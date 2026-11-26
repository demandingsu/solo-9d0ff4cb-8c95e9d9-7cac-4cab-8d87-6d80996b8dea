"""核心记账领域逻辑（与 HTTP 框架无关，可被测试 / Demo / 脚本直接调用）。

占用口径（单位均为 lux·分钟）
-----------------------------
* ``signed``  已签单未开灯：``预留 = 计划照度 × 分钟数``，实耗 0；
* ``lit``     已开灯：
    - 已补报的分钟：实耗 = 每分钟历史最高实测值之和（补报的最高实测替换该分钟预留）；
    - 未补报的分钟：仍按计划照度预留；
* ``revoked`` 已撤销：实耗 / 预留均为 0。

总占用 = 实耗 + 预留。签单时要求 ``总占用 + 本单计划量 <= 上限``
（加上本单预留恰好满额时照常签发，超额则拒签且不占额度）；
补报提交后若确实超限，在同一个 ``BEGIN IMMEDIATE`` 事务内，从最近签发的
``signed`` 单开始（按 id 倒序）逐单撤销，直到回到上限内或没有可撤单。

精确核算
--------
所有额度判定（签单核额、补报撤单、台账 ``over_limit``）都在有理数域进行：
SQLite REAL 读出后按 ``repr`` 的最短往返十进制表示转成 :func:`exact`
（``Fraction(Decimal(repr(x)))``），加、减、乘与比较全程精确，
既不引入二进制浮点舍入，也不与输出层的 6 位小数舍入耦合。
因此“0.9999996 + 0.0000004 = 1 恰好满额”这类边界不会再被误判。
库表结构不变（仍是 REAL 列），旧库可直接续用。
用量字段在输出时仍统一按 6 位小数精度返回（:func:`r6`），
``over_limit`` 等判定字段一律按精确合计给出。

内存
----
签单 / 补报核额只保留“逐单汇总”（每单一个精确实耗累加器 + 已报分钟计数），
分钟级读数以游标逐行流式累计，额外内存不随每单已报分钟数增长。
"""
from __future__ import annotations

import math
import secrets
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
from typing import Any, Iterable

from . import config, db
from .errors import LedgerError

STATUS_LABELS = {
    "signed": "已签单·待开灯",
    "lit": "已开灯",
    "revoked": "已撤销",
}

ZERO = Fraction(0)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def exact(value: float | int | Fraction | None) -> Fraction:
    """把一个 SQLite REAL（或 int）按最短往返十进制表示转成精确有理数。

    ``repr(float)`` 是能往返回同一 REAL 值的最短十进制串；``Decimal`` 精确
    解析该串，``Fraction`` 再精确持有它。后续合计与比较全部在有理数域完成，
    不受二进制浮点舍入影响。``None`` 按 0 处理。
    """
    if value is None:
        return ZERO
    if isinstance(value, Fraction):
        return value
    return Fraction(Decimal(repr(float(value))))


def r6(value: Fraction | float | int | None) -> float:
    """用量字段输出：统一舍入到 6 位小数（仅显示层舍入，不参与任何额度判定）。"""
    if value is None:
        return 0.0
    return round(float(value) + 0.0, config.ROUND_DIGITS)


def _finite_float(value: Any, code: str, message: str) -> float:
    """把输入校验并转成有限浮点数；非数 / 非有限一律 422。"""
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise LedgerError(code, message, status_code=422) from None
    if not math.isfinite(result):
        raise LedgerError(code, message, status_code=422)
    return result


