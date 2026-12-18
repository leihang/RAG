"""入库时标记「电子表格 + 含数字」文档：问答侧凭 ``metadata_json`` 走计算旁路。

原则（产品拍板）：是否在库文件支持旁路，在**解析入库**判定，不靠问句堆正则。
"""

from __future__ import annotations

import json
import re

from ekbs.ingest.parser import is_spreadsheet_source
from ekbs.logging import get_logger

log = get_logger(component="ingest.numeric_bypass")

NUMERIC_BYPASS_META_KEY = "numeric_bypass"
_NUMERIC_CELL_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def metadata_has_numeric_bypass(metadata_json: str | None) -> bool:
    if not metadata_json:
        return False
    try:
        meta = json.loads(metadata_json)
    except json.JSONDecodeError:
        return False
    return bool(meta.get(NUMERIC_BYPASS_META_KEY))


def eligible_numeric_bypass(conn, doc_id: int, source_path: str) -> bool:  # noqa: ANN001
    """电子表格原件且库内存在可聚合/抄写的数值观测或表块数字。"""
    if not is_spreadsheet_source(source_path or ""):
        return False
    obs_n = int(
        conn.execute(
            "SELECT COUNT(*) FROM ekbs_table_observation "
            "WHERE doc_id = ? AND value IS NOT NULL",
            (int(doc_id),),
        ).fetchone()[0]
    )
    if obs_n > 0:
        return True
    rows = conn.execute(
        "SELECT content FROM ekbs_chunk "
        "WHERE doc_id = ? AND chunk_type IN ('table', 'child')",
        (int(doc_id),),
    ).fetchall()
    for row in rows:
        text = str(row["content"] or "")
        if _NUMERIC_CELL_RE.search(text):
            return True
    return False


def clear_numeric_bypass_metadata(conn, doc_id: int) -> None:  # noqa: ANN001
    """纯散文 RAG 时清掉旁路标记（勿走 ``stamp``：块内仍有数字时会误标 true）。"""
    row = conn.execute(
        "SELECT metadata_json FROM ekbs_document WHERE doc_id = ?",
        (int(doc_id),),
    ).fetchone()
    if not row:
        return
    meta: dict = {}
    if row["metadata_json"]:
        try:
            parsed = json.loads(str(row["metadata_json"]))
            if isinstance(parsed, dict):
                meta = parsed
        except json.JSONDecodeError:
            meta = {}
    if NUMERIC_BYPASS_META_KEY not in meta and "numeric_bypass_reason" not in meta:
        return
    meta.pop(NUMERIC_BYPASS_META_KEY, None)
    meta.pop("numeric_bypass_reason", None)
    payload = json.dumps(meta, ensure_ascii=False) if meta else None
    conn.execute(
        "UPDATE ekbs_document SET metadata_json = ? WHERE doc_id = ?",
        (payload, int(doc_id)),
    )
    log.info("numeric_bypass_cleared", doc_id=int(doc_id))


def stamp_numeric_bypass_metadata(conn, doc_id: int, source_path: str) -> bool:  # noqa: ANN001
    """合并写入 ``ekbs_document.metadata_json``；返回是否标记为旁路库。"""
    flag = eligible_numeric_bypass(conn, doc_id, source_path)
    row = conn.execute(
        "SELECT metadata_json FROM ekbs_document WHERE doc_id = ?",
        (int(doc_id),),
    ).fetchone()
    meta: dict = {}
    if row and row["metadata_json"]:
        try:
            meta = json.loads(str(row["metadata_json"]))
            if not isinstance(meta, dict):
                meta = {}
        except json.JSONDecodeError:
            meta = {}
    reason = "spreadsheet_numeric_observations" if flag else None
    if flag:
        meta[NUMERIC_BYPASS_META_KEY] = True
        if reason:
            meta["numeric_bypass_reason"] = reason
    else:
        meta.pop(NUMERIC_BYPASS_META_KEY, None)
        meta.pop("numeric_bypass_reason", None)
    payload = json.dumps(meta, ensure_ascii=False) if meta else None
    conn.execute(
        "UPDATE ekbs_document SET metadata_json = ? WHERE doc_id = ?",
        (payload, int(doc_id)),
    )
    log.info(
        "numeric_bypass_stamped",
        doc_id=int(doc_id),
        enabled=flag,
        source_path=(source_path or "")[:120],
    )
    return flag
