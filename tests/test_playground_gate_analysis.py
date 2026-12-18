"""调试台：输出门禁后的模型原文与忠实度快照（管理台分析用）。"""

from __future__ import annotations

from ekbs.api.playground import (
    _analysis_citations,
    _analysis_faithfulness,
    _model_output_for_analysis,
)
from ekbs.retrieval.pipeline import AnswerResult, Citation, RetrievalResult


def _minimal_answer(**kwargs: object) -> AnswerResult:
    base = dict(
        answer="",
        citations=[],
        retrieval=RetrievalResult(query="q", chunks=[]),
        model="mock-llm",
    )
    base.update(kwargs)
    return AnswerResult(**base)  # type: ignore[arg-type]


def test_model_output_uses_pre_gate_body_on_text_refuse() -> None:
    answer = _minimal_answer(
        answer="资料中没有可核对的文字依据。",
        refused=True,
        refusal_reason="answer_text_evidence_missing",
        answer_before_gates="开闭所物联网设备用于在线监测。[1]",
        output_gate_debug={"text": {"strip_ratio": 0.8, "stripped_sentences": ["开闭所"]}},
    )
    assert _model_output_for_analysis(answer) == "开闭所物联网设备用于在线监测。[1]"


def test_faithfulness_falls_back_to_pre_gate_snapshot() -> None:
    pre = {"ok": False, "reason": "unsupported_ratio", "claims": [{"text": "x"}]}
    answer = _minimal_answer(
        faithfulness={},
        output_gate_debug={"faithfulness_before_gates": pre},
    )
    assert _analysis_faithfulness(answer) == pre


def test_citations_fall_back_to_pre_gate_snapshot() -> None:
    cite = Citation(
        cite_index=1,
        chunk_id=99,
        doc_id=1,
        doc_title="t",
        doc_version="v1",
        heading_path="h",
        page_from=1,
        page_to=1,
        rerank_score=0.9,
        acl_result="pass",
        page_check="pass",
    )
    from dataclasses import asdict

    answer = _minimal_answer(
        citations=[],
        output_gate_debug={"citations_before_gates": [asdict(cite)]},
    )
    restored = _analysis_citations(answer)
    assert len(restored) == 1 and restored[0].chunk_id == 99


def test_model_output_on_generate_refuse_still_shows_body() -> None:
    answer = _minimal_answer(
        answer="抱歉，资料不足无法回答。",
        refused=True,
        refusal_reason="faithfulness_unsupported",
    )
    assert _model_output_for_analysis(answer) == "抱歉，资料不足无法回答。"
