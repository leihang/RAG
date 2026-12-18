"""问答区间统计的纯函数：分位、拒答与空窗。"""

from __future__ import annotations

import pytest

from ekbs.observability.qa_window import parse_window_bounds, percentile, summarize_qa_window


def test_percentile_interpolates() -> None:
    values = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert percentile(values, 0.5) == 30.0
    assert percentile(values, 0.95) == 48.0
    assert percentile([], 0.95) is None
    assert percentile([8.0], 0.95) == 8.0


def test_window_bounds_are_inclusive_days() -> None:
    lo, hi = parse_window_bounds("2026-12-01", "2026-12-02")
    assert lo == "2026-12-01 00:00:00"
    assert hi == "2026-12-03 00:00:00"
    assert parse_window_bounds(None, None) == (None, None)
    with pytest.raises(ValueError, match="since"):
        parse_window_bounds("12/01", None)
    with pytest.raises(ValueError, match="不能晚于"):
        parse_window_bounds("2026-12-03", "2026-12-01")


def test_summarize_groups_channel_and_day_without_filling_gaps() -> None:
    body = summarize_qa_window(
        [
            {
                "user_id": 1,
                "session_id": "s1",
                "channel": "dingtalk_robot",
                "day": "2026-12-01",
                "refused": 0,
                "cited": 1,
                "wall_ms": 1000,
                "retrieve_ms": 200,
                "rerank_ms": 80,
                "generate_ms": 600,
                "ttft_ms": 300,
                "prompt_tokens": 100,
                "completion_tokens": 40,
            },
            {
                "user_id": 1,
                "session_id": "s1",
                "channel": "dingtalk_robot",
                "day": "2026-12-03",
                "refused": 1,
                "cited": 0,
                "wall_ms": 3000,
                "retrieve_ms": 400,
                "rerank_ms": 100,
                "generate_ms": 2000,
                "ttft_ms": 900,
                "prompt_tokens": 300,
                "completion_tokens": 20,
            },
        ],
        since="2026-12-01",
        until="2026-12-03",
    )
    assert body["turns"] == 2
    assert body["users"] == 1
    assert body["sessions"] == 1
    assert body["refused"] == 1
    assert body["refusal_rate"] == 0.5
    assert body["cite_rate"] == 0.5
    assert body["latency"]["wall_p50"] == 2000.0
    assert body["by_channel"] == [{"channel": "dingtalk_robot", "turns": 2, "refused": 1}]
    assert [day["day"] for day in body["by_day"]] == ["2026-12-01", "2026-12-03"]
    assert body["tokens"]["prompt_avg"] == 200.0


def test_zero_stage_time_and_missing_wall_stay_out_of_averages() -> None:
    """0 是没跑这一段；没有 wall_ms 时不能拿生成耗时冒充墙钟。"""
    body = summarize_qa_window(
        [
            {
                "user_id": 2,
                "session_id": "chat",
                "channel": "dingtalk_robot",
                "day": "2026-12-01",
                "refused": 0,
                "cited": 0,
                "wall_ms": None,
                "retrieve_ms": 0,
                "rerank_ms": 0,
                "generate_ms": 0,
                "ttft_ms": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
            },
            {
                "user_id": 2,
                "session_id": "lookup",
                "channel": "web",
                "day": "2026-12-01",
                "refused": 0,
                "cited": 1,
                "wall_ms": 1000,
                "retrieve_ms": 200,
                "rerank_ms": 40,
                "generate_ms": 600,
                "ttft_ms": 80,
                "prompt_tokens": 100,
                "completion_tokens": 40,
            },
        ],
        since=None,
        until=None,
    )
    assert body["turns"] == 2
    assert body["latency"]["wall_avg"] == 1000.0
    assert body["latency"]["retrieve_avg"] == 200.0
    assert body["latency"]["rerank_avg"] == 40.0
    assert body["latency"]["generate_avg"] == 600.0
    assert body["tokens"]["prompt_avg"] == 100.0


def test_empty_window_does_not_invent_a_zero_rate() -> None:
    body = summarize_qa_window([], since="2026-12-01", until="2026-12-01")
    assert body["turns"] == 0
    assert body["refusal_rate"] is None
    assert body["cite_rate"] is None
    assert body["latency"]["wall_p95"] is None
    assert body["by_day"] == []
