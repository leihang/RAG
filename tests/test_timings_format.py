"""全链路耗时格式化（钉钉附录 + API 合并口径）。"""

from __future__ import annotations

from ekbs.retrieval.timings_format import (
    format_pipeline_timings_markdown,
    format_pipeline_timings_plain,
    merge_pipeline_timings,
    timing_rows,
)


def test_merge_prefers_pipeline_stamp() -> None:
    out = merge_pipeline_timings(
        pipeline={"embed": 10, "wall": 100, "generate": 50},
        retrieval={"embed": 99, "total": 80},
        total_request_ms=120,
    )
    assert out["embed"] == 10
    assert out["wall"] == 100
    assert out["total_request"] == 120


def test_merge_falls_back_to_retrieval() -> None:
    out = merge_pipeline_timings(
        pipeline=None,
        retrieval={"embed": 11.5, "recall": 20, "rerank": 30, "expand": 1, "total": 62},
        total_request_ms=90,
    )
    assert out["embed"] == 11.5
    assert out["retrieve_total"] == 62
    assert out["total_request"] == 90


def test_timing_rows_skip_zeros_keep_wall() -> None:
    rows = timing_rows(
        {
            "embed": 0,
            "recall": 12,
            "wall": 0,
            "generate": 40,
        }
    )
    keys = [k for k, _label, _ms in rows]
    assert "embed" not in keys
    assert "recall" in keys
    assert "generate" in keys
    assert "wall" in keys  # 墙钟允许 0 仍展示（联调对照）


def test_markdown_footer_contains_nodes() -> None:
    text = format_pipeline_timings_markdown(
        {
            "embed": 80.2,
            "recall": 45,
            "rerank": 300,
            "generate": 1500,
            "wall": 2100,
            "rewrite": 0,
            "rewrite_context_llm": 0,
        }
    )
    assert "全链路流程" in text
    assert "向量化" in text
    assert "精排" in text
    assert "多轮改写LLM" in text  # 改写子步即使 0 也展示
    assert "↓" in text


def test_plain_footer() -> None:
    text = format_pipeline_timings_plain({"recall": 10, "wall": 20})
    assert "全链路流程" in text
    assert "召回" in text
    assert "多轮改写LLM" in text  # 缺键也占位
    assert "润色LLM" in text
    assert "**" not in text