# --------------------------------------------------------------------------- #
# 展品
# --------------------------------------------------------------------------- #
def create_exhibit(
    name: str,
    lux_minute_limit: float,
    *,
    code: str | None = None,
    category: str = "paper",
) -> dict[str, Any]:
    db.init_db()
    limit = _finite_float(
        lux_minute_limit, "LIMIT_INVALID", "累计光照上限必须是有限的正数"
    )
    if limit <= 0:
        raise LedgerError(
            "LIMIT_INVALID", "累计光照上限必须是有限的正数", status_code=422
        )
    ts = now_iso()
    with db.immediate_transaction() as conn:
        try:
            cur = conn.execute(
                """INSERT INTO exhibits(code, name, category, lux_minute_limit, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (code, name, category, limit, ts),
            )
        except sqlite3.IntegrityError as exc:
            raise LedgerError(
                "EXHIBIT_CODE_EXISTS",
                f"展品编号 {code!r} 已存在",
                status_code=409,
            ) from exc
        exhibit_id = cur.lastrowid
        row = conn.execute("SELECT * FROM exhibits WHERE id=?", (exhibit_id,)).fetchone()
    return dict(row)


def list_exhibits() -> list[dict[str, Any]]:
    db.init_db()
    with db.read_connection() as conn:
        rows = conn.execute("SELECT * FROM exhibits ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def list_exhibit_summaries() -> list[dict[str, Any]]:
    """展品列表 + 每个展品的实耗/预留/单状态计数，方便总览查询。"""
    summaries: list[dict[str, Any]] = []
    for exhibit in list_exhibits():
        ledger_view = get_ledger(exhibit["id"])
        status_counts = {"signed": 0, "lit": 0, "revoked": 0}
        for order in ledger_view["orders"]:
            status_counts[order["status"]] = status_counts.get(order["status"], 0) + 1
        summaries.append({
            **exhibit,
            "actual_consumption_lux_min": ledger_view["actual_consumption_lux_min"],
            "reserved_lux_min": ledger_view["reserved_lux_min"],
            "total_occupied_lux_min": ledger_view["total_occupied_lux_min"],
            "remaining_quota_lux_min": ledger_view["remaining_quota_lux_min"],
            "over_limit": ledger_view["over_limit"],
            "order_status_counts": status_counts,
        })
    return summaries


def _get_exhibit_row(conn: sqlite3.Connection, exhibit_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM exhibits WHERE id=?", (exhibit_id,)).fetchone()
    if row is None:
        raise LedgerError("EXHIBIT_NOT_FOUND", f"展品 {exhibit_id} 不存在", status_code=404)
    return row


# --------------------------------------------------------------------------- #
# 占用计算（精确核算）
# --------------------------------------------------------------------------- #
_ORDERS_SQL = """
SELECT o.*
  FROM orders o
 WHERE o.exhibit_id = ?
 ORDER BY o.id DESC
"""

# 分钟级读数逐行流式读取：核额只累积“逐单汇总”，内存不随每单已报分钟数增长
_READINGS_STREAM_SQL = """
SELECT m.order_id, m.max_lux
  FROM minute_readings m
  JOIN orders o ON o.id = m.order_id
 WHERE o.exhibit_id = ?
 ORDER BY m.order_id, m.minute_seq
"""


def _reading_totals(
    conn: sqlite3.Connection, exhibit_id: int
) -> dict[int, list[Any]]:
    """逐单汇总已补报分钟：``{order_id: [精确实耗 Fraction, 已报分钟数]}``。

    游标逐行流式累计，不把分钟级明细展开到内存：
    额外内存只随单据数增长，不随每单已报分钟数增长。
    """
    totals: dict[int, list[Any]] = {}
    cursor = conn.execute(_READINGS_STREAM_SQL, (exhibit_id,))
    for order_id, max_lux in cursor:
        slot = totals.get(order_id)
        if slot is None:
            slot = [ZERO, 0]
            totals[order_id] = slot
        slot[0] += exact(max_lux)
        slot[1] += 1
    return totals


def _order_amounts(
    row: sqlite3.Row | dict[str, Any],
    reading_slot: list[Any] | None,
) -> tuple[Fraction, Fraction]:
    """返回某张单的 (精确实耗, 精确预留)。"""
    status = row["status"]
    if status == "revoked":
        return ZERO, ZERO
    planned = exact(row["planned_lux"])
    minutes = int(row["minutes"])
    if status == "signed":
        return ZERO, planned * minutes
    # lit：已报分钟按历史最高实测计实耗，未报分钟仍按计划照度预留
    actual = reading_slot[0] if reading_slot else ZERO
    reported = reading_slot[1] if reading_slot else 0
    unreported = max(0, minutes - reported)
    return actual, planned * unreported


def _totals(
    conn: sqlite3.Connection, exhibit_id: int
) -> tuple[Fraction, Fraction, list[sqlite3.Row], dict[int, list[Any]]]:
    """返回 (精确实耗合计, 精确预留合计, 订单行, 逐单读数汇总)。

    合计全程为精确有理数，不做任何舍入；舍入只发生在输出层 :func:`r6`。
    """
    rows = conn.execute(_ORDERS_SQL, (exhibit_id,)).fetchall()
    readings = _reading_totals(conn, exhibit_id)
    actual = ZERO
    reserved = ZERO
    for row in rows:
        a, r = _order_amounts(row, readings.get(row["id"]))
        actual += a
        reserved += r
    return actual, reserved, rows, readings


def _readings_map(conn: sqlite3.Connection, exhibit_id: int) -> dict[int, list[dict[str, Any]]]:
    rows = conn.execute(
        """
        SELECT m.order_id, m.minute_seq, m.max_lux, m.report_count, m.updated_at
          FROM minute_readings m
          JOIN orders o ON o.id = m.order_id
         WHERE o.exhibit_id = ?
         ORDER BY m.order_id, m.minute_seq
        """,
        (exhibit_id,),
    ).fetchall()
    grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        item = dict(row)
        item["max_lux"] = r6(item["max_lux"])
        grouped[row["order_id"]].append(item)
    return grouped


def _serialize_order(
    row: sqlite3.Row | dict[str, Any],
    reading_slot: list[Any] | None = None,
    readings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    d = dict(row)
    actual, reserved = _order_amounts(row, reading_slot)
    minutes = int(d["minutes"])
    reported_count = int(reading_slot[1]) if reading_slot else 0
    planned_total = exact(d["planned_lux"]) * minutes
    out: dict[str, Any] = {
        "id": d["id"],
        "order_no": d["order_no"],
        "voucher_code": d["voucher_code"],
        "exhibit_id": d["exhibit_id"],
        "case_code": d["case_code"],
        "note": d["note"],
        "planned_lux": r6(d["planned_lux"]),
        "minutes": minutes,
        "planned_total_lux_min": r6(planned_total),
        "status": d["status"],
        "status_label": STATUS_LABELS[d["status"]],
        "reported_minute_count": reported_count,
        "actual_consumption_lux_min": r6(actual),
        "reserved_lux_min": r6(reserved),
        "occupied_lux_min": r6(actual + reserved),
        "signed_at": d["signed_at"],
        "lit_at": d["lit_at"],
        "revoked_at": d["revoked_at"],
        "revoke_reason": d["revoke_reason"],
        "revoked_by_batch_id": d["revoked_by_batch_id"],
        "readings": readings or [],
    }
    return out


def get_ledger(exhibit_id: int) -> dict[str, Any]:
    """查询展品的实耗、预留与全部单子状态；over_limit 按精确合计判定。"""
    db.init_db()
    with db.read_connection() as conn:
        exhibit = _get_exhibit_row(conn, exhibit_id)
        actual, reserved, rows, reading_totals = _totals(conn, exhibit_id)
        readings_map = _readings_map(conn, exhibit_id)
        orders = [
            _serialize_order(row, reading_totals.get(row["id"]), readings_map.get(row["id"], []))
            for row in rows
        ]

    limit = exact(exhibit["lux_minute_limit"])
    occupied = actual + reserved
    return {
        "exhibit": {
            "id": exhibit["id"],
            "code": exhibit["code"],
            "name": exhibit["name"],
            "category": exhibit["category"],
            "lux_minute_limit": r6(limit),
            "created_at": exhibit["created_at"],
        },
        "actual_consumption_lux_min": r6(actual),
        "reserved_lux_min": r6(reserved),
        "total_occupied_lux_min": r6(occupied),
        "remaining_quota_lux_min": r6(limit - occupied),
        "over_limit": occupied > limit,
        "order_count": len(orders),
        "orders": orders,
    }


def get_order(order_id: int) -> dict[str, Any]:
    db.init_db()
    with db.read_connection() as conn:
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise LedgerError("ORDER_NOT_FOUND", f"亮灯单 {order_id} 不存在", status_code=404)
        reading_rows = conn.execute(
            "SELECT minute_seq, max_lux, report_count, updated_at "
            "FROM minute_readings WHERE order_id=? ORDER BY minute_seq",
            (order_id,),
        ).fetchall()
        slot = [ZERO, 0]
        readings = []
        for rr in reading_rows:
            slot[0] += exact(rr["max_lux"])
            slot[1] += 1
            item = dict(rr)
            item["max_lux"] = r6(item["max_lux"])
            readings.append(item)
        return _serialize_order(row, slot, readings)


# --------------------------------------------------------------------------- #
# 签单 + 预留
# --------------------------------------------------------------------------- #
def _new_order_no(conn: sqlite3.Connection) -> str:
    for _ in range(5):
        candidate = "LO-" + datetime.now(timezone.utc).strftime("%Y%m%d") + "-" + secrets.token_hex(3).upper()
        exists = conn.execute("SELECT 1 FROM orders WHERE order_no=?", (candidate,)).fetchone()
        if not exists:
            return candidate
    raise LedgerError("ORDER_NO_GEN_FAILED", "生成单号失败，请重试", status_code=500)


def create_order(
    exhibit_id: int,
    planned_lux: float,
    minutes: int,
    *,
    case_code: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """额度足够才签单，并把计划量全额预留。

    核额用精确合计：加上本单预留恰好满额时照常签发；确实超额才拒签，
    拒签发生在写库之前，不占任何额度。
    """
    db.init_db()
    planned = _finite_float(
        planned_lux, "PLANNED_LUX_INVALID", "计划照度必须是有限的非负数"
    )
    if planned < 0:
        raise LedgerError(
            "PLANNED_LUX_INVALID", "计划照度必须是有限的非负数", status_code=422
        )
    minutes = int(minutes)
    if minutes < 1:
        raise LedgerError("MINUTES_INVALID", "亮灯分钟数必须是正整数", status_code=422)
    planned_total = exact(planned) * minutes
    with db.immediate_transaction() as conn:
        exhibit = _get_exhibit_row(conn, exhibit_id)
        limit = exact(exhibit["lux_minute_limit"])
        actual, reserved, _, _ = _totals(conn, exhibit_id)
        occupied = actual + reserved
        if occupied + planned_total > limit:
            raise LedgerError(
                "QUOTA_EXCEEDED",
                "累计光照额度不足，无法签单",
                status_code=409,
                details={
                    "exhibit_id": exhibit_id,
                    "lux_minute_limit": r6(limit),
                    "actual_consumption_lux_min": r6(actual),
                    "reserved_lux_min": r6(reserved),
                    "occupied_lux_min": r6(occupied),
                    "requested_planned_lux": r6(planned),
                    "requested_minutes": minutes,
                    "requested_lux_min": r6(planned_total),
                    "available_quota_lux_min": r6(limit - occupied),
                },
            )

        order_no = _new_order_no(conn)
        voucher = secrets.token_hex(6)
        ts = now_iso()
        try:
            cur = conn.execute(
                """INSERT INTO orders(order_no, voucher_code, exhibit_id, case_code, note,
                                     planned_lux, minutes, status, signed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'signed', ?)""",
                (order_no, voucher, exhibit_id, case_code, note,
                 planned, minutes, ts),
            )
        except sqlite3.IntegrityError as exc:  # 凭证/单号极小概率碰撞
            raise LedgerError("ORDER_CREATE_CONFLICT", "签单冲突，请重试", status_code=409) from exc
        order_id = cur.lastrowid
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        return _serialize_order(row)


# --------------------------------------------------------------------------- #
# 凭单开灯
# --------------------------------------------------------------------------- #
def light_order(
    order_id: int,
    voucher_code: str,
    *,
    case_code: str | None = None,
) -> dict[str, Any]:
    """单子有效（存在、凭证匹配、signed）且从未开过灯才放行。"""
    db.init_db()
    with db.immediate_transaction() as conn:
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise LedgerError("ORDER_NOT_FOUND", f"亮灯单 {order_id} 不存在", status_code=404)
        if not voucher_code or not secrets.compare_digest(str(row["voucher_code"]), str(voucher_code)):
            raise LedgerError("VOUCHER_INVALID", "亮灯凭证无效，拒绝开灯", status_code=403)
        if case_code and row["case_code"] and case_code != row["case_code"]:
            raise LedgerError(
                "CASE_MISMATCH",
                "展柜编号与签单展柜不一致，拒绝开灯",
                status_code=409,
                details={"order_case_code": row["case_code"], "request_case_code": case_code},
            )
        if row["status"] == "lit":
            raise LedgerError(
                "ORDER_ALREADY_LIT",
                "该单已开过灯，不能重复开灯",
                status_code=409,
                details={"order_id": order_id, "lit_at": row["lit_at"]},
            )
        if row["status"] == "revoked":
            raise LedgerError(
                "ORDER_REVOKED",
                "该单已因累计光照超额被撤销，拒绝开灯",
                status_code=409,
                details={"order_id": order_id, "revoked_at": row["revoked_at"],
                         "revoke_reason": row["revoke_reason"]},
            )

        ts = now_iso()
        cur = conn.execute(
            "UPDATE orders SET status='lit', lit_at=? "
            "WHERE id=? AND status='signed' AND voucher_code=?",
            (ts, order_id, voucher_code),
        )
        if cur.rowcount != 1:
            # 并发下被别的事务抢先改了状态（理论上 IMMEDIATE 锁内不会发生）
            fresh = conn.execute("SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()
            raise LedgerError(
                "ORDER_STATE_CONFLICT",
                "开灯状态竞争失败，请刷新后确认",
                status_code=409,
                details={"current_status": fresh["status"] if fresh else None},
            )
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        return _serialize_order(row)


# --------------------------------------------------------------------------- #
# 分批补报 + 最高值合并 + 超额撤单（同一事务）
# --------------------------------------------------------------------------- #
Reading = tuple[int, float]


def submit_report(order_id: int, readings: Iterable[Reading]) -> dict[str, Any]:
    db.init_db()
    items = list(readings)
    if not items:
        raise LedgerError("EMPTY_REPORT", "补报内容不能为空", status_code=422)

    with db.immediate_transaction() as conn:
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise LedgerError("ORDER_NOT_FOUND", f"亮灯单 {order_id} 不存在", status_code=404)
        if row["status"] != "lit":
            raise LedgerError(
                "REPORT_ONLY_FOR_LIT_ORDER",
                "只有已开灯的单子才能补报照度",
                status_code=409,
                details={"order_id": order_id, "status": row["status"],
                         "status_label": STATUS_LABELS[row["status"]]},
            )

        minutes = int(row["minutes"])
        bad_minutes = sorted({int(m) for m, _ in items if int(m) < 1 or int(m) > minutes})
        if bad_minutes:
            raise LedgerError(
                "MINUTE_OUT_OF_RANGE",
                f"分钟序号必须在 1..{minutes} 之间",
                status_code=422,
                details={"order_id": order_id, "minutes": minutes,
                         "invalid_minute_seq": bad_minutes},
            )
        bad_lux: list[Any] = []
        for _, lux in items:
            try:
                lux_value = float(lux)
            except (TypeError, ValueError):
                bad_lux.append(lux)
                continue
            if not math.isfinite(lux_value) or lux_value < 0:
                bad_lux.append(lux)
        if bad_lux:
            raise LedgerError("LUX_INVALID", "照度必须是有限的非负数", status_code=422)

        ts = now_iso()
        batch_cur = conn.execute(
            "INSERT INTO report_batches(order_id, received_at, item_count) VALUES (?, ?, ?)",
            (order_id, ts, len(items)),
        )
        batch_id = batch_cur.lastrowid

        conn.executemany(
            "INSERT INTO reading_observations(batch_id, order_id, minute_seq, lux, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [(batch_id, order_id, int(seq), float(lux), ts) for seq, lux in items],
        )

        # 本批次内同一分钟多条：先在批次内取 max 与条数
        batch_max: dict[int, float] = {}
        batch_count: dict[int, int] = defaultdict(int)
        for seq, lux in items:
            seq = int(seq)
            lux = float(lux)
            batch_count[seq] += 1
            if seq not in batch_max or lux > batch_max[seq]:
                batch_max[seq] = lux

        for seq, max_lux in batch_max.items():
            conn.execute(
                """
                INSERT INTO minute_readings(order_id, minute_seq, max_lux, report_count, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(order_id, minute_seq) DO UPDATE SET
                    max_lux      = MAX(minute_readings.max_lux, excluded.max_lux),
                    report_count = minute_readings.report_count + excluded.report_count,
                    updated_at   = excluded.updated_at
                """,
                (order_id, seq, max_lux, batch_count[seq], ts),
            )

        exhibit_id = int(row["exhibit_id"])
        exhibit = _get_exhibit_row(conn, exhibit_id)
        limit = exact(exhibit["lux_minute_limit"])

        # 实测入账后按精确合计判定：确实超额才撤单。
        # 撤单只释放 signed 单的预留，用精确余额逐笔扣减，无需重复全量汇总。
        actual, reserved, _, _ = _totals(conn, exhibit_id)
        occupied = actual + reserved

        revoked: list[dict[str, Any]] = []
        while occupied > limit:
            victim = conn.execute(
                "SELECT * FROM orders WHERE exhibit_id=? AND status='signed' "
                "ORDER BY id DESC LIMIT 1",
                (exhibit_id,),
            ).fetchone()
            if victim is None:
                break  # 无单可撤：已发生的实耗保留，账面如实超额

            freed = exact(victim["planned_lux"]) * int(victim["minutes"])
            reason = (
                f"补报批次 #{batch_id} 入账后总占用 {r6(occupied)} lux·min "
                f"超过上限 {r6(limit)} lux·min，按最近签发未开灯单优先撤销"
            )
            revoke_ts = now_iso()
            cur = conn.execute(
                "UPDATE orders SET status='revoked', revoked_at=?, revoke_reason=?, "
                "revoked_by_batch_id=? WHERE id=? AND status='signed'",
                (revoke_ts, reason, batch_id, victim["id"]),
            )
            if cur.rowcount != 1:
                raise LedgerError(
                    "REVOKE_CONFLICT",
                    "撤单时状态发生竞争，事务回滚",
                    status_code=409,
                    details={"order_id": victim["id"]},
                )
            occupied -= freed
            reserved -= freed
            revoked.append({
                "id": victim["id"],
                "order_no": victim["order_no"],
                "exhibit_id": victim["exhibit_id"],
                "planned_lux": r6(victim["planned_lux"]),
                "minutes": victim["minutes"],
                "freed_lux_min": r6(freed),
                "revoked_at": revoke_ts,
                "revoke_reason": reason,
            })

        merged_rows = conn.execute(
            "SELECT minute_seq, max_lux, report_count, updated_at "
            "FROM minute_readings WHERE order_id=? ORDER BY minute_seq",
            (order_id,),
        ).fetchall()
        merged = []
        slot = [ZERO, 0]
        for mr in merged_rows:
            slot[0] += exact(mr["max_lux"])
            slot[1] += 1
            d = dict(mr)
            d["max_lux"] = r6(mr["max_lux"])
            merged.append(d)

        # 被补报的单是 lit，不会被撤单循环选中，直接重读序列化
        target = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        order_summary = _serialize_order(target, slot, merged)

        return {
            "report_batch_id": batch_id,
            "order_id": order_id,
            "received_items": len(items),
            "merged_minute_readings": merged,
            "order": order_summary,
            "revoked_orders": revoked,
            "exhibit_totals": {
                "exhibit_id": exhibit_id,
                "lux_minute_limit": r6(limit),
                "actual_consumption_lux_min": r6(actual),
                "reserved_lux_min": r6(reserved),
                "total_occupied_lux_min": r6(occupied),
                "remaining_quota_lux_min": r6(limit - occupied),
                "over_limit": occupied > limit,
            },
        }
