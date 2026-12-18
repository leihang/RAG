"""缓存过期清理：同步入口必须能在线程池（无事件循环）里工作。

回归背景（2026-11-23 实测）：``job_cache_cleanup`` 曾用
``asyncio.get_event_loop().create_task(...)``，而 APScheduler 的同步作业跑在线程池里，
那里没有事件循环 → Python 3.11 抛 ``RuntimeError: There is no current event loop in thread``。
该作业因此连续 12 天每次触发都失败，``ekbs_cache`` 的过期行从 11-11 累积到 11-23
（1,103 条 / 约 19MB），从未被真正清过。
"""

from __future__ import annotations

import concurrent.futures
import time

from ekbs.scheduler import job_cache_cleanup


def _insert(runtime, key: str, expires_at: int) -> None:
    with runtime.db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_cache(cache_key, value, expires_at) VALUES (?, ?, ?)",
            (key, "v", expires_at),
        )
        conn.commit()


def test_cleanup_expired_sync_removes_only_expired(runtime) -> None:
    now = int(time.time())
    _insert(runtime, "ekbs:cache:embed:old", now - 10)
    _insert(runtime, "ekbs:cache:embed:new", now + 3600)

    removed = runtime.cache.cleanup_expired_sync()

    assert removed == 1
    with runtime.db.sync_connect() as conn:
        keys = {row["cache_key"] for row in conn.execute("SELECT cache_key FROM ekbs_cache")}
    assert keys == {"ekbs:cache:embed:new"}


def test_job_cache_cleanup_runs_in_thread_without_event_loop(runtime) -> None:
    """回归：在线程池（无事件循环）里执行也不得抛异常。"""
    _insert(runtime, "ekbs:cache:embed:stale", int(time.time()) - 5)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(job_cache_cleanup, runtime).result(timeout=10)  # 不得抛
    with runtime.db.sync_connect() as conn:
        remaining = int(conn.execute("SELECT COUNT(*) FROM ekbs_cache").fetchone()[0])
    assert remaining == 0
