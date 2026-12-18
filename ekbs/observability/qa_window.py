"""问答区间统计：管理台概览按北京墙钟聚合 ``ekbs_qa_message``。

探针渠道与日报同一组，不进「用户问答」口径。拒答按答案正文判定，
与问答日志列表一致（历史 ``refused=1`` 有误判，不能直接数标记）。
墙钟只认 ``wall_ms``；检索、精排、生成、token 的 0 表示这段没跑，不进均值。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

# 与 ``daily_report._EXCLUDED_CHANNELS`` 保持同一组：合成探针不是用户问答。
EXCLUDED_QA_CHANNELS = ("synthetic_probe", "canary")


def parse_window_bounds(since: str | None, until: str | None) -> tuple[str | None, str | None]:
    """``YYYY-MM-DD`` → 北京墙钟闭开区间 ``[lo, hi)``。两端都空表示不限。

    ``until`` 含当天。非法日期或 since > until 抛 ``ValueError``。
    """
    lo = _day_start(since, "since")
    hi_day = _day_start(until, "until")
    hi = None
    if hi_day is not None:
        hi = (datetime.strptime(hi_day, "%Y-%m-%d %H:%M:%S") + timedelta(days=1)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    if lo and hi and lo >= hi:
        raise ValueError("since 不能晚于 until")
    return lo, hi


def _day_start(value: str | None, name: str) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        day = date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"{name} 需要 YYYY-MM-DD") from exc
    if text[:10] != day.isoformat():
        raise ValueError(f"{name} 需要 YYYY-MM-DD")
    return f"{day.isoformat()} 00:00:00"


def percentile(values: list[float], p: float) -> float | None:
    """线性插值分位。空列表返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 1)
    rank = (len(ordered) - 1) * p
    lo = int(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return round(ordered[lo] * (1 - frac) + ordered[hi] * frac, 1)


def _avg(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 1)


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def _ran(value: Any) -> float | None:
    """0 是「这一段没跑 / 没记」，不进均值和分位。"""
    number = _num(value)
    if number is None or number <= 0:
        return None
    return number


def summarize_qa_window(
    rows: list[dict[str, Any]],
    *,
    since: str | None,
    until: str | None,
) -> dict[str, Any]:
    """把已按区间滤好的 assistant 行收成概览报文。不补没有问答的日期。"""
    users: set[int] = set()
    sessions: set[str] = set()
    refused = 0
    cited = 0
    walls: list[float] = []
    retrieves: list[float] = []
    reranks: list[float] = []
    generates: list[float] = []
    ttfts: list[float] = []
    prompts: list[float] = []
    completions: list[float] = []
    by_channel: dict[str, dict[str, int]] = {}
    by_day: dict[str, dict[str, Any]] = {}

    for row in rows:
        user_id = _num(row.get("user_id"))
        if user_id is not None:
            users.add(int(user_id))
        session_id = str(row.get("session_id") or "")
        if session_id:
            sessions.add(session_id)
        is_refused = int(row.get("refused") or 0) == 1
        if is_refused:
            refused += 1
        if int(row.get("cited") or 0) == 1:
            cited += 1
        wall = _ran(row.get("wall_ms"))
        if wall is not None:
            walls.append(wall)
        for bucket, key in (
            (retrieves, "retrieve_ms"),
            (reranks, "rerank_ms"),
            (generates, "generate_ms"),
            (ttfts, "ttft_ms"),
            (prompts, "prompt_tokens"),
            (completions, "completion_tokens"),
        ):
            number = _ran(row.get(key))
            if number is not None:
                bucket.append(number)

        channel = str(row.get("channel") or "unknown")
        ch = by_channel.setdefault(channel, {"turns": 0, "refused": 0})
        ch["turns"] += 1
        if is_refused:
            ch["refused"] += 1

        day = str(row.get("day") or "")[:10]
        if day:
            bucket_day = by_day.setdefault(day, {"turns": 0, "refused": 0, "walls": []})
            bucket_day["turns"] += 1
            if is_refused:
                bucket_day["refused"] += 1
            if wall is not None:
                bucket_day["walls"].append(wall)

    turns = len(rows)
    channels = [
        {"channel": name, "turns": item["turns"], "refused": item["refused"]}
        for name, item in sorted(by_channel.items(), key=lambda kv: (-kv[1]["turns"], kv[0]))
    ]
    days = [
        {
            "day": day,
            "turns": item["turns"],
            "refused": item["refused"],
            "wall_avg": _avg(item["walls"]),
        }
        for day, item in sorted(by_day.items())
    ]
    return {
        "since": since,
        "until": until,
        "turns": turns,
        "users": len(users),
        "sessions": len(sessions),
        "refused": refused,
        "answered": turns - refused,
        "refusal_rate": round(refused / turns, 4) if turns else None,
        "cited_turns": cited,
        "cite_rate": round(cited / turns, 4) if turns else None,
        "latency": {
            "wall_avg": _avg(walls),
            "wall_p50": percentile(walls, 0.50),
            "wall_p95": percentile(walls, 0.95),
            "retrieve_avg": _avg(retrieves),
            "rerank_avg": _avg(reranks),
            "generate_avg": _avg(generates),
            "ttft_avg": _avg(ttfts),
            "ttft_p95": percentile(ttfts, 0.95),
        },
        "tokens": {
            "prompt_avg": _avg(prompts),
            "completion_avg": _avg(completions),
        },
        "by_channel": channels,
        "by_day": days,
        "excluded_channels": list(EXCLUDED_QA_CHANNELS),
    }
