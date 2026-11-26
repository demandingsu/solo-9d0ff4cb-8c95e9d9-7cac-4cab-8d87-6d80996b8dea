"""运行配置。

所有路径/参数均可通过环境变量覆盖，便于容器与测试使用。
"""
from __future__ import annotations

import os
from pathlib import Path


def _default_db_path() -> str:
    return os.environ.get("LEDGER_DB", "data/museum_light.db")


DATABASE_PATH: str = _default_db_path()
DB_BUSY_TIMEOUT_MS: int = int(os.environ.get("LEDGER_BUSY_TIMEOUT_MS", "30000"))

# 用量字段的输出小数位（仅显示层舍入；额度判定一律用精确有理数，见 ledger.exact，
# 不再使用任何浮点容差）
ROUND_DIGITS: int = 6


def ensure_db_dir(path: str | None = None) -> None:
    """确保 SQLite 文件的父目录存在（内存库除外）。"""
    target = path or DATABASE_PATH
    if target == ":memory:":
        return
    Path(target).expanduser().parent.mkdir(parents=True, exist_ok=True)
