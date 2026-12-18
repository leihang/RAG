"""改写/扩写通用不变量 + 预算口径确定性变体。"""

from __future__ import annotations

from ekbs.retrieval.structured_query import (
    StructuredQueryHit,
    format_shop_ledger_answer,
    shop_unit_lookup_intent,
)
from ekbs.session import (
    QueryRewriter,
    _accept_angles,
    _retrieval_surface_variants,
    _rewrite_nounified_retrieval_phrase,
    _rewrite_preserves_invariants,
)


def test_budget_total_surface_variants() -> None:
    primary = "2027年物业工程部预算总额"
    alts = _retrieval_surface_variants(primary)
    assert any("预算合计" in v or "合计" in v for v in alts)
    assert all(_rewrite_preserves_invariants(primary, v) for v in alts)


def test_meta_utterance_not_rewritten_to_factual_query() -> None:
    from ekbs.session import (
        _is_non_retrieval_utterance,
        _parse_meta_judge_verdict,
        _parse_rewrite_pipeline_output,
    )

    assert _is_non_retrieval_utterance("我需要帮助")
    assert _is_non_retrieval_utterance("在吗")
    assert not _is_non_retrieval_utterance("21号楼的苕皮豆干电表在那")
    assert _parse_meta_judge_verdict("meta") == "meta"
    assert _parse_meta_judge_verdict("retrieval") == "retrieval"
    assert _parse_meta_judge_verdict('{"intent":"meta"}') == "meta"
    assert _parse_meta_judge_verdict("一期开闭所") is None
    assert _parse_rewrite_pipeline_output(
        '{"intent":"retrieval","query":"年假有多少天","variants":["年假天数"]}'
    ) == {
        "intent": "retrieval",
        "query": "年假有多少天",
        "variants": ["年假天数"],
    }
    chat = _parse_rewrite_pipeline_output(
        '{"intent":"chat","reply":"在的，直接问就行。","query":"","variants":[]}'
    )
    assert chat["intent"] == "meta"
    assert chat["reply"] == "在的，直接问就行。"
    assert _parse_rewrite_pipeline_output("meta")["intent"] == "meta"
    assert _parse_rewrite_pipeline_output("年假申请需要提前几天")["query"] == (
        "年假申请需要提前几天"
    )


def test_discourse_guard_rejects_nounified_causal_and_location() -> None:
    assert _rewrite_nounified_retrieval_phrase(
        "为什么按单元代码查不到呢？",
        "煎饼屋按单元代码查不到电表位置的原因",
    )
    assert _rewrite_nounified_retrieval_phrase(
        "21号楼的苕皮豆干电表在那",
        "21号楼苕皮豆干电表位置",
    )
    assert not _rewrite_nounified_retrieval_phrase(
        "21号楼的苕皮豆干电表在哪",
        "21号楼的苕皮豆干电表在哪",
    )


def test_accept_angles_rejects_dropped_aggregate_token() -> None:
    primary = "2027年物业工程部预算总额"
    raw = "2027年物业工程部各月预算明细\n2027年物业工程部预算合计是多少\n"
    accepted = _accept_angles(raw, primary, limit=2)
    assert all(_rewrite_preserves_invariants(primary, a) for a in accepted)
    assert "各月" not in "".join(accepted)


def test_expand_variants_include_surface_alternates(settings) -> None:
    settings.retrieval.multi_query = 3
    rewriter = QueryRewriter(settings=settings, llm=None)
    primary = "2027年物业工程部预算总额"
    sparse = rewriter.expand_variants(primary, original=primary)
    assert primary in sparse
    assert len(sparse) >= 2
    assert any("合计" in v or "总计" in v for v in sparse)


def test_shop_unit_lookup_intent() -> None:
    assert shop_unit_lookup_intent("UNIT-01-01-1F40电表位置")
    assert not shop_unit_lookup_intent("何家冲变电站高压电杆位置")


def test_format_shop_ledger_answer_lists_attrs() -> None:
    hit = StructuredQueryHit(
        value=2,
        surface="2 条",
        op="extract",
        entity_key="UNIT-01-01-1F40",
        detail=[
            {
                "entity_key": "UNIT-01-01-1F40",
                "attrs": {"电表位置": "1F40铺外东侧", "表号": "A001"},
            },
            {
                "entity_key": "UNIT-01-01-1F40",
                "attrs": {"电表位置": "1F40铺外西侧", "表号": "A002"},
            },
        ],
        extras={"source": "shop_unit_ledger"},
    )
    text = format_shop_ledger_answer("UNIT-01-01-1F40电表位置", hit)
    assert "1F40铺外东侧" in text
    assert "1F40铺外西侧" in text
    assert "表号" in text
