"""同章挂表挤占闸（批次 3.1）：每表 ≤2 段、每文档 ≤12、总 room 收紧。"""

from __future__ import annotations

from ekbs.retrieval.pipeline import RetrievedChunk, _select_tables_for_query


def _table(chunk_id: int, doc_id: int, name: str, *, seq: int = 0) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=chunk_id,
        doc_id=doc_id,
        shard_id="kb_test_L1",
        content=f"表名: {name}\n核心实体: {name}\n相关表头: A | B\nA={chunk_id}; B={seq}",
        chunk_type="table",
        table_group=f"doc{doc_id}:{name}",
        rerank_score=0.5,
    )


def test_select_tables_caps_per_table_and_per_doc() -> None:
    """mock 40 张同章表 → 上下文表块 ≤12。"""
    tables = [_table(i, 1, f"栏目{i}") for i in range(1, 41)]
    # 空问句跳过主题过滤，专门钉住挤占闸
    selected = _select_tables_for_query(
        tables,
        "",
        max_tables=40,
        expand_max=24,
        per_doc=12,
        per_table=2,
    )
    assert len(selected) <= 12
    assert len(selected) == 12


def test_select_tables_keeps_at_most_two_segments_per_table() -> None:
    tables = [_table(i, 1, "同名表", seq=i) for i in range(1, 8)]
    selected = _select_tables_for_query(
        tables, "", max_tables=40, expand_max=24, per_doc=12, per_table=2
    )
    assert len(selected) == 2
