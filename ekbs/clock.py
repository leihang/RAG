"""北京时间。

SQLite 的 ``datetime('now')`` 是 UTC。问答、审计、文档更新这些给人看的时间
统一用 ``datetime('now', '+8 hours')``。中国没有夏令时，所以写死 +8，
不跟操作系统时区走（生产机若是 UTC，``localtime`` 仍会偏 8 小时）。

和 Unix 时间戳算年龄时要注意：``strftime('%s', 墙钟)`` 会把不带时区的字符串
当成 UTC。库存的是北京墙钟，要么现在这一侧用 ``strftime('%s','now','+8 hours')``
（两边同样多算 8 小时，差值是真秒数），要么把墙钟减回 UTC：
``strftime('%s', 墙钟, '-8 hours')``。
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


def now_naive(now: datetime | None = None) -> datetime:
    """当前北京时间，去掉 tzinfo，方便和库里的墙钟字符串比较。"""
    if now is None:
        return datetime.now(SHANGHAI).replace(tzinfo=None)
    if now.tzinfo is not None:
        return now.astimezone(SHANGHAI).replace(tzinfo=None)
    return now
