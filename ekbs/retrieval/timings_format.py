"""全链路耗时：统一标签 + 钉钉/调试可读文案。

与 ``ekbs/api/playground.py::_PIPELINE_MONITOR_STEPS``、
管理台 ``playgroundData.TIMING_LABELS`` 保持同一键名口径。
"""

from __future__ import annotations

from typing import Any, Mapping

#: 有序展示键（仅输出存在且 >0 的项；未知键原样附后）
PIPELINE_TIMING_STEPS: tuple[tuple[str, str], ...] = (
    ("session", "会话"),
    ("rewrite", "改写"),
    ("rewrite_context_llm", "多轮改写LLM"),
    ("rewrite_polish", "润色LLM"),
    ("query_expand", "扩写LLM"),
    ("embed", "向量化"),
    ("recall", "召回"),
    ("rerank", "精排"),
    ("expand", "扩展"),
    ("retrieve_total", "检索合计"),
    ("generate", "生成"),
    ("ttft", "首字"),
    ("output_gate", "输出门禁"),
    ("wall", "墙钟"),
    ("total_request", "请求合计"),
)

PIPELINE_TIMING_LABELS: dict[str, str] = dict(PIPELINE_TIMING_STEPS)


def coerce_timings_ms(raw: Any) -> dict[str, float]:
    """把 API/Answer 上的 timings 规范成 ``dict[str, float]``。"""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, float] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        try:
            ms = float(value)
        except (TypeError, ValueError):
            continue
        if ms == ms:  # not NaN
            out[key] = ms
    return out


def merge_pipeline_timings(
    *,
    pipeline: Mapping[str, Any] | None = None,
    retrieval: Mapping[str, Any] | None = None,
    total_request_ms: float | None = None,
) -> dict[str, float]:
    """优先用 ``pipeline_timings_ms``；缺省时回落检索分项。"""
    stamp = coerce_timings_ms(pipeline)
    if stamp:
        if total_request_ms is not None and "total_request" not in stamp:
            stamp["total_request"] = float(total_request_ms)
        return stamp
    retrieve = coerce_timings_ms(retrieval)
    out = {
        "embed": float(retrieve.get("embed") or 0),
        "recall": float(retrieve.get("recall") or 0),
        "rerank": float(retrieve.get("rerank") or 0),
        "expand": float(retrieve.get("expand") or 0),
        "retrieve_total": float(retrieve.get("total") or 0),
    }
    if total_request_ms is not None:
        out["total_request"] = float(total_request_ms)
        out.setdefault("wall", float(total_request_ms))
    return {k: v for k, v in out.items() if v > 0 or k in {"wall", "total_request"}}


def format_ms(ms: float) -> str:
    """人可读毫秒：<1s 用 ms，否则用 s。"""
    if ms < 1000:
        return f"{ms:.0f}ms" if ms >= 10 else f"{ms:.1f}ms"
    return f"{ms / 1000.0:.2f}s"


def timing_rows(timings: Mapping[str, float] | None) -> list[tuple[str, str, float]]:
    """返回 ``(key, label, ms)``，已知键按序，未知键附后；跳过 ≤0（墙钟/合计除外）。"""
    data = coerce_timings_ms(timings)
    if not data:
        return []
    rows: list[tuple[str, str, float]] = []
    seen: set[str] = set()
    for key, label in PIPELINE_TIMING_STEPS:
        if key not in data:
            continue
        ms = data[key]
        if ms <= 0 and key not in {"wall", "total_request", "retrieve_total"}:
            continue
        rows.append((key, label, ms))
        seen.add(key)
    for key, ms in data.items():
        if key in seen:
            continue
        if ms <= 0:
            continue
        rows.append((key, key, ms))
    return rows


#: 钉钉流程图节点顺序（含改写子步；无数据也占位说明）
_FLOW_NODES: tuple[tuple[str, str, bool], ...] = (
    # key, label, always_show
    ("session", "会话加载", False),
    ("rewrite", "查询改写", True),
    ("rewrite_context_llm", "　↳ 多轮改写LLM", True),
    ("rewrite_polish", "　↳ 单轮润色LLM", True),
    ("query_expand", "　↳ 扩写变体LLM", True),
    ("embed", "向量化", False),
    ("recall", "召回", False),
    ("rerank", "精排", False),
    ("expand", "扩展", False),
    ("generate", "生成", False),
    ("ttft", "首字", False),
    ("output_gate", "输出门禁", False),
    ("wall", "墙钟", True),
)


def format_pipeline_timings_markdown(
    timings: Mapping[str, float] | None,
    *,
    title: str = "全链路流程（含改写）",
) -> str:
    """钉钉答案末尾：竖向流程图 + 各节点耗时（改写子步必显）。"""
    data = coerce_timings_ms(timings)
    if not data:
        return ""
    lines = [f"\n\n---\n⏱ **{title}**"]
    shown = False
    for key, label, always in _FLOW_NODES:
        ms = data.get(key)
        if ms is None:
            if not always:
                continue
            lines.append(f"↓ {label} · 未调用/0ms")
            shown = True
            continue
        if ms <= 0 and not always:
            continue
        if ms <= 0 and always:
            lines.append(f"↓ {label} · 未调用/0ms")
        else:
            lines.append(f"↓ {label} · **{format_ms(float(ms))}**")
        shown = True
    if not shown:
        # 回落紧凑一行
        parts = [f"{label} {format_ms(ms)}" for _k, label, ms in timing_rows(data)]
        return f"\n\n---\n⏱ **{title}**\n" + " · ".join(parts)
    return "\n".join(lines)


def format_pipeline_timings_plain(
    timings: Mapping[str, float] | None,
    *,
    title: str = "全链路流程（含改写）",
) -> str:
    """纯文本流程图。"""
    text = format_pipeline_timings_markdown(timings, title=title)
    return text.replace("**", "")
