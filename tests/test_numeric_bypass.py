"""入库旁路标记 + 问答路由（非问句堆正则）。"""

from __future__ import annotations

import json

from ekbs.ingest.chunker import TableInput
from ekbs.ingest.numeric_bypass import (
    NUMERIC_BYPASS_META_KEY,
    clear_numeric_bypass_metadata,
    eligible_numeric_bypass,
    metadata_has_numeric_bypass,
    stamp_numeric_bypass_metadata,
)
from ekbs.ingest.table_observations import write_observations_for_tables
from ekbs.retrieval.numeric_bypass import (

    is_value_seeking_question,
    should_route_structured_numeric_bypass,
)
from ekbs.retrieval.pipeline import RetrievedChunk, RetrievalPipeline, RetrievalResult


def _html(matrix: list[list[str]]) -> str:
    parts = ["<table>"]
    for i, row in enumerate(matrix):
        tag = "th" if i == 0 else "td"
        parts.append("<tr>" + "".join(f"<{tag}>{c}</{tag}>" for c in row) + "</tr>")
    parts.append("</table>")
    return "".join(parts)


def test_stamp_numeric_bypass_on_xlsx_with_observations(db) -> None:
    body = _html(
        [
            ["项目类型", "项目类型", "2027年预算（商管稿）"],
            ["六、工程费用", "电梯费用", "704,050"],
        ]
    )
    caption = "目标责任书附件"
    source_path = "/data/budget.xlsx"
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) VALUES ('nb', 't', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, visible_dept_ids, "
            "status, checksum, doc_version) "
            "VALUES (?, '预算', ?, 2, '[]', 'indexing', 'c', 'v1')",
            (kb_id, source_path),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        write_observations_for_tables(
            conn,
            doc_id=doc_id,
            shard_id="kb_t_L2",
            tables=[TableInput(body=body, caption=caption, table_id="1")],
            source_path=source_path,
        )
        assert eligible_numeric_bypass(conn, doc_id, source_path)
        assert stamp_numeric_bypass_metadata(conn, doc_id, source_path)
        meta_row = conn.execute(
            "SELECT metadata_json FROM ekbs_document WHERE doc_id = ?", (doc_id,)
        ).fetchone()
        conn.commit()
    assert metadata_has_numeric_bypass(str(meta_row["metadata_json"]))
    meta = json.loads(meta_row["metadata_json"])
    assert meta[NUMERIC_BYPASS_META_KEY] is True


def test_clear_numeric_bypass_metadata(db) -> None:
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) VALUES ('c', 't', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, visible_dept_ids, "
            "status, checksum, doc_version, metadata_json) "
            "VALUES (?, '预算', 'b.xlsx', 2, '[]', 'published', 'c', 'v1', ?)",
            (kb_id, json.dumps({NUMERIC_BYPASS_META_KEY: True}, ensure_ascii=False)),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_chunk(doc_id, parent_id, chunk_type, seq, content, "
            "token_count, heading_path, shard_id, embedding_fingerprint) "
            "VALUES (?, NULL, 'child', 0, '预算=704050', 10, '', 'kb_L2', 'fp')",
            (doc_id,),
        )
        clear_numeric_bypass_metadata(conn, doc_id)
        row = conn.execute(
            "SELECT metadata_json FROM ekbs_document WHERE doc_id = ?", (doc_id,)
        ).fetchone()
        conn.commit()
    assert not metadata_has_numeric_bypass(str(row["metadata_json"]))


def test_route_requires_ingest_flag_and_value_seeking() -> None:
    chunk_ok = RetrievedChunk(
        chunk_id=1,
        doc_id=61,
        shard_id="kb_p86_L2",
        content="x",
        source_path="/a/budget.xlsx",
        doc_numeric_bypass=True,
    )
    chunk_no_flag = RetrievedChunk(
        chunk_id=2,
        doc_id=62,
        shard_id="kb_p86_L2",
        content="x",
        source_path="/a/budget.xlsx",
        doc_numeric_bypass=False,
    )
    assert is_value_seeking_question("2027年电梯总预算")
    assert should_route_structured_numeric_bypass(
        "2027年电梯总预算", [chunk_ok], has_spreadsheet=True
    )
    assert not should_route_structured_numeric_bypass(
        "这份预算表的编制说明", [chunk_ok], has_spreadsheet=True
    )
    assert not should_route_structured_numeric_bypass(
        "2027年电梯总预算", [chunk_no_flag], has_spreadsheet=True
    )


def test_numeric_bypass_value_query_refuses_prose_fallback() -> None:
    """P2：旁路库求值 + structured 失败 → 硬拒，即使有说明正文也不散文加总。"""
    prose = RetrievedChunk(
        chunk_id=1,
        doc_id=63,
        shard_id="s",
        content="本预算说明：工程费用含电梯维保等多项，详见附件表格。" * 2,
        chunk_type="parent",
        source_path="/var/raw/personal/qa/2027年度预算.xlsx",
        doc_numeric_bypass=True,
    )
    table = RetrievedChunk(
        chunk_id=2,
        doc_id=63,
        shard_id="s",
        content="相关表头: 项目类型 | 2027年预算\n项目类型=电梯费用; 2027年预算=704050",
        chunk_type="table",
        source_path="/var/raw/personal/qa/2027年度预算.xlsx",
        doc_numeric_bypass=True,
    )
    retrieval = RetrievalResult(
        query="2027预算，工程电梯费用是多少",
        chunks=[prose, table],
        top_score=0.9,
    )
    pipe = object.__new__(RetrievalPipeline)
    out = pipe._refuse_or_prose_fallback_numeric(
        "2027预算，工程电梯费用是多少", retrieval, "not_found"
    )
    assert out is not None
    assert out.refused is True
    assert out.mode_used == "structured_query"
    assert "numeric_calc_no_prose_fallback" in out.degraded
    assert "读表加总" in out.answer or "核定" in out.answer


def test_non_bypass_spreadsheet_may_prose_fallback_with_basis() -> None:
    """非旁路：取数失败但有实质正文 → 可回退散文（PPT 结论页场景）。"""
    prose = RetrievedChunk(
        chunk_id=1,
        doc_id=1,
        shard_id="s",
        content="分析页：公共用电同比下降 19.47%，主要因空调节能改造。" * 2,
        chunk_type="child",
        source_path="/data/汇报.pptx",
        doc_numeric_bypass=False,
    )
    retrieval = RetrievalResult(query="同比下降多少", chunks=[prose], top_score=0.8)
    pipe = object.__new__(RetrievalPipeline)
    out = pipe._refuse_or_prose_fallback_numeric(
        "同比下降多少", retrieval, "not_found"
    )
    assert out is None
