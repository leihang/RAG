"""FAISS → FTS → publish 中断后的不可见性、重试与三方一致性。"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from ekbs.ingest.pipeline import IngestPipeline
from ekbs.ingest.retrievable import RETRIEVABLE_PREDICATE
from ekbs.tools.seed_demo import seed


def _pipeline(runtime: Any) -> IngestPipeline:
    return IngestPipeline(
        db=runtime.db,
        settings=runtime.settings,
        providers=runtime.providers,
        shards=runtime.shards,
        fts=runtime.fts,
        figure_index=runtime.figure_index,
    )


def _document_kwargs(doc_id: int | None = None) -> dict[str, Any]:
    return {
        "title": "P0 故障恢复验证",
        "markdown": (
            "# P0 故障恢复验证\n\n"
            "P0RECOVERYUNIQUE 是用于验证中断恢复的唯一业务标记。\n\n"
            "恢复完成后，这一条款必须能够通过混合检索找到，且不得出现重复版本。"
        ),
        "kb_id": 1,
        "level": 1,
        "visible_dept_ids": [],
        "source_path": "p0-fault-recovery.md",
        "existing_doc_id": doc_id,
    }


def _chunk_ids(runtime: Any, doc_id: int) -> list[int]:
    with runtime.db.sync_connect() as conn:
        return [
            int(row["chunk_id"])
            for row in conn.execute(
                "SELECT chunk_id FROM ekbs_chunk c WHERE doc_id = ? "
                f"AND {RETRIEVABLE_PREDICATE} ORDER BY chunk_id",
                (doc_id,),
            ).fetchall()
        ]


def _status(runtime: Any, doc_id: int) -> str:
    with runtime.db.sync_connect() as conn:
        return str(
            conn.execute(
                "SELECT status FROM ekbs_document WHERE doc_id = ?", (doc_id,)
            ).fetchone()["status"]
        )


def _doc_fts_rows(runtime: Any, doc_id: int) -> int:
    with runtime.db.sync_connect() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM ekbs_chunk_fts f "
                "JOIN ekbs_chunk c ON c.chunk_id = CAST(f.chunk_id AS INTEGER) "
                "WHERE c.doc_id = ?",
                (doc_id,),
            ).fetchone()[0]
        )


def _vector_ids(runtime: Any, shard_id: str = "kb_all_L1") -> set[int]:
    index = runtime.shards.get(shard_id)
    assert index is not None
    _vectors, labels = index.export()
    return {int(label) for label in labels}


def _assert_published_indexes_consistent(runtime: Any) -> None:
    with runtime.db.sync_connect() as conn:
        children = int(
            conn.execute(
                "SELECT COUNT(*) FROM ekbs_chunk c "
                "JOIN ekbs_document d ON d.doc_id = c.doc_id "
                f"WHERE {RETRIEVABLE_PREDICATE} AND d.status = 'published'"
            ).fetchone()[0]
        )
    assert runtime.fts.count() == children
    assert runtime.shards.total_vectors() == children
    assert all(check.ok for check in runtime.shards.self_check())


@pytest.mark.parametrize("stage", ["append", "fts", "publish"])
async def test_index_failure_is_invisible_and_retry_removes_partial_state(
    runtime,
    monkeypatch,
    caplog,
    stage: str,
) -> None:
    runtime.settings.retrieval.doc2query_enabled = False
    await seed(runtime.settings, runtime=runtime)
    pipeline = _pipeline(runtime)

    async def skip_recommend(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(pipeline, "_auto_doc_recommend", skip_recommend)
    original_append = runtime.shards.append
    original_index_fts = pipeline._index_fts
    original_publish = pipeline._publish

    def fail_after_append(*args: Any, **kwargs: Any) -> None:
        original_append(*args, **kwargs)
        raise RuntimeError("injected after FAISS append")

    def fail_after_fts(*args: Any, **kwargs: Any) -> None:
        original_index_fts(*args, **kwargs)
        raise RuntimeError("injected after FTS write")

    def fail_before_publish(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("status") == "published":
            raise RuntimeError("injected before publish")
        return original_publish(*args, **kwargs)

    if stage == "append":
        monkeypatch.setattr(runtime.shards, "append", fail_after_append)
    elif stage == "fts":
        monkeypatch.setattr(pipeline, "_index_fts", fail_after_fts)
    else:
        monkeypatch.setattr(pipeline, "_publish", fail_before_publish)

    with pytest.raises(RuntimeError, match="injected"):
        await pipeline.ingest_markdown(**_document_kwargs())
    with runtime.db.sync_connect() as conn:
        doc_id = int(
            conn.execute(
                "SELECT doc_id FROM ekbs_document WHERE title = ?", ("P0 故障恢复验证",)
            ).fetchone()["doc_id"]
        )
    old_ids = _chunk_ids(runtime, doc_id)
    assert old_ids
    assert _status(runtime, doc_id) == "failed"
    assert set(old_ids) <= _vector_ids(runtime)
    assert _doc_fts_rows(runtime, doc_id) == (0 if stage == "append" else len(old_ids))

    with runtime.db.sync_connect() as conn:
        user_id = int(
            conn.execute(
                "SELECT user_id FROM ekbs_user WHERE dingtalk_userid = 'demo_carol'"
            ).fetchone()["user_id"]
        )
    perm = await runtime.perm_context(user_id)
    failed_retrieval = await runtime.pipeline.retrieve("P0RECOVERYUNIQUE", perm)
    assert doc_id not in {int(chunk.doc_id) for chunk in failed_retrieval.chunks}

    if stage in {"fts", "publish"}:
        from ekbs.scheduler import job_reconcile

        with caplog.at_level(logging.ERROR):
            job_reconcile(runtime)
        assert "reconcile_mismatch" in caplog.text
        caplog.clear()

    monkeypatch.setattr(runtime.shards, "append", original_append)
    monkeypatch.setattr(pipeline, "_index_fts", original_index_fts)
    monkeypatch.setattr(pipeline, "_publish", original_publish)
    result = await pipeline.ingest_markdown(**_document_kwargs(doc_id))

    assert result.status == "published"
    assert _status(runtime, doc_id) == "published"
    new_ids = _chunk_ids(runtime, doc_id)
    assert new_ids and not (set(old_ids) & set(new_ids))
    vector_ids = _vector_ids(runtime)
    assert not (set(old_ids) & vector_ids)
    assert set(new_ids) <= vector_ids
    assert _doc_fts_rows(runtime, doc_id) == len(new_ids)
    _assert_published_indexes_consistent(runtime)

    recovered = await runtime.pipeline.retrieve("P0RECOVERYUNIQUE", perm)
    assert doc_id in {int(chunk.doc_id) for chunk in recovered.chunks}
    from ekbs.scheduler import job_reconcile

    with caplog.at_level(logging.ERROR):
        job_reconcile(runtime)
    assert "reconcile_mismatch" not in caplog.text
