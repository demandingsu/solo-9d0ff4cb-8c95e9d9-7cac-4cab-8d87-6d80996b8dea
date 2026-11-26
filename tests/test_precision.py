"""额度判定的精确核算回归测试。

每个 SQLite REAL 按最短往返十进制表示精确核算（ledger.exact），
签单 / 补报撤单 / 台账 over_limit 都不再受浮点与显示舍入影响；
用量字段仍按 6 位小数精度返回。
"""
from __future__ import annotations

import tracemalloc

import pytest

from app import ledger
from app.errors import LedgerError


def make_exhibit(client, limit, code=None):
    payload = {"name": "精确核算-纸本展品", "lux_minute_limit": limit}
    if code:
        payload["code"] = code
    r = client.post("/api/exhibits", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def make_order(client, exhibit_id, lux, minutes, **extra):
    return client.post("/api/orders", json={
        "exhibit_id": exhibit_id, "planned_lux": lux, "minutes": minutes, **extra})


def light(client, order):
    r = client.post(f"/api/orders/{order['id']}/light",
                    json={"voucher_code": order["voucher_code"]})
    assert r.status_code == 200, r.text
    return r


# --------------------------------------------------------------------------- #
# 签单核额
# --------------------------------------------------------------------------- #
def test_tiny_remainder_signs_when_exactly_full(client):
    """题目场景：额度 1，先签 0.9999996，再签 0.0000004 必须恰好满额放行。"""
    ex = make_exhibit(client, 1)
    eid = ex["id"]

    r1 = make_order(client, eid, 0.9999996, 1)
    assert r1.status_code == 201, r1.text

    r2 = make_order(client, eid, 0.0000004, 1)  # 0.9999996 + 0.0000004 == 1 恰好满额
    assert r2.status_code == 201, r2.text

    # 恰好满额后再申领任何正数都拒签，且拒签不占额度
    blocked = make_order(client, eid, 0.0000001, 1)
    assert blocked.status_code == 409
    detail = blocked.json()["error"]
    assert detail["code"] == "QUOTA_EXCEEDED"
    assert detail["details"]["available_quota_lux_min"] == 0.0

    view = client.get(f"/api/exhibits/{eid}/ledger").json()
    assert view["order_count"] == 2  # 被拒的单没有落库占额
    assert view["total_occupied_lux_min"] == 1.0
    assert view["remaining_quota_lux_min"] == 0.0
    assert view["over_limit"] is False

    # 台账口径不变：拒签后仍然可以查询，额度保持恰好满额
    again = make_order(client, eid, 0.0000001, 1)
    assert again.status_code == 409


def test_float_trap_exact_full_signs(client):
    """0.1×3 在二进制浮点下是 0.30000000000000004，精确核算下恰等于 0.3。"""
    ex = make_exhibit(client, 0.3)
    eid = ex["id"]

    r = make_order(client, eid, 0.1, 3)
    assert r.status_code == 201, r.text

    view = client.get(f"/api/exhibits/{eid}/ledger").json()
    assert view["total_occupied_lux_min"] == 0.3
    assert view["over_limit"] is False

    assert make_order(client, eid, 0.1, 1).status_code == 409


def test_over_quota_claim_rejected_without_reserving(client):
    """超额申领：拒签且不占额度，台账保持原样。"""
    ex = make_exhibit(client, 1)
    eid = ex["id"]
    assert make_order(client, eid, 0.6, 1).status_code == 201

    blocked = make_order(client, eid, 0.4, 2)  # 0.6 + 0.8 > 1
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "QUOTA_EXCEEDED"

    view = client.get(f"/api/exhibits/{eid}/ledger").json()
    assert view["order_count"] == 1
    assert view["reserved_lux_min"] == 0.6
    assert view["remaining_quota_lux_min"] == 0.4

    # 额度内仍可正常签单
    ok = make_order(client, eid, 0.4, 1)
    assert ok.status_code == 201


def test_non_finite_inputs_rejected(client, db_path):
    ex = make_exhibit(client, 10)
    eid = ex["id"]

    # API 层：非标准 JSON 的 Infinity / NaN 被 422 拒绝
    for bad in ("Infinity", "-Infinity", "NaN"):
        r = client.post(
            "/api/orders",
            content=f'{{"exhibit_id": {eid}, "planned_lux": {bad}, "minutes": 1}}',
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 422, bad
        r = client.post(
            "/api/exhibits",
            content=f'{{"name": "x", "lux_minute_limit": {bad}}}',
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 422, bad

    # 服务层：同样拒绝非有限值，不会写坏账库
    with pytest.raises(LedgerError):
        ledger.create_order(eid, float("inf"), 1)
    with pytest.raises(LedgerError):
        ledger.create_exhibit("bad", float("nan"))

    order = make_order(client, eid, 1, 1).json()
    light(client, order)
    with pytest.raises(LedgerError) as excinfo:
        ledger.submit_report(order["id"], [(1, float("inf"))])
    assert excinfo.value.code == "LUX_INVALID"


# --------------------------------------------------------------------------- #
# 补报核额：不错撤、不漏撤
# --------------------------------------------------------------------------- #
def test_report_does_not_revoke_when_exactly_at_limit(client):
    """补报后精确合计恰等于上限：一张都不撤（旧逻辑会因舍入错撤）。"""
    ex = make_exhibit(client, 0.9999999)
    eid = ex["id"]
    s = make_order(client, eid, 0.0000001, 1).json()   # 待开灯单，预留 1e-7
    big = make_order(client, eid, 0.9999998, 1).json()  # 0.9999998，签后恰好满额
    light(client, big)

    r = client.post("/api/reports", json={
        "order_id": big["id"], "readings": [{"minute_seq": 1, "lux": 0.9999998}]})
    assert r.status_code == 200, r.text
    body = r.json()
    # 精确合计 0.9999998 + 0.0000001 == 0.9999999 == 上限，不超不撤
    assert body["revoked_orders"] == []
    assert body["exhibit_totals"]["over_limit"] is False

    view = client.get(f"/api/exhibits/{eid}/ledger").json()
    status = {o["id"]: o["status"] for o in view["orders"]}
    assert status[s["id"]] == "signed"
    assert view["over_limit"] is False


def test_report_revokes_when_exactly_over_limit(client):
    """补报后精确合计超限 5e-8：必须撤（旧逻辑舍入后漏撤）。"""
    ex = make_exhibit(client, 1)
    eid = ex["id"]
    big = make_order(client, eid, 0.9999996, 1).json()
    s = make_order(client, eid, 0.0000004, 1).json()  # 签后恰好满额
    light(client, big)

    # 迟报实测 0.99999965 > 计划 0.9999996：精确合计 1.00000005 > 1
    r = client.post("/api/reports", json={
        "order_id": big["id"], "readings": [{"minute_seq": 1, "lux": 0.99999965}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert [o["id"] for o in body["revoked_orders"]] == [s["id"]]
    totals = body["exhibit_totals"]
    assert totals["over_limit"] is False
    assert totals["actual_consumption_lux_min"] == 1.0  # 0.99999965 按 6 位小数显示
    assert totals["reserved_lux_min"] == 0.0

    view = client.get(f"/api/exhibits/{eid}/ledger").json()
    status = {o["id"]: o["status"] for o in view["orders"]}
    assert status[s["id"]] == "revoked"
    assert status[big["id"]] == "lit"
    assert view["over_limit"] is False


def test_report_revocation_stops_exactly_at_limit(client):
    """撤单后恰好回到上限：立即停撤，over_limit 按精确合计为 False。"""
    ex = make_exhibit(client, 1)
    eid = ex["id"]
    big = make_order(client, eid, 0.9999996, 1).json()
    s = make_order(client, eid, 0.0000004, 1).json()
    light(client, big)

    # 实测顶格 1.0：合计 1.0000004 > 1，撤掉 S(-0.0000004) 后恰为 1.0
    r = client.post("/api/reports", json={
        "order_id": big["id"], "readings": [{"minute_seq": 1, "lux": 1.0}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert [o["id"] for o in body["revoked_orders"]] == [s["id"]]
    totals = body["exhibit_totals"]
    assert totals["total_occupied_lux_min"] == 1.0
    assert totals["remaining_quota_lux_min"] == 0.0
    assert totals["over_limit"] is False


def test_reported_minute_replaces_reservation_exactly(client):
    """补报用每分钟最高实测替换该分钟预留；未报分钟仍按计划占用。"""
    ex = make_exhibit(client, 10)
    eid = ex["id"]
    order = make_order(client, eid, 0.1, 3).json()
    light(client, order)

    r = client.post("/api/reports", json={
        "order_id": order["id"], "readings": [{"minute_seq": 1, "lux": 0.2}]})
    assert r.status_code == 200, r.text
    totals = r.json()["exhibit_totals"]
    assert totals["actual_consumption_lux_min"] == 0.2
    assert totals["reserved_lux_min"] == 0.2   # 未报 2 分钟 × 0.1
    assert totals["total_occupied_lux_min"] == 0.4

    # 同分钟报更低值不替换（取最高），新分钟照实入账
    r = client.post("/api/reports", json={
        "order_id": order["id"],
        "readings": [{"minute_seq": 1, "lux": 0.15}, {"minute_seq": 2, "lux": 0.05}]})
    assert r.status_code == 200, r.text
    totals = r.json()["exhibit_totals"]
    assert totals["actual_consumption_lux_min"] == 0.25  # max(0.2,0.15)+0.05
    assert totals["reserved_lux_min"] == 0.1


# --------------------------------------------------------------------------- #
# 核额内存：不随每单已报分钟数增长
# --------------------------------------------------------------------------- #
def _report_range(order_id, lo, hi, chunk=2000):
    for start in range(lo, hi + 1, chunk):
        ledger.submit_report(
            order_id, [(seq, 1.0) for seq in range(start, min(start + chunk, hi + 1))])


def _peak_of_rejected_signing(exhibit_id):
    def attempt():
        try:
            ledger.create_order(exhibit_id, 2, 1)  # 超额被拒，不新增单据
        except LedgerError as exc:
            assert exc.code == "QUOTA_EXCEEDED"

    if tracemalloc.is_tracing():
        tracemalloc.stop()
    tracemalloc.start()
    try:
        attempt()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak


def test_quota_check_memory_flat_in_reported_minutes(db_path):
    """签单核额只保留逐单汇总：已报分钟 1k → 20k，峰值内存基本不变。"""
    ex = ledger.create_exhibit("内存-纸本", 20000)
    eid = ex["id"]
    order = ledger.create_order(eid, 1, 20000)
    ledger.light_order(order["id"], order["voucher_code"])

    _report_range(order["id"], 1, 1000)
    peak_1k = _peak_of_rejected_signing(eid)

    _report_range(order["id"], 1001, 20000)
    peak_20k = _peak_of_rejected_signing(eid)

    growth = peak_20k - peak_1k
    print(f"\n[mem] 1k minutes peak={peak_1k}B, 20k minutes peak={peak_20k}B, "
          f"growth={growth}B")
    # 流式逐单汇总下增长应接近 0；留 256KiB 余量防环境噪声。
    # 若退化为把分钟明细读入内存，20k 行将多出数 MiB，必然触发失败。
    assert growth < 256 * 1024
