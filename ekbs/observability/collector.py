"""把各进程内的指标快照低频写入共享 SQLite；告警仍只由 scheduler 判定。"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Mapping

from ekbs.db import Database
from ekbs.logging import get_logger
from ekbs.observability.metrics import snapshot

log = get_logger(component="observability.collector")

FLUSH_INTERVAL_SECONDS = 60.0


def flush_process_metrics(
    database: Database,
    *,
    values: Mapping[str, float] | None = None,
) -> int:
    """写入主机值与本进程快照，返回本次快照中的进程指标数。"""
    in_process = snapshot()
    rows: list[tuple[str, float, str | None]] = [
        (name, float(value), None) for name, value in (values or {}).items()
    ]
    rows.extend(
        (
            name,
            float(value),
            json.dumps(labels, ensure_ascii=False) if labels else None,
        )
        for name, value, labels in in_process
    )
    if not rows:
        return 0
    with database.sync_connect() as conn:
        conn.executemany(
            "INSERT INTO ekbs_metric(name, value, labels, created_at) "
            "VALUES (?, ?, ?, datetime('now', '+8 hours'))",
            rows,
        )
        conn.commit()
    return len(in_process)


async def flush_process_metrics_async(database: Database, *, service: str) -> None:
    try:
        await asyncio.to_thread(flush_process_metrics, database)
    except Exception as exc:  # noqa: BLE001 - 监控失败不能拖垮主服务
        log.error("process_metrics_flush_failed", service=service, error=str(exc)[:200])


async def metrics_flush_loop(database: Database, *, service: str) -> None:
    while True:
        await flush_process_metrics_async(database, service=service)
        await asyncio.sleep(FLUSH_INTERVAL_SECONDS)


async def stop_metrics_flush(
    task: asyncio.Task[None],
    database: Database,
    *,
    service: str,
) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await flush_process_metrics_async(database, service=service)
