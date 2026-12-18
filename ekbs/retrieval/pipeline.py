"""检索与生成编排 —— `00` §2.1/§2.2 的链路落地。

链路顺序（不可调换）：

.. code-block:: text

    查询嵌入 → 逐分片 FAISS 召回 ┐
                                 ├→ RRF(k=60) → rerank(20→5, ≥0.30) → C5 闸门
    FTS5/BM25 召回（权限下推）  ┘        → 父块扩展 → 再过一次 C5 → 生成 → 引用后置校验

三处必须遵守的硬约束：

* **C1**：无权分片根本不参与计算 —— 召回只在 ``perm.visible_shard_ids`` 上做；
* **C5**：进 Prompt 前逐候选过文档级 ACL；被丢弃的内容**不得**进入上下文、答案缓存或日志正文；
  父块扩展后的父块**仍需过闸**（`00` C5 + §2.1）；
* **嵌入不可用即拒答**：查询期嵌入失败时，命中缓存则继续，否则**明确拒答**，
  **禁止**降级为「只走 FTS5 假装语义检索」（`00` §2.3）。
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Sequence

from ekbs.cache.store import CacheStore
from ekbs.config import Settings
from ekbs.db import Database
from ekbs.errors import EmbeddingUnavailable, ModelUnavailable, RerankUnavailable
from ekbs.index.faiss_store import ShardIndexManager
from ekbs.index.figure_faiss import FigureIndex
from ekbs.index.fts import FtsIndex
from ekbs.ingest.chunker import count_tokens, retrieval_text
from ekbs.logging import get_logger
from ekbs.permission.acl import DocumentGate
from ekbs.permission.context import PermContext
from ekbs.provider.base import LLMResult, RerankDoc
from ekbs.provider.registry import Providers
from ekbs.retrieval.answer_table_format import normalize_answer_markdown_tables
from ekbs.retrieval.answer_verify import AnswerVerifier, VerifyResult
from ekbs.retrieval.faithfulness import (
    DEGRADED_UNSUPPORTED,
    REFUSE_MISSING_CITATION,
    REFUSE_TEXT_EVIDENCE_MISSING,
    TEXT_EVIDENCE_REFUSAL_ANSWER,
    FaithfulnessReport,
    _peel_figure_footer,
    assess_faithfulness,
    assess_text_evidence,
    build_evidence,
    clause_mismatches,
    mostly_unsupported,
    supporting_chunk_indices,
    table_cell_support,
)
from ekbs.retrieval.numeric import (
    MODE_AUTO,
    MODE_NUMERIC,
    MODE_PROSE,
    MODE_STRUCTURED,
    MODE_TABLE_RANK,
    build_numeric_prompt,
    find_scope_alternatives,
    format_numeric_user_reply,
    format_scope_clarify_reply,
    parse_numeric_payload,
    question_pins_scope,
    resolve_answer_mode,
    verify_copied,
    verify_scope,
)
from ekbs.retrieval.intent import IntentSplitter, SubQuestion
from ekbs.retrieval.rrf import ranks_of, rrf_fuse
from ekbs.retrieval.structured_plan import (
    PLANNER_REPAIR_SYSTEM,
    PLANNER_SYSTEM,
    STRUCTURED_PLAN_REPAIR_MAX,
    StructuredPlan,
    build_narrator_messages,
    build_planner_repair_user_message,
    build_planner_user_message,
    parse_structured_plan,
    verify_answer_uses_hit,
)
from ekbs.retrieval.numeric_bypass import (
    is_value_seeking_question,
    retrieval_has_numeric_bypass_doc,
    should_route_structured_numeric_bypass,
)
from ekbs.retrieval.structured_query import (
    execute_structured_plan,
    is_numeric_calc_intent,
    is_structured_query_intent,
    resolve_structured_op,
    try_structured_query,
)
from ekbs.retrieval.table_extract import (
    TableListAllIntent,
    extract_from_table_chunks,
    format_table_list_all_answer,
    parse_table_list_all_intent,
)
from ekbs.retrieval.table_rank import (
    is_compare_rank_intent,
    peer_keys_from_chunks,
    try_constrained_rank,
)

log = get_logger(component="retrieval")

#: 拒答原因（写进 ``ekbs_qa_message.refused`` 的旁证，供审计与评测分组）
REFUSE_NO_SHARD = "no_visible_shard"
REFUSE_EMBED_UNAVAILABLE = "embedding_unavailable"
REFUSE_NO_CANDIDATE = "no_candidate"
REFUSE_BELOW_THRESHOLD = "below_threshold"
#: 预算裁剪时，"最后一块"低于这个 token 数就不再截断（再截就没信息了）
_BUDGET_MIN_CHUNK_TOKENS = 128
#: 比较/排名意图下，按 (doc, 年, 月) 补齐 tidy 同行叶子的预算。
PEER_EXPAND_MAX_LEAVES = 120
PEER_EXPAND_MAX_TOKENS = 12000

REFUSE_ALL_DENIED = "all_denied_by_c5"
REFUSE_EMPTY_ANSWER = "empty_answer"
REFUSE_NO_BASIS = "no_basis_in_context"
#: 生成后置"资料充分性"核验判定为不支持（见 ekbs/retrieval/answer_verify.py）
REFUSE_ANSWER_VERIFY = "answer_verify_unsupported"
REFUSE_ANSWER_VERIFY_UNAVAILABLE = "answer_verify_unavailable"
# REFUSE_MISSING_CITATION / REFUSE_UNSUPPORTED_CLAIM 自 faithfulness 导入后原样再导出

#: 提示词约定的「资料不足」口径（`00` §2.1 要求「直接回复『未找到可靠依据』」）。
#: 模型可能带引号/前缀标点，故只在开头比对，不做全文包含判断 ——
#: 否则正文里正常引用这句话的答案会被误判成拒答。
NO_BASIS_MARKER = "未找到可靠依据"


def refusal_answer_text(reason: str) -> str:
    """检索侧拒答的**对外文案**，按 ``refusal_reason`` 区分。

    机器可读原因仍走 ``refusal_reason`` 字段（审计/评测用）；这里只决定用户看到什么。
    ⚠️ 区分「无权限」与「未找到」会在文案层暴露权限边界（侧信道），是产品明确要求的取舍。

    * ``no_visible_shard``：无可见分片 → 引导联系管理员授权；
    * ``no_candidate`` / ``below_threshold`` / ``all_denied_by_c5``：有权限但没命中/被拦 → 引导「帮助」查目录；
    * 其余（嵌入/LLM 不可用等）：维持原口径「未找到可靠依据。」。
    """
    if reason == REFUSE_NO_SHARD:
        return "对不起，你无权查阅资料，如需授权请联系管理员。"
    if reason in (REFUSE_NO_CANDIDATE, REFUSE_BELOW_THRESHOLD, REFUSE_ALL_DENIED):
        return "对不起，未找到相关信息。你可以输入帮助，来确认你可以查阅的资料目录清单。"
    return f"{NO_BASIS_MARKER}。"

_CITATION_RE = re.compile(r"\[(\d+)\]")


def _is_no_basis(text: str) -> bool:
    """判断生成结果是否为模型主动拒答（而非真的答了）。"""
    head = text.strip().lstrip("*#>-—・ \t\r\n「『\"'《")
    return head.startswith(NO_BASIS_MARKER)


def _merge_faithfulness(parts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """多子问的忠实度报告合并（保守：任一子问不 ok → 整体不 ok）。

    ``AnswerResult.faithfulness`` 只有合并成一份，调试台「忠诚度」卡片才有数据可渲染；
    不合并时多问句查询的该字段为空，界面就显示成 0。
    """
    reports = [p for p in parts if p]
    if not reports:
        return {}
    claims: list[Any] = []
    unsupported: list[str] = []
    cited: list[int] = []
    ok = True
    reason = ""
    for report in reports:
        claims.extend(report.get("claims") or [])
        unsupported.extend(report.get("unsupported") or [])
        for index in report.get("cited_indices") or []:
            if index not in cited:
                cited.append(index)
        if not report.get("ok"):
            ok = False
        if not reason and report.get("reason"):
            reason = str(report["reason"])
    return {
        "ok": ok,
        "cited_indices": cited,
        "claims": claims,
        "unsupported": unsupported,
        "reason": reason,
    }


def _merge_prompt_context(
    parts: Sequence[AnswerResult],
) -> tuple[list[RetrievedChunk], list[int]]:
    """多子问合并「模型上下文」：按首见顺序去重（与全局引用重编号同序）。

    引用是**全局**重编号的，上下文也必须全局去重；否则同一块在多个子问里各出现一次，
    前端按 index 看到的 ``[n]`` 与真正喂给模型的编号就对不上。
    """
    chunks: list[RetrievedChunk] = []
    ids: list[int] = []
    seen: set[int] = set()
    for part in parts:
        for chunk in part.context_chunks:
            if chunk.chunk_id in seen:
                continue
            seen.add(chunk.chunk_id)
            chunks.append(chunk)
            ids.append(chunk.chunk_id)
        # 缓存命中的子结果只有 id、没有正文：id 仍必须并进来，两个列表保持同序
        for chunk_id in part.context_chunk_ids:
            if chunk_id in seen:
                continue
            seen.add(chunk_id)
            ids.append(chunk_id)
    return chunks, ids


#: 空壳正文块的判据：去掉表格/图片锚点、页标记、目录标记后，实质文字不足这么多字符。
#: 这类块（PPT 的「第N页 + 标题」、多表 xlsx 的「[表格 1] 土建」）本身不携带信息，
#: 命中它时必须把挂在下面的 table 叶一并带进上下文，否则模型只看到"这里有张表"。
_HOLLOW_MIN_CHARS = 30
_HOLLOW_NOISE_RE = re.compile(r"\[表格\s*\d+\]|\[图片[^\]]*\]|第\s*\d+\s*页|\bPART\b|CONTENTS|目录")


def _is_hollow_prose(content: str) -> bool:
    """正文块是否**空壳**：有表格锚点，但除锚点/页标记外几乎没有可读内容。

    必须**同时**满足「含 ``[表格 N]`` 锚点」才算：短正文父块（测试夹具、条款片段）
    只是短，不是空壳 —— 给它们补表叶会改变既有的 ``prose_table_mode`` 语义。
    """
    text = content or ""
    if not re.search(r"\[表格\s*\d+\]", text):
        return False
    core = _HOLLOW_NOISE_RE.sub("", text)
    core = re.sub(r"\s+", "", core)
    return len(core) < _HOLLOW_MIN_CHARS

def _dedupe_expanded(
    chunks: Sequence[RetrievedChunk],
) -> tuple[list[RetrievedChunk], int]:
    """按 ``chunk_id`` 去重扩展后的上下文块，保留首次出现（=精排序里的最高分）。

    父块扩展会把「同一父块下的多个叶子」折叠成同一个父块；这些重复块既白占
    prompt 预算，又让引用编号出现两个指向同一块的条目。保留第一次出现的那份，
    也即保留**精排分最高**的来源（``expanded_from`` 随保留项一起留下）。

    若同一父块先以 ``expanded_from=None`` 占坑、随后直系展开带上溯源，则**升级**
    保留项，避免调试台永远显示无来源。

    返回 ``(去重后列表, 丢弃数)``。
    """
    index_of: dict[int, int] = {}
    kept: list[RetrievedChunk] = []
    dropped = 0
    for chunk in chunks:
        cid = int(chunk.chunk_id)
        prev_i = index_of.get(cid)
        if prev_i is not None:
            dropped += 1
            prev = kept[prev_i]
            if prev.expanded_from is None and chunk.expanded_from is not None:
                kept[prev_i] = chunk
            continue
        index_of[cid] = len(kept)
        kept.append(chunk)
    return kept, dropped


def _prefer_table_chunks_for_snippets(
    chunks: Sequence[RetrievedChunk], *, limit: int = 8
) -> list[RetrievedChunk]:
    """槽位模版片段：table 优先，再 parent，再其它（保证 Word 表 KV 进 LLM）。"""
    tables = [c for c in chunks if getattr(c, "chunk_type", "") == "table"]
    parents = [c for c in chunks if getattr(c, "chunk_type", "") == "parent"]
    others = [
        c
        for c in chunks
        if getattr(c, "chunk_type", "") not in {"table", "parent"}
    ]
    ordered = tables + parents + others
    return list(ordered[: max(1, int(limit))])


_QUERY_TOKEN_RE = re.compile(
    r"(?:20\d{2}\s*年)|(?:1[0-2]|[1-9])\s*月|"
    r"[\u4e00-\u9fff]{2,12}|[A-Za-z0-9_]{2,}"
)
_QUERY_STOP = frozenset(
    {
        "多少",
        "什么",
        "怎么",
        "如何",
        "请问",
        "一下",
        "额度",
        "为多少",
        "是多少",
        "分别",
    }
)
_YEAR_TOKEN_RE = re.compile(r"^20\d{2}年$")
_MONTH_TOKEN_RE = re.compile(r"^(?:1[0-2]|[1-9])月$")
#: 问句尾巴「为多少」等会被 {2,12} 吃进主题词，剥掉再匹配表叶
_QUERY_TAIL_RE = re.compile(r"(?:为多少|是多少|多少|呢|吗)+$")
#: 问句命中的表叶一律保留的上限（避免整本预算表打爆上下文）
_MUST_TABLE_CAP = 80
#: 同名表展开前每表最多保留几段（与 config.table_expand_* 配合）
_TABLE_EXPAND_PER_TABLE = 2
_TABLE_NAME_RE = re.compile(r"表名:\s*([^\n]+)")


def _query_keys(query: str) -> list[str]:
    tokens = [
        t.replace(" ", "")
        for t in _QUERY_TOKEN_RE.findall(query or "")
        if t.replace(" ", "") not in _QUERY_STOP and len(t.replace(" ", "")) >= 2
    ]
    seen: set[str] = set()
    keys: list[str] = []
    for token in tokens:
        cleaned = _QUERY_TAIL_RE.sub("", token).strip()
        if not cleaned or cleaned in _QUERY_STOP or len(cleaned) < 2:
            continue
        if cleaned in seen:
            continue
        seen.add(cleaned)
        keys.append(cleaned)
    return keys


def _query_topic_keys(query: str) -> list[str]:
    """年份/月份以外的主题词（如「工程费用」）。"""
    return [
        key
        for key in _query_keys(query)
        if not _YEAR_TOKEN_RE.fullmatch(key) and not _MONTH_TOKEN_RE.fullmatch(key)
    ]


def _query_month_keys(query: str) -> list[str]:
    return [key for key in _query_keys(query) if _MONTH_TOKEN_RE.fullmatch(key)]


def _topic_match_variants(topic: str) -> list[str]:
    """「预算工程费用」在表里常只写「工程费用」——展开连续子串供命中。"""
    topic = (topic or "").strip()
    if not topic:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for length in range(len(topic), 2, -1):
        for start in range(0, len(topic) - length + 1):
            sub = topic[start : start + length]
            if sub in seen or sub in _QUERY_STOP:
                continue
            seen.add(sub)
            out.append(sub)
    return out


def _text_hits_topics(text: str, topics: Sequence[str]) -> bool:
    """优先认 ≥4 字主题片段，避免单靠「预算」之类过宽词误挂。

    修复（2026-11-10）：≥4 字片段不命中时，回退检查 3 字片段，覆盖「示例物联」
    这类被整句查询淹没的专有名词。根因：``_query_keys`` 用正则把整句中文当
    一个 token，未做 jieba 分词，导致 3 字专有名词被 strong 分支直接忽略。
    """
    variants: list[str] = []
    for topic in topics:
        variants.extend(_topic_match_variants(topic))
    strong = [v for v in variants if len(v) >= 4]
    if strong:
        if any(v in text for v in strong):
            return True
        short = [v for v in variants if len(v) == 3]
        return any(v in text for v in short)
    return any(v in text for v in variants)


def _figure_matches_query(figure_heading: str, query: str) -> bool:
    """图题注是否命中问句（jieba 分词 + 大小写不敏感，专供图片回源回退）。

    修复（2026-11-10）：``_query_keys`` 的正则会把「物联网如何下载」当整串，
    拆不出「下载」；且用户用词（物联网）与题注专名（示例物联）、大小写（app/APP）
    都可能不一致。这里用 jieba 分词问句、逐词小写后查题注，覆盖这些偏差。
    """
    text = (figure_heading or "").lower()
    if not text:
        return False
    try:
        import jieba

        words = [w.strip().lower() for w in jieba.lcut(query or "") if len(w.strip()) >= 2]
    except Exception:  # noqa: BLE001 — jieba 不可用时退化为空白切词
        words = [w.lower() for w in re.split(r"\s+", (query or "")) if len(w) >= 2]
    return any(w in text for w in words)


def _table_must_keep(chunk: RetrievedChunk, query: str) -> bool:
    """问句主题（及月份）命中的表叶：截断时不得丢掉。"""
    text = str(getattr(chunk, "content", "") or "")
    if not text.strip():
        return False
    topics = _query_topic_keys(query)
    if not topics or not _text_hits_topics(text, topics):
        return False
    months = _query_month_keys(query)
    return not (months and not any(month in text for month in months))


def _rank_tables_by_query(
    tables: Sequence[RetrievedChunk], query: str
) -> list[RetrievedChunk]:
    """宽表补挂过多时：问句关键词命中多的表叶优先。"""
    keys = _query_keys(query)
    topic_variants: list[str] = []
    for topic in _query_topic_keys(query):
        topic_variants.extend(_topic_match_variants(topic))

    def _score(chunk: RetrievedChunk) -> tuple[int, int, int]:
        text = str(getattr(chunk, "content", "") or "")
        hits = sum(1 for key in keys if key in text)
        hits += sum(1 for key in topic_variants if key not in keys and key in text)
        must = 1 if _table_must_keep(chunk, query) else 0
        return (must, hits, -int(getattr(chunk, "chunk_id", 0) or 0))

    return sorted(tables, key=_score, reverse=True)


def _table_query_hit_count(chunk: RetrievedChunk, query: str) -> int:
    """表叶与问句关键词的粗命中数（兄妹表灌入时用来丢掉零相关栏目）。"""
    text = str(getattr(chunk, "content", "") or "")
    if not text.strip():
        return 0
    keys = _query_keys(query)
    topic_variants: list[str] = []
    for topic in _query_topic_keys(query):
        topic_variants.extend(_topic_match_variants(topic))
    hits = sum(1 for key in keys if key in text)
    hits += sum(1 for key in topic_variants if key not in keys and key in text)
    return hits


def _table_identity_key(chunk: RetrievedChunk) -> tuple[int, str]:
    """``(doc_id, 表名)``：同表多段去重用。无表名时退 table_group / chunk_id。"""
    doc_id = int(getattr(chunk, "doc_id", 0) or 0)
    content = str(getattr(chunk, "content", "") or "")
    match = _TABLE_NAME_RE.search(content)
    if match:
        name = match.group(1).strip()
    else:
        group = getattr(chunk, "table_group", None)
        name = str(group).strip() if group else f"chunk:{getattr(chunk, 'chunk_id', 0)}"
    return (doc_id, name)


def _select_tables_for_query(
    tables: Sequence[RetrievedChunk],
    query: str,
    *,
    max_tables: int,
    expand_max: int = 24,
    per_doc: int = 12,
    per_table: int = _TABLE_EXPAND_PER_TABLE,
) -> list[RetrievedChunk]:
    """问句命中表叶优先；再按 (doc, 表名) / 每文档 / 总 room 收紧，防同章 80 表灌爆。

    ``room = min(max_tables + 12, expand_max)``；must 不再抬高上限（旧逻辑
    ``room = max(max_tables, len(must))`` 让 40 上限失效）。
    """
    ranked = _rank_tables_by_query(tables, query)
    must = [c for c in ranked if _table_must_keep(c, query)][:_MUST_TABLE_CAP]
    must_ids = {int(c.chunk_id) for c in must}
    rest = [c for c in ranked if int(c.chunk_id) not in must_ids]
    topics = _query_topic_keys(query)
    if topics:
        themed = [c for c in rest if _table_query_hit_count(c, query) > 0]
        # 主题问句下：宁可少挂，也不把「用电明细第 3/4 段」这类无关栏目塞满
        rest = themed if (must or themed) else ranked[: min(2, len(ranked))]
        rest = [c for c in rest if int(c.chunk_id) not in must_ids]
    room = min(int(max_tables) + 12, int(expand_max) if expand_max > 0 else 24)
    per_table_n = max(1, int(per_table))
    per_doc_n = max(1, int(per_doc))
    per_table_counts: dict[tuple[int, str], int] = {}
    per_doc_counts: dict[int, int] = {}
    selected: list[RetrievedChunk] = []
    for chunk in must + rest:
        if len(selected) >= room:
            break
        key = _table_identity_key(chunk)
        doc_id = key[0]
        if per_table_counts.get(key, 0) >= per_table_n:
            continue
        if per_doc_counts.get(doc_id, 0) >= per_doc_n:
            continue
        selected.append(chunk)
        per_table_counts[key] = per_table_counts.get(key, 0) + 1
        per_doc_counts[doc_id] = per_doc_counts.get(doc_id, 0) + 1
    return selected


def _prioritize_context_chunks(
    chunks: Sequence[RetrievedChunk], query: str
) -> list[RetrievedChunk]:
    """生成前把问句命中的表叶提前，降低被 prompt 预算裁掉的概率。"""
    if not chunks:
        return []
    must: list[RetrievedChunk] = []
    parents: list[RetrievedChunk] = []
    others: list[RetrievedChunk] = []
    for chunk in chunks:
        if getattr(chunk, "chunk_type", "") == "table" and _table_must_keep(chunk, query):
            must.append(chunk)
        elif getattr(chunk, "chunk_type", "") == "parent":
            parents.append(chunk)
        else:
            others.append(chunk)
    return must + parents + others


@dataclass
class RetrievedChunk:
    """最终进入 Prompt 的块（引用卡片所需字段一并带上，见 `00` §2.2）。"""

    chunk_id: int
    doc_id: int
    shard_id: str
    content: str
    heading_path: str = ""
    page_from: int | None = None
    page_to: int | None = None
    chunk_type: str = "child"
    figure_id: str | None = None
    image_path: str | None = None
    doc_title: str = ""
    doc_version: str = "v1"
    #: 文档原件路径（用于判定是否电子表格旁路；PPT/Word 内嵌表不算）
    source_path: str = ""
    #: 入库时写入的 ``metadata_json`` 原文（旁路标记 ``numeric_bypass``）
    doc_metadata_json: str = ""
    doc_numeric_bypass: bool = False
    parent_chunk_id: int | None = None
    dense_rank: int | None = None
    sparse_rank: int | None = None
    rrf_score: float = 0.0
    rerank_score: float | None = None
    #: 本块是**上下文块**（父块/表容器），是由哪个**精排候选块**扩展而来的。
    #: ``None`` = 它本身就是精排候选（没被父块扩展替换）。
    #: 为什么单独记：父块扩展会丢掉「精排选中的是哪个叶子」，审计/回源/调试都指着
    #: ``chunk_id`` 时，看到的会是一个从未参与 rerank 的父块 id（见 task-3）。
    expanded_from: int | None = None
    #: 表格父容器**分段组** id（``t<表 id>``）：同表所有分段共用；非分段表/其它块为 None。
    #: 命中任一分组内的叶子时，``_expand_parents`` 按组把全部分段展开进上下文。
    table_group: str | None = None

    @property
    def is_visual(self) -> bool:
        return self.chunk_type in {"figure", "table"}

    @property
    def is_spreadsheet(self) -> bool:
        """是否来自 xlsx/xls 等电子表格原件（旁路唯一准入条件）。"""
        from ekbs.ingest.parser import is_spreadsheet_source

        return is_spreadsheet_source(self.source_path or "")


#: 文档编号（``DOC-GC-09`` / ``XIWY-QR-GC-002`` / ``UNIT-01-11-1F02``）：
#: 字母开头 + 至少两段「分隔符 + 字母数字」。用来从标题里剥出中文核心名。
_DOC_CODE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:[-_/][A-Za-z0-9]+)+")
#: 标题头/尾的版本标记（``维修作业指导书 - 定稿`` / ``（定稿）DOC-…``）：
#: 定稿/征求意见稿并存时，核心名应能被剥成同一个。
_DRAFT_SUFFIX_RE = re.compile(r"[\s\-_—－·]*(?:[（(]\s*定稿\s*[）)]|定稿)\s*$")
_DRAFT_PREFIX_RE = re.compile(r"^\s*(?:[（(]\s*定稿\s*[）)]|定稿)[\s\-_—－·]*")
#: 剥掉文档编号后，核心名前面可能残留的分隔标点。
_TITLE_LEAD_STRIP = " \t\-_—－·.、，,（）()【】[]:：/／"
#: 只由**通用体裁词**构成的标题不参与点名匹配。
#: 否则问「作业指导书的编制要求」会把库里所有叫「作业指导书」的文件都点成目标，
#: 而真正被点名的往往是「维修作业指导书」这类带限定词的核心名。
_GENERIC_TITLE_KEYS = frozenset(
    {
        "作业指导书",
        "操作规程",
        "管理办法",
        "管理制度",
        "管理规定",
        "实施细则",
        "工作规程",
        "工作标准",
        "岗位职责",
        "岗位说明书",
        "应急预案",
        "使用说明",
        "操作手册",
        "技术规范",
    }
)


#: 元数据类问句（问文档生效/截止/版本/编号等）：这类问题的答案现在只存在于
#: 解析层抽取的文档元数据里（父块上下文行），正文检索单元里没有日期。
_METADATA_QUERY_RE = re.compile(
    r"(生效|截止|失效|有效期|实施日期|发布日期|发布日|文件编号|文档编号|版本号|版本"
    r"|编制|审核|批准|审批|制定|起草|校对)"
)


def _is_metadata_query(query: str) -> bool:
    """问句是否在问文档元数据（生效/截止/失效/有效期/编号/版本…）。"""
    return bool(_METADATA_QUERY_RE.search(query or ""))


#: 问句里的年份（用于「哪些制度 2025 年生效」这类**未点名文档**的元数据问题）
_METADATA_YEAR_RE = re.compile(r"(20\d{2})")
#: 问句里紧邻「编制/审核/批准/审批/制定/起草/校对」的人名候选（2~4 个汉字）。
#: 例：「李四批准了哪些制度」→ 李四；「由李四编制的制度」→ 李四（去掉前导「由/被/是/为」）。
_METADATA_PERSON_RE = re.compile(
    r"([\u4e00-\u9fa5]{2,4})(?=(?:编制|审核|批准|审批|制定|起草|校对))"
)


def _extract_metadata_person(query: str) -> str:
    """从元数据问句里抽人名候选（只用于结构化 LIKE 扫描，不猜、不扩展）。"""
    for match in _METADATA_PERSON_RE.finditer(query or ""):
        name = match.group(1).lstrip("由被是为让给")
        if len(name) >= 2:
            return name
    return ""


def _normalize_for_doc_title(text: str) -> str:
    """标题匹配归一化：小写 + 只留字母/数字/CJK（去空白与标点）。

    为什么不用 ``str.lower()`` 后直接比对：同一份文件在不同来源里会写成
    ``DOC-GC-09 维修作业指导书`` / ``DOC-GC-09维修作业指导书`` /
    ``DOC-GC-09（维修作业指导书）``，标点与全半角差异会让包含判断失效。
    """
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def _title_match_keys(doc_title: str) -> tuple[str, str, str]:
    """``doc_title`` → ``(归一化全名, 归一化核心名, 归一化文档编号)``。

    全名去导入路径前缀（``工程部/1、程序文件/DOC-GC-02设备编号作业指导书``
    → ``DOC-GC-02设备编号作业指导书``）、去扩展名与 ``- 定稿`` 尾巴；
    核心名 = 全名再剥掉开头文档编号（``DOC-GC-02`` → ``设备编号作业指导书``）。
    """
    text = (doc_title or "").strip()
    if "/" in text or "\\" in text:
        text = text.replace("\\", "/").rsplit("/", 1)[-1].strip()
    # 扩展名（``demo/service.py`` 之类）会影响「编号 / 核心名」的切分
    text = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", text).strip()
    text = _DRAFT_SUFFIX_RE.sub("", text).strip()
    text = _DRAFT_PREFIX_RE.sub("", text).strip()
    match = _DOC_CODE_RE.match(text)
    if match:
        code = match.group(0)
        core = text[len(code):].lstrip(_TITLE_LEAD_STRIP)
    else:
        code = ""
        core = text
    return (
        _normalize_for_doc_title(text),
        _normalize_for_doc_title(core),
        _normalize_for_doc_title(code),
    )


def _title_match_doc_ids(query: str, chunks: Sequence[RetrievedChunk]) -> set[int]:
    """问句**点名**了哪些候选文档（文档名 / 核心名 / 文档编号硬匹配）。

    只在传入的候选块里找（不查全库）：命中集合为空 = 问句没点名任何候选文档。
    匹配口径（归一化后判断包含）：

    * 全名被问句包含（``DOC-GC-09维修作业指导书`` 整串出现）；
    * 核心名（去文档编号，长度 ≥ 4）被问句包含（``维修作业指导书``）；
    * 文档编号（长度 ≥ 4）被问句包含（``doc-gc-09``，容忍任意分隔/空格）。

    短标题（< 4）不参与匹配：两三个字的标题在长问句里几乎必然误命中。
    通用体裁词（见 ``_GENERIC_TITLE_KEYS``）同样不算被点名。
    """
    query_key = _normalize_for_doc_title(query)
    if len(query_key) < 2:
        return set()
    keys_by_title: dict[str, tuple[str, str, str]] = {}
    matched: set[int] = set()
    for chunk in chunks:
        title = chunk.doc_title or ""
        keys = keys_by_title.get(title)
        if keys is None:
            keys = _title_match_keys(title)
            keys_by_title[title] = keys
        display, core, code = keys
        if display and len(display) >= 4 and display in query_key or (
            core
            and len(core) >= 4
            and core not in _GENERIC_TITLE_KEYS
            and core in query_key
        ) or code and len(code) >= 4 and code in query_key:
            matched.add(int(chunk.doc_id))
    return matched


def _apply_title_priority(
    query: str, survivors: list[RetrievedChunk]
) -> tuple[list[RetrievedChunk], dict[str, Any]]:
    """问句点名文档时，把幸存候选**硬过滤**到这些文档；返回 (候选, 调试信息)。

    为什么是硬过滤而不是加分：同模板的「文件信息」块在不同文档里几乎逐字相同，
    精排分差只反映文档名等细枝末节（实测点名文档 0.9486、其它三份 0.66~0.75 都能
    过阈值），软加权仍会把别人的块带进上下文，答案照样可能引错文件。
    只过滤、不动精排顺序：点名的多份文档之间仍按精排分排序。
    """
    before = len(survivors)
    matched = _title_match_doc_ids(query, survivors)
    debug: dict[str, Any] = {
        "matched_doc_ids": sorted(matched),
        "before": before,
        "after": before,
    }
    if not matched:
        return survivors, debug
    survivor_docs = {int(c.doc_id) for c in survivors}
    if matched == survivor_docs:
        # 幸存候选本来就只属于被点名的文档：无需过滤
        return survivors, debug
    filtered = [c for c in survivors if int(c.doc_id) in matched]
    if not filtered:
        # 理论上 matched ⊆ survivor_docs 保证非空；兜底保持原候选（宁可多给不可漏给）
        return survivors, debug
    debug["after"] = len(filtered)
    log.info(
        "retrieval_title_priority",
        matched_doc_ids=debug["matched_doc_ids"],
        matched_docs=len(matched),
        total_docs=len(survivor_docs),
        before=before,
        after=len(filtered),
    )
    return filtered, debug


@dataclass
class RetrievalResult:
    query: str
    chunks: list[RetrievedChunk] = field(default_factory=list)
    candidate_count: int = 0
    c5_dropped: int = 0
    #: D18 粗筛（rerank 之前的 doc 级 ACL）丢弃数；与 c5_dropped（rerank 后复检）分列
    c5_pre_dropped: int = 0
    #: 扩展后按 ``chunk_id`` 去重丢掉的数量（多个叶子扩到同一父块/表容器时 > 0）
    deduped_chunks: int = 0
    top_score: float | None = None
    refused: bool = False
    refusal_reason: str = ""
    degraded: list[str] = field(default_factory=list)
    timings_ms: dict[str, float] = field(default_factory=dict)
    #: 调试台用的分阶段明细（仅在 collect_debug=True 时填充；正常问答不产生这份数据）
    stage_debug: dict[str, Any] = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        return bool(self.chunks) and not self.refused


@dataclass
class _RecallLanes:
    """② 召回阶段的产物：dense/sparse/figure 三路 + 查询变体。"""

    variants: list[str]
    dense_scored: list[tuple[int, float]]
    sparse_scored: list[tuple[int, float]]
    dense_ids: list[int]
    sparse_ids: list[int]
    figure_ids: list[int]
    figure_scored: list[tuple[int, float]]
    use_figure_mm: bool
    degraded: list[str] = field(default_factory=list)


@dataclass
class _FusionOutcome:
    """③ 融合阶段的产物。"""

    fused: list[tuple[int, float]]
    dense_ranks: dict[int, int]
    sparse_ranks: dict[int, int]
    mode: str


@dataclass
class Citation:
    """落库到 ``ekbs_qa_citation`` 的引用（只存 hash 与页码，不存片段全文）。"""

    cite_index: int
    chunk_id: int
    doc_id: int
    doc_title: str
    doc_version: str
    heading_path: str
    page_from: int | None
    page_to: int | None
    rerank_score: float | None
    acl_result: str
    page_check: str
    figure_id: str | None = None
    image_path: str | None = None
    #: 该引用块是由哪个**精排候选块**扩展来的（上下文块 ≠ 精排来源）。
    #: ``chunk_id`` 仍是实际喂给 LLM 的上下文块 id（对外契约不变）；
    #: ``source_chunk_id`` 让审计/回源/调试台能追到真正被精排选中的那块。
    #: 默认 ``None``：老答案缓存里没有这个键时 ``Citation(**item)`` 仍可重建。
    source_chunk_id: int | None = None


@dataclass
class AnswerResult:
    answer: str
    citations: list[Citation]
    retrieval: RetrievalResult
    model: str
    #: 查询改写结果（原始问题 → 实际检索用的查询）；审计要存两份（01 §5.4 的 rewritten_query）
    rewritten_query: str = ""
    history_used: bool = False
    #: 降级痕迹（如 rerank_skipped / generation_skipped_by_content_guard），供审计与告警
    degraded: list[str] = field(default_factory=list)
    refused: bool = False
    refusal_reason: str = ""
    hallucinated_citations: list[int] = field(default_factory=list)
    #: 生成侧忠实度报告（规则型 claim 支撑检查；调试台面板用）
    faithfulness: dict[str, Any] = field(default_factory=dict)
    #: **取数模式**的结构化结果（值/单位/页码/原文片段/是否通过抄写校验）。
    #: 业务问答（prose）下为 None —— 两种模式的答案形态不同，前端据此分别渲染。
    numeric: dict[str, Any] | None = None
    #: 解析后的实际作答模式（``prose`` | ``numeric``）；请求可为 ``auto``
    mode_used: str = MODE_PROSE
    #: 查询改写侧意图标签（factual / numeric / figure / procedure）
    intent: str = "factual"
    #: 本回答可提取的图片清单（相对 data_dir）；**不主动推送**，由通道按「发N张」取用
    available_figures: list[dict[str, Any]] = field(default_factory=list)
    #: 兼容旧字段：与 ``available_figures`` 同内容；发送闸在通道侧（钉钉不自动发）
    figure_attachments: list[dict[str, Any]] = field(default_factory=list)
    ttft_ms: int = 0
    total_ms: int = 0
    #: 端到端分阶段耗时（改写/检索各跳/生成/墙钟），管理台全过程监控用
    pipeline_timings_ms: dict[str, float] = field(default_factory=dict)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    #: 上下文预算裁剪痕迹（可观测性：丢了几块 / 几轮、是否截断）
    dropped_chunks: int = 0
    dropped_history: int = 0
    context_truncated: bool = False
    #: **输出**被截断（模型 finish_reason=length，撞到 max_tokens 上限）。
    #: 与 context_truncated（输入侧裁剪）不是一回事：它意味着答案本身不完整。
    truncated: bool = False
    #: 多意图拆分（P0）：单问时为空；多子问时为 [{index,text,rewritten,source}]
    sub_questions: list[dict[str, Any]] = field(default_factory=list)
    #: 子问覆盖情况：{total, covered, uncovered}；单问时为空 dict
    coverage: dict[str, Any] = field(default_factory=dict)
    #: **真正进入生成 prompt 的上下文块**（``_fit_prompt`` 裁剪后），按 ``build_context``
    #: 的 ``[n]`` 顺序排列 —— 索引 i 对应引用编号 i+1。
    #: 为什么需要它：``citations`` 只说明「模型引用了哪几块」，不等于「模型看到了哪几块」。
    #: 实测 doc 205 的 prompt 有 3 块而只引用 2 块，用户因此误以为未被引用的块没发出去。
    #: 缓存命中路径无法重建块内容，保持空列表（id 仍可见 ``context_chunk_ids``）。
    context_chunks: list[RetrievedChunk] = field(default_factory=list)
    #: 与 ``context_chunks`` 同序的 chunk_id；**缓存命中也从缓存载荷恢复**，
    #: 保证「这次喂了哪些块」在任何返回路径上都不丢。
    context_chunk_ids: list[int] = field(default_factory=list)
    #: **真正发给大模型的 messages 原文**（system 里已内联资料段），只在
    #: ``collect_debug=True``（检索调试台）时填充，正常问答保持空列表。
    #: 为什么要它：``context_chunks`` 只给"用了哪几块"的元数据，看不到
    #: 系统提示词的样子、编号顺序、以及资料段是怎么拼进去的 —— 排查
    #: "模型到底看到了什么" 必须能逐字对照。缓存命中路径无法重建，保持空。
    prompt_messages: list[dict[str, str]] = field(default_factory=list)
    #: 输出门禁改写/拒答前的模型正文（仅调试台 ``collect_debug`` 路径）。
    answer_before_gates: str = ""
    #: 输出门禁明细 + 门禁前的忠实度/引用快照（调试台分析用）。
    output_gate_debug: dict[str, Any] = field(default_factory=dict)
    #: 查询改写明细（与检索 MultiQuery 分开；``collect_debug``）
    query_rewrite_debug: dict[str, Any] = field(default_factory=dict)
    #: 改写模型实际收到的 messages。正式问答也写入审计，问答日志据此回看提示词。
    rewrite_prompt_messages: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class RetrievalOverrides:
    """检索参数覆盖（检索调试台用）。

    **为什么不直接改 ``settings.retrieval``**：配置是进程级单例，``uvicorn --workers 1``
    下仍有并发协程 —— 按请求临时改全局配置会串到别的请求上。因此覆盖值沿调用链传递，
    默认 ``None`` 表示"用配置里的值"。
    """

    dense_top_k: int | None = None
    sparse_top_k: int | None = None
    rrf_k: int | None = None
    rerank_enabled: bool | None = None
    rerank_top_n: int | None = None
    rerank_keep: int | None = None
    rerank_min_score: float | None = None
    parent_expand: bool | None = None
    prose_table_mode: str | None = None
    multi_query: int | None = None
    dense_multi_query: int | None = None
    figure_multimodal: bool | None = None

    def effective(self, settings: Settings) -> dict[str, Any]:
        cfg = settings.retrieval
        return {
            "dense_top_k": cfg.dense_top_k if self.dense_top_k is None else self.dense_top_k,
            "sparse_top_k": cfg.sparse_top_k if self.sparse_top_k is None else self.sparse_top_k,
            "rrf_k": cfg.rrf_k if self.rrf_k is None else self.rrf_k,
            "rerank_enabled": cfg.rerank.enabled if self.rerank_enabled is None else self.rerank_enabled,
            "rerank_top_n": self.rerank_top_n or cfg.rerank.top_n,
            "rerank_keep": self.rerank_keep or cfg.rerank.keep,
            "rerank_min_score": (
                cfg.rerank.min_score if self.rerank_min_score is None else self.rerank_min_score
            ),
            "parent_expand": cfg.parent_expand if self.parent_expand is None else self.parent_expand,
            "prose_table_mode": (
                cfg.prose_table_mode
                if self.prose_table_mode is None
                else self.prose_table_mode
            ),
            "multi_query": (
                cfg.multi_query if self.multi_query is None else self.multi_query
            ),
            "dense_multi_query": (
                getattr(cfg, "dense_multi_query", 1)
                if self.dense_multi_query is None
                else self.dense_multi_query
            ),
            "figure_multimodal": (
                bool(getattr(cfg, "figure_multimodal", False))
                if self.figure_multimodal is None
                else bool(self.figure_multimodal)
            ),
        }


SYSTEM_PROMPT = """你是企业知识库助手：只依据【资料】作答，禁止编造；不足则只回「未找到可靠依据」。
资料块用 [n] 引用，不得自创编号；不同块不共用编号。句末标 [n]，分条各标各号，表格外引用。【图片】条目为可展示原图。同事实多源取生效日期最新并注明版本。

规则：
0 切题：只答当前问句直接需要的内容。资料旁支（协议、账号密码、登录、架构、未问章节）禁止顺带输出。「怎么办/如何处理/怎么帮」只给处置关键步骤；「是什么/有哪些」才定义或列清单。流程/处置只列相关关键步骤。
1 禁计算：只抄现成数字，禁止相加/汇总/换算。有印刷「合计/总计」须抄原值，否则回「资料未直接提供该合计」。
2 年份：问了某年只抄该年；未指定年则抄最近一年并写明年份；禁止跨年罗列或相加。
3 穷尽：仅当问「有哪些/列出/清单/全部」时列全该对象条目（去重）。覆盖不全须说明范围，不得静默省略。
4 表格：沿用资料表头；空单元格「—」；禁止编造同比/环比。
5 日期：仅有生效日时写「未标注截止日期（仅标注生效日期 YYYY-MM-DD）」。

排版：先结论再要点，禁止凑字。多资料用小标题分组再各自引用；要点用短标题+列表，禁止整段堆砌。

例：资料含协议+到场确认+清灰，问「火灾报警怎么办」→只答到场与误报处理，不要输出通信协议。

# 资料
{context}"""

#: 输出被截断时追加给用户的提示（不把半截答案伪装成完整答案）
TRUNCATION_NOTICE = "（提示：回答已达长度上限被截断，未显示的部分请缩小问题范围或查看引用原文。）"

#: 提示词版本（进答案缓存键）：**改动 SYSTEM_PROMPT 必须同步 +1**，
#: 否则旧提示词生成的答案会继续从缓存里被服务。
#: 管理台改「业务问答 · system」时会自动抬 ``var/prompts/overrides.json`` 里的 revision。
PROMPT_REVISION = "v24"


def _prompt_text(key: str) -> str:
    from ekbs.prompts import get_prompt

    return get_prompt(key)


def _answer_prompt_revision() -> str:
    from ekbs.prompts import get_prompt_revision

    return get_prompt_revision()

_ANSWER_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?%?")
_CITATION_MARK_RE = re.compile(r"\[\d+\]")


def _numeric_tokens_in_answer(answer: str) -> list[str]:
    text = _CITATION_MARK_RE.sub("", str(answer or ""))
    return _ANSWER_NUMBER_RE.findall(text)


def _is_skippable_evidence_number(raw: str) -> bool:
    """门禁豁免：年份、短序号、文档版本日期（非金额/计量）。

    实测：DeepSeek 排版后偶发抄文档名里的 ``2026.11`` / ``2026.11.8``，
    而块正文未必含该串 → ``answer_number_evidence_denied`` 把整段散文掐掉
    （照明巡检要求 2026-11-17）。这类日期不是「模型算出来的数」。
    """
    if re.fullmatch(r"(?:19|20)\d{2}", raw):
        return True
    if raw.isdigit() and len(raw) <= 2:
        return True
    # 2026.11 / 2026.11.8 / 2026-11 / 2026-11-08
    return bool(re.fullmatch(r"(?:19|20)\d{2}[./-]\d{1,2}(?:[./-]\d{1,2})?", raw))


def _number_evidence_gate(answer: str, chunks: Sequence[Any]) -> list[str]:
    """返回 **LLM 正文** 中无法在检索原文逐字找到的数字；空列表表示通过。

    只做“抄写校验”，不做任何算术：模型可以引用原文数字，不能自行算出新数字。
    代码追加的发图尾注不在核对域（pipeline 也是先门禁再拼尾注；此处剥尾注防事后整串）。
    """
    body, _footer = _peel_figure_footer(answer)
    tokens = _numeric_tokens_in_answer(body)
    if not tokens:
        return []
    # 标题/章节路径也会进生成上下文；允许作为数字依据（手册名常带版本日期）。
    source = "".join(
        re.sub(
            r"[\s,，]",
            "",
            "".join(
                [
                    str(getattr(chunk, "content", "") or ""),
                    str(getattr(chunk, "doc_title", "") or ""),
                    str(getattr(chunk, "heading_path", "") or ""),
                ]
            ),
        )
        for chunk in chunks
    )
    missing: list[str] = []
    for token in tokens:
        raw = token.rstrip("%").replace(",", "")
        if _is_skippable_evidence_number(raw):
            continue
        variants = {raw, raw.rstrip("0").rstrip(".") if "." in raw else raw}
        if not any(variant and variant in source for variant in variants):
            missing.append(token)
    return missing


class RetrievalPipeline:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        providers: Providers,
        cache: CacheStore,
        gate: DocumentGate,
        shard_manager: ShardIndexManager,
        fts: FtsIndex | None = None,
        session_store: Any | None = None,
        rewriter: Any | None = None,
        content_guard: Any | None = None,
        figure_index: FigureIndex | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.providers = providers
        self.cache = cache
        self.gate = gate
        self.shards = shard_manager
        self.fts = fts or FtsIndex(db)
        # 多轮会话与查询改写（00 §2.1）；为 None 时退化为单轮行为
        self.sessions = session_store
        self.rewriter = rewriter
        # 内容安全闸门（04 §6.4）：L4 输出侧检测未授权文档名
        self.content_guard = content_guard
        self.figure_index = figure_index
        # 生成后置核验（默认关闭；只对边界分调用，见 AnswerVerifyCfg）
        self.answer_verifier = AnswerVerifier(settings.answer_verify)
        # 多意图拆分（P0）：默认关闭；enabled 时多子问走独立召回 + 配额精排
        self.intent_splitter = IntentSplitter(settings)

    # ------------------------------------------------------------------
    # 查询嵌入（含缓存与「不可用即拒答」）
    # ------------------------------------------------------------------

    async def _multimodal_query_vector(self, query: str) -> list[float] | None:
        """多模态查询向量（**带缓存**）。

        为什么必须缓存：文本查询向量早就走了 `query_embedding_ttl` 缓存，而这条曾经
        每次都直连云端 —— 于是**同一个问题每问一次就多打一次多模态嵌入**，在连续提问下
        把低配额端点打成持续 429（实测 sweep：858 次调用 vs 882 次 429，一轮 A/B 从 7 分钟
        被拖到 50 分钟）。这不是"要不要图片旁路"的问题，是"别重复付费"的问题。

        键用 :meth:`CacheStore.mm_embed_key`：**与文本嵌入分开命名空间** ——
        两个向量维度不同（1152 vs 1024），混用会把错误的向量喂进错误的索引。
        """
        key = CacheStore.mm_embed_key(query)
        cached = await self.cache.get(key)
        if cached is not None:
            return list(cached)
        vector = await self.providers.multimodal.embed_text(query)
        if not vector:
            return None
        expected = getattr(self.figure_index, "dim", None)
        if expected and len(vector) != int(expected):
            # 维度不符时**不写缓存**：否则会把错的向量缓存 24 小时
            log.warning(
                "mm_embed_dim_mismatch", got=len(vector), expected=int(expected)
            )
            return None
        await self.cache.set(
            key, list(vector), ttl=self.settings.retrieval.cache.query_embedding_ttl
        )
        return list(vector)

    async def query_vector(self, query: str) -> list[float] | None:
        """返回查询向量；None 表示嵌入不可用（调用方必须拒答，不得降级）。"""
        # 缓存键带上模型指纹：开启/关闭不对称编码（text_type）后指纹会变，
        # 不带它就会命中"另一种编码"算出来的旧向量（语义混用，静默错搜）。
        key = CacheStore.embed_key(query, variant=self.providers.embed.ref.fingerprint)
        cached = await self.cache.get(key)
        if cached is not None:
            return list(cached)
        try:
            # 查询侧用 embed_query（不对称编码时为 text_type=query；对称时等价 embed_one）
            vector = await self.providers.embed.embed_query(query)
        except EmbeddingUnavailable:
            raise
        except Exception as exc:  # 云端超时/限流等一并以「嵌入不可用」处理
            log.error("embed_failed", error=str(exc))
            return None
        await self.cache.set(
            key, vector, ttl=self.settings.retrieval.cache.query_embedding_ttl
        )
        return vector

    # ------------------------------------------------------------------
    # 召回
    # ------------------------------------------------------------------

    def _dense_recall(
        self, vector: Sequence[float], perm: PermContext, top_k: int | None = None
    ) -> list[int]:
        """逐分片 FAISS 召回（C1：只查可见分片；顺序稳定以便复现）。"""
        return [chunk_id for chunk_id, _ in self._dense_recall_scored(vector, perm, top_k)]

    def _dense_recall_scored(
        self, vector: Sequence[float], perm: PermContext, top_k: int | None = None
    ) -> list[tuple[int, float]]:
        import numpy as np

        query = np.asarray(vector, dtype="float32")
        per_shard: list[tuple[float, int]] = []
        for shard_id in perm.visible_shard_ids:  # 已是 sorted()
            hits = self.shards.search(shard_id, query, top_k or self.settings.retrieval.dense_top_k)
            if not hits:
                continue
            mapping = self._chunk_ids_by_faiss_row(shard_id, [row for row, _ in hits])
            for row, score in hits:
                chunk_id = mapping.get(row)
                if chunk_id is not None:
                    per_shard.append((score, chunk_id))
        per_shard.sort(key=lambda pair: (-pair[0], pair[1]))
        return [(chunk_id, score) for score, chunk_id in per_shard]

    def _chunk_ids_by_faiss_row(self, shard_id: str, rows: Sequence[int]) -> dict[int, int]:
        """FAISS 命中 → ``chunk_id``；同时做**权限与状态下推**（与 FTS5 路径语义等价）。

        索引换成 ``IndexIDMap2`` 后，FAISS 返回的标签**就是 ``chunk_id``**，
        所以这里直接按主键回表。名字保留 ``faiss_row`` 是为了不动调用方；
        语义已从"行号"变成"身份"（见 ``ekbs/index/faiss_store.py`` 的说明）。
        """
        if not rows:
            return {}
        placeholders = ",".join("?" for _ in rows)
        sql = (
            "SELECT c.chunk_id AS chunk_id "
            "FROM ekbs_chunk c JOIN ekbs_document d ON d.doc_id = c.doc_id "
            "WHERE c.shard_id = ? AND c.chunk_id IN (" + placeholders + ") "
            "AND d.status = 'published' "
            "AND (d.effective_date IS NULL OR d.effective_date <= date('now', '+8 hours')) "
            "AND (d.expire_date IS NULL OR d.expire_date > date('now', '+8 hours'))"
        )
        with self.db.sync_connect() as conn:
            result = conn.execute(sql, (shard_id, *[int(r) for r in rows])).fetchall()
        return {int(r["chunk_id"]): int(r["chunk_id"]) for r in result}

    def _sparse_recall(
        self, query: str, perm: PermContext, top_k: int | None = None
    ) -> list[int]:
        return [chunk_id for chunk_id, _ in self._sparse_recall_scored(query, perm, top_k)]

    def _sparse_recall_scored(
        self,
        query: str,
        perm: PermContext,
        top_k: int | None = None,
        *,
        variants: Sequence[str] | None = None,
    ) -> list[tuple[int, float]]:
        """BM25 召回；``variants`` 非空时 MultiQuery 多路取最佳（分数已翻转为越高越好）。"""
        queries = [q for q in (variants or [query]) if (q or "").strip()]
        if not queries:
            queries = [query]
        best: dict[int, float] = {}
        for q in queries:
            hits = self.fts.search(
                q,
                shard_ids=perm.visible_shard_ids,
                clearance=perm.clearance,
                dept_chain=perm.dept_chain,
                top_k=top_k or self.settings.retrieval.sparse_top_k,
                # 双路径等价（03 §5.3）：稀疏路放行语义须与闸门一致，
                # 否则跨部门授权用户的 BM25 一路静默为空
                acl_allow_shards=sorted(perm.acl_allow_shards),
                subjects=sorted(perm.subjects),
            )
            for hit in hits:
                # bm25 越小越相关 → 取负后越大越好（MultiQuery 取最佳一路）
                score = -float(hit.score)
                prev = best.get(hit.chunk_id)
                if prev is None or score > prev:
                    best[hit.chunk_id] = score
        return sorted(best.items(), key=lambda pair: (-pair[1], pair[0]))

    def _query_variants(self, query: str, *, limit: int) -> list[str]:
        if limit <= 1:
            return [query]
        if self.rewriter is not None and hasattr(self.rewriter, "expand_variants"):
            # 传显式 limit：否则会再按**进程级配置**截断一次，把调试台的 override 吞掉
            return self.rewriter.expand_variants(query, limit=limit)[:limit]
        return [query]

    def _dense_query_variants(self, query: str, *, limit: int) -> list[str]:
        """**稠密侧**变体：语义改写（不是关键词碎片）。

        与 `_query_variants`（BM25 用）分开 —— 把 `_keyword_focus` 那种碎片喂给嵌入模型
        会把语义拉偏。没有 rewriter 或未实现时退化为单查询（保持旧行为）。
        """
        if limit <= 1:
            return [query]
        if self.rewriter is not None and hasattr(self.rewriter, "expand_dense_variants"):
            return self.rewriter.expand_dense_variants(query, limit=limit)[:limit] or [query]
        return [query]

    def _figure_recall_scored(
        self,
        mm_vector: Sequence[float],
        perm: PermContext,
        top_k: int | None = None,
    ) -> list[tuple[int, float]]:
        """多模态 figure 旁路召回；命中后按可见分片 + published 过滤（C1）。"""
        if self.figure_index is None or not mm_vector:
            return []
        k = top_k or self.settings.retrieval.dense_top_k
        hits = self.figure_index.search(mm_vector, k)
        if not hits:
            return []
        chunk_ids = [cid for cid, _ in hits]
        placeholders = ",".join("?" for _ in chunk_ids)
        sql = (
            "SELECT c.chunk_id, c.shard_id FROM ekbs_chunk c "
            "JOIN ekbs_document d ON d.doc_id = c.doc_id "
            f"WHERE c.chunk_id IN ({placeholders}) "
            "AND c.chunk_type = 'figure' "
            "AND d.status = 'published' "
            "AND (d.effective_date IS NULL OR d.effective_date <= date('now', '+8 hours')) "
            "AND (d.expire_date IS NULL OR d.expire_date > date('now', '+8 hours'))"
        )
        with self.db.sync_connect() as conn:
            rows = conn.execute(sql, tuple(chunk_ids)).fetchall()
        allowed = {
            int(r["chunk_id"])
            for r in rows
            if str(r["shard_id"]) in set(perm.visible_shard_ids)
        }
        return [(cid, score) for cid, score in hits if cid in allowed]

    # ------------------------------------------------------------------
    # 块加载
    # ------------------------------------------------------------------

    def load_chunks(self, chunk_ids: Sequence[int]) -> dict[int, RetrievedChunk]:
        if not chunk_ids:
            return {}
        placeholders = ",".join("?" for _ in chunk_ids)
        sql = (
            "SELECT c.chunk_id, c.doc_id, c.parent_id, c.chunk_type, c.content, c.heading_path, "
            "       c.page_from, c.page_to, c.figure_id, c.image_path, c.shard_id, "
            "       c.table_group, d.title AS doc_title, d.doc_version, d.source_path, "
            "       d.metadata_json AS doc_metadata_json "
            "FROM ekbs_chunk c JOIN ekbs_document d ON d.doc_id = c.doc_id "
            f"WHERE c.chunk_id IN ({placeholders})"
        )
        with self.db.sync_connect() as conn:
            rows = conn.execute(sql, tuple(int(c) for c in chunk_ids)).fetchall()
        result: dict[int, RetrievedChunk] = {}
        from ekbs.ingest.numeric_bypass import metadata_has_numeric_bypass

        for row in rows:
            meta_json = str(row["doc_metadata_json"] or "")
            result[int(row["chunk_id"])] = RetrievedChunk(
                chunk_id=int(row["chunk_id"]),
                doc_id=int(row["doc_id"]),
                shard_id=str(row["shard_id"]),
                content=str(row["content"]),
                heading_path=str(row["heading_path"] or ""),
                page_from=row["page_from"],
                page_to=row["page_to"],
                chunk_type=str(row["chunk_type"]),
                figure_id=row["figure_id"],
                image_path=row["image_path"],
                doc_title=str(row["doc_title"]),
                doc_version=str(row["doc_version"]),
                source_path=str(row["source_path"] or ""),
                doc_metadata_json=meta_json,
                doc_numeric_bypass=metadata_has_numeric_bypass(meta_json),
                parent_chunk_id=row["parent_id"],
                table_group=row["table_group"],
            )
        return result

    # ------------------------------------------------------------------
    # 检索主流程
    # ------------------------------------------------------------------

    async def retrieve(
        self,
        query: str,
        perm: PermContext,
        *,
        overrides: RetrievalOverrides | None = None,
        collect_debug: bool = False,
    ) -> RetrievalResult:
        """检索主流程。

        ``overrides`` 供检索调试台按请求调参（不改全局配置）；``collect_debug=True``
        会额外收集分阶段明细（各分片召回、FTS 命中、RRF 排名、rerank 分数、C5 结果），
        正常问答路径不产生这份开销。
        """
        params = (overrides or RetrievalOverrides()).effective(self.settings)
        started = time.perf_counter()
        result = RetrievalResult(query=query)
        if collect_debug:
            result.stage_debug["params"] = dict(params)

        if not perm.visible_shard_ids:
            result.refused = True
            result.refusal_reason = REFUSE_NO_SHARD
            result.timings_ms["total"] = _ms(started)
            return result

        # ① 查询嵌入（C1 的分片集合 + 嵌入不可用即拒答）
        try:
            vector = await self.query_vector(query)
        except EmbeddingUnavailable:
            vector = None
        if vector is None:
            result.refused = True
            result.refusal_reason = REFUSE_EMBED_UNAVAILABLE
            result.timings_ms["total"] = _ms(started)
            log.warning("embedding_unavailable_refuse", query_len=len(query))
            return result

        embed_done = time.perf_counter()

        # ② 两路召回（FAISS 是同步 C 调用，放线程池；04 §1.5）+ figure 第三路
        lanes = await self._recall_lanes(query, perm, params, vector)
        result.degraded.extend(lanes.degraded)
        recall_done = time.perf_counter()
        if collect_debug:
            self._record_recall_debug(result, params, perm, vector, lanes)

        # ③ 融合：RRF（dense + sparse，可选 figure 第三路）
        fusion_outcome = self._fuse_lanes(lanes, params)
        fused = fusion_outcome.fused
        dense_ranks = fusion_outcome.dense_ranks
        sparse_ranks = fusion_outcome.sparse_ranks
        if not fused:
            result.refused = True
            result.refusal_reason = REFUSE_NO_CANDIDATE
            result.timings_ms.update(
                embed=_ms(started, embed_done),
                recall=_ms(embed_done, recall_done),
                total=_ms(started),
            )
            return result

        # ④ 精排（含 D18 粗筛；rerank 不可用/关闭时降级为 RRF Top-keep）
        rerank_enabled, ranked, pre_dropped_ids = await self._rerank_candidates(
            query, perm, params, fused, dense_ranks, sparse_ranks, result, collect_debug
        )

        rerank_done = time.perf_counter()

        # ④ C5 复检（00 v4.0 C5 双闸之第二闸：rerank 之后、进 Prompt 之前；
        #    与 D18 粗筛冗余互补 —— 防「粗筛→复检」之间的权限变更窗口；被丢弃者不得进入任何下游）
        kept, dropped = await asyncio.to_thread(
            self.gate.filter_chunks, perm, [(c.chunk_id, c.doc_id) for c in ranked]
        )
        dropped_ids = {chunk_id for chunk_id, _ in dropped}
        result.c5_dropped = len(dropped)
        survivors = [c for c in ranked if c.chunk_id not in dropped_ids]

        # ④.5 文档标题命中优先级：问句点名了某份文档时，只保留点名文档的候选。
        # 为什么放在阈值判定之前：top_score 必须从**过滤后**的候选重算 ——
        # 否则「点名文档分低、别的文档分高」时，阈值判定看的是别人的分，
        # 既可能掩盖点名文档其实不相关，也可能错误抬高/压低拒答判定。
        survivors, title_debug = _apply_title_priority(query, survivors)
        self._record_title_debug(result, title_debug, collect_debug)

        # 阈值判定：以**幸存候选**的最高分为准（否则会出现「最高分被 C5 拦掉却仍回答」）
        if survivors:
            result.top_score = max(
                (c.rerank_score for c in survivors if c.rerank_score is not None),
                default=None,
            )
        # ④.6 元数据兜底：点名文档的元数据问题（生效/截止/编号/版本）在正文精排分
        # 低于阈值时，用该文档顶层父块的【文档信息】行兜底（见 _apply_metadata_rescue）。
        survivors = await self._apply_metadata_rescue(
            query, title_debug, params, result, survivors, perm, collect_debug
        )

        if not survivors:
            result.refused = True
            # 粗筛（D18）与复检（C5）任一拦截过候选，都算「全被权限拦掉」而非「无候选」
            result.refusal_reason = (
                REFUSE_ALL_DENIED if (dropped or pre_dropped_ids) else REFUSE_NO_CANDIDATE
            )
            result.timings_ms.update(
                embed=_ms(started, embed_done),
                recall=_ms(embed_done, recall_done),
                rerank=_ms(recall_done, rerank_done),
                total=_ms(started),
            )
            return result

        if collect_debug:
            result.stage_debug["rrf"] = {
                "k": params["rrf_k"],
                "mode": fusion_outcome.mode,
                "figure_lane": bool(lanes.figure_ids),
                "fused": [
                    {"chunk_id": chunk_id, "score": round(score, 8)} for chunk_id, score in fused
                ],
            }
            result.stage_debug["rerank"] = {
                "enabled": rerank_enabled,
                "requested_top_n": params["rerank_top_n"],
                "keep": params["rerank_keep"],
                "min_score": params["rerank_min_score"],
                # preview：管理台全过程折叠条目用，避免再回表；截断防爆 payload
                "scores": [
                    {
                        "chunk_id": c.chunk_id,
                        "rerank_score": c.rerank_score,
                        "doc_title": c.doc_title,
                        "heading_path": c.heading_path,
                        "chunk_type": c.chunk_type,
                        "preview": (c.content or "").strip()[:280],
                    }
                    for c in ranked
                ],
            }

        if (
            rerank_enabled
            and "rerank_skipped" not in result.degraded
            and result.top_score is not None
            and result.top_score < params["rerank_min_score"]
            and "metadata_rescue" not in result.degraded
            and "metadata_scan" not in result.degraded
        ):
            result.refused = True
            result.refusal_reason = REFUSE_BELOW_THRESHOLD
            result.timings_ms.update(
                embed=_ms(started, embed_done),
                recall=_ms(embed_done, recall_done),
                rerank=_ms(recall_done, rerank_done),
                total=_ms(started),
            )
            return result

        # ⑤ 单块精排阈值：低于 min_score 的候选不得进上下文。
        # 此前 min_score 只用于 top_score 拒答：UI 把低分块标成「低于阈值」，但 keep 仍
        # 会选中它，父块/整表扩展还会把它放大后送进 prompt（用户实测 35382=0.6025 ✖
        # 仍被展开成整表 35380）。过滤放在扩展之前，低分块及其容器都不会出现。
        survivors = self._filter_below_threshold(survivors, params, result, collect_debug)
        # ⑤.1 figure 已不入召回白名单；保留薄封装，兼容旧索引里偶发混入的 figure。
        survivors = self._prefer_prose_over_figures(survivors, result, collect_debug)

        # ⑤ 父块扩展（扩展后的父块**仍需过 C5**，00 §2.1 / C5）
        selected = self._admit_context_leaves(survivors, params, result, collect_debug)
        kept_for_expand = list(selected)
        if collect_debug:
            result.stage_debug["c5"] = {
                "kept": [chunk_id for chunk_id, _ in kept],
                "dropped": [chunk_id for chunk_id, _ in dropped],
            }
        selected = await self._expand_context_chunks(
            selected,
            perm,
            query=query,
            parent_expand=bool(params["parent_expand"]),
            prose_table_mode=str(params.get("prose_table_mode") or "parent_only"),
        )
        # 父块/整表扩展会把同一父块的多个叶子折叠成重复块（实测 35274×2 / 35281×2）：
        # 必须在**所有扩展之后**去重，否则重复块会白占 prompt 预算、生成两个指向同块的引用编号。
        selected, deduped = _dedupe_expanded(selected)
        result.deduped_chunks = deduped
        if deduped:
            log.info(
                "retrieval_expanded_deduped",
                dropped=deduped,
                kept=len(selected),
                user_id=perm.user_id,
            )
        if collect_debug:
            # 调试台「精排保留 ≠ 模型上下文」：同表多叶子折叠、或预算裁剪都会让 keep
            # 条数对不上 context 行数；这里把折叠掉的叶子显式列出，避免误判成 bug。
            result.stage_debug["expand"] = self._expand_stage_debug(
                kept_leaves=kept_for_expand,
                context_chunks=selected,
                deduped=deduped,
                parent_expand=bool(params["parent_expand"]),
            )

        expand_done = time.perf_counter()
        result.chunks = selected
        result.timings_ms.update(
            embed=_ms(started, embed_done),
            recall=_ms(embed_done, recall_done),
            rerank=_ms(recall_done, rerank_done),
            expand=_ms(rerank_done, expand_done),
            total=_ms(started, expand_done),
        )
        return result

    async def _recall_lanes(
        self,
        query: str,
        perm: PermContext,
        params: dict[str, Any],
        vector: list[float],
    ) -> _RecallLanes:
        """② 双路召回（dense 多变体 + sparse）+ figure 第三路。"""
        variants = self._query_variants(query, limit=int(params.get("multi_query") or 1))
        # 稠密多查询：每个语义变体各嵌一次、各召回一路，再**用 RRF 融合**。
        # 为什么不平均向量：变体越多平均向量越糊（把多个语义中心折中），实测更差。
        # 单变体（默认 dense_multi_query=1）时就是 `vector` 那一路，**与旧行为完全一致**。
        dense_variants = self._dense_query_variants(
            query, limit=int(params.get("dense_multi_query") or 1)
        )
        dense_vectors = [vector]
        for variant in dense_variants[1:]:
            extra = await self.query_vector(variant)
            if extra is None:
                log.warning("dense_variant_embed_failed", variant_len=len(variant))
                continue
            dense_vectors.append(extra)
        dense_lanes = []
        for dense_vector in dense_vectors:
            lane = await asyncio.to_thread(
                self._dense_recall_scored, dense_vector, perm, params["dense_top_k"]
            )
            dense_lanes.append(lane)
        if len(dense_lanes) > 1:
            dense_scored = rrf_fuse(
                [[chunk_id for chunk_id, _ in lane] for lane in dense_lanes],
                k=params["rrf_k"],
            )
        else:
            dense_scored = dense_lanes[0]
        sparse_scored = await asyncio.to_thread(
            self._sparse_recall_scored,
            query,
            perm,
            params["sparse_top_k"],
            variants=variants,
        )
        figure_ids, figure_scored, use_figure_mm, degraded = await self._recall_figures(
            query, perm, params
        )
        return _RecallLanes(
            variants=variants,
            dense_scored=dense_scored,
            sparse_scored=sparse_scored,
            dense_ids=[chunk_id for chunk_id, _ in dense_scored],
            sparse_ids=[chunk_id for chunk_id, _ in sparse_scored],
            figure_ids=figure_ids,
            figure_scored=figure_scored,
            use_figure_mm=use_figure_mm,
            degraded=degraded,
        )

    async def _recall_figures(
        self, query: str, perm: PermContext, params: dict[str, Any]
    ) -> tuple[list[int], list[tuple[int, float]], bool, list[str]]:
        """②ʹ figure 多模态第三路；失败降级不拖垮检索。"""
        use = (
            bool(params.get("figure_multimodal"))
            and self.figure_index is not None
            and self.providers.multimodal is not None
        )
        if not use:
            return [], [], False, []
        try:
            mm_vector = await self._multimodal_query_vector(query)
            scored = await asyncio.to_thread(
                self._figure_recall_scored, mm_vector, perm, params["dense_top_k"]
            )
            return [chunk_id for chunk_id, _ in scored], scored, True, []
        except Exception as exc:  # noqa: BLE001 - 多模态旁路失败不拖垮检索
            log.warning("figure_mm_recall_failed", error=str(exc)[:160])
            return [], [], True, ["figure_mm_unavailable"]

    def _admit_context_leaves(
        self,
        survivors: list[RetrievedChunk],
        params: dict[str, Any],
        result: RetrievalResult,
        collect_debug: bool,
    ) -> list[RetrievedChunk]:
        """决定哪些叶子进入扩展、再进模型。

        低于 ``min_score`` 的已在上一步丢掉。这里再按 ``keep`` 取前 N 条
        （精排分从高到低；没有分时就是 RRF 顺序）。
        """
        keep = int(params["rerank_keep"])
        selected = survivors[:keep]
        mode = "keep"
        log.info(
            "retrieval_leaves_admitted",
            admit_mode=mode,
            admitted=len(selected),
            configured_keep=params["rerank_keep"],
            min_score=params["rerank_min_score"],
        )
        if collect_debug and isinstance(result.stage_debug.get("rerank"), dict):
            result.stage_debug["rerank"]["admit_mode"] = mode
            result.stage_debug["rerank"]["admitted"] = len(selected)
        return selected

    def _filter_below_threshold(
        self,
        survivors: list[RetrievedChunk],
        params: dict[str, Any],
        result: Any,
        collect_debug: bool,
    ) -> list[RetrievedChunk]:
        """丢掉单块精排分低于阈值的候选（与 UI 的「低于阈值 ✖」对齐）。

        为什么现在才加：``min_score`` 之前只参与「top_score 拒答」判定，不看单块；
        UI 逐行标 ✖ 只是展示。于是低分块既不会被拒答淘汰，又会被 keep/父块扩展带进
        prompt（实测表格叶子 35382=0.6025 被展开成 2048 token 整表给 LLM）。
        元数据兜底块 ``rerank_score is None`` 不参与精排，必须保留。
        """
        min_score = float(params["rerank_min_score"])
        kept: list[RetrievedChunk] = []
        dropped: list[int] = []
        for chunk in survivors:
            score = chunk.rerank_score
            if score is not None and float(score) < min_score:
                dropped.append(chunk.chunk_id)
            else:
                kept.append(chunk)
        if dropped:
            result.degraded.append("below_threshold_dropped")
            log.info(
                "retrieval_below_threshold_dropped",
                min_score=min_score,
                count=len(dropped),
                chunk_ids=dropped,
            )
            if collect_debug:
                result.stage_debug["threshold_filter"] = {
                    "min_score": min_score,
                    "dropped_chunk_ids": dropped,
                }
        return kept

    def _prefer_prose_over_figures(
        self,
        survivors: list[RetrievedChunk],
        result: Any,
        collect_debug: bool,
    ) -> list[RetrievedChunk]:
        """丢掉精排里偶发出现的 figure（新口径 figure 不入召回；兼容未重解析旧索引）。

        挂图改走 ``_expand_bound_figures``（按 ``parent_id``），不再靠 figure 抢 keep。
        """
        if not survivors:
            return survivors
        prose = [c for c in survivors if c.chunk_type != "figure"]
        figures = [c for c in survivors if c.chunk_type == "figure"]
        if not figures:
            return survivors
        dropped = [f.chunk_id for f in figures]
        result.degraded.append("figure_recall_dropped")
        log.info(
            "retrieval_figure_recall_dropped",
            count=len(dropped),
            chunk_ids=dropped,
        )
        if collect_debug:
            result.stage_debug["figure_demote"] = {
                "prose_first": True,
                "junk_dropped": dropped,
                "figure_kept": [],
            }
        return prose if prose else survivors

    def _record_title_debug(
        self, result: RetrievalResult, debug: dict[str, Any], collect_debug: bool
    ) -> None:
        """把标题命中优先级结果写进调试台（仅 ``collect_debug`` 时）。

        单独成方法而不是在 ``retrieve`` 里写 ``if collect_debug``：``retrieve``
        的圈复杂度已卡在棘轮上限（mccabe max-complexity=15），加一个分支就超。
        """
        if collect_debug:
            result.stage_debug["title_match"] = debug

    async def _apply_metadata_rescue(
        self,
        query: str,
        title_debug: dict[str, Any],
        params: dict[str, Any],
        result: Any,
        survivors: list[RetrievedChunk],
        perm: PermContext,
        collect_debug: bool,
    ) -> list[RetrievedChunk]:
        """④.6 元数据兜底：把相关文档的父块上下文插到候选最前面。

        两条路径：
        * **点名文档**：问句点名了某文档、问的是元数据类字段、精排未降级且 top_score
          低于阈值 → 该文档顶层父块兜底（记 ``metadata_rescue``）；
        * **未点名文档**：问句问元数据且带年份（「哪些制度 2025 年生效」）→ 按
          ``ekbs_document.effective_date/expire_date`` 扫出该年份的文档，用它们的父块
          兜底（记 ``metadata_scan``）。元数据没有单独的检索单元，这类列表问题靠正文
          召回必然落空，只能查元数据表。

        兜底块不伪造精排分；ACL 仍在 ``_metadata_context_chunks`` 里过 C5。
        """
        if not _is_metadata_query(query) or "rerank_skipped" in result.degraded:
            return survivors
        matched = [int(doc_id) for doc_id in (title_debug.get("matched_doc_ids") or [])]
        marker = ""
        doc_ids: list[int] = []
        if matched:
            min_score = float(params["rerank_min_score"])
            if result.top_score is not None and float(result.top_score) >= min_score:
                return survivors
            doc_ids, marker = matched, "metadata_rescue"
        else:
            scanned = await asyncio.to_thread(self._metadata_scan_doc_ids, query)
            if scanned:
                doc_ids, marker = scanned, "metadata_scan"
        if not doc_ids:
            return survivors
        chunks = await asyncio.to_thread(self._metadata_context_chunks, doc_ids, perm)
        if not chunks:
            return survivors
        result.degraded.append(marker)
        log.info(
            marker,
            doc_ids=doc_ids,
            chunk_ids=[c.chunk_id for c in chunks],
            top_score=result.top_score,
        )
        if collect_debug:
            result.stage_debug[marker] = {
                "doc_ids": doc_ids,
                "chunk_ids": [c.chunk_id for c in chunks],
            }
        # 被元数据兜底的文档不再保留它自己的其它候选块：父块正文已含该文档全文，
        # 再带一个同文档父块/子块只会在引用里重复同一篇文档（实测 doc 207 两个父块）。
        rescued_docs = {chunk.doc_id for chunk in chunks}
        survivors = [chunk for chunk in survivors if chunk.doc_id not in rescued_docs]
        return [*chunks, *survivors]

    def _metadata_scan_doc_ids(self, query: str) -> list[int]:
        """未点名文档、但问句带年份时：按文档生效/截止日期扫出该年份的文档。

        只扫 ``published`` 文档，最多 5 篇（避免「所有制度」类列表把上下文撑爆）；
        返回空 = 该年份没有文档或问句没有年份。权限在 ``_metadata_context_chunks``
        里按父块过 C5，不在这里放宽。
        """
        years = sorted({str(year) for year in _METADATA_YEAR_RE.findall(query or "")})
        person = _extract_metadata_person(query)
        if not years and not person:
            return []
        conditions: list[str] = []
        params: list[str] = []
        if years:
            conditions.append(
                "("
                + " OR ".join("(effective_date LIKE ? OR expire_date LIKE ?)" for _ in years)
                + ")"
            )
            for year in years:
                params.extend([f"{year}-%", f"{year}-%"])
        if person:
            # 人名字段住在 metadata_json 里（文档级 JSON），LIKE 扫描足够 100~1000 篇量级；
            # 真到十万级再抽成独立列/表加索引，不在当前阶段过度设计。
            conditions.append("metadata_json LIKE ?")
            params.append(f"%{person}%")
        with self.db.sync_connect() as conn:
            rows = conn.execute(
                "SELECT doc_id FROM ekbs_document WHERE status = 'published' AND "
                + " AND ".join(conditions)
                + " ORDER BY effective_date DESC, doc_id LIMIT 5",
                tuple(params),
            ).fetchall()
        return [int(row["doc_id"]) for row in rows]

    def _metadata_context_chunks(
        self, doc_ids: Sequence[int], perm: PermContext
    ) -> list[RetrievedChunk]:
        """点名文档的顶层父块（其正文含入库时注入的【文档信息】行）。

        元数据答案路径**不伪造精排分**：这些块不参与 rerank，作为兜底上下文注入，
        `retrieval.degraded` 会记 ``metadata_rescue`` 供调试台/审计识别。
        """
        if not doc_ids:
            return []
        placeholders = ",".join("?" for _ in doc_ids)
        with self.db.sync_connect() as conn:
            rows = conn.execute(
                "SELECT chunk_id, doc_id FROM ekbs_chunk "
                "WHERE doc_id IN (" + placeholders + ") "
                "AND chunk_type = 'parent' AND parent_id IS NULL ORDER BY doc_id, seq",
                tuple(int(doc_id) for doc_id in doc_ids),
            ).fetchall()
        # 每篇文档只取**一个**顶层父块：长文档可能有多个父块，但【文档信息】行是
        # 同一份元数据，多取只会在上下文/引用里重复同一文档（实测 doc 207 两个父块）。
        ids: list[int] = []
        seen_docs: set[int] = set()
        for row in rows:
            doc_id = int(row["doc_id"])
            if doc_id in seen_docs:
                continue
            seen_docs.add(doc_id)
            ids.append(int(row["chunk_id"]))
        if not ids:
            return []
        docs = self.load_chunks(ids)
        kept, _dropped = self.gate.filter_chunks(
            perm, [(cid, docs[cid].doc_id) for cid in ids if cid in docs]
        )
        allowed = {cid for cid, _ in kept}
        return [
            docs[cid]
            for cid in ids
            if cid in docs and cid in allowed and "【文档信息】" in docs[cid].content
        ]

    def _record_recall_debug(
        self,
        result: RetrievalResult,
        params: dict[str, Any],
        perm: PermContext,
        vector: list[float],
        lanes: _RecallLanes,
    ) -> None:
        """把召回阶段的分片/BM25/figure 命中写进调试台（仅 collect_debug 时）。"""
        import numpy as np  # 本模块按需导入 numpy（不在模块顶层引入）

        result.stage_debug["dense"] = {
            "requested_top_k": params["dense_top_k"],
            "per_shard": {
                shard_id: [
                    {"faiss_row": row, "score": round(score, 6)}
                    for row, score in self.shards.search(
                        shard_id, np.asarray(vector, dtype="float32"), params["dense_top_k"]
                    )
                ]
                for shard_id in perm.visible_shard_ids
            },
            "merged_chunk_ids": lanes.dense_ids,
        }
        sparse_top = lanes.sparse_scored[: params["sparse_top_k"]]
        shard_by_chunk: dict[int, str] = {}
        if sparse_top:
            ids = [chunk_id for chunk_id, _score in sparse_top]
            ph = ",".join("?" for _ in ids)
            with self.db.sync_connect() as conn:
                shard_by_chunk = {
                    int(row["chunk_id"]): str(row["shard_id"])
                    for row in conn.execute(
                        f"SELECT chunk_id, shard_id FROM ekbs_chunk WHERE chunk_id IN ({ph})",
                        ids,
                    )
                }
        result.stage_debug["sparse"] = {
            "requested_top_k": params["sparse_top_k"],
            "variants": lanes.variants,
            "hits": [
                {
                    "chunk_id": chunk_id,
                    # 前端列名是 BM25 分数；同时保留 score 兼容旧调试台契约
                    "bm25": round(score, 6),
                    "score": round(score, 6),
                    "shard_id": shard_by_chunk.get(int(chunk_id)),
                }
                for chunk_id, score in sparse_top
            ],
        }
        result.stage_debug["figure_mm"] = {
            "enabled": lanes.use_figure_mm,
            "hits": [
                {"chunk_id": chunk_id, "score": round(score, 6)}
                for chunk_id, score in lanes.figure_scored[: params["dense_top_k"]]
            ],
        }

    def _fuse_lanes(self, lanes: _RecallLanes, params: dict[str, Any]) -> _FusionOutcome:
        """③ 融合：稠密 / 稀疏（及可选 figure）各路 RRF。"""
        fusion_lanes = [lanes.dense_ids, lanes.sparse_ids]
        if lanes.figure_ids:
            fusion_lanes.append(lanes.figure_ids)
        fused = rrf_fuse(fusion_lanes, k=params["rrf_k"])
        return _FusionOutcome(
            fused=fused,
            dense_ranks=ranks_of(lanes.dense_ids),
            sparse_ranks=ranks_of(lanes.sparse_ids),
            mode="rrf",
        )

    async def _rerank_candidates(
        self,
        query: str,
        perm: PermContext,
        params: dict[str, Any],
        fused: list[tuple[int, float]],
        dense_ranks: dict[int, int],
        sparse_ranks: dict[int, int],
        result: RetrievalResult,
        collect_debug: bool,
    ) -> tuple[bool, list[RetrievedChunk], set[int]]:
        """④ 精排：D18 粗筛 → 云端 rerank（不可用降级 RRF）→ ``(enabled, ranked, pre_dropped_ids)``。"""
        rerank_enabled = bool(params["rerank_enabled"]) and self.providers.rerank is not None
        shortlist = [chunk_id for chunk_id, _ in fused[: params["rerank_top_n"]]]
        result.candidate_count = len(shortlist)
        ranked: list[RetrievedChunk] = []
        #: D18 粗筛丢弃的候选（rerank 路径填充；关闭路径无出网行为，由 C5 复检兜底）
        pre_dropped_ids: set[int] = set()

        if not rerank_enabled:
            # rerank 关闭：直接取 RRF Top-keep
            docs = self.load_chunks(shortlist[: params["rerank_keep"]])
            for chunk_id, rrf_score in fused[: params["rerank_keep"]]:
                chunk = docs.get(chunk_id)
                if chunk is None:
                    continue
                chunk.rrf_score = rrf_score
                chunk.dense_rank = dense_ranks.get(chunk_id)
                chunk.sparse_rank = sparse_ranks.get(chunk_id)
                ranked.append(chunk)
            return rerank_enabled, ranked, pre_dropped_ids

        docs = self.load_chunks(shortlist)
        # D18 粗筛（00 v4.0 C5 双闸之第一闸）：云端 rerank **之前**先做 doc 级 ACL。
        # 无权 chunk 不进入 payload、不发出企业边界 —— 分片过滤只能保证「片级有权」，
        # 片内 deny / ACL 补丁整片加载的无权文档，必须在出网前拦下（rerank 后仍有 C5 复检）。
        pre_pairs = [(cid, docs[cid].doc_id) for cid in shortlist if cid in docs]
        _, pre_dropped = await asyncio.to_thread(self.gate.filter_chunks, perm, pre_pairs)
        pre_dropped_ids = {chunk_id for chunk_id, _ in pre_dropped}
        result.c5_pre_dropped = len(pre_dropped)
        if collect_debug:
            result.stage_debug["c5_pre"] = {
                "checked": len(pre_pairs),
                "dropped": len(pre_dropped),
                "dropped_chunk_ids": [cid for cid, _ in pre_dropped],
            }
        payload = [
            RerankDoc(
                chunk_id=chunk_id,
                # 与嵌入同口径：文档名 + 小节标题，精排才看得见「第二条 住宿标准」这类限定词
                text=retrieval_text(
                    docs[chunk_id].heading_path,
                    docs[chunk_id].content,
                    doc_title=docs[chunk_id].doc_title,
                ),
                shard_id=docs[chunk_id].shard_id,
                rrf_score=score,
                dense_rank=dense_ranks.get(chunk_id),
                sparse_rank=sparse_ranks.get(chunk_id),
            )
            for chunk_id, score in fused[: params["rerank_top_n"]]
            if chunk_id in docs and chunk_id not in pre_dropped_ids
        ]
        reranked: list = []
        if payload:
            try:
                reranked = await self.providers.rerank.rerank(
                    query, payload, params["rerank_top_n"]
                )
            except (RerankUnavailable, ModelUnavailable) as exc:
                # 00 §2.3：跳过精排，直接取 RRF Top-5（仍须过 C5）
                log.warning("rerank_unavailable_degrade", error=str(exc))
                result.degraded.append("rerank_skipped")
        else:
            # 候选被 D18 全部丢弃：不向外部发任何请求（顺带省一次 rerank 调用）
            log.info(
                "d18_prefilter_emptied_payload", user_id=perm.user_id, dropped=len(pre_dropped)
            )

        score_map = {item.chunk_id: item.score for item in reranked}
        if score_map:
            for chunk_id, rrf_score in fused[: params["rerank_top_n"]]:
                if chunk_id in pre_dropped_ids:
                    continue  # D18：被粗筛丢弃者不回流 ranked
                chunk = docs.get(chunk_id)
                if chunk is None:
                    continue
                chunk.rrf_score = rrf_score
                chunk.dense_rank = dense_ranks.get(chunk_id)
                chunk.sparse_rank = sparse_ranks.get(chunk_id)
                chunk.rerank_score = score_map.get(chunk_id)
                ranked.append(chunk)
            ranked.sort(key=lambda c: (-(c.rerank_score or 0.0), c.chunk_id))
        else:
            if payload:
                result.degraded.append("rerank_fallback_rrf")
            for chunk_id, rrf_score in fused[: params["rerank_keep"]]:
                if chunk_id in pre_dropped_ids:
                    continue  # D18：降级路径同样不放行
                chunk = docs.get(chunk_id)
                if chunk is None:
                    continue
                chunk.rrf_score = rrf_score
                chunk.dense_rank = dense_ranks.get(chunk_id)
                chunk.sparse_rank = sparse_ranks.get(chunk_id)
                ranked.append(chunk)
        return rerank_enabled, ranked, pre_dropped_ids

    @staticmethod
    def _round_robin_expand_seeds(
        per_seed: Sequence[Sequence[RetrievedChunk]],
    ) -> list[RetrievedChunk]:
        """按精排叶子轮转合并扩展结果，避免 top-1 整表段先占满、后续 keep 叶子被挤掉。

        ``_fit_prompt`` 超预算时从**尾部**丢块；若按叶子串行展开（A 全段 → B 全段），
        上下文里往往只剩精排 #1/#2 的表容器，和「Rerank 保留 5」对不上。轮转后顺序是
        A1,B1,C1… 再 A2,B2…，裁剪后每个 keep 叶子仍尽量各留至少一段。
        """
        if not per_seed:
            return []
        if len(per_seed) == 1:
            return list(per_seed[0])
        max_len = max(len(seed) for seed in per_seed)
        merged: list[RetrievedChunk] = []
        for index in range(max_len):
            for seed in per_seed:
                if index < len(seed):
                    merged.append(seed[index])
        return merged

    def _expand_stage_debug(
        self,
        *,
        kept_leaves: Sequence[RetrievedChunk],
        context_chunks: Sequence[RetrievedChunk],
        deduped: int,
        parent_expand: bool,
    ) -> dict[str, Any]:
        """精排保留叶子 → 扩展后上下文的溯源明细（调试台第 5 跳）。"""
        ranks = {
            int(chunk.chunk_id): index
            for index, chunk in enumerate(kept_leaves, start=1)
        }
        kept_leaf_ids = [int(chunk.chunk_id) for chunk in kept_leaves]
        expanded_entries: list[dict[str, Any]] = []
        represented: set[int] = set()
        for chunk in context_chunks:
            source_id = getattr(chunk, "expanded_from", None)
            source_key = int(source_id) if source_id is not None else int(chunk.chunk_id)
            represented.add(source_key)
            if source_id is None:
                continue
            expanded_entries.append(
                {
                    "context_chunk_id": chunk.chunk_id,
                    "source_chunk_id": source_id,
                    "chunk_type": chunk.chunk_type,
                    "heading_path": chunk.heading_path,
                    "rerank_score": chunk.rerank_score,
                    "rerank_rank": ranks.get(int(source_id)),
                }
            )
        # 同表/同父块多叶子展开后去重：只保留首次（通常分更高）来源；其余 keep 叶子
        # 内容已在上下文里，但 source 溯源不再指向它们 —— 调试台需标成「已折叠」。
        collapsed_kept_ids = [
            leaf_id for leaf_id in kept_leaf_ids if leaf_id not in represented
        ]
        return {
            "enabled": parent_expand,
            "deduped": deduped,
            "kept_leaf_ids": kept_leaf_ids,
            "represented_source_ids": sorted(represented),
            "collapsed_kept_ids": collapsed_kept_ids,
            "expanded": expanded_entries,
        }

    @staticmethod
    def _normalize_prose_table_mode(mode: str | None) -> str:
        text = str(mode or "parent_only").strip().lower()
        if text not in {"parent_only", "leaf_only", "both"}:
            return "parent_only"
        return text

    def _expand_parents(
        self,
        chunks: list[RetrievedChunk],
        perm: PermContext,
        *,
        prose_table_mode: str | None = None,
    ) -> list[RetrievedChunk]:
        """子块/表行组命中 → 直系父块进上下文（不过 C5 的父块则保留叶子）；父块仍需过 C5。

        表父块（``chunk_type == 'table'`` 且是容器）只在**行组叶子命中**时展开；
        叶子仍保留且排在父段前（超限表中部行易被漏读）。

        正文父下挂的小表（``parent.chunk_type == 'parent'``）由
        ``retrieval.prose_table_mode`` 决定：默认 ``parent_only`` 只送父，避免
        child 升父后再叠三张自带周围正文的表叶（中央空调方案实测重复）。

        超限表同 ``table_group`` 的兄妹父段**不**顺带展开。
        多叶子时按精排顺序**轮转**合并，避免 top-1 先占满、后续 keep 被挤掉。
        """
        parent_ids = [
            c.parent_chunk_id
            for c in chunks
            if c.parent_chunk_id and c.chunk_type in ("child", "table")
        ]
        if not parent_ids:
            return chunks
        parents = self.load_chunks([int(p) for p in parent_ids])
        kept, dropped = self.gate.filter_chunks(
            perm, [(pid, parents[pid].doc_id) for pid in parents]
        )
        allowed = {chunk_id for chunk_id, _ in kept}
        if dropped:
            log.info("c5_denied_parent", count=len(dropped), user_id=perm.user_id)
        prose_mode = self._normalize_prose_table_mode(
            prose_table_mode
            if prose_table_mode is not None
            else getattr(self.settings.retrieval, "prose_table_mode", "parent_only")
        )
        per_seed: list[list[RetrievedChunk]] = []
        for chunk in chunks:
            parent = parents.get(int(chunk.parent_chunk_id)) if chunk.parent_chunk_id else None
            table_under_table = (
                chunk.chunk_type == "table"
                and parent is not None
                and parent.chunk_type == "table"
            )
            table_under_prose = (
                chunk.chunk_type == "table"
                and parent is not None
                and parent.chunk_type == "parent"
            )
            should_expand = chunk.chunk_type == "child" or table_under_table or (
                table_under_prose and prose_mode in {"parent_only", "both"}
            )
            if parent is not None and parent.chunk_id in allowed and should_expand:
                # 父块只提供**上下文内容**；``heading_path`` 保留命中子块的条款层。
                # 为什么不能整块换成父块：父块是章节容器，标题只剩「5. 工作程序和要求」，
                # 答案里写「第X条」时 clause_mismatches 在引用块标题里找不到条号 →
                # 正确的条款引用被判幻觉、整答拒掉（faithfulness.clause_mismatches）。
                hit = replace(
                    parent,
                    heading_path=chunk.heading_path or parent.heading_path,
                    expanded_from=chunk.chunk_id,
                )
                hit.rerank_score = chunk.rerank_score
                hit.rrf_score = chunk.rrf_score
                hit.dense_rank = chunk.dense_rank
                hit.sparse_rank = chunk.sparse_rank
                if table_under_table or (table_under_prose and prose_mode == "both"):
                    per_seed.append([chunk, hit])
                elif parent.chunk_type == "parent" and _is_hollow_prose(parent.content):
                    # 空壳正文父（PPT 页 / 多表文档）：父块只有「第N页 + [表格 N]」锚点，
                    # 真实内容全挂在表叶上。只送父等于什么都没送 —— 补挂表叶。
                    leaves = self._load_table_leaves(int(parent.chunk_id), perm)
                    per_seed.append([hit, *leaves] if leaves else [hit])
                else:
                    per_seed.append([hit])
            else:
                per_seed.append([chunk])
        expanded = self._round_robin_expand_seeds(per_seed)
        if prose_mode == "leaf_only":
            return self._drop_prose_parents_covered_by_tables(expanded)
        return expanded

    def _load_table_leaves(
        self, parent_chunk_id: int, perm: PermContext
    ) -> list[RetrievedChunk]:
        """取某个正文父块下的 table 叶（已过 C5），按 chunk_id 升序。

        只给**空壳父块**用：正常正文父块的表叶由 ``prose_table_mode`` 管，
        这里不能擅自补充，否则会引入重复叙事（中央空调方案实测）。
        """
        db = getattr(self.gate, "db", None)
        if db is None:  # 测试替身没有 DB：不补叶，走原有 prose_table_mode 语义
            return []
        with db.sync_connect() as conn:
            rows = conn.execute(
                "SELECT chunk_id FROM ekbs_chunk WHERE parent_id = ? AND chunk_type = 'table' "
                "ORDER BY chunk_id",
                (int(parent_chunk_id),),
            ).fetchall()
        ids = [int(row["chunk_id"]) for row in rows]
        if not ids:
            return []
        loaded = self.load_chunks(ids)
        pairs = [(cid, loaded[cid].doc_id) for cid in ids if cid in loaded]
        kept, _dropped = self.gate.filter_chunks(perm, pairs)
        allowed = {cid for cid, _ in kept}
        return [loaded[cid] for cid in ids if cid in loaded and cid in allowed]

    @staticmethod
    def _drop_prose_parents_covered_by_tables(
        chunks: list[RetrievedChunk],
    ) -> list[RetrievedChunk]:
        """``leaf_only``：若某正文父下已有表叶进上下文，去掉该父，避免叙事重复。"""
        table_parent_ids = {
            int(c.parent_chunk_id)
            for c in chunks
            if c.chunk_type == "table" and c.parent_chunk_id
        }
        if not table_parent_ids:
            return chunks
        return [
            c
            for c in chunks
            if not (c.chunk_type == "parent" and int(c.chunk_id) in table_parent_ids)
        ]
    async def _expand_context_chunks(
        self,
        selected: list[RetrievedChunk],
        perm: PermContext,
        *,
        query: str,
        parent_expand: bool,
        prose_table_mode: str | None = None,
    ) -> list[RetrievedChunk]:
        """精排后扩展：叶子升父；补挂这些父块下的表；绑图；固定窗同表补段。

        口径：``keep`` 条叶子最多对应同样多的**父块**。父块正文里的表是父块内容，
        要一并送进模型（``_attach_tables_under_prose_parents``）。空壳父在升父时
        也会先带上表叶。不要把这理解成「只送光秃秃的父、把表丢掉」。
        """
        compare_intent = is_compare_rank_intent(query)
        prose_mode = self._normalize_prose_table_mode(
            prose_table_mode
            if prose_table_mode is not None
            else getattr(self.settings.retrieval, "prose_table_mode", "parent_only")
        )
        # 比较/排名必须保留 tidy 长叶子：父块展开会换成宽表容器，月份观测被淹没。
        if parent_expand and not compare_intent:
            selected = await asyncio.to_thread(
                self._expand_parents,
                selected,
                perm,
                prose_table_mode=prose_mode,
            )
        if not compare_intent:
            # 已入选父块下的表叶 = 父块内容，parent_only / both 都要带上。
            selected = await asyncio.to_thread(
                self._attach_tables_under_prose_parents,
                selected,
                perm,
                query=query,
            )
            selected = await asyncio.to_thread(self._expand_short_siblings, selected, perm)
        if compare_intent:
            selected = await asyncio.to_thread(
                self._expand_compare_peers, selected, perm, query
            )
        selected = await asyncio.to_thread(
            self._expand_bound_figures, selected, perm, query=query
        )
        # 固定窗/续表：同 (doc_id, table_group) 按 seq 补齐，避免只召回半表。
        selected = await asyncio.to_thread(self._expand_same_table, selected, perm)
        if not compare_intent:
            selected = _prioritize_context_chunks(selected, query)
        return selected

    def _expand_same_table(  # noqa: C901 — 分组加载/C5/插回同路径
        self,
        chunks: list[RetrievedChunk],
        perm: PermContext,
    ) -> list[RetrievedChunk]:
        """按 ``(doc_id, table_group)`` 补齐同表其余段（seq 升序，每表上限可配）。

        固定窗 xlsx 无 parent/table 叶时，只召回一块会把半表当全集（msg388：6/10）。
        仍过 C5；无 ``table_group`` 的块原样保留。
        """
        if not chunks:
            return chunks
        max_segments = int(
            getattr(self.settings.retrieval, "table_expand_segments", 6) or 6
        )
        max_segments = max(1, max_segments)
        group_keys: list[tuple[int, str]] = []
        seen_keys: set[tuple[int, str]] = set()
        for chunk in chunks:
            group = (chunk.table_group or "").strip()
            if not group:
                continue
            key = (int(chunk.doc_id), group)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            group_keys.append(key)
        if not group_keys:
            return chunks

        # key → 按 seq 排序且过 C5 的 chunk_id 列表
        # 重要：围绕**命中块的 seq** 开窗，禁止 ORDER BY seq LIMIT N 只取表头前 N 段
        # （整表一个 table_group 时会漏掉后段，doc73 配电柜 6/10 根因）。
        ordered_ids: dict[tuple[int, str], list[int]] = {}
        loaded_all: dict[int, RetrievedChunk] = {int(c.chunk_id): c for c in chunks}
        hits_by_key: dict[tuple[int, str], list[int]] = {}
        for chunk in chunks:
            group = (chunk.table_group or "").strip()
            if not group:
                continue
            hits_by_key.setdefault((int(chunk.doc_id), group), []).append(
                int(chunk.chunk_id)
            )
        with self.db.sync_connect() as conn:
            for doc_id, group in group_keys:
                hit_ids = hits_by_key.get((doc_id, group), [])
                hit_seqs: list[int] = []
                if hit_ids:
                    ph = ",".join("?" for _ in hit_ids)
                    hit_seqs = [
                        int(r["seq"])
                        for r in conn.execute(
                            f"SELECT seq FROM ekbs_chunk WHERE chunk_id IN ({ph})",
                            tuple(hit_ids),
                        ).fetchall()
                    ]
                if hit_seqs:
                    lo, hi = min(hit_seqs), max(hit_seqs)
                    center = (lo + hi) // 2
                    rows = conn.execute(
                        "SELECT chunk_id, doc_id, seq FROM ekbs_chunk "
                        "WHERE doc_id = ? AND table_group = ? "
                        "ORDER BY ABS(seq - ?) ASC, seq ASC LIMIT ?",
                        (doc_id, group, center, max_segments),
                    ).fetchall()
                    # 多个命中相距很远时不能填满整个序号区间（实测 5 块扩成 190 块、
                    # 14.5 万 token）。原命中始终保留，其余只取邻近段并受上限约束。
                    ph = ",".join("?" for _ in hit_ids)
                    hit_rows = conn.execute(
                        f"SELECT chunk_id, doc_id, seq FROM ekbs_chunk WHERE chunk_id IN ({ph})",
                        tuple(hit_ids),
                    ).fetchall()
                    by_id = {int(row["chunk_id"]): row for row in rows}
                    by_id.update({int(row["chunk_id"]): row for row in hit_rows})
                    if len(by_id) > max_segments:
                        required_ids = {int(row["chunk_id"]) for row in hit_rows}
                        required = [row for row in hit_rows]
                        optional = sorted(
                            (row for cid, row in by_id.items() if cid not in required_ids),
                            key=lambda row: (abs(int(row["seq"]) - center), int(row["seq"])),
                        )
                        rows = required + optional[: max(0, max_segments - len(required))]
                        log.info(
                            "same_table_span_capped",
                            doc_id=doc_id,
                            table_group=group,
                            hit_span=hi - lo + 1,
                            max_segments=max_segments,
                        )
                    else:
                        rows = list(by_id.values())
                    rows = sorted(rows, key=lambda r: int(r["seq"]))
                else:
                    rows = conn.execute(
                        "SELECT chunk_id, doc_id, seq FROM ekbs_chunk "
                        "WHERE doc_id = ? AND table_group = ? "
                        "ORDER BY seq ASC LIMIT ?",
                        (doc_id, group, max_segments),
                    ).fetchall()
                if not rows:
                    log.warning(
                        "table_expand_no_rows",
                        doc_id=doc_id,
                        table_group=group,
                    )
                    continue
                pairs = [(int(r["chunk_id"]), int(r["doc_id"])) for r in rows]
                kept, dropped = self.gate.filter_chunks(perm, pairs)
                if dropped:
                    log.info(
                        "c5_denied_same_table",
                        count=len(dropped),
                        doc_id=doc_id,
                        table_group=group,
                        user_id=getattr(perm, "user_id", None),
                    )
                allowed = {int(cid) for cid, _ in kept}
                ordered = [int(r["chunk_id"]) for r in rows if int(r["chunk_id"]) in allowed]
                ordered_ids[(doc_id, group)] = ordered
                missing = [cid for cid in ordered if cid not in loaded_all]
                if missing:
                    loaded_all.update(self.load_chunks(missing))

        extras_n = sum(
            1
            for ids in ordered_ids.values()
            for cid in ids
            if cid not in {int(c.chunk_id) for c in chunks}
        )
        if extras_n == 0 and not ordered_ids:
            return chunks

        out: list[RetrievedChunk] = []
        emitted: set[int] = set()
        flushed_groups: set[tuple[int, str]] = set()
        for chunk in chunks:
            group = (chunk.table_group or "").strip()
            if not group:
                cid = int(chunk.chunk_id)
                if cid not in emitted:
                    out.append(chunk)
                    emitted.add(cid)
                continue
            key = (int(chunk.doc_id), group)
            if key in flushed_groups:
                continue
            flushed_groups.add(key)
            for cid in ordered_ids.get(key, [int(chunk.chunk_id)]):
                if cid in emitted:
                    continue
                member = loaded_all.get(cid)
                if member is None:
                    log.warning(
                        "table_expand_chunk_missing",
                        chunk_id=cid,
                        doc_id=chunk.doc_id,
                        table_group=group,
                    )
                    continue
                out.append(member)
                emitted.add(cid)
        log.info(
            "same_table_expanded",
            groups=len(group_keys),
            extras=extras_n,
            total=len(out),
        )
        return out

    def _attach_tables_under_prose_parents(  # noqa: C901 — 父块挂表同路径，历史债
        self,
        chunks: list[RetrievedChunk],
        perm: PermContext,
        *,
        query: str = "",
        max_tables: int = 40,
    ) -> list[RetrievedChunk]:
        """给已入选的正文父补挂其 ``table`` 子块（表是父块内容的一部分）。

        精排 keep 限制的是父块个数，不是「把表叶丢掉」。大宽表按问句关键词
        优先保留，避免单父挂整章时把几十上百张表全塞进 prompt。权限过 C5。
        figure 走 ``_expand_bound_figures``。

        入库 ``numeric_bypass`` 的预算表：求金额类问句走观测/结构化旁路，禁止在此铺全文表叶让模型枚举数字。
        """
        if not chunks:
            return chunks
        if query and is_value_seeking_question(query) and retrieval_has_numeric_bypass_doc(
            chunks
        ):
            has_sheet = any(bool(getattr(c, "is_spreadsheet", False)) for c in chunks)
            if has_sheet or should_route_structured_numeric_bypass(
                query, chunks, has_spreadsheet=has_sheet
            ):
                log.info(
                    "prose_parent_tables_skipped_numeric_bypass",
                    user_id=getattr(perm, "user_id", None),
                )
                return chunks
        parent_ids: list[int] = []
        seen_parents: set[int] = set()
        for chunk in chunks:
            pid: int | None = None
            if chunk.chunk_type == "parent":
                pid = int(chunk.chunk_id)
            elif chunk.parent_chunk_id:
                # 已是某正文父下的叶子：仍按其父补兄妹表
                pid = int(chunk.parent_chunk_id)
            if pid is None or pid in seen_parents:
                continue
            seen_parents.add(pid)
            parent_ids.append(pid)
        if not parent_ids:
            return chunks
        placeholders = ",".join("?" for _ in parent_ids)
        with self.db.sync_connect() as conn:
            rows = conn.execute(
                f"SELECT chunk_id, doc_id FROM ekbs_chunk "
                f"WHERE parent_id IN ({placeholders}) AND chunk_type = 'table' "
                f"ORDER BY seq",
                tuple(parent_ids),
            ).fetchall()
        if not rows:
            return chunks
        kept, dropped = self.gate.filter_chunks(
            perm, [(int(r["chunk_id"]), int(r["doc_id"])) for r in rows]
        )
        if dropped:
            log.info(
                "c5_denied_prose_child_table",
                count=len(dropped),
                user_id=getattr(perm, "user_id", None),
            )
        allowed_ids = [int(cid) for cid, _ in kept]
        if not allowed_ids:
            return chunks
        loaded = self.load_chunks(allowed_ids)
        have = {int(c.chunk_id) for c in chunks}
        extras = [loaded[i] for i in allowed_ids if i in loaded and i not in have]
        if not extras:
            return chunks
        before = len(extras)
        ret_cfg = getattr(getattr(self, "settings", None), "retrieval", None)
        extras = _select_tables_for_query(
            extras,
            query,
            max_tables=max_tables,
            expand_max=int(getattr(ret_cfg, "table_expand_max", 24) or 24),
            per_doc=int(getattr(ret_cfg, "table_expand_per_doc", 12) or 12),
        )
        must_n = sum(1 for c in extras if _table_must_keep(c, query))
        # 插到对应正文父之后，便于 prompt 里「正文 → 其表」成组
        by_parent: dict[int, list[RetrievedChunk]] = {}
        for table in extras:
            pid = int(table.parent_chunk_id or 0)
            by_parent.setdefault(pid, []).append(table)
        out: list[RetrievedChunk] = []
        for chunk in chunks:
            out.append(chunk)
            if chunk.chunk_type == "parent":
                out.extend(by_parent.pop(int(chunk.chunk_id), []))
        for leftover in by_parent.values():
            out.extend(leftover)
        log.info(
            "prose_parent_tables_attached",
            parents=len(parent_ids),
            tables=len(extras),
            must_tables=must_n,
            capped=before > len(extras),
            user_id=getattr(perm, "user_id", None),
        )
        return out

    def _year_from_doc_title(self, doc_id: int) -> str | None:
        with self.db.sync_connect() as conn:
            title_row = conn.execute(
                "SELECT title FROM ekbs_document WHERE doc_id = ?",
                (int(doc_id),),
            ).fetchone()
        title = str(title_row["title"] if title_row else "")
        match = re.search(r"(20\d{2})\s*年", title)
        return match.group(1) if match else None

    def _table_stems_from_chunks(self, chunks: Sequence[RetrievedChunk]) -> set[str]:
        stem_re = re.compile(r"表名:\s*([^\n（(]+)")
        stems = {
            stem_re.search(c.content).group(1).strip()
            for c in chunks
            if c.chunk_type == "table" and stem_re.search(c.content or "")
        }
        stems.discard("")
        return stems

    def _peer_ids_for_key(
        self,
        *,
        doc_id: int,
        year: str | None,
        month: int,
        table_stems: set[str],
        existing: set[int],
    ) -> list[int]:
        resolved_year = year or self._year_from_doc_title(doc_id)
        sql = (
            "SELECT chunk_id FROM ekbs_chunk "
            "WHERE doc_id = ? AND chunk_type = 'table' "
            "AND parent_id IS NOT NULL "
            "AND content LIKE ? "
        )
        params: list[Any] = [int(doc_id), f"%月份={month}%"]
        if resolved_year:
            sql += "AND content LIKE ? "
            params.append(f"%年度={resolved_year}%")
        if table_stems:
            sql += "AND (" + " OR ".join(["content LIKE ?" for _ in table_stems]) + ") "
            params.extend(f"%表名: {stem}%" for stem in sorted(table_stems))
        sql += "AND content NOT LIKE '%排名类型=%' ORDER BY seq LIMIT ?"
        params.append(PEER_EXPAND_MAX_LEAVES)
        with self.db.sync_connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [int(r["chunk_id"]) for r in rows if int(r["chunk_id"]) not in existing]

    def _expand_compare_peers(
        self,
        chunks: list[RetrievedChunk],
        perm: PermContext,
        question: str,
    ) -> list[RetrievedChunk]:
        """比较/排名意图：按命中表的 (doc_id, 年度, 月份) 补齐更多 tidy 长叶子。

        只补 ``chunk_type=table`` 且可解析为月份观测的叶子；仍走 C5。普通查数不触发。
        跨分节表（餐饮/娱乐…）靠同 doc + 同年月 + 同表名前缀对齐。
        """
        if not is_compare_rank_intent(question):
            return chunks
        keys = peer_keys_from_chunks(chunks, question)
        if not keys:
            return chunks
        existing = {c.chunk_id for c in chunks}
        added: list[RetrievedChunk] = []
        total_tokens = sum(count_tokens(c.content) for c in chunks)
        table_stems = self._table_stems_from_chunks(chunks)
        for doc_id, year, month in keys:
            if len(added) >= PEER_EXPAND_MAX_LEAVES:
                break
            peer_ids = self._peer_ids_for_key(
                doc_id=doc_id,
                year=year,
                month=month,
                table_stems=table_stems,
                existing=existing,
            )
            if not peer_ids:
                continue
            loaded = self.load_chunks(peer_ids)
            kept, dropped = self.gate.filter_chunks(
                perm, [(cid, loaded[cid].doc_id) for cid in loaded]
            )
            if dropped:
                log.info(
                    "c5_denied_compare_peer",
                    count=len(dropped),
                    user_id=perm.user_id,
                    doc_id=doc_id,
                    year=year,
                    month=month,
                )
            allowed = {cid for cid, _ in kept}
            seed = next(
                (c for c in chunks if c.doc_id == doc_id and c.chunk_type == "table"),
                chunks[0] if chunks else None,
            )
            for cid in peer_ids:
                if cid not in allowed or cid in existing:
                    continue
                peer = loaded.get(cid)
                if peer is None:
                    continue
                tokens = count_tokens(peer.content)
                if added and total_tokens + tokens > PEER_EXPAND_MAX_TOKENS:
                    break
                if seed is not None:
                    peer = replace(
                        peer,
                        expanded_from=seed.expanded_from or seed.chunk_id,
                        rerank_score=seed.rerank_score,
                        rrf_score=seed.rrf_score,
                        dense_rank=seed.dense_rank,
                        sparse_rank=seed.sparse_rank,
                    )
                added.append(peer)
                existing.add(cid)
                total_tokens += tokens
                if len(added) >= PEER_EXPAND_MAX_LEAVES:
                    break
        if added:
            log.info(
                "compare_peers_expanded",
                added=len(added),
                keys=keys,
                user_id=perm.user_id,
            )
            return [*chunks, *added]
        return chunks

    def _expand_short_siblings(
        self,
        chunks: list[RetrievedChunk],
        perm: PermContext,
        *,
        short_chars: int = 160,
        window: int = 4,
        max_total: int = 16,
    ) -> list[RetrievedChunk]:
        """短叶子父块命中时，拉取同文档、同一级标题下的相邻兄弟进上下文。

        交接班类 Word 常被切成「每条 4.x 一个 20～90 字父块」且无 child；
        仅靠 keep=5 只能带上几条碎片。兄弟扩展在**不重切库**的前提下补全同章条款。
        扩展块仍过 C5。
        """
        if not chunks:
            return chunks
        present = {c.chunk_id for c in chunks}
        anchors = [
            c
            for c in chunks
            if c.chunk_type == "parent" and len((c.content or "").strip()) < short_chars
        ]
        if not anchors:
            return chunks

        extra_ids: list[int] = []
        seen_extra: set[int] = set()
        with self.db.sync_connect() as conn:
            for anchor in anchors:
                root = (anchor.heading_path or "").split(" > ", 1)[0].strip()
                if not root:
                    continue
                rows = conn.execute(
                    "SELECT chunk_id, heading_path, seq FROM ekbs_chunk "
                    "WHERE doc_id = ? AND chunk_type = 'parent' "
                    "AND (heading_path = ? OR heading_path LIKE ?) "
                    "ORDER BY seq",
                    (int(anchor.doc_id), root, f"{root} > %"),
                ).fetchall()
                if not rows:
                    continue
                ids = [int(r["chunk_id"]) for r in rows]
                try:
                    idx = ids.index(int(anchor.chunk_id))
                except ValueError:
                    idx = 0
                lo = max(0, idx - window)
                hi = min(len(ids), idx + window + 1)
                for cid in ids[lo:hi]:
                    if cid in present or cid in seen_extra:
                        continue
                    seen_extra.add(cid)
                    extra_ids.append(cid)
                    if len(extra_ids) >= max_total:
                        break
                if len(extra_ids) >= max_total:
                    break

        if not extra_ids:
            return chunks

        loaded = self.load_chunks(extra_ids)
        kept, dropped = self.gate.filter_chunks(
            perm, [(cid, loaded[cid].doc_id) for cid in loaded]
        )
        allowed = {chunk_id for chunk_id, _ in kept}
        if dropped:
            log.info("c5_denied_sibling", count=len(dropped), user_id=perm.user_id)

        # 按锚点分数赋予扩展块略低的分，保持原命中优先
        score_by_doc = {
            c.doc_id: (c.rerank_score, c.rrf_score) for c in anchors
        }
        out = list(chunks)
        for cid in extra_ids:
            if cid not in allowed or cid not in loaded:
                continue
            sib = loaded[cid]
            base = score_by_doc.get(sib.doc_id, (0.0, 0.0))
            sib.rerank_score = float(base[0]) * 0.85 if base[0] else 0.0
            sib.rrf_score = float(base[1]) * 0.85 if base[1] else 0.0
            out.append(sib)
            present.add(cid)
        return out

    def _page_figure_ids(
        self,
        anchors: list[RetrievedChunk],
        present: set[int],
        *,
        max_per_anchor: int,
        max_total: int,
    ) -> list[int]:
        """按锚点页重叠查同文档 figure 块 id（去重 + 上限）。"""
        figure_ids: list[int] = []
        seen_fig: set[int] = set()
        with self.db.sync_connect() as conn:
            for anchor in anchors:
                page_lo = int(anchor.page_from or 0)
                page_hi = int(anchor.page_to or page_lo)
                rows = conn.execute(
                    "SELECT chunk_id FROM ekbs_chunk "
                    "WHERE doc_id = ? AND chunk_type = 'figure' "
                    "AND page_from IS NOT NULL "
                    "AND page_from <= ? AND COALESCE(page_to, page_from) >= ? "
                    "ORDER BY seq LIMIT ?",
                    (int(anchor.doc_id), page_hi, page_lo, int(max_per_anchor)),
                ).fetchall()
                for row in rows:
                    cid = int(row["chunk_id"])
                    if cid in present or cid in seen_fig:
                        continue
                    seen_fig.add(cid)
                    figure_ids.append(cid)
                    if len(figure_ids) >= max_total:
                        break
                if len(figure_ids) >= max_total:
                    break
        return figure_ids

    @staticmethod
    def _group_figures_by_page(
        figure_ids: list[int],
        allowed: set[int],
        figures: dict[int, RetrievedChunk],
    ) -> dict[tuple[int, int, int], list[RetrievedChunk]]:
        by_doc_page: dict[tuple[int, int, int], list[RetrievedChunk]] = {}
        for cid in figure_ids:
            if cid not in allowed:
                continue
            fig = figures[cid]
            lo = int(fig.page_from or 0)
            hi = int(fig.page_to or lo)
            by_doc_page.setdefault((int(fig.doc_id), lo, hi), []).append(fig)
        return by_doc_page

    @staticmethod
    def _figures_for_chunk(
        chunk: RetrievedChunk,
        by_doc_page: dict[tuple[int, int, int], list[RetrievedChunk]],
    ) -> list[RetrievedChunk]:
        lo = int(chunk.page_from or 0)
        hi = int(chunk.page_to or lo)
        matches: list[RetrievedChunk] = []
        for (doc_id, flo, fhi), figs in by_doc_page.items():
            if doc_id != int(chunk.doc_id):
                continue
            if fhi < lo or flo > hi:
                continue
            matches.extend(figs)
        return matches

    def _attach_figures_by_page(
        self,
        expanded: list[RetrievedChunk],
        by_doc_page: dict[tuple[int, int, int], list[RetrievedChunk]],
        present: set[int],
    ) -> tuple[list[RetrievedChunk], set[int]]:
        """把插图挂在对应正文锚点后面，方便模型就近引用。"""
        out: list[RetrievedChunk] = []
        inserted: set[int] = set()
        for chunk in expanded:
            out.append(chunk)
            if chunk.chunk_type == "figure" or chunk.page_from is None:
                continue
            for fig in self._figures_for_chunk(chunk, by_doc_page):
                if fig.chunk_id in inserted or fig.chunk_id in present:
                    continue
                fig.rerank_score = chunk.rerank_score
                fig.rrf_score = chunk.rrf_score
                out.append(fig)
                inserted.add(fig.chunk_id)
        return out, inserted

    @staticmethod
    def _preferred_pages_for_query(content: str, query: str) -> set[int]:
        """从锚点正文里找「第 N 页」段落，命中问句主题的页优先挂图。"""
        text = content or ""
        topics = _query_topic_keys(query)
        if not text.strip() or not topics:
            return set()
        preferred: set[int] = set()
        parts = re.split(r"(第\s*\d+\s*页)", text)
        if len(parts) < 3:
            return set()
        current: int | None = None
        for part in parts:
            marker = re.fullmatch(r"第\s*(\d+)\s*页", (part or "").strip())
            if marker:
                current = int(marker.group(1))
                continue
            if current is None or not (part or "").strip():
                continue
            if _text_hits_topics(part, topics):
                preferred.add(current)
        return preferred

    def _bound_figure_ids(  # noqa: C901 — 多锚点打分 + 两遍配额，历史债同路径
        self,
        anchors: list[RetrievedChunk],
        present: set[int],
        *,
        max_per_anchor: int,
        max_total: int,
        query: str = "",
    ) -> list[int]:
        """同 parent 绑图；有页码时优先与问句主题页重叠的图（PPT 大父块不能按 seq 瞎取前 N）。

        配额两遍：先每个锚点各取 1 张，再按锚点补齐。避免前几页吃光 ``max_total``
        导致后面被引用的页一张图都进不了上下文。
        """
        container_meta: dict[int, tuple[set[int], set[int]]] = {}
        for anchor in anchors:
            if anchor.chunk_type == "figure":
                continue
            container: int | None = None
            if anchor.chunk_type == "parent":
                container = int(anchor.chunk_id)
            elif anchor.parent_chunk_id:
                container = int(anchor.parent_chunk_id)
            elif anchor.chunk_type == "child":
                # 扁平 800 窗：figure.parent_id 指向含锚点的 child，本身无 parent 容器
                container = int(anchor.chunk_id)
            if container is None:
                continue
            theme, fallback = container_meta.get(container, (set(), set()))
            theme |= self._preferred_pages_for_query(
                str(getattr(anchor, "content", "") or ""), query
            )
            if anchor.page_from is not None:
                lo = int(anchor.page_from)
                hi = int(anchor.page_to or lo)
                fallback |= set(range(lo, hi + 1))
            container_meta[container] = (theme, fallback)
        if not container_meta:
            return []

        per_container: list[list[int]] = []
        with self.db.sync_connect() as conn:
            for container_id, (theme_pages, fallback_pages) in container_meta.items():
                preferred_pages = theme_pages or fallback_pages
                rows = conn.execute(
                    "SELECT chunk_id, page_from, page_to, seq, heading_path FROM ekbs_chunk "
                    "WHERE parent_id = ? AND chunk_type = 'figure' "
                    "ORDER BY seq",
                    (int(container_id),),
                ).fetchall()
                scored: list[tuple[tuple[int, int, int, int], int]] = []
                for row in rows:
                    cid = int(row["chunk_id"])
                    if cid in present:
                        continue
                    flo = row["page_from"]
                    fhi = row["page_to"] if row["page_to"] is not None else flo
                    page_score = 0
                    dist = 10_000
                    if flo is not None and preferred_pages:
                        flo_i = int(flo)
                        fhi_i = int(fhi if fhi is not None else flo)
                        overlap = preferred_pages & set(range(flo_i, fhi_i + 1))
                        if overlap:
                            page_score = 3 if theme_pages and overlap & theme_pages else 2
                            dist = 0
                        else:
                            page_score = 1
                            dist = min(abs(flo_i - p) for p in preferred_pages)
                    heading = str(row["heading_path"] or "")
                    topic_bonus = 0
                    if query and heading and (
                        _text_hits_topics(heading, _query_topic_keys(query))
                        or _figure_matches_query(heading, query)
                    ):
                        topic_bonus = 1
                    scored.append(
                        (
                            (
                                topic_bonus,
                                page_score,
                                -dist,
                                -int(row["seq"] or 0),
                            ),
                            cid,
                        )
                    )
                if preferred_pages:
                    scored = [item for item in scored if item[0][1] >= 2]
                else:
                    # 无页码文档：同 parent 常等于整篇；无主题命中时按 seq 取前 N
                    # 会把封面/装饰/无关章节图带进上下文。硬规则：必须 heading 主题命中。
                    scored = [item for item in scored if item[0][0] >= 1]
                scored.sort(key=lambda item: item[0], reverse=True)
                per_container.append([cid for _, cid in scored[: int(max_per_anchor)]])

        # 多锚点：尽量把同页图都挂进上下文，再由回源 MAX_FIGURE_ATTACHMENTS 截
        available = sum(len(cands) for cands in per_container)
        cap = int(RetrievalPipeline.MAX_FIGURE_ATTACHMENTS)
        eff_total = max(int(max_total), min(cap, available or len(container_meta)))

        figure_ids: list[int] = []
        seen_fig: set[int] = set()
        # pass1: 每锚点 1 张
        for cands in per_container:
            if not cands:
                continue
            cid = cands[0]
            if cid in seen_fig:
                continue
            seen_fig.add(cid)
            figure_ids.append(cid)
            if len(figure_ids) >= eff_total:
                break
        # pass2: 按锚点轮询补齐
        if len(figure_ids) < eff_total:
            idx = 1
            progress = True
            while len(figure_ids) < eff_total and progress:
                progress = False
                for cands in per_container:
                    if idx >= len(cands):
                        continue
                    cid = cands[idx]
                    if cid in seen_fig:
                        continue
                    seen_fig.add(cid)
                    figure_ids.append(cid)
                    progress = True
                    if len(figure_ids) >= eff_total:
                        break
                idx += 1

        if len(figure_ids) < eff_total:
            page_extra = self._page_figure_ids(
                anchors,
                present | set(figure_ids),
                max_per_anchor=max_per_anchor,
                max_total=eff_total - len(figure_ids),
            )
            for cid in page_extra:
                if cid in seen_fig:
                    continue
                seen_fig.add(cid)
                figure_ids.append(cid)
                if len(figure_ids) >= eff_total:
                    break
        # 扁平窗滑动重叠：当前窗含 [图片 img-…] 但 figure.parent_id 落在前一窗
        exclude = present | set(figure_ids)
        for anchor in anchors:
            if anchor.chunk_type == "figure":
                continue
            for cid in self._figure_chunk_ids_from_inline_anchors(anchor, exclude):
                if cid in seen_fig:
                    continue
                seen_fig.add(cid)
                exclude.add(cid)
                figure_ids.append(cid)
                if len(figure_ids) >= eff_total:
                    return figure_ids
        return figure_ids

    _INLINE_FIGURE_ANCHOR_RE = re.compile(r"\[图片\s+(img-[a-f0-9]+)\]", re.IGNORECASE)

    @classmethod
    def _figure_ids_in_chunk_text(cls, text: str) -> set[str]:
        return set(cls._INLINE_FIGURE_ANCHOR_RE.findall(text or ""))

    def _figure_chunk_ids_from_inline_anchors(
        self, anchor: RetrievedChunk, exclude: set[int]
    ) -> list[int]:
        """正文行内锚点 → figure 块 id（按 figure_id 回查，不依赖 parent_id 容器）。"""
        tokens = self._figure_ids_in_chunk_text(str(getattr(anchor, "content", "") or ""))
        if not tokens:
            return []
        out: list[int] = []
        for cid in self._figure_chunk_ids_for_inline_tokens(tokens, {int(anchor.doc_id)}):
            if cid in exclude:
                continue
            out.append(cid)
        return out

    def _figure_chunk_ids_for_inline_tokens(
        self, tokens: set[str], doc_ids: set[int]
    ) -> list[int]:
        """行内 ``img-`` stem → figure ``chunk_id``（锚点 12 位与库内 figure_id 可对前缀）。"""
        if not tokens or not doc_ids:
            return []
        out: list[int] = []
        seen: set[int] = set()
        with self.db.sync_connect() as conn:
            for doc_id in doc_ids:
                for fid in tokens:
                    token = str(fid or "").strip()
                    if not token:
                        continue
                    row = conn.execute(
                        "SELECT chunk_id, figure_id FROM ekbs_chunk "
                        "WHERE doc_id = ? AND chunk_type = 'figure' "
                        "AND figure_id IS NOT NULL "
                        "AND (figure_id = ? OR figure_id LIKE ? OR ? LIKE figure_id || '%') "
                        "ORDER BY seq LIMIT 1",
                        (int(doc_id), token, f"{token}%", token),
                    ).fetchone()
                    if not row:
                        continue
                    cid = int(row["chunk_id"])
                    if cid in seen:
                        continue
                    seen.add(cid)
                    out.append(cid)
        return out

    def _figure_chunks_for_inline_tokens(
        self, tokens: set[str], doc_ids: set[int]
    ) -> list[RetrievedChunk]:
        """缓存命中/未展开绑图时，仍按引用正文锚点并入 figure 块供回源清单。"""
        ids = self._figure_chunk_ids_for_inline_tokens(tokens, doc_ids)
        if not ids:
            return []
        return list(self.load_chunks(ids).values())

    def _expand_bound_figures(
        self,
        chunks: list[RetrievedChunk],
        perm: PermContext,
        *,
        max_per_anchor: int = 8,
        max_total: int | None = None,
        query: str = "",
    ) -> list[RetrievedChunk]:
        """正文/表命中后，把**同主题页优先**的绑定 figure 并入结果（供回源，不进 prompt）。"""
        if max_total is None:
            max_total = int(RetrievalPipeline.MAX_FIGURE_ATTACHMENTS)
        if not chunks:
            return chunks
        present = {c.chunk_id for c in chunks}
        anchors = [c for c in chunks if c.chunk_type != "figure"]
        if not anchors:
            return chunks

        figure_ids = self._bound_figure_ids(
            anchors,
            present,
            max_per_anchor=max_per_anchor,
            max_total=max_total,
            query=query,
        )
        if not figure_ids:
            return chunks

        figures = self.load_chunks(figure_ids)
        kept, dropped = self.gate.filter_chunks(
            perm, [(cid, figures[cid].doc_id) for cid in figures]
        )
        allowed = {chunk_id for chunk_id, _ in kept}
        if dropped:
            log.info("c5_denied_bound_figure", count=len(dropped), user_id=perm.user_id)

        score_by_parent: dict[int, tuple[float, float]] = {}
        for c in anchors:
            key = (
                int(c.chunk_id)
                if c.chunk_type == "parent"
                else int(c.parent_chunk_id or 0)
            )
            if not key:
                continue
            prev = score_by_parent.get(key, (0.0, 0.0))
            score_by_parent[key] = (
                max(prev[0], float(c.rerank_score or 0.0)),
                max(prev[1], float(c.rrf_score or 0.0)),
            )

        out = list(chunks)
        inserted = 0
        for cid in figure_ids:
            if cid not in allowed or cid in present:
                continue
            fig = figures[cid]
            parent_key = int(fig.parent_chunk_id or 0)
            base = score_by_parent.get(parent_key, (0.0, 0.0))
            fig.rerank_score = float(base[0]) * 0.9 if base[0] else 0.0
            fig.rrf_score = float(base[1]) * 0.9 if base[1] else 0.0
            out.append(fig)
            present.add(cid)
            inserted += 1
        if inserted:
            log.info(
                "bound_figures_expanded",
                anchors=len(anchors),
                figures=inserted,
                user_id=perm.user_id,
            )
        return out

    def _expand_page_figures(
        self,
        chunks: list[RetrievedChunk],
        perm: PermContext,
        *,
        max_per_anchor: int = 8,
        max_total: int = 12,
        query: str = "",
    ) -> list[RetrievedChunk]:
        """兼容旧测试名：转发到 ``_expand_bound_figures``（同 parent + 主题页优先）。"""
        return self._expand_bound_figures(
            chunks,
            perm,
            max_per_anchor=max_per_anchor,
            max_total=max_total,
            query=query,
        )

    def _expand_doc_figures(
        self,
        chunks: list[RetrievedChunk],
        perm: PermContext,
        *,
        max_per_doc: int = 4,
        max_total: int = 8,
        query: str = "",
    ) -> list[RetrievedChunk]:
        """兼容旧测试名：无页码时同样走 parent 绑定展开（``max_per_doc`` 映射为每锚点上限）。"""
        return self._expand_bound_figures(
            chunks,
            perm,
            max_per_anchor=max_per_doc,
            max_total=max_total,
            query=query,
        )

    # ------------------------------------------------------------------
    # 生成与引用
    # ------------------------------------------------------------------

    @staticmethod
    def _cap_flat_windows_per_doc(
        chunks: Sequence[RetrievedChunk],
        *,
        max_per_doc: int = 2,
    ) -> list[RetrievedChunk]:
        """扁平 fixed 窗：同文档滑动重叠子块大量重复，prompt 只保留精排最高的若干块。"""
        if max_per_doc <= 0:
            return list(chunks)
        by_doc: dict[int, list[RetrievedChunk]] = {}
        for c in chunks:
            if c.chunk_type != "child" or c.parent_chunk_id:
                continue
            by_doc.setdefault(int(c.doc_id), []).append(c)
        if not by_doc:
            return list(chunks)
        keep: set[int] = set()
        for items in by_doc.values():
            ranked = sorted(
                items,
                key=lambda x: (float(x.rerank_score or 0.0), float(x.rrf_score or 0.0)),
                reverse=True,
            )
            for c in ranked[:max_per_doc]:
                keep.add(int(c.chunk_id))
        out: list[RetrievedChunk] = []
        for c in chunks:
            if c.chunk_type == "child" and not c.parent_chunk_id and int(c.chunk_id) not in keep:
                continue
            out.append(c)
        return out

    def _prose_chunks_for_prompt(
        self, chunks: Sequence[RetrievedChunk]
    ) -> list[RetrievedChunk]:
        """进 LLM 的文字块：figure 不进；父已在上下文时不重复喂子块（00 §2.1）。"""
        parent_ids = {
            int(c.chunk_id)
            for c in chunks
            if getattr(c, "chunk_type", "") in {"parent", "table"}
        }
        prose: list[RetrievedChunk] = []
        dropped_children = 0
        for c in chunks:
            if c.chunk_type == "figure":
                continue
            pid = int(c.parent_chunk_id or 0)
            if c.chunk_type == "child" and pid and pid in parent_ids:
                dropped_children += 1
                continue
            prose.append(c)
        if dropped_children:
            log.info("prompt_child_dropped_parent_present", count=dropped_children)
        fixed = int(getattr(self.settings.retrieval, "fixed_chunk_tokens", 0) or 0)
        if fixed > 0:
            # 2026-11-20 取消「每篇文档最多 N 块」的默认管制：**精排选出的块全部进上下文**。
            #
            # 为什么撤：分块策略本身已经把单块压到 ~800 token（`fixed_chunk_tokens`），
            # 上下文体量在分块阶段就控制过了，出口处再砍一刀是重复管制，而且砍错了对象 ——
            # 实测「3号楼配电柜2有哪些电表？」：台账 12 行分布在 3 个块里，检索全部召回，
            # 但 `max_per_doc=2` 只放 2 块进 prompt，模型只看到 9 行，答案少 4 行，
            # 且 degraded 为空、日志无痕 —— 静默丢数据。
            #
            # 该上限当初是为「滑动重叠窗去重」设的，但实测相邻窗只重叠 99~198 字符，
            # 其余 550+ 字符是各自独有的行；按块丢弃 = 连同独有数据一起丢。
            #
            # 仍保留开关（默认 0 = 不限制），需要回滚时在 yaml 里给
            # `retrieval.flat_window_max_per_doc: 2` 即可，不用改代码。
            cap = int(getattr(self.settings.retrieval, "flat_window_max_per_doc", 0) or 0)
            if cap > 0:
                before = len(prose)
                prose = self._cap_flat_windows_per_doc(prose, max_per_doc=cap)
                if len(prose) < before:
                    log.info(
                        "flat_window_capped",
                        max_per_doc=cap,
                        before=before,
                        after=len(prose),
                        dropped=before - len(prose),
                    )
        return prose

    @staticmethod
    def build_context(chunks: Sequence[RetrievedChunk]) -> str:
        """构造 Prompt 里的资料段：``[n] 标题（第 x 页）: 正文``。

        表格块优先还原为 HTML（课程 19：LLM 对 HTML 表结构理解更好）；失败回退原文。
        编号 → chunk_id 的映射由调用方随请求保存（`00` §2.2）。
        """
        from ekbs.ingest.table_serialize import information_block_to_html

        lines: list[str] = []
        # figure 只走附件回源，不进 LLM 上下文（避免占位/旧 OCR 题注污染答案）
        prose_chunks = [c for c in chunks if c.chunk_type != "figure"]
        for index, chunk in enumerate(prose_chunks, start=1):
            page = ""
            if chunk.page_from:
                page = f"（第 {chunk.page_from} 页）" if chunk.page_from == chunk.page_to else (
                    f"（第 {chunk.page_from}-{chunk.page_to} 页）"
                )
            from ekbs.discovery import display_doc_title

            heading = f"{chunk.heading_path} " if chunk.heading_path else ""
            kind = ""
            body = chunk.content
            # xlsx 固定窗是 child + table_group；层级表是 chunk_type=table。两者都还原 HTML。
            if chunk.chunk_type == "table" or chunk.table_group:
                kind = "【表格】"
                html = information_block_to_html(chunk.content)
                if html:
                    body = html
            title = display_doc_title(chunk.doc_title)
            lines.append(
                f"[{index}] {kind}{title}{page} {heading}: {body}".strip()
            )
        return "\n".join(lines)

    def _context_budget(self) -> int:
        """prompt 的 token 上限（0 = 不限制）。"""
        return int(getattr(self.settings.models.llm, "max_input_tokens", 0) or 0)

    def _fit_prompt(
        self,
        chunks: Sequence[RetrievedChunk],
        history: Sequence[dict[str, str]],
        question: str,
        *,
        system_tokens: int,
    ) -> tuple[list[RetrievedChunk], list[dict[str, str]], dict[str, Any]]:
        """把「资料 + 记忆 + 问题」压进上下文预算，返回裁剪后的三者与统计。

        为什么要它：资料块、多轮记忆、问题**是一起塞给模型的**，而模型窗口有限
        （qwen-max 最大输入 30,720）。实测最坏情况（5 个表格块 × 2048 + 10 轮 ×
        （答 2048 + 问 2000））≈ 4 万 token ⇒ 不设上限会直接超窗，且原先**没有任何兜底**。

        **牺牲顺序**（先丢谁）：① 最旧的轮次 → ② 排名最低的块 → ③ 截断最后剩下的块。
        理由：资料是答案的**唯一依据**（忠实度校验盯着它），记忆只是辅助；而排名最低的块
        本来就在 `keep` 边缘。**永远保留**：最近 1 轮 + 至少 1 个块（哪怕被截断）。
        """
        budget = self._context_budget()
        stats: dict[str, Any] = {
            "budget": budget, "dropped_chunks": 0, "dropped_history": 0,
            "truncated": False, "prompt_tokens": 0,
        }
        kept_chunks = list(chunks)
        kept_history = list(history)
        if not kept_chunks:
            return kept_chunks, kept_history, stats

        # 固定开销：系统提示（不含资料，调用方已渲染好）+ 问题 + 一点格式余量
        # 注意**不要在模板上做 .format()** —— 取数提示词里有 JSON 花括号，会被当成占位符
        base = int(system_tokens) + count_tokens(question) + 64

        def total() -> int:
            return (
                base
                + count_tokens(self.build_context(kept_chunks))
                + sum(count_tokens(str(m.get("content") or "")) for m in kept_history)
            )

        stats["prompt_tokens"] = total()
        if budget <= 0:
            return kept_chunks, kept_history, stats

        # ① 丢最旧的轮次（按"轮"成对丢，避免把 user/assistant 拆散）。
        # 永远保留最近 1 轮（至多 2 条）：记忆再紧也不该把「刚问过什么」丢光。
        while len(kept_history) > 2 and total() > budget:
            kept_history = kept_history[2:]
            stats["dropped_history"] += 2
        # ② 丢排名最低的块（保留至少 1 个）
        while len(kept_chunks) > 1 and total() > budget:
            kept_chunks.pop()
            stats["dropped_chunks"] += 1
        # ③ 只剩 1 个块仍超预算 → 截断正文（保开头，明确标注，别让模型以为内容就这些）
        while kept_chunks and total() > budget:
            body = kept_chunks[-1].content
            if count_tokens(body) <= _BUDGET_MIN_CHUNK_TOKENS:
                break
            shorter = body[: max(64, int(len(body) * 0.75))]
            if len(shorter) >= len(body):
                break
            kept_chunks[-1] = replace(
                kept_chunks[-1], content=shorter + "\n…（内容超上下文预算，已截断）"
            )
            stats["truncated"] = True
        stats["prompt_tokens"] = total()
        if stats["dropped_chunks"] or stats["dropped_history"] or stats["truncated"]:
            log.warning("prompt_budget_trimmed", **stats)
        return kept_chunks, kept_history, stats

    async def _run_generation(
        self,
        messages: Sequence[dict[str, str]],
        token_callback: Callable[[str], None] | None,
    ) -> tuple[LLMResult | None, float | None]:
        """流式优先、失败回退非流式。

        返回 ``(result, first_token_at)``：``first_token_at`` 为流式首字的
        ``perf_counter`` 时刻；非流式或失败回退时为 ``None``（调用方用完成时刻兜底）。
        ``result is None`` = 模型不可用。

        即使无 ``token_callback`` 也走流式，以便审计记下真实 TTFT（同步 /qa/chat 同口径）。
        """
        if hasattr(self.providers.llm, "generate_stream"):
            parts: list[str] = []
            first_token_at: float | None = None
            try:
                async for piece in self.providers.llm.generate_stream(messages):
                    if not piece:
                        continue
                    if first_token_at is None:
                        first_token_at = time.perf_counter()
                    parts.append(piece)
                    if token_callback is not None:
                        token_callback(piece)
                text = "".join(parts)
                # 空流等于这次生成没成功，回退非流式，避免把空答案当成拒答。
                if text:
                    return (
                        LLMResult(
                            text=text,
                            model=self.providers.llm.ref.ident,
                            prompt_tokens=sum(
                                count_tokens(str(message.get("content") or ""))
                                for message in messages
                            ),
                            completion_tokens=count_tokens(text),
                            finish_reason="stop",
                        ),
                        first_token_at,
                    )
                log.warning("llm_stream_empty", model=self.providers.llm.ref.ident)
            except ModelUnavailable as exc:
                log.warning("llm_stream_failed", error=str(exc)[:160])
            except Exception as exc:  # noqa: BLE001 —— 流式解析失败也要有非流式兜底
                log.warning("llm_stream_error", error=str(exc)[:160])
        try:
            result = await self.providers.llm.generate(messages)
        except ModelUnavailable as exc:
            log.error("llm_failed", error=str(exc))
            return None, None
        if token_callback is not None and result.text:
            # provider 无流式能力/流式失败：至少把完整答案作为一次 delta 推给前端
            token_callback(result.text)
        return result, None

    @staticmethod
    def _apply_truncation_notice(
        answer_text: str,
        *,
        finish_reason: str,
        model: str,
        completion_tokens: int,
        degraded: list[str],
    ) -> tuple[str, bool]:
        if finish_reason != "length":
            return answer_text, False
        degraded.append("output_truncated")
        log.warning(
            "answer_truncated",
            model=model,
            completion_tokens=completion_tokens,
        )
        return f"{answer_text}\n\n{_prompt_text('answer.truncation_notice')}", True

    async def generate(
        self,
        question: str,
        retrieval: RetrievalResult,
        perm: PermContext,
        *,
        history: Sequence[dict[str, str]] = (),
        token_callback: Callable[[str], None] | None = None,
        collect_debug: bool = False,
    ) -> AnswerResult:
        started = time.perf_counter()
        chunks = retrieval.chunks
        if not chunks:
            reason = retrieval.refusal_reason or REFUSE_EMPTY_ANSWER
            return AnswerResult(
                answer=refusal_answer_text(reason),
                citations=[],
                retrieval=retrieval,
                model=self.providers.llm.ref.ident,
                refused=True,
                refusal_reason=reason,
            )

        # prompt 只喂文字；绑定 figure 留在 retrieval.chunks 供 figure_attachments
        prose_for_prompt = self._prose_chunks_for_prompt(chunks)
        if not prose_for_prompt:
            reason = retrieval.refusal_reason or REFUSE_EMPTY_ANSWER
            return AnswerResult(
                answer=refusal_answer_text(reason),
                citations=[],
                retrieval=retrieval,
                model=self.providers.llm.ref.ident,
                refused=True,
                refusal_reason=reason or REFUSE_NO_BASIS,
            )

        # **上下文预算**：资料 + 记忆 + 问题一起裁（保证至少 1 块 + 最近 1 轮）
        chunks, history, budget = self._fit_prompt(
            prose_for_prompt, history, question,
            system_tokens=count_tokens(_prompt_text("answer.system").format(context="")),
        )
        # 裁剪后的 ``chunks`` 正是 ``build_context`` 编号 [1]..[N] 的那几块，也就是
        # 「模型实际看到的上下文」。记住快照，下面**每条**返回路径都要带上：引用只说明
        # 模型用了哪几块，未被引用的块不等于没发出去（doc 205 的 35281 就是这么被误解的）。
        prompt_chunks = list(chunks)
        context_kw = {
            "context_chunks": prompt_chunks,
            "context_chunk_ids": [chunk.chunk_id for chunk in prompt_chunks],
        }
        messages: list[dict[str, str]] = [
            {
                "role": "system",
                "content": _prompt_text("answer.system").format(
                    context=self.build_context(chunks)
                ),
            }
        ]
        messages.extend(dict(m) for m in history)
        messages.append({"role": "user", "content": question})
        # 调试台要能逐字对照"模型看到了什么"：把**这一份** messages 原样留住
        # （不是事后重建 —— 重建会漂移）。正常问答不存，省一份大文本。
        prompt_snapshot = [dict(m) for m in messages] if collect_debug else []
        if prompt_snapshot:
            context_kw["prompt_messages"] = prompt_snapshot

        llm_started = time.perf_counter()
        llm_result, llm_first_token = await self._run_generation(messages, token_callback)
        llm_done = time.perf_counter()
        if llm_result is None:
            return AnswerResult(
                answer="生成服务暂时不可用，请稍后重试。",
                citations=[],
                retrieval=retrieval,
                model=self.providers.llm.ref.ident,
                refused=True,
                refusal_reason="llm_unavailable",
                **context_kw,
            )
        finish_reason = str(getattr(llm_result, "finish_reason", "") or "")

        answer_text, hallucinated = self._drop_hallucinated(llm_result.text, len(chunks))
        # L4 输出侧检测：答案里不得出现当前用户看不到的文档名（04 §6.4）
        answer_text, leaked_titles = self._apply_output_guard(answer_text, perm)
        if hallucinated:
            self.gate.record_security_event(
                "hallucinated_citation",
                user_id=perm.user_id,
                severity="medium",
                detail={"indices": hallucinated, "model": llm_result.model},
            )

        total = _ms(started)
        timing_kw = dict(
            # 流式首字真实 TTFT；非流式兜底用整段生成完成时刻
            ttft_ms=int(_ms(llm_started, llm_first_token or llm_done)),
            total_ms=total,
            prompt_tokens=llm_result.prompt_tokens,
            completion_tokens=llm_result.completion_tokens,
        )
        # 模型自己判定「资料不足」时，必须回 refused=True 且清空引用：
        # 否则接口出现 refused=false + 5 条引用 + 答案「未找到可靠依据」的自相矛盾状态，
        # 前端照 refused 渲染，会把"没答"显示成"答了并给了出处"（实测踩到）。
        if not answer_text.strip() or _is_no_basis(answer_text):
            self.gate.record_security_event(
                "no_basis_in_context",
                user_id=perm.user_id,
                severity="low",
                detail={"model": llm_result.model, "candidate_count": len(chunks)},
            )
            return AnswerResult(
                answer=answer_text.strip() or f"{NO_BASIS_MARKER}。",
                citations=[],
                retrieval=retrieval,
                model=llm_result.model,
                refused=True,
                refusal_reason=REFUSE_NO_BASIS,
                hallucinated_citations=hallucinated,
                **context_kw,
                **timing_kw,
            )

        # P0 忠实度：无 [n] 不成溯源；数字/量词须落在入选分块原文中
        #
        # 分级处理（实测教训：`2026年7月能耗分析` 这类**表格汇总**问题，模型会做单位换算与
        # 格式化，旧的"一条对不上就整答拒答 + 清空引用"会把好答案打成拒答 —— 25 条 claim
        # 误杀 9 条，用户看到的是"答不出来"，而检索其实完全正常）：
        #   * `missing_citation`：答案根本没标 [n] → **仍然硬拒**（不允许假溯源）；
        #   * `unsupported_claim` 且占比过高（`mostly_unsupported`）→ **仍然硬拒**（大概整篇是编的）；
        #   * `unsupported_claim` 占比不高 → **降级**：答案与引用都保留，标 degraded、
        #     写审计（`faithfulness_degraded`），由界面提示"部分数字未能逐字核对"。
        report = assess_faithfulness(answer_text, chunks)
        degraded: list[str] = (
            [f"output_title_masked:{len(leaked_titles)}"] if leaked_titles else []
        )
        # 模型漏标 [n]、但所有 claim 都能在资料里找到 → 按答案里的编号/特异数字反查分块补引用，
        # 不整篇拒答（实测「XX 的编号是多少」这种一句话回答，模型常忘记标 [1]；
        # 旧逻辑直接 missing_citation 硬拒，用户看到"答不出来 + 忠诚度 0"）。
        if report.reason == REFUSE_MISSING_CITATION and not report.unsupported:
            auto_indices = supporting_chunk_indices(answer_text, chunks)
            if auto_indices:
                report = FaithfulnessReport(
                    ok=True,
                    cited_indices=auto_indices,
                    claims=report.claims,
                    unsupported=[],
                    reason="",
                )
                degraded.append("missing_citation:auto_cited")
        if not report.ok:
            hard_refuse = report.reason == REFUSE_MISSING_CITATION or mostly_unsupported(report)
            self.gate.record_security_event(
                "faithfulness_refused" if hard_refuse else "faithfulness_degraded",
                user_id=perm.user_id,
                severity="medium" if hard_refuse else "low",
                detail={
                    "reason": report.reason,
                    "unsupported": report.unsupported[:10],
                    "claims": len(report.claims),
                    "model": llm_result.model,
                },
            )
            if hard_refuse:
                return AnswerResult(
                    answer=answer_text,
                    citations=[],
                    retrieval=retrieval,
                    model=llm_result.model,
                    refused=True,
                    refusal_reason=report.reason,
                    hallucinated_citations=hallucinated,
                    faithfulness=report.as_dict(),
                    degraded=degraded,
                    **context_kw,
                    **timing_kw,
                )
            degraded.append(f"{DEGRADED_UNSUPPORTED}:{len(report.unsupported)}")

        # 表格逐列核对（批次 3.2）：只告警+脚注，不拒答；answer_verify 保持关闭。
        cell_annotated, bad_cell_rows = table_cell_support(
            answer_text, build_evidence(chunks)
        )
        if bad_cell_rows:
            log.warning(
                "table_cell_support_mismatch",
                bad_rows=list(bad_cell_rows),
                count=len(bad_cell_rows),
            )
            answer_text = cell_annotated
            degraded.append(f"table_cell_unverified:{len(bad_cell_rows)}")

        # 答案里的「第X条/章」必须出现在被引用块的标题路径里，写错条号就整答拒掉。
        mismatched = clause_mismatches(answer_text, chunks)
        if mismatched:
            self.gate.record_security_event(
                "clause_mismatch",
                user_id=perm.user_id,
                severity="medium",
                detail={"clauses": mismatched[:8], "model": llm_result.model},
            )
            return AnswerResult(
                answer=f"{NO_BASIS_MARKER}。",
                citations=[],
                retrieval=retrieval,
                model=llm_result.model,
                refused=True,
                refusal_reason="clause_mismatch",
                hallucinated_citations=hallucinated,
                faithfulness=report.as_dict(),
                degraded=degraded,
                **context_kw,
                **timing_kw,
            )

        verdict = await self._verify_answer(question, answer_text, chunks, retrieval)
        if verdict is not None and verdict.supported is not True:
            cfg = self.settings.answer_verify
            # supported=None 表示判官不可用；fail_open 时放行，否则按"不可用"拒答
            if verdict.supported is False or not cfg.fail_open:
                reason = REFUSE_ANSWER_VERIFY if verdict.supported is False else REFUSE_ANSWER_VERIFY_UNAVAILABLE
                self.gate.record_security_event(
                    "answer_verify_refused",
                    user_id=perm.user_id,
                    severity="medium" if verdict.supported is False else "low",
                    detail={
                        "reason": reason,
                        "verifier_reason": verdict.reason,
                        "error": verdict.error,
                        "top_score": retrieval.top_score,
                        "model": verdict.model,
                    },
                )
                timing_kw["total_ms"] = int(_ms(started))
                return AnswerResult(
                    answer=f"{NO_BASIS_MARKER}。",
                    citations=[],
                    retrieval=retrieval,
                    model=llm_result.model,
                    refused=True,
                    refusal_reason=reason,
                    hallucinated_citations=hallucinated,
                    faithfulness=report.as_dict(),
                    degraded=degraded,
                    **context_kw,
                    **timing_kw,
                )

        # 引用编号以 `report.cited_indices` 为准：正常路径它来自答案里的 [n]，
        # 而「漏标但全部 claim 都被支撑」时由 `supporting_chunk_indices` 反查补上。
        citations = self._post_check_citations(
            answer_text, chunks, perm, indices=report.cited_indices
        )
        # 输出截断：撞到 max_tokens 上限时答案本身不完整，必须明确告诉用户，
        # 不能把半截答案伪装成完整答案（评测与用户都会被骗）。
        answer_text, truncated = self._apply_truncation_notice(
            answer_text,
            finish_reason=finish_reason,
            model=llm_result.model,
            completion_tokens=llm_result.completion_tokens,
            degraded=degraded,
        )
        return AnswerResult(
            answer=answer_text,
            citations=citations,
            retrieval=retrieval,
            model=llm_result.model,
            refused=False,
            hallucinated_citations=hallucinated,
            faithfulness=report.as_dict(),
            degraded=degraded,
            dropped_chunks=int(budget["dropped_chunks"]),
            dropped_history=int(budget["dropped_history"]),
            context_truncated=bool(budget["truncated"]),
            truncated=truncated,
            **context_kw,
            **timing_kw,
        )

    async def _verify_answer(
        self,
        question: str,
        answer_text: str,
        chunks: Sequence[Any],
        retrieval: RetrievalResult,
    ) -> VerifyResult | None:
        """按配置对"边界分"答案做资料充分性核验；返回 None 表示不需要核验。"""
        cfg = self.settings.answer_verify
        if not cfg.enabled:
            return None
        score = retrieval.top_score
        if score is None or not (cfg.min_score <= float(score) <= cfg.max_score):
            return None
        try:
            return await self.answer_verifier.verify(
                question, answer_text, [str(getattr(c, "content", "")) for c in chunks]
            )
        except Exception as exc:  # noqa: BLE001 - 门禁失败不能拖垮问答
            log.warning("answer_verify_failed", error=str(exc))
            return VerifyResult(supported=None, error=f"{type(exc).__name__}: {exc}")

    @staticmethod
    def _retrieval_has_spreadsheet(retrieval: RetrievalResult) -> bool:
        """命中证据是否来自电子表格原件（xlsx/xls）——旁路唯一准入。"""
        return any(bool(getattr(c, "is_spreadsheet", False)) for c in (retrieval.chunks or []))

    def _should_try_structured_plan(
        self,
        question: str,
        retrieval: RetrievalResult,
        mode_used: str,
    ) -> bool:
        """是否尝试结构化旁路。

        * 入库：``metadata_json.numeric_bypass``（电子表格 + 含数字）；
        * 检索：命中这类文档的 xlsx 分片；
        * 问句：仅判断是否「在要数值」，不猜表内科目名。
        """
        settings = getattr(self, "settings", None)
        if settings is not None and not bool(
            getattr(settings.retrieval, "structured_answer_enabled", False)
        ):
            return False
        has_sheet = self._retrieval_has_spreadsheet(retrieval)
        if mode_used == MODE_NUMERIC and has_sheet:
            return should_route_structured_numeric_bypass(
                question, retrieval.chunks, has_spreadsheet=True
            ) or bool(is_numeric_calc_intent(question))
        if should_route_structured_numeric_bypass(
            question, retrieval.chunks, has_spreadsheet=has_sheet
        ):
            return True
        if not has_sheet:
            return False
        if is_numeric_calc_intent(question):
            return True
        return bool(is_structured_query_intent(question))

    @staticmethod
    def _chunk_has_substantive_prose(chunk: Any) -> bool:
        """是否为可作答的正文块（非纯表格占位）。

        PPT/汇报常把「同比 -19.47%」写在分析页正文；数值旁路只服务抄表/台账运算，
        正文里已写明的结论应允许散文回退，不能因旁路失败就硬拒。
        """
        if getattr(chunk, "chunk_type", "") not in {"parent", "child"}:
            return False
        text = str(getattr(chunk, "content", "") or "").strip()
        if len(text) < 40:
            return False
        cleaned = re.sub(r"第\s*\d+\s*页\s*", "", text)
        cleaned = re.sub(r"\[(?:表格|图片)\s*\d*\]", "", cleaned)
        cleaned = cleaned.strip(" \n\t（）()备注：:")
        return len(cleaned) >= 30

    @classmethod
    def _retrieval_has_prose_basis(cls, retrieval: RetrievalResult) -> bool:
        return any(cls._chunk_has_substantive_prose(c) for c in (retrieval.chunks or []))

    def _refuse_numeric_calc(
        self, question: str, retrieval: RetrievalResult, reason: str
    ) -> AnswerResult:
        """数字计算类取数失败：拒答，禁止散文读表加总（P2 / 第 4 步 A）。"""
        return AnswerResult(
            answer=(
                "无法从结构化观测核定该数字，已停止由模型直接读表加总。"
                "请换更具体的科目/期间，或确认表已入库观测。"
            ),
            citations=[],
            retrieval=retrieval,
            model="structured_query",
            refused=True,
            refusal_reason=reason or "numeric_calc_not_found",
            mode_used=MODE_STRUCTURED,
            intent="numeric",
            degraded=["numeric_calc_no_prose_fallback"],
            numeric={"reason": reason, "verified": False},
        )

    def _refuse_or_prose_fallback_numeric(
        self, question: str, retrieval: RetrievalResult, reason: str
    ) -> AnswerResult | None:
        """旁路失败后的出口（P2）。

        * **入库 numeric_bypass + 求值问句**：A 失败一律硬拒，禁止散文心算
          （即使检索里夹着说明性正文）。
        * 其它电子表格取数：无可用正文 → 硬拒；有 PPT/制度正文结论 → 允许回退散文。

        """
        has_sheet = self._retrieval_has_spreadsheet(retrieval)
        if should_route_structured_numeric_bypass(
            question, retrieval.chunks, has_spreadsheet=has_sheet
        ):
            log.info(
                "numeric_bypass_refuse_no_prose",
                reason=reason,
                question=(question or "")[:80],
            )
            return self._refuse_numeric_calc(question, retrieval, reason)
        if self._retrieval_has_prose_basis(retrieval):
            log.info(
                "numeric_calc_prose_fallback",
                reason=reason,
                question=(question or "")[:80],
            )
            return None
        return self._refuse_numeric_calc(question, retrieval, reason)

    async def _repair_structured_plan(
        self,
        question: str,
        snippets: Sequence[str],
        *,
        failed_plan: StructuredPlan | None,
        fail_reason: str,
        attempt: int = 1,
        max_attempts: int = STRUCTURED_PLAN_REPAIR_MAX,
        history: Sequence[dict[str, Any]] = (),
    ) -> StructuredPlan | None:
        """旁路执行失败后：让 LLM 按失败原因修正指令（只修命令，不降级散文）。"""
        try:
            repaired_result = await self.providers.llm.generate(
                [
                    {"role": "system", "content": PLANNER_REPAIR_SYSTEM},
                    {
                        "role": "user",
                        "content": build_planner_repair_user_message(
                            question,
                            snippets,
                            failed_plan=failed_plan,
                            fail_reason=fail_reason,
                            attempt=attempt,
                            max_attempts=max_attempts,
                            history=history,
                        ),
                    },
                ]
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "structured_plan_repair_llm_failed",
                attempt=attempt,
                error=str(exc)[:200],
            )
            return None
        repaired = parse_structured_plan(repaired_result.text)
        if repaired is None:
            log.info(
                "structured_plan_repair_na_or_invalid",
                attempt=attempt,
                prior_reason=fail_reason,
            )
            return None
        # 与失败指令完全相同则无意义，跳过
        if failed_plan is not None and (
            repaired.op == failed_plan.op
            and repaired.entity == failed_plan.entity
            and repaired.period == failed_plan.period
            and repaired.metric == failed_plan.metric
            and repaired.attrs_contains == failed_plan.attrs_contains
            and list(repaired.columns or []) == list(failed_plan.columns or [])
        ):
            log.info(
                "structured_plan_repair_unchanged",
                attempt=attempt,
                prior_reason=fail_reason,
            )
            return None
        return repaired

    @staticmethod
    def _structured_plan_fingerprint(plan: StructuredPlan | None) -> dict[str, Any]:
        if plan is None:
            return {"op": None}
        return {
            "op": plan.op,
            "entity": plan.entity,
            "period": plan.period,
            "metric": plan.metric,
            "attrs_contains": plan.attrs_contains,
            "columns": list(plan.columns or []),
        }

    def _chunks_for_doc_extract(
        self, doc_ids: Sequence[int], *, complete: bool = False
    ) -> list[RetrievedChunk]:
        """加载精排文档下可提取块；完整枚举不截断，兼容 child 中的 KV 表行。"""
        if not doc_ids:
            return []
        placeholders = ",".join("?" for _ in doc_ids)
        order_clause = "doc_id, seq, chunk_id" if complete else "seq"
        with self.db.sync_connect() as conn:
            rows = conn.execute(
                f"SELECT chunk_id FROM ekbs_chunk WHERE doc_id IN ({placeholders}) "
                f"AND chunk_type IN ('table','child','parent') ORDER BY {order_clause}",
                tuple(int(d) for d in doc_ids),
            ).fetchall()
        ids = [int(r["chunk_id"]) for r in rows]
        if not ids:
            return []
        loaded = self.load_chunks(ids)
        chunks = [loaded[i] for i in ids if i in loaded]
        # table 优先（KV/宽表），再 parent/child 叙述（电价、节约比例）
        rank = {"table": 0, "parent": 1, "child": 2}
        chunks.sort(
            key=lambda c: (rank.get(str(c.chunk_type), 9), int(c.chunk_id or 0))
        )
        return chunks if complete else chunks[:120]

    def _answer_table_list_all(
        self,
        question: str,
        retrieval: RetrievalResult,
        perm: PermContext,
        intent: TableListAllIntent,
    ) -> AnswerResult | None:
        """在已授权文档内确定性枚举整表，只把实际命中块加入证据集。"""
        prefer_docs = sorted(
            {
                int(c.doc_id)
                for c in retrieval.chunks
                if getattr(c, "doc_id", None) is not None
            }
        )
        chunks = self._chunks_for_doc_extract(prefer_docs, complete=True)
        hit = extract_from_table_chunks(
            chunks,
            attrs_field=intent.filter_field or None,
            attrs_exact=intent.filter_value,
            columns=[intent.column],
            prefer_doc_ids=prefer_docs,
            limit=None,
        )
        if hit.is_na:
            return None
        hit.entity_key = intent.filter_value
        hit.extras = {
            **(hit.extras or {}),
            "source": "table_list_all",
            "filter_field": intent.filter_field,
            "filter_value": intent.filter_value,
        }
        hit_ids = set(hit.chunk_ids)
        known_ids = {c.chunk_id for c in retrieval.chunks}
        for chunk in chunks:
            if chunk.chunk_id in hit_ids and chunk.chunk_id not in known_ids:
                retrieval.chunks.append(chunk)
                known_ids.add(chunk.chunk_id)
        result = self._try_structured_answer(
            question, retrieval, perm, precomputed=hit
        )
        if result is not None:
            result.model = "table_list_all"
        log.info(
            "table_list_all_hit",
            doc_ids=list(hit.doc_ids),
            rows=hit.rows_touched,
            evidence_chunks=len(hit.chunk_ids),
        )
        return result

    async def _answer_with_numeric_slots(
        self,
        question: str,
        retrieval: RetrievalResult,
        perm: PermContext,
        *,
        prefer_docs: Sequence[int],
        table_chunks: Sequence[RetrievedChunk],
    ) -> AnswerResult | None:
        """方案类：LLM 出带 ``[[槽]]`` 的模版 → extract 回填 → 闸门 → 回传。

        失败时回退表格式核定稿（仍禁止自由 prose 心算）。
        """
        from ekbs.retrieval.answer_slots import (
            build_template_messages,
            fallback_slotted_table,
            fill_answer_template,
            layout_slotted_answer,
            merge_slot_hits,
            parse_answer_template,
            resolve_slot_values,
            scrub_unverified_numbers,
            verify_slotted_answer,
        )
        from ekbs.retrieval.structured_query import stated_value_extract_columns
        from ekbs.retrieval.table_extract import extract_from_table_chunks

        extract_chunks = list(self._chunks_for_doc_extract(prefer_docs) or table_chunks)
        # 表叶优先：Word 正文父只有「[表格 N]」占位，模版 LLM 必须看见真实 KV/宽表
        snippet_chunks = _prefer_table_chunks_for_snippets(extract_chunks, limit=8)
        snippets = [
            str(c.content or "")
            for c in snippet_chunks
            if str(c.content or "").strip()
        ]
        log.info(
            "answer_slot_snippets",
            total=len(snippets),
            tables=sum(1 for c in snippet_chunks if c.chunk_type == "table"),
            parents=sum(1 for c in snippet_chunks if c.chunk_type == "parent"),
            prefer_docs=list(prefer_docs)[:8],
        )

        template = None
        try:
            drafted = await self.providers.llm.generate(
                build_template_messages(question, snippets)
            )
            template = parse_answer_template(drafted.text)
        except Exception as exc:  # noqa: BLE001
            log.warning("answer_slot_template_failed", error=str(exc)[:160])
            template = None

        # 模版失败：用默认槽（问句推导列）；无正文时再退表格式
        if template is None:
            cols = stated_value_extract_columns(question)
            from ekbs.retrieval.answer_slots import AnswerSlot, AnswerTemplate

            template = AnswerTemplate(
                template="",
                slots=[AnswerSlot(id=c, columns=[c]) for c in cols],
                reason="template_fallback",
            )

        slot_values = resolve_slot_values(
            template.slots, extract_chunks, prefer_doc_ids=list(prefer_docs)
        )
        hit = merge_slot_hits(
            template.slots, extract_chunks, prefer_doc_ids=list(prefer_docs)
        )

        if template.template.strip():
            filled = (
                fill_answer_template(template.template, slot_values)
                if template.slots
                else template.template
            )
            gate_ok = verify_slotted_answer(
                filled,
                slot_values,
                template=template.template,
                context_snippets=snippets,
            )
            if not gate_ok:
                # 保留正文：只把未核定数字洗成 —，禁止整篇退化成 KPI 表
                scrubbed = scrub_unverified_numbers(
                    filled, slot_values, context_snippets=snippets
                )
                log.warning(
                    "answer_slot_gate_scrubbed",
                    answer=filled[:120],
                    scrubbed=scrubbed[:120],
                    slots=list(slot_values.keys()),
                )
                filled = scrubbed
                gate_ok = True
                degraded_extra = ["slot_numbers_scrubbed"]
            else:
                degraded_extra = []
            if gate_ok:
                laid_out = layout_slotted_answer(filled)
                if laid_out != filled and "slot_answer_layout" not in degraded_extra:
                    degraded_extra.append("slot_answer_layout")
                labeled, citations, cite_chunks = self._bind_structured_provenance(
                    laid_out, hit, retrieval, perm
                )
                # 上下文审计：引用块 + 喂给模版的表叶/父块（避免 UI 只见父块占位）
                ctx: list[RetrievedChunk] = []
                seen_ctx: set[int] = set()
                for chunk in list(cite_chunks) + list(snippet_chunks):
                    cid = int(chunk.chunk_id)
                    if cid in seen_ctx:
                        continue
                    seen_ctx.add(cid)
                    ctx.append(chunk)
                degraded = list(degraded_extra)
                if any(v == "—" for v in slot_values.values()):
                    degraded.append("slot_missing_values")
                return AnswerResult(
                    answer=labeled,
                    citations=citations,
                    retrieval=retrieval,
                    model="structured_query+slots",
                    refused=False,
                    mode_used=MODE_STRUCTURED,
                    intent="structured",
                    context_chunks=ctx[:8],
                    context_chunk_ids=[c.chunk_id for c in ctx[:8]],
                    numeric={
                        **hit.as_dict(),
                        "slots": slot_values,
                        "template_reason": template.reason,
                    },
                    degraded=degraded,
                )

        # 无正文模版：表格式核定稿
        if not slot_values:
            cols = stated_value_extract_columns(question)
            fallback_hit = extract_from_table_chunks(
                extract_chunks, columns=cols, prefer_doc_ids=list(prefer_docs)
            )
            if fallback_hit is not None and not fallback_hit.is_na:
                base = self._try_structured_answer(
                    question, retrieval, perm, precomputed=fallback_hit
                )
                if base is not None:
                    base.model = f"{base.model}+slots_fallback"
                    return base
            return None

        safe = fallback_slotted_table(slot_values)
        labeled, citations, cite_chunks = self._bind_structured_provenance(
            safe, hit, retrieval, perm
        )
        return AnswerResult(
            answer=labeled,
            citations=citations,
            retrieval=retrieval,
            model="structured_query+slots_fallback",
            refused=False,
            mode_used=MODE_STRUCTURED,
            intent="structured",
            context_chunks=cite_chunks[:8],
            context_chunk_ids=[c.chunk_id for c in cite_chunks[:8]],
            numeric={**hit.as_dict(), "slots": slot_values},
            degraded=["slot_template_or_gate_fallback"],
        )

    async def _answer_structured_planned(  # noqa: C901 — 规划/双源执行/拒答/表述同路径
        self,
        question: str,
        retrieval: RetrievalResult,
        perm: PermContext,
    ) -> AnswerResult | None:
        """精排后：LLM 出指令 → 计算模块 →（失败则 LLM 修正指令再跑一次）→ 表述。

        数字计算类：旁路失败后只允许「修正命令重试」，不降级散文读表；
        重试仍空才拒答。
        """
        # 硬拒散文只对电子表格：旁路失败不得去「读表幻觉」；非表格不会进本路径
        force_no_prose = self._retrieval_has_spreadsheet(retrieval)
        snippets = [
            str(c.content or "")
            for c in retrieval.chunks[:8]
            if getattr(c, "chunk_type", "") in {"table", "child", "parent"}
        ]
        table_chunks = [
            c
            for c in retrieval.chunks
            if getattr(c, "chunk_type", "") in {"table", "child", "parent"}
        ]
        prefer_docs = sorted(
            {
                int(c.doc_id)
                for c in retrieval.chunks
                if getattr(c, "doc_id", None) is not None
            }
        )
        miss_reasons = {
            "no_rows",
            "not_found",
            "no_entity",
            "underspecified",
            "ambiguous",
            "no_scope_docs",
        }
        plan_repaired = False

        # 预算总额 / 费项清单：规则路径优先于 LLM 规划
        # （LLM 曾把 entity 设成「六、工程费用」→ 观测打空 → chunk 抽出 350000=350000）
        from ekbs.retrieval.structured_query import _budget_fee_list_intent

        if resolve_structured_op(question) == "printed_total" or _budget_fee_list_intent(
            question
        ):
            with self.db.sync_connect() as conn:
                rule_hit = try_structured_query(
                    conn,
                    question,
                    perm,
                    prefer_doc_ids=prefer_docs or None,
                    require_prefer_docs=bool(prefer_docs) and force_no_prose,
                )
            if rule_hit is not None and not rule_hit.is_na:
                ruled = self._try_structured_answer(
                    question, retrieval, perm, precomputed=rule_hit
                )
                if ruled is not None and not ruled.refused:
                    return ruled

        plan: StructuredPlan | None = None
        try:
            plan_result = await self.providers.llm.generate(
                [
                    {"role": "system", "content": PLANNER_SYSTEM},
                    {
                        "role": "user",
                        "content": build_planner_user_message(question, snippets),
                    },
                ]
            )
            plan = parse_structured_plan(plan_result.text)
        except Exception as exc:  # noqa: BLE001
            log.warning("structured_plan_llm_failed", error=str(exc)[:200])
            plan = None

        def _run_plan(active: StructuredPlan):
            with self.db.sync_connect() as conn:
                return execute_structured_plan(
                    conn,
                    perm,
                    op=active.op,  # type: ignore[arg-type]
                    entity=active.entity,
                    period=active.period,
                    metric=active.metric,
                    attrs_contains=active.attrs_contains,
                    columns=active.columns,
                    question=question,
                    prefer_doc_ids=prefer_docs or None,
                    require_prefer_docs=bool(prefer_docs) and force_no_prose,
                    table_chunks=table_chunks,
                )

        hit = _run_plan(plan) if plan is not None else None
        # 旁路失败：LLM 修正命令，最多 STRUCTURED_PLAN_REPAIR_MAX 轮（不降级散文）
        repair_history: list[dict[str, Any]] = []
        repair_round = 0
        while (
            repair_round < STRUCTURED_PLAN_REPAIR_MAX
            and (hit is None or (hit.is_na and hit.reason in miss_reasons))
        ):
            fail_reason = hit.reason if hit is not None else "not_found"
            repair_history.append(
                {
                    **self._structured_plan_fingerprint(plan),
                    "fail_reason": fail_reason,
                }
            )
            repair_round += 1
            repaired = await self._repair_structured_plan(
                question,
                snippets,
                failed_plan=plan,
                fail_reason=fail_reason,
                attempt=repair_round,
                max_attempts=STRUCTURED_PLAN_REPAIR_MAX,
                history=repair_history,
            )
            if repaired is None:
                log.info(
                    "structured_plan_repair_stop",
                    attempt=repair_round,
                    prior_reason=fail_reason,
                )
                break
            plan = repaired
            plan_repaired = True
            hit = _run_plan(plan)
            log.info(
                "structured_plan_repaired",
                attempt=repair_round,
                op=plan.op,
                entity=plan.entity,
                period=plan.period,
                columns=list(plan.columns or []),
                prior_reason=fail_reason,
                ok=not (hit is None or hit.is_na),
            )
        # 修正后仍空：回退规则解析 / 块提取（仍限 prefer_docs）
        if hit is None or (hit.is_na and hit.reason in miss_reasons):
            with self.db.sync_connect() as conn:
                hit = try_structured_query(
                    conn,
                    question,
                    perm,
                    prefer_doc_ids=prefer_docs or None,
                    # 强制计算路径不得放宽到精排文档之外（防方案问句扫进电费账单）
                    require_prefer_docs=bool(prefer_docs) and force_no_prose,
                )
                # 规则路径仍空：块提取兜底（数字计算类）
                if (
                    force_no_prose
                    and table_chunks
                    and (
                        hit is None
                        or (
                            hit.is_na
                            and hit.reason
                            in {
                                "not_found",
                                "no_entity",
                                "underspecified",
                                "ambiguous",
                                "no_rows",
                            }
                        )
                    )
                ):
                    from ekbs.retrieval.table_extract import extract_from_table_chunks

                    from ekbs.retrieval.structured_query import (
                        _entity_from_question,
                        _metric_from_question,
                        _period_from_question,
                        normalize_entity_query,
                    )

                    entity = plan.entity if plan else None
                    period = plan.period if plan else None
                    metric = plan.metric if plan else None
                    attrs = plan.attrs_contains if plan else None
                    cols = plan.columns if plan else ["项目", "用量"]
                    # 启发式：问句含「公共」则 attrs/entity
                    if not attrs and "公共" in question:
                        attrs = "公共"
                        entity = entity or "公共"
                    if not period:
                        period = _period_from_question(question)
                    if not metric:
                        metric = _metric_from_question(question)
                    entity = normalize_entity_query(entity) or entity
                    hit = extract_from_table_chunks(
                        table_chunks,
                        entity=entity,
                        period=period,
                        metric=metric,
                        attrs_contains=attrs,
                        columns=cols or ["项目", "用量"],
                        prefer_doc_ids=prefer_docs or None,
                    )
                    # 规划列常指错表（如「每月损耗」理论表）；回退项目+用量再抽一次
                    if hit.is_na and cols and list(cols) != ["项目", "用量"]:
                        retry_entity = (
                            normalize_entity_query(entity)
                            or _entity_from_question(question)
                            or entity
                        )
                        retry = extract_from_table_chunks(
                            table_chunks,
                            entity=retry_entity,
                            period=period or _period_from_question(question),
                            metric=metric,
                            attrs_contains=attrs,
                            columns=["项目", "用量"],
                            prefer_doc_ids=prefer_docs or None,
                        )
                        if not retry.is_na:
                            hit = retry

        if hit is None or (hit.is_na and hit.reason in miss_reasons):
            fail_reason = hit.reason if hit else "not_found"
            if force_no_prose:
                return self._refuse_or_prose_fallback_numeric(
                    question, retrieval, fail_reason
                )
            return None
        # 复用规则路径的拒答/出数包装，再视需要二次表述
        base = self._try_structured_answer(question, retrieval, perm, precomputed=hit)
        if base is None:
            if force_no_prose:
                return self._refuse_or_prose_fallback_numeric(
                    question, retrieval, "wrap_failed"
                )
            return None
        if plan_repaired and "structured_plan_repaired" not in base.degraded:
            base.degraded.append("structured_plan_repaired")
        if base.refused or hit.is_na:
            return base
        # 排版已在 _try_structured_answer 完成；费项清单禁止 narrate 压成裸数字
        from ekbs.retrieval.structured_query import _budget_fee_list_intent

        skip_narrate = _budget_fee_list_intent(question) and bool(hit.detail)
        if not skip_narrate:
            try:
                narrated = await self.providers.llm.generate(
                    build_narrator_messages(question, hit, leaf_snippets=snippets[:3])
                )
                answer_text = (narrated.text or "").strip()
                if answer_text and verify_answer_uses_hit(answer_text, hit):
                    labeled, citations, cite_chunks = self._bind_structured_provenance(
                        answer_text, hit, retrieval, perm
                    )
                    base.answer = labeled
                    base.citations = citations
                    base.context_chunks = cite_chunks[:8]
                    base.context_chunk_ids = [c.chunk_id for c in cite_chunks[:8]]
                    base.model = f"{base.model}+narrate"
                elif answer_text and not verify_answer_uses_hit(answer_text, hit):
                    log.warning(
                        "structured_narrate_verify_failed",
                        surface=str(hit.surface)[:40],
                        answer=answer_text[:80],
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning("structured_narrate_failed", error=str(exc)[:160])
        if base.numeric is not None and plan is not None:
            base.numeric = {**dict(base.numeric), "plan": plan.raw}
        return base

    def _try_structured_answer(
        self,
        question: str,
        retrieval: RetrievalResult,
        perm: PermContext,
        *,
        precomputed: Any | None = None,
    ) -> AnswerResult | None:
        """受限观测表聚合/查找；无可见分片或无命中时返回 ``None`` 以降级。"""
        prefer_docs = sorted(
            {
                int(c.doc_id)
                for c in retrieval.chunks
                if getattr(c, "doc_id", None) is not None
            }
        )
        if precomputed is not None:
            hit = precomputed
        else:
            with self.db.sync_connect() as conn:
                hit = try_structured_query(
                    conn, question, perm, prefer_doc_ids=prefer_docs or None
                )
        if hit is None:
            return None
        if hit.is_na and hit.reason in {
            "no_rows",
            "not_found",
            "no_entity",
            "underspecified",
            "ambiguous",
        }:
            # 降级：让 numeric/prose 再试（underspecified=缺实体/指标的裸合计，禁止扫库）
            return None
        if hit.is_na and hit.reason == "no_visible_shard":
            return AnswerResult(
                answer="当前权限下没有可访问的资料。",
                citations=[],
                retrieval=retrieval,
                model="structured_query",
                refused=True,
                refusal_reason="no_visible_shard",
                mode_used=MODE_STRUCTURED,
                intent="structured",
                numeric=hit.as_dict(),
            )
        if hit.is_na and hit.reason == "yoy_column_missing":
            return AnswerResult(
                answer="资料中没有同比/环比列，无法计算，已按规则返回 N/A（禁止推算）。",
                citations=[],
                retrieval=retrieval,
                model="structured_query",
                refused=False,
                mode_used=MODE_STRUCTURED,
                intent="structured",
                numeric=hit.as_dict(),
            )
        # 有数值/查找结果
        if hit.op == "filter":
            answer_text = f"共 {hit.value} 条：{hit.surface}"
        elif hit.op in {"lookup", "extract", "compare", "diff"}:
            source = (hit.extras or {}).get("source")
            if source == "table_list_all":
                list_intent = TableListAllIntent(
                    filter_value=str((hit.extras or {}).get("filter_value") or ""),
                    column=str(list((hit.extras or {}).get("columns") or [""])[0]),
                    filter_field=str((hit.extras or {}).get("filter_field") or ""),
                )
                answer_text = format_table_list_all_answer(list_intent, hit)
            elif source == "shop_unit_ledger":
                from ekbs.retrieval.structured_query import format_shop_ledger_answer

                answer_text = format_shop_ledger_answer(question, hit)
            elif hit.detail:
                from ekbs.retrieval.structured_query import format_structured_detail_answer

                answer_text = format_structured_detail_answer(question, hit)
            else:
                answer_text = str(hit.surface)
        elif hit.op == "count":
            answer_text = f"{hit.surface} 笔"
        elif hit.op == "printed_total":
            if (hit.extras or {}).get("yoy_copied"):
                kind = (hit.extras or {}).get("yoy_kind") or "同比"
                answer_text = f"{hit.surface}（表内印刷{kind}列）"
            else:
                period = hit.period or ""
                suffix = f"，{period}" if period else ""
                answer_text = f"{hit.surface}（表内印刷合计{suffix}）"
        else:
            answer_text = str(hit.surface)
        answer_text, citations, cite_chunks = self._bind_structured_provenance(
            answer_text, hit, retrieval, perm
        )
        return AnswerResult(
            answer=answer_text,
            citations=citations,
            retrieval=retrieval,
            model="structured_query",
            refused=False,
            mode_used=MODE_STRUCTURED,
            intent="structured",
            context_chunks=cite_chunks[:8],
            context_chunk_ids=[c.chunk_id for c in cite_chunks[:8]],
            numeric=hit.as_dict(),
        )

    def _evidence_chunks_for_hit(
        self, hit: Any, retrieval: RetrievalResult
    ) -> list[RetrievedChunk]:
        """按 hit.chunk_ids 顺序取依据块；无 id 时退回同 doc 精排块（仍非瞎挂前 3）。"""
        by_id = {c.chunk_id: c for c in retrieval.chunks}
        ordered: list[RetrievedChunk] = []
        seen: set[int] = set()
        for cid in hit.chunk_ids or ():
            chunk = by_id.get(int(cid))
            if chunk is not None and chunk.chunk_id not in seen:
                ordered.append(chunk)
                seen.add(chunk.chunk_id)
        if ordered:
            return ordered[:8]
        doc_ids = {int(d) for d in (hit.doc_ids or ())}
        if not doc_ids:
            return []
        for chunk in retrieval.chunks:
            if int(chunk.doc_id) in doc_ids and chunk.chunk_id not in seen:
                ordered.append(chunk)
                seen.add(chunk.chunk_id)
            if len(ordered) >= 8:
                break
        return ordered

    def _bind_structured_provenance(
        self,
        answer_text: str,
        hit: Any,
        retrieval: RetrievalResult,
        perm: PermContext,
    ) -> tuple[str, list[Citation], list[RetrievedChunk]]:
        """提取→挂来源块；运算→挂依据集 + 标明模块 op（不假装单块印刷）。"""
        evidence = self._evidence_chunks_for_hit(hit, retrieval)
        kind = str(getattr(hit, "provenance_kind", "") or "extract")
        if not evidence:
            # 有运算结果但无块可挂：仍返答案，numeric.provenance 保留 doc/rows
            return answer_text, [], []
        marks = "".join(f"[{i}]" for i in range(1, len(evidence) + 1))
        rows = int(getattr(hit, "rows_touched", 0) or len(evidence))
        op = str(getattr(hit, "op", "") or "")
        if kind == "aggregate":
            labeled = (
                f"{answer_text.rstrip()}"
                f"（模块{op or '计算'}，依据 {rows} 条输入）{marks}"
            )
        else:
            labeled = f"{answer_text.rstrip()}{marks}"
        citations = self._post_check_citations(
            labeled,
            evidence,
            perm,
            indices=list(range(1, len(evidence) + 1)),
        )
        return labeled, citations, evidence

    def _answer_from_rank(
        self,
        question: str,
        retrieval: RetrievalResult,
        perm: PermContext,
        rank: Any,
    ) -> AnswerResult:
        """受限排序答题：服务端 max/min/rank，答案引用可解析 tidy 叶子。

        与 numeric「只抄不算」并存：比较类不走 LLM 计算；引用编号写入答案文本，
        再经 ``_post_check_citations`` 走同一套 ACL/页码校验。
        """
        from ekbs.retrieval.table_rank import RankAnswer

        assert isinstance(rank, RankAnswer)
        chunks_by_id = {c.chunk_id: c for c in retrieval.chunks}
        ordered: list[RetrievedChunk] = []
        for cid in rank.cite_chunk_ids:
            chunk = chunks_by_id.get(cid)
            if chunk is not None and chunk not in ordered:
                ordered.append(chunk)
        # 其余同行也进上下文（审计可见），但引用优先冠军/亚军
        for chunk in retrieval.chunks:
            if chunk not in ordered:
                ordered.append(chunk)
        # 答案里标 [1]..[n] 对应 cite_chunk_ids 顺序
        cite_marks = " ".join(f"[{i}]" for i in range(1, len(rank.cite_chunk_ids) + 1))
        answer_text = f"{rank.answer} {cite_marks}".strip()
        citations = self._post_check_citations(
            answer_text,
            ordered[: max(len(rank.cite_chunk_ids), 1)],
            perm,
            indices=list(range(1, len(rank.cite_chunk_ids) + 1)),
        )
        return AnswerResult(
            answer=answer_text,
            citations=citations,
            retrieval=retrieval,
            model="table_rank",
            refused=False,
            mode_used=MODE_TABLE_RANK,
            intent="compare",
            context_chunks=ordered[: PEER_EXPAND_MAX_LEAVES],
            context_chunk_ids=[c.chunk_id for c in ordered[:PEER_EXPAND_MAX_LEAVES]],
            numeric={
                "value": rank.winner_value,
                "unit": "",
                "indicator": rank.metric,
                "scope": f"{rank.year}年{rank.month}月",
                "surface": rank.winner_surface,
                "entity": rank.winner_entity,
                "op": rank.op,
                "verified": True,
            },
        )

    async def _answer_numeric(
        self, question: str, retrieval: RetrievalResult, perm: PermContext
    ) -> AnswerResult:
        """**取数模式**：类型锁死 + 抄写校验（口径同课程 19，见 :mod:`ekbs.retrieval.numeric`）。

        与业务问答（:meth:`generate`）的三处**刻意差异**：

        1. 用**独立提示词** `NUMERIC_SYSTEM_PROMPT` —— 全局 `SYSTEM_PROMPT` 一个字不动，
           否则"宁可 N/A 也不解释"的铁律会污染业务问答；
        2. **不跑自由文本的忠实度校验** `assess_faithfulness`：那是"事后拿规则对账"，
           对结构化取数值不适用；取而代之的是**更强的抄写校验**（值必须逐字来自它引用的
           原文片段）。两者互斥但不等价 —— 后者是结构验证，强度更高；
        3. 拒答语义与业务问答**完全一致**：`refused=True` + `citations=[]`
           （课程防线 7 与我们既有的"拒答必清引用"是同一条，不新增状态）。
        """
        chunks = self._prose_chunks_for_prompt(retrieval.chunks)
        model_ident = self.providers.llm.ref.ident
        if not chunks:
            return AnswerResult(
                answer="未找到可靠依据。",
                citations=[],
                retrieval=retrieval,
                model=model_ident,
                refused=True,
                refusal_reason=retrieval.refusal_reason or REFUSE_EMPTY_ANSWER,
            )

        chunks, _numeric_history, _numeric_budget = self._fit_prompt(
            chunks, (), question,
            system_tokens=count_tokens(build_numeric_prompt("")),
        )
        if _numeric_budget["dropped_chunks"] or _numeric_budget["truncated"]:
            log.warning("prompt_budget_trimmed_numeric", **_numeric_budget)
        # 与 generate() 同口径：裁剪后的 chunks 就是 prompt 里 [1]..[N] 的上下文
        numeric_prompt_chunks = list(chunks)
        context_kw = {
            "context_chunks": numeric_prompt_chunks,
            "context_chunk_ids": [chunk.chunk_id for chunk in numeric_prompt_chunks],
        }
        messages = [
            {
                "role": "system",
                "content": build_numeric_prompt(self.build_context(chunks)),
            },
            {"role": "user", "content": question},
        ]
        started = time.perf_counter()
        # JSON 模式：让服务端约束输出形态（课程防线 2/5 的做法）。取数模式**只在**这里用它，
        # 业务问答不带该字段 —— 请求体逐字不变。
        response_format = {"type": "json_object"}
        try:
            llm_result = await self.providers.llm.generate(
                messages, response_format=response_format
            )
        except ModelUnavailable as exc:
            log.error("numeric_llm_failed", error=str(exc))
            return AnswerResult(
                answer="生成服务暂时不可用，请稍后重试。",
                citations=[],
                retrieval=retrieval,
                model=model_ident,
                refused=True,
                refusal_reason="llm_unavailable",
                **context_kw,
            )
        numeric = parse_numeric_payload(llm_result.text)
        if numeric.parse_error:
            # 一次修复重试（课程防线 5 的"二次重解析"）：**只修格式，不重新取数**。
            # 只在"格式失败"时触发 —— 模型按规则返回 N/A 时不重试（重试无意义且多烧一次调用）。
            log.warning("numeric_parse_retry", model=llm_result.model, detail=numeric.reason)
            retry_messages = [
                *messages,
                {
                    "role": "user",
                    "content": "上次的输出不是合法 JSON。只输出一个 JSON 对象，不要任何其它文字或代码块。",
                },
            ]
            try:
                retry_result = await self.providers.llm.generate(
                    retry_messages, response_format=response_format
                )
            except ModelUnavailable as exc:
                log.warning("numeric_parse_retry_failed", error=str(exc)[:120])
            else:
                retried = parse_numeric_payload(retry_result.text)
                if not retried.parse_error:
                    llm_result = retry_result
                    numeric = retried
        elapsed_ms = int((time.perf_counter() - started) * 1000)

        def _refuse(
            reason: str, detail: dict[str, Any], *, answer_text: str = "未找到可靠依据。"
        ) -> AnswerResult:
            """取数失败一律走这里：**答案与引用同时清空**，不留"有答案没出处"的中间态。"""
            self.gate.record_security_event(
                "numeric_refused",
                user_id=perm.user_id,
                severity="low",
                detail={"reason": reason, "model": llm_result.model, **detail},
            )
            return AnswerResult(
                answer=answer_text,
                citations=[],
                retrieval=retrieval,
                model=llm_result.model,
                refused=True,
                refusal_reason=reason,
                numeric=numeric.as_dict(),
                total_ms=elapsed_ms,
                prompt_tokens=llm_result.prompt_tokens,
                completion_tokens=llm_result.completion_tokens,
                **context_kw,
            )

        if numeric.is_na:
            # 格式失败（重试也没修好）与"资料没有该指标"共用拒答，但 reason 里如实区分
            return _refuse("numeric_na", {"why": numeric.reason[:120], "parse_error": numeric.parse_error})

        verified, cite_index = verify_copied(numeric, chunks)
        if not verified:
            # 值不在它引用的片段里 → 要么是编的、要么是算出来的（课程两条铁律都不许）
            return _refuse(
                "numeric_unverified",
                {"value": numeric.value, "quote": numeric.quote[:60]},
            )

        # 口径（年份/期间/表名）必须也能从引用的分块里逐字核到 —— 编出来的口径
        # 等于"答非所问还显得权威"，比错的数字更难被发现（README §四 第 79 条）
        if not verify_scope(numeric, chunks, cite_index):
            return _refuse(
                "numeric_invalid_scope",
                {"scope": numeric.scope[:40], "quote": numeric.quote[:60]},
            )

        numeric.verified = True
        numeric.cite_index = cite_index
        # P1：同标签多口径且问题未钉死年份/表名 → 拒答并反问（消掉「同一问两个真数」）
        alternatives = find_scope_alternatives(
            chunks, quote=numeric.quote, value=numeric.value
        )
        if alternatives and not question_pins_scope(question, numeric.scope):
            numeric.alternatives = alternatives
            clarify = format_scope_clarify_reply(numeric, alternatives)
            return _refuse(
                "numeric_scope_ambiguous",
                {"alternatives": len(alternatives)},
                answer_text=clarify,
            )

        answer_text, _leaked = self._apply_output_guard(
            format_numeric_user_reply(numeric, cite_index), perm
        )
        # 复用既有引用路径：ACL 二次确认 + 页码区间校验，与业务问答同一套（不另写一份）
        citations = self._post_check_citations(answer_text, chunks, perm)
        return AnswerResult(
            answer=answer_text,
            citations=citations,
            retrieval=retrieval,
            model=llm_result.model,
            numeric=numeric.as_dict(),
            # 取数模式的"忠实度"由抄写校验承担：显式写清口径，
            # 免得调试台按业务问答的面板显示成"未通过"（那是另一套判据）
            faithfulness={
                "ok": True,
                "reason": "numeric_copy_verified",
                "cited_indices": [cite_index] if cite_index else [],
                "claims": [],
                "unsupported": [],
            },
            total_ms=elapsed_ms,
            prompt_tokens=llm_result.prompt_tokens,
            completion_tokens=llm_result.completion_tokens,
            **context_kw,
        )

    def _retrieval_only_answer(
        self, question: str, retrieval: RetrievalResult, perm: PermContext
    ) -> AnswerResult:
        """纯检索答复（不调用 LLM）：只列出检索到的资料与可溯源的引用。"""
        chunks = retrieval.chunks
        if not chunks:
            return AnswerResult(
                answer="未找到可靠依据。", citations=[], retrieval=retrieval,
                model="retrieval-only", refused=True,
                refusal_reason=retrieval.refusal_reason or REFUSE_EMPTY_ANSWER,
            )
        lines = ["（内容安全策略：本次仅返回检索到的资料，未启用生成）"]
        for index, chunk in enumerate(chunks, start=1):
            page = f"第 {chunk.page_from} 页 " if chunk.page_from else ""
            lines.append(f"[{index}] {chunk.doc_title} {page}{chunk.heading_path}".strip())
        answer = "\n".join(lines)
        citations = self._post_check_citations(answer, chunks, perm)
        return AnswerResult(
            answer=answer, citations=citations, retrieval=retrieval,
            model="retrieval-only", refused=False,
            degraded=["generation_skipped_by_content_guard"],
            # 不调 LLM 时「模型上下文」就是这份证据列表（接口对外仍是同一契约）
            context_chunks=list(chunks),
            context_chunk_ids=[chunk.chunk_id for chunk in chunks],
        )

    def _apply_output_guard(
        self, answer: str, perm: PermContext
    ) -> tuple[str, list[str]]:
        """L4：答案里出现当前用户**看不到**的文档名 → 替换为「内容受保护」。"""
        if self.content_guard is None or not answer:
            return answer, []
        titles = self.gate.unauthorized_titles(perm)
        decision = self.content_guard.check_output(answer, unauthorized_titles=titles)
        if decision.action != "allow":
            self.gate.record_security_event(
                "output_title_leak",
                user_id=perm.user_id,
                severity="high",
                detail={"titles": decision.hits[:5], "reason": decision.reason},
            )
            return decision.text, list(decision.hits)
        return answer, []

    @staticmethod
    def _drop_hallucinated(answer: str, chunk_count: int) -> tuple[str, list[int]]:
        """引用编号不存在于 ``citation_map`` → 幻觉引用：剔除标记并留痕（`00` §2.2）。"""
        bad: list[int] = []
        for match in _CITATION_RE.finditer(answer or ""):
            index = int(match.group(1))
            if index < 1 or index > chunk_count:
                bad.append(index)
        if not bad:
            return answer, []
        cleaned = answer
        for index in sorted(set(bad)):
            cleaned = cleaned.replace(f"[{index}]", "")
        return cleaned, sorted(set(bad))

    def _post_check_citations(
        self,
        answer: str,
        chunks: Sequence[RetrievedChunk],
        perm: PermContext,
        *,
        indices: Sequence[int] | None = None,
    ) -> list[Citation]:
        """引用后置校验（`00` §2.2、`docs/spec/10` §8）：编号存在 + ACL 二次确认 + 页码区间。

        **P0**：答案里没有 ``[n]`` 时返回空列表 —— 禁止「没标出处却挂上全部候选」的假溯源。
        ``indices``：显式指定引用编号（1 基）。默认从答案里的 ``[n]`` 解析；
        「漏标但全部 claim 都被支撑」时由 :func:`supporting_chunk_indices` 反查补上。
        """
        if not answer.strip():
            return []
        cited_indices = (
            {int(i) for i in indices}
            if indices is not None
            else {int(m.group(1)) for m in _CITATION_RE.finditer(answer)}
        )
        if not cited_indices:
            return []
        allowed, dropped = self.gate.filter_chunks(
            perm, [(c.chunk_id, c.doc_id) for c in chunks]
        )
        allowed_ids = {chunk_id for chunk_id, _ in allowed}
        revoked = {chunk_id for chunk_id, _ in dropped}

        citations: list[Citation] = []
        for index, chunk in enumerate(chunks, start=1):
            if index not in cited_indices:
                continue
            if chunk.chunk_id in revoked:
                # 长对话期间权限被回收：删引用标记 + 记审计（03 §5.5）
                self.gate.record_security_event(
                    "citation_acl_revoked",
                    user_id=perm.user_id,
                    severity="high",
                    detail={"chunk_id": chunk.chunk_id, "doc_id": chunk.doc_id},
                )
                continue
            page_check = "pass"
            if chunk.page_from is not None and chunk.page_to is not None:
                page_check = "pass" if int(chunk.page_from) <= int(chunk.page_to) else "out_of_range"
            citations.append(
                Citation(
                    cite_index=index,
                    chunk_id=chunk.chunk_id,
                    doc_id=chunk.doc_id,
                    doc_title=chunk.doc_title,
                    doc_version=chunk.doc_version,
                    heading_path=chunk.heading_path,
                    page_from=chunk.page_from,
                    page_to=chunk.page_to,
                    rerank_score=chunk.rerank_score,
                    acl_result="pass" if chunk.chunk_id in allowed_ids else "revoked",
                    page_check=page_check,
                    figure_id=chunk.figure_id,
                    image_path=chunk.image_path,
                    # 上下文块（父块/整表）被引用时，审计要能追到真正的精排来源；
                    # 未扩展的块这里就是 None（它自己就是精排候选）。
                    # getattr 兼容测试/降级路径里没有这个字段的轻量 chunk 对象。
                    source_chunk_id=getattr(chunk, "expanded_from", None),
                )
            )
        return citations

    @staticmethod
    def _norm_question_for_repeat(text: Any) -> str:
        return re.sub(r"\s+|[，。；：,.;:!?！？]", "", str(text or ""))

    @classmethod
    def _history_has_question(
        cls, messages: Sequence[dict[str, Any]], question: str
    ) -> bool:
        target = cls._norm_question_for_repeat(question)
        if not target:
            return False
        return any(
            str(item.get("role")) == "user"
            and cls._norm_question_for_repeat(item.get("content")) == target
            for item in messages
        )

    @classmethod
    def _drop_repeated_question_history(
        cls, messages: list[dict[str, Any]], question: str
    ) -> list[dict[str, Any]]:
        """同一问题重复问时，丢掉历史里该问题的旧问答，避免旧回答把模型带偏。"""
        target = cls._norm_question_for_repeat(question)
        if not target:
            return messages
        for i in range(len(messages) - 1, -1, -1):
            item = messages[i]
            if str(item.get("role")) == "user" and cls._norm_question_for_repeat(
                item.get("content")
            ) == target:
                return messages[:i]
        return messages

    async def answer(  # noqa: C901
        self,
        question: str,
        perm: PermContext,
        *,
        history: Sequence[dict[str, str]] = (),
        conversation_id: str | None = None,
        use_cache: bool = True,
        allow_generation: bool = True,
        overrides: RetrievalOverrides | None = None,
        collect_debug: bool = False,
        mode: str = MODE_AUTO,
        fresh_on_repeat: bool = False,
        token_callback: Callable[[str], None] | None = None,
        progress_callback: Callable[[str, str], None] | None = None,
    ) -> AnswerResult:
        """检索 + 生成的一条龙（供 API 与钉钉适配器调用）。

        ``allow_generation=False``：内容安全闸门判定为「疑似提示词注入」时的降级路径 ——
        **仍然做检索并返回可溯源引用，但不调用 LLM**（`04` §6.4 的 L3 层）。


        多轮时：先把会话历史取出来（``ekbs_session_ctx``，键含用户维度）→ **查询改写**
        → 用改写后的查询检索 → 生成（历史只用于改写，不进生成 prompt）→ 把本轮写回上下文。
        每轮都重新加载 ``PermContext`` 由调用方负责（`03` §6.1 V5）。

        ``mode``：``auto``（默认，按意图 + ``qa.auto_numeric`` 路由）|
        ``prose`` / ``numeric``（显式覆盖，管理台用）。

        ``overrides`` / ``collect_debug``：检索调试台用；正式问答保持默认即可。
        """
        wall_started = time.perf_counter()

        def _progress(phase: str, message: str) -> None:
            if progress_callback is not None:
                progress_callback(phase, message)

        _progress("understanding", "正在理解问题…")
        # ① 会话历史：调用方显式给了就用给的，否则按 (conversation_id, 用户) 取
        messages = list(history)
        session_ms = 0.0
        if not messages and self.sessions is not None and conversation_id:
            session_started = time.perf_counter()
            messages = await asyncio.to_thread(
                self.sessions.load, conversation_id, perm.dingtalk_userid
            )
            session_ms = _ms(session_started)
        # 重复问题：钉钉等长会话入口可要求不让该问题的旧回答参与本轮生成
        # （修复后重问/换模式场景）；默认保留历史，以兼容“同一会话追问”的缓存契约。
        # 重问时还必须跳过答案缓存，否则修数后钉钉仍吐旧错答（管理台 use_cache=false 无此问题）。
        bypass_answer_cache = False
        if fresh_on_repeat:
            bypass_answer_cache = self._history_has_question(messages, question)
            messages = self._drop_repeated_question_history(messages, question)

        # ② 查询改写（00 §2.1 的第一步）；改写后的查询才是检索输入
        caller = self._entry_caller(perm)
        rewrite_started = time.perf_counter()
        rewrite = await self._rewrite(
            question, messages, collect_debug=collect_debug, caller=caller
        )
        rewrite_ms = _ms(rewrite_started)
        from ekbs.session import entry_should_talk

        if entry_should_talk(str(getattr(rewrite, "strategy", "") or "")):
            return await self._answer_entry_chat(
                question,
                messages,
                perm,
                conversation_id,
                rewrite,
                caller=caller,
                rewrite_ms=rewrite_ms,
                wall_started=wall_started,
                session_ms=session_ms,
                collect_debug=collect_debug,
            )
        intent = str(getattr(rewrite, "intent", "factual") or "factual")
        auto_numeric = bool((getattr(self.settings, "qa", None) or {}).get("auto_numeric", True))
        mode_used = resolve_answer_mode(mode, intent, auto_numeric=auto_numeric)
        # 生成必须用改写后问句：检索已按 rewritten 取块，若仍把「新东方1-3月」原句送给模型，
        # 会丢掉会话补全的年份（实测改写=2025年…，答案却抄了2026「最近一年」）。
        gen_question = str(getattr(rewrite, "rewritten", "") or "").strip() or question
        table_list_all_intent = parse_table_list_all_intent(gen_question)
        # ②.5 多意图拆分（P0）：一次问多个问题时拆成子问。
        # 单问（默认）→ sub_questions 只有 1 个，下面走与原实现完全一致的链路。
        sub_questions: list[SubQuestion] = self.intent_splitter.split(question)
        multi_intent = len(sub_questions) > 1
        numeric_overridden = False
        if multi_intent and mode_used == MODE_NUMERIC:
            # 多子问合并回答属 prose 语义；取数模式是单问题语义。覆盖必须留痕，便于排障。
            numeric_overridden = True
            mode_used = MODE_PROSE
        # 缓存键用「路由候选 mode」：比较意图与 prose 答案形态不同，必须分键，
        # 否则 rank 成功后会写进 prose 键，显式 prose 请求会串到约束答案。
        # 不按合计意图分 structured 键：答案链路禁止预 LLM 聚合。
        cache_mode = mode_used
        if mode_used == MODE_PROSE and is_compare_rank_intent(question):
            cache_mode = MODE_TABLE_RANK
        if table_list_all_intent is not None or (
            bool(getattr(self.settings.retrieval, "structured_answer_enabled", False))
            and is_structured_query_intent(question)
        ):
            # 与 rank 同理：结构化出数与 prose 形态不同，必须分键
            cache_mode = MODE_STRUCTURED
        sub_key = (
            "|subq=" + "|".join(sq.text for sq in sub_questions) if multi_intent else ""
        )
        # 会话历史**只**服务于查询改写（帮向量/嵌入模型判定意图），绝不进生成 prompt：
        # 生成只吃「改写后查询召回的 chunks + 用户原问题」，钉钉与 UI 用同一份 prompt。
        cached = None
        # 答案缓存键以**改写后的查询**分区：历史只影响改写，追问/指代的上下文已经被
        # 并进 `rewrite.rewritten`，所以不同上下文自然落到不同键（C2 的同类问题）。
        # 键还要含**检索配置版本**：只按 (权限指纹, 问题) 建键时，改了 min_score /
        # 换精排模型 / 开关 rerank 之后，旧答案会继续被服务到 TTL 到期。
        # 实测踩到：阈值从 0.30 改到 0.60 后，同一个问题仍在 3ms 内返回旧语义的
        # `refused=false + 5 条引用 + 答案「未找到可靠依据」`。
        cache_key = CacheStore.answer_key(
            perm.fingerprint,
            f"{rewrite.rewritten}{sub_key}|gen={int(allow_generation)}"
            # 模式必须进键：取数/排名/结构化/散文答案形态完全不同。
            f"|mode={cache_mode}|rc={self.retrieval_cache_revision()}|idx={self.index_cache_revision()}",
        )
        if use_cache and not collect_debug and not bypass_answer_cache:
            cached = await self.cache.get(cache_key)
        if cached:
            _progress("cache", "已命中缓存，正在整理回答…")
            result = self._answer_from_cache(cached, rewrite, mode_used, intent)
            # 旧缓存常无 available_figures；规则升级后须按当前块重算，否则钉钉无张数提示
            self._refresh_cached_figure_inventory(result, perm, question=question)
            self._stamp_pipeline_timings(
                result,
                rewrite_ms=rewrite_ms,
                wall_started=wall_started,
                session_ms=session_ms,
                rewrite=rewrite,
            )
            if collect_debug:
                from ekbs.session import rewrite_debug_payload

                result.query_rewrite_debug = rewrite_debug_payload(rewrite, self.rewriter)
            # 命中缓存也要记这一轮上下文：否则多轮追问会丢掉这一轮（实测踩到）
            await self._remember_turn(conversation_id, perm, question, result)
            return result

        _progress("retrieving", "正在检索企业知识库…")
        retrieval, intent_hits, per_sub, sub_rewrite_ms = await self._retrieve_for_answer(
            rewrite=rewrite,
            sub_questions=sub_questions,
            multi_intent=multi_intent,
            messages=messages,
            perm=perm,
            overrides=overrides,
            collect_debug=collect_debug,
            caller=caller,
        )
        if allow_generation:
            _progress("generating", "正在生成回答…")
        # 自动取数旁路仅电子表格；显式 mode=numeric（管理台/单测）仍走取数路径。
        explicit_numeric = str(mode or "").strip().lower() == MODE_NUMERIC
        if (
            mode_used == MODE_NUMERIC
            and not explicit_numeric
            and not self._retrieval_has_spreadsheet(retrieval)
        ):
            mode_used = MODE_PROSE
            if "numeric_requires_spreadsheet" not in retrieval.degraded:
                retrieval.degraded.append("numeric_requires_spreadsheet")
        # table_rank → 完整表格枚举 → structured_plan（观测表白名单）→ numeric → prose。
        # 合计/取数由引擎算，LLM 只规划指令与表述（用户拍板 1A）。
        rank_hit = (
            try_constrained_rank(question, retrieval.chunks)
            if allow_generation and is_compare_rank_intent(question)
            else None
        )
        structured_result: AnswerResult | None = None
        table_list_result: AnswerResult | None = None
        shop_ledger_result: AnswerResult | None = None
        from ekbs.retrieval.structured_query import shop_unit_lookup_intent

        if allow_generation and rank_hit is None and table_list_all_intent is not None:
            table_list_result = self._answer_table_list_all(
                gen_question, retrieval, perm, table_list_all_intent
            )
        if (
            allow_generation
            and rank_hit is None
            and table_list_result is None
            and shop_unit_lookup_intent(gen_question)
        ):
            prefer_docs = sorted(
                {
                    int(c.doc_id)
                    for c in retrieval.chunks
                    if getattr(c, "doc_id", None) is not None
                }
            )
            with self.db.sync_connect() as conn:
                shop_hit = try_structured_query(
                    conn,
                    gen_question,
                    perm,
                    prefer_doc_ids=prefer_docs or None,
                )
            if shop_hit is not None and not shop_hit.is_na:
                shop_ledger_result = self._try_structured_answer(
                    gen_question, retrieval, perm, precomputed=shop_hit
                )
        if (
            allow_generation
            and rank_hit is None
            and table_list_result is None
            and shop_ledger_result is None
            and self._should_try_structured_plan(gen_question, retrieval, mode_used)
        ):
            structured_result = await self._answer_structured_planned(
                gen_question, retrieval, perm
            )
        if allow_generation and rank_hit is not None:
            result = self._answer_from_rank(question, retrieval, perm, rank_hit)
            mode_used = MODE_TABLE_RANK
        elif allow_generation and table_list_result is not None:
            result = table_list_result
            mode_used = MODE_STRUCTURED
        elif allow_generation and shop_ledger_result is not None:
            result = shop_ledger_result
            mode_used = MODE_STRUCTURED
        elif allow_generation and structured_result is not None:
            result = structured_result
            mode_used = MODE_STRUCTURED
        elif allow_generation and mode_used == MODE_NUMERIC:
            result = await self._answer_numeric(gen_question, retrieval, perm)
        elif allow_generation and multi_intent and per_sub:
            result = await self._answer_multi_intent(sub_questions, per_sub, retrieval, perm)
        elif allow_generation:
            result = await self.generate(
                gen_question, retrieval, perm,
                token_callback=token_callback, collect_debug=collect_debug,
            )
        else:
            result = self._retrieval_only_answer(gen_question, retrieval, perm)
        self._annotate_result(
            result,
            rewrite,
            sub_questions,
            multi_intent,
            intent_hits,
            retrieval,
            mode_used=mode_used,
            intent=intent,
            numeric_overridden=numeric_overridden,
        )
        # 核对域 = LLM 正文：先门禁，再拼代码侧发图尾注（尾注不进 claim / 数字门禁）。
        result = self._normalize_answer_tables(result)
        pre_gate: dict[str, Any] | None = None
        if collect_debug:
            from dataclasses import asdict

            pre_gate = {
                "answer": result.answer or "",
                "faithfulness": dict(result.faithfulness or {}),
                "citations": [asdict(c) for c in (result.citations or [])],
            }
        gate_started = time.perf_counter()
        result = self._enforce_number_evidence(result, retrieval)
        result = self._enforce_text_evidence(result, retrieval)
        output_gate_ms = _ms(gate_started)
        if pre_gate is not None:
            post = (result.answer or "").strip()
            pre = (pre_gate["answer"] or "").strip()
            gate_refuse = result.refused and result.refusal_reason in {
                "answer_text_evidence_missing",
                "answer_number_evidence_missing",
            }
            if gate_refuse or post != pre:
                result.answer_before_gates = pre_gate["answer"]
                dbg = dict(result.output_gate_debug or {})
                if not result.faithfulness and pre_gate.get("faithfulness"):
                    dbg.setdefault("faithfulness_before_gates", pre_gate["faithfulness"])
                if not result.citations and pre_gate.get("citations"):
                    dbg.setdefault("citations_before_gates", pre_gate["citations"])
                result.output_gate_debug = dbg
        self._apply_figure_adjustments(
            result, retrieval, intent=intent, question=question, perm=perm
        )
        self._stamp_pipeline_timings(
            result,
            rewrite_ms=rewrite_ms,
            wall_started=wall_started,
            session_ms=session_ms,
            output_gate_ms=output_gate_ms,
            sub_rewrite_ms=sub_rewrite_ms,
            rewrite=rewrite,
        )

        # ③ 写回上下文（群聊按用户隔离，见 session.py 的说明）
        await self._remember_turn(conversation_id, perm, question, result)

        if collect_debug:
            from ekbs.session import rewrite_debug_payload

            result.query_rewrite_debug = rewrite_debug_payload(rewrite, self.rewriter)
        if use_cache and not collect_debug and result.answer and not result.refused:
            await self.cache.set(
                cache_key,
                self._answer_cache_payload(result, mode_used, intent),
                ttl=self.settings.retrieval.cache.answer_ttl,
            )
        return result

    @staticmethod
    def _stamp_pipeline_timings(
        result: AnswerResult,
        *,
        rewrite_ms: float,
        wall_started: float,
        session_ms: float = 0.0,
        output_gate_ms: float = 0.0,
        sub_rewrite_ms: float = 0.0,
        rewrite: Any | None = None,
    ) -> None:
        """汇总「提问 → 出答案」各跳耗时，供管理台全过程监控。"""
        retrieve = dict(getattr(result.retrieval, "timings_ms", None) or {})
        rewrite_detail = dict(getattr(rewrite, "timings_ms", None) or {})
        wall_ms = _ms(wall_started)
        result.pipeline_timings_ms = {
            "session": float(session_ms),
            "rewrite": float(rewrite_ms + sub_rewrite_ms),
            # 流水线改写记在 rewrite_pipeline；旧键 rewrite_context_llm 仍兼容。
            "rewrite_context_llm": float(
                rewrite_detail.get("rewrite_context_llm", 0)
                or rewrite_detail.get("rewrite_pipeline", 0)
                or 0
            ),
            "rewrite_polish": float(rewrite_detail.get("rewrite_polish", 0) or 0),
            "query_expand": float(rewrite_detail.get("query_expand", 0) or 0),
            "embed": float(retrieve.get("embed") or 0),
            "recall": float(retrieve.get("recall") or 0),
            "rerank": float(retrieve.get("rerank") or 0),
            "expand": float(retrieve.get("expand") or 0),
            "retrieve_total": float(retrieve.get("total") or 0),
            # total_ms = 生成整段；ttft_ms = 首字（管理台可对照卡顿在首字还是续写）
            "generate": float(result.total_ms or 0),
            "ttft": float(result.ttft_ms or 0),
            "output_gate": float(output_gate_ms),
            "wall": float(wall_ms),
        }
        sent = list(getattr(rewrite, "sent_messages", None) or [])
        if sent:
            result.rewrite_prompt_messages = [
                {"role": str(item.get("role") or ""), "content": str(item.get("content") or "")}
                for item in sent
                if isinstance(item, dict)
            ]

    # ------------------------------------------------------------------
    # answer() 的后处理（缓存命中 / 结果标注 / 找图修正 / 缓存写回）
    # ------------------------------------------------------------------

    def _refresh_cached_figure_inventory(
        self,
        result: AnswerResult,
        perm: PermContext,
        *,
        question: str,
    ) -> None:
        """缓存命中路径：按 ``context_chunk_ids`` 重载块并重算可提取图清单。"""
        if result.refused:
            return
        chunk_ids = list(result.context_chunk_ids)
        if not chunk_ids:
            chunk_ids = [int(c.chunk_id) for c in result.citations if c.chunk_id]
        if not chunk_ids:
            return
        loaded = self.load_chunks(chunk_ids)
        if not loaded:
            return
        chunks = list(loaded.values())
        q = str(result.rewritten_query or question or "").strip()
        chunks = self._expand_bound_figures(chunks, perm, query=q)
        retrieval = RetrievalResult(
            query=q or question,
            chunks=chunks,
            refused=False,
            timings_ms={"embed": 0.0, "recall": 0.0, "rerank": 0.0, "expand": 0.0, "total": 0.0},
        )
        intent = str(result.intent or "factual")
        self._apply_figure_adjustments(
            result, retrieval, intent=intent, question=question, perm=perm
        )

    def _answer_from_cache(
        self, cached: dict[str, Any], rewrite: Any, mode_used: str, intent: str
    ) -> AnswerResult:
        """用答案缓存重建 ``AnswerResult``（缓存命中路径）。"""
        retrieval = RetrievalResult(
            query=rewrite.rewritten, chunks=[], refused=False,
            timings_ms={"embed": 0.0, "recall": 0.0, "rerank": 0.0, "expand": 0.0, "total": 0.0},
        )
        citations = [Citation(**item) for item in cached.get("citations", [])]
        return AnswerResult(
            answer=str(cached.get("answer", "")),
            citations=citations,
            retrieval=retrieval,
            model=str(cached.get("model", "")),
            rewritten_query=str(cached.get("rewritten_query") or rewrite.rewritten),
            history_used=rewrite.used_history,
            refused=bool(cached.get("refused", False)),
            refusal_reason=str(cached.get("refusal_reason", "")),
            numeric=cached.get("numeric"),
            mode_used=str(cached.get("mode_used") or mode_used),
            intent=str(cached.get("intent") or intent),
            available_figures=list(
                cached.get("available_figures")
                or cached.get("figure_attachments")
                or []
            ),
            figure_attachments=list(
                cached.get("available_figures")
                or cached.get("figure_attachments")
                or []
            ),
            sub_questions=list(cached.get("sub_questions") or []),
            coverage=dict(cached.get("coverage") or {}),
            # 缓存只存 id、不存块内容（payload 里没有正文）：这样「这次喂了哪些块」在
            # 缓存命中路径上依然可查；老缓存条目没有该键 → 空列表，不崩。
            context_chunk_ids=[int(cid) for cid in (cached.get("context_chunk_ids") or [])],
            degraded=["answer_cache_hit"],
        )

    def _normalize_answer_tables(self, result: AnswerResult) -> AnswerResult:
        """出口 Markdown 表：去单元格引用、空值统一、列内小数对齐。"""
        if result.refused or not (result.answer or "").strip():
            return result
        # 结构化/取数短答一般不是明细表；跳过避免改写 surface
        if result.mode_used in {MODE_NUMERIC, MODE_STRUCTURED, MODE_TABLE_RANK}:
            return result
        normalized = normalize_answer_markdown_tables(result.answer)
        if normalized != result.answer:
            result.answer = normalized
            if "answer_table_normalized" not in result.degraded:
                result.degraded.append("answer_table_normalized")
        return result

    def _enforce_number_evidence(self, result: AnswerResult, retrieval: RetrievalResult) -> AnswerResult:
        """输出门禁：答案里的数字必须能在检索内容中找到，禁止模型计算/编造。"""
        # 取数 / 排名 / 结构化聚合都是服务端约束输出，不走散文数字门禁
        if result.refused or result.mode_used in {
            MODE_NUMERIC,
            MODE_STRUCTURED,
            MODE_TABLE_RANK,
        }:
            return result
        missing = _number_evidence_gate(result.answer, retrieval.chunks)
        if not missing:
            return result
        log.warning(
            "answer_number_evidence_denied",
            model=result.model,
            missing=missing[:5],
        )
        gate_dbg = dict(getattr(result, "output_gate_debug", None) or {})
        gate_dbg["number"] = {"missing_tokens": list(missing)}
        return replace(
            result,
            answer="资料中没有可直接引用的数字依据，已停止输出计算/推断结果。",
            citations=[],
            retrieval=retrieval,
            refused=True,
            refusal_reason="answer_number_evidence_missing",
            degraded=["answer_number_evidence_missing"],
            truncated=False,
            faithfulness={},
            hallucinated_citations=[],
            output_gate_debug=gate_dbg,
        )

    def _enforce_text_evidence(self, result: AnswerResult, retrieval: RetrievalResult) -> AnswerResult:
        """输出门禁：散文按句核对文字是否能在资料中找到支撑；无支撑句删除，删太多则拒答。

        数字硬门禁之后执行。取数 / 结构化 / 表排名跳过（与数字门禁同集合）。
        """
        if result.refused or result.mode_used in {
            MODE_NUMERIC,
            MODE_STRUCTURED,
            MODE_TABLE_RANK,
        }:
            return result
        # 截断提示是代码追加的通道文案，不进文字门禁核对域（与发图尾注同理）。
        answer_for_gate = result.answer or ""
        truncation_suffix = ""
        trunc_notice = _prompt_text("answer.truncation_notice")
        if result.truncated and trunc_notice in answer_for_gate:
            cut = answer_for_gate.rfind(trunc_notice)
            if cut >= 0:
                truncation_suffix = answer_for_gate[cut:]
                answer_for_gate = answer_for_gate[:cut].rstrip()
        report = assess_text_evidence(answer_for_gate, retrieval.chunks)
        if not report.ok:
            log.warning(
                "answer_text_evidence_denied",
                model=result.model,
                strip_ratio=report.strip_ratio,
                stripped=len(report.stripped_sentences),
            )
            gate_dbg = dict(getattr(result, "output_gate_debug", None) or {})
            gate_dbg["text"] = report.as_dict()
            # 保留 sub_questions / rewritten_query 等元信息：门禁拒答不等于「没拆过多子问」。
            return replace(
                result,
                answer=TEXT_EVIDENCE_REFUSAL_ANSWER,
                citations=[],
                retrieval=retrieval,
                refused=True,
                refusal_reason=REFUSE_TEXT_EVIDENCE_MISSING,
                degraded=["answer_text_evidence_missing"],
                truncated=False,
                faithfulness={},
                hallucinated_citations=[],
                output_gate_debug=gate_dbg,
            )
        kept = report.kept_answer
        if truncation_suffix:
            kept = f"{kept.rstrip()}\n\n{truncation_suffix.lstrip()}" if kept.strip() else truncation_suffix
        if report.stripped_sentences:
            result.answer = kept
            tag = f"answer_text_evidence_stripped:{len(report.stripped_sentences)}"
            if tag not in result.degraded:
                result.degraded.append(tag)
            log.info(
                "answer_text_evidence_stripped",
                model=result.model,
                stripped=len(report.stripped_sentences),
                strip_ratio=report.strip_ratio,
            )
        elif truncation_suffix and result.answer != kept:
            result.answer = kept
        return result

    def _annotate_result(
        self,
        result: AnswerResult,
        rewrite: Any,
        sub_questions: Sequence[SubQuestion],
        multi_intent: bool,
        intent_hits: dict[int, set[int]],
        retrieval: RetrievalResult,
        *,
        mode_used: str,
        intent: str,
        numeric_overridden: bool,
    ) -> None:
        """把改写/意图/子问覆盖等元信息写回结果。"""
        result.rewritten_query = (
            " ; ".join(sq.rewritten for sq in sub_questions) if multi_intent else rewrite.rewritten
        )
        result.history_used = rewrite.used_history
        result.mode_used = mode_used
        result.intent = intent
        result.sub_questions = (
            [
                {"index": sq.index, "text": sq.text, "rewritten": sq.rewritten, "source": sq.source}
                for sq in sub_questions
            ]
            if multi_intent
            else []
        )
        result.coverage = (
            self._coverage(sub_questions, retrieval, intent_hits) if multi_intent else {}
        )
        if numeric_overridden:
            result.degraded.append("multi_intent_numeric_to_prose")

    @staticmethod
    def _prose_anchor_ids(prose: Sequence[RetrievedChunk]) -> set[int]:
        ids = {int(c.chunk_id) for c in prose}
        for c in prose:
            pid = int(c.parent_chunk_id or 0)
            if pid:
                ids.add(pid)
        return ids

    @staticmethod
    def _doc_page_hits(prose: Sequence[RetrievedChunk]) -> dict[int, set[int]]:
        hit_pages: dict[int, set[int]] = {}
        for c in prose:
            if c.page_from is None:
                continue
            lo = int(c.page_from)
            hi = int(c.page_to if c.page_to is not None else lo)
            hit_pages.setdefault(int(c.doc_id), set()).update(
                range(min(lo, hi), max(lo, hi) + 1)
            )
        return hit_pages

    @staticmethod
    def _retrieval_figure_in_scope(
        chunk: RetrievedChunk,
        *,
        anchor_ids: set[int],
        prose_docs: set[int],
        hit_pages: dict[int, set[int]],
    ) -> bool:
        parent_id = int(chunk.parent_chunk_id or 0)
        if parent_id and parent_id in anchor_ids:
            return True
        doc_id = int(chunk.doc_id or 0)
        if doc_id not in prose_docs or not hit_pages or chunk.page_from is None:
            return False
        page_lo = int(chunk.page_from)
        page_hi = int(chunk.page_to if chunk.page_to is not None else page_lo)
        doc_pages = hit_pages.get(doc_id)
        return bool(
            doc_pages and doc_pages & set(range(min(page_lo, page_hi), max(page_lo, page_hi) + 1))
        )

    def _scope_chunks_from_retrieval(
        self,
        prose: Sequence[RetrievedChunk],
        retrieval_chunks: Sequence[RetrievedChunk],
        citations: Sequence[Citation] | None = None,
    ) -> list[RetrievedChunk]:
        """无 DB 扩图时：只在 retrieval 袋内补与 context 块 parent/同页绑定的 figure。"""
        if not prose:
            return []
        anchor_ids = self._prose_anchor_ids(prose)
        prose_docs = {int(c.doc_id) for c in prose}
        hit_pages = self._doc_page_hits(prose)
        pool = list(prose)
        seen = {int(c.chunk_id) for c in pool}
        by_id = {int(c.chunk_id): c for c in prose}
        for c in retrieval_chunks:
            by_id[int(c.chunk_id)] = c
        for c in retrieval_chunks:
            cid = int(c.chunk_id)
            if cid in seen:
                continue
            is_fig = c.chunk_type == "figure" or bool(c.figure_id)
            if not is_fig:
                if cid in anchor_ids:
                    pool.append(c)
                    seen.add(cid)
                continue
            if self._retrieval_figure_in_scope(
                c,
                anchor_ids=anchor_ids,
                prose_docs=prose_docs,
                hit_pages=hit_pages,
            ):
                pool.append(c)
                seen.add(cid)
        inline_ids: set[str] = set()
        for cite in citations or []:
            if getattr(cite, "figure_id", None) or getattr(cite, "image_path", None):
                continue
            src = by_id.get(int(cite.chunk_id))
            if src is not None:
                inline_ids |= self._figure_ids_in_chunk_text(src.content)
        if inline_ids:
            for c in retrieval_chunks:
                fid = str(c.figure_id or "").strip()
                cid = int(c.chunk_id)
                if fid and fid in inline_ids and cid not in seen:
                    pool.append(c)
                    seen.add(cid)
        return pool

    def _figure_scope_chunks(
        self,
        result: AnswerResult,
        retrieval: RetrievalResult,
        *,
        intent: str,
        perm: PermContext | None,
        query: str,
        citations: Sequence[Citation] | None = None,
    ) -> list[RetrievedChunk]:
        """挂图范围 = 模型实际采用的上下文块（及同主题绑图），不是整袋 recall。"""
        if intent == "figure" and not result.context_chunks and not result.context_chunk_ids:
            return list(retrieval.chunks)
        prose = list(result.context_chunks)
        if not prose and result.context_chunk_ids:
            loaded = self.load_chunks(result.context_chunk_ids)
            prose = [loaded[cid] for cid in result.context_chunk_ids if cid in loaded]
        if not prose:
            prose = [
                c
                for c in retrieval.chunks
                if c.chunk_type != "figure" and not c.figure_id
            ]
        if not prose:
            return []
        q = str(query or "").strip()
        if perm is not None:
            scoped = self._expand_bound_figures(prose, perm, query=q)
            if not citations:
                return scoped
            # 行内锚点图 parent 可能指向前窗；perm 扩图未命中时从 recall 袋补齐
            extra = self._scope_chunks_from_retrieval(prose, retrieval.chunks, citations)
            if not extra:
                return scoped
            seen = {int(c.chunk_id) for c in scoped}
            for c in extra:
                cid = int(c.chunk_id)
                if cid in seen:
                    continue
                scoped.append(c)
                seen.add(cid)
            return scoped
        return self._scope_chunks_from_retrieval(
            prose, retrieval.chunks, citations or result.citations
        )

    def _apply_figure_adjustments(
        self,
        result: AnswerResult,
        retrieval: RetrievalResult,
        *,
        intent: str,
        question: str,
        perm: PermContext | None = None,
    ) -> None:
        """图片清单 + 发图闸门。

        * 挂图范围锚定 ``context_chunks``（模型 prompt 采用的块），再按引用/绑图收集清单；
        * **不主动推图**：``figure_attachments`` 与清单同内容供调试台展示，
          钉钉等通道须等用户「发N张 / 发全图」再按序提取；
        * 找图意图下若模型口头拒答但清单非空，纠正为可提取提示；
        * 通用拒答（门禁/无依据）且非找图意图：不得从残余召回块挂图，避免「无出处却有图」。
        """
        if result.refused and intent != "figure":
            result.available_figures = []
            result.figure_attachments = []
            return
        scope_chunks = self._figure_scope_chunks(
            result,
            retrieval,
            intent=intent,
            perm=perm,
            query=result.rewritten_query or question,
            citations=result.citations,
        )
        inventory = self._collect_figure_attachments(
            scope_chunks,
            result.citations,
            intent=intent,
            query=result.rewritten_query or question,
        )
        result.available_figures = inventory
        result.figure_attachments = list(inventory)
        if intent == "figure" and inventory:
            keep_ids = {int(a["chunk_id"]) for a in inventory}
            cleaned: list[Citation] = []
            for cite in result.citations:
                is_fig = bool(cite.figure_id or cite.image_path)
                if is_fig and int(cite.chunk_id) not in keep_ids:
                    continue
                cleaned.append(cite)
            if cleaned:
                for i, cite in enumerate(cleaned, 1):
                    cite.cite_index = i
                result.citations = cleaned
        if (
            intent == "figure"
            and inventory
            and result.refused
            and result.refusal_reason in {REFUSE_NO_BASIS, REFUSE_EMPTY_ANSWER, ""}
        ):
            titles = sorted(
                {
                    str(a.get("doc_title") or "").strip()
                    for a in inventory
                    if str(a.get("doc_title") or "").strip()
                }
            )
            doc_hint = f"（来自{'、'.join(titles[:2])}）" if titles else ""
            result.answer = (
                f"已找到相关图片{doc_hint}共 {len(inventory)} 张。"
                "需要时回复「发1张」「发3张」或「发全图」（按序提取，不重复）。"
            )
            result.refused = False
            result.refusal_reason = ""
            if not result.citations:
                by_id = {c.chunk_id: c for c in retrieval.chunks}
                rebuilt: list[Citation] = []
                for i, att in enumerate(inventory, 1):
                    src = by_id.get(int(att.get("chunk_id") or 0))
                    if src is None:
                        continue
                    rebuilt.append(
                        Citation(
                            cite_index=i,
                            chunk_id=int(src.chunk_id),
                            doc_id=int(src.doc_id),
                            doc_title=str(src.doc_title or ""),
                            doc_version=str(getattr(src, "doc_version", None) or "v1"),
                            heading_path=str(src.heading_path or ""),
                            page_from=src.page_from,
                            page_to=src.page_to,
                            rerank_score=src.rerank_score,
                            acl_result="pass",
                            page_check="pass",
                            figure_id=src.figure_id,
                            image_path=src.image_path,
                            source_chunk_id=src.expanded_from,
                        )
                    )
                result.citations = rebuilt
        result.answer = self._with_figure_inventory_hint(result.answer, len(inventory))

    @staticmethod
    def _with_figure_inventory_hint(answer: str, total: int) -> str:
        """答案末尾告知可提取张数；已含同类提示则不重复追加。"""
        if total <= 0:
            return answer or ""
        text = (answer or "").rstrip()
        if "可提取图片" in text or "发全图" in text:
            return text
        return (
            f"{text}\n\n本回答可提取图片 {total} 张。"
            "需要时回复「发1张」「发3张」或「发全图」（按序提取，不重复）。"
        )

    @staticmethod
    def _answer_cache_payload(result: AnswerResult, mode_used: str, intent: str) -> dict[str, Any]:
        """答案缓存落库载荷（字段变更需同步 ``_answer_from_cache``）。"""
        inventory = list(result.available_figures or result.figure_attachments or [])
        return {
            "answer": result.answer,
            "model": result.model,
            "refused": result.refused,
            "refusal_reason": result.refusal_reason,
            "citations": [c.__dict__ for c in result.citations],
            "numeric": result.numeric,
            "mode_used": mode_used,
            "intent": intent,
            "available_figures": inventory,
            "figure_attachments": inventory,
            "rewritten_query": result.rewritten_query,
            "sub_questions": result.sub_questions,
            "coverage": result.coverage,
            # 只存 id，不存块正文（审计/缓存都不该复制片段全文）；缓存命中时重建
            # context_chunks 已不可能，但「喂过哪些块」仍必须可查。
            "context_chunk_ids": result.context_chunk_ids,
        }

    @staticmethod
    def _figure_is_junk(content: str, heading_path: str = "") -> bool:
        """多模态旁路常把扫描件空白页 / 水印壳 / 手写误识当「图」召回；这类不得回源。"""
        from ekbs.ingest.clean import is_low_quality_figure_caption

        blob = f"{content or ''}\n{heading_path or ''}"
        if any(
            mark in blob
            for mark in (
                "无可读文字",
                "纯白背景",
                "纯白色的背景",
                "没有任何可识别",
                "[手写表格照片]",
                "[现场照片]",
            )
        ):
            return True
        return is_low_quality_figure_caption(blob)

    @staticmethod
    def _figure_query_score(
        *,
        query: str,
        doc_title: str,
        content: str,
        text_hit_docs: set[int],
        doc_id: int,
    ) -> int:
        """找图回源排序：正文命中文档 > 题注/标题与问句重合 > 垃圾图垫底。"""
        q = (query or "").strip().lower()
        title = (doc_title or "").strip().lower()
        body = (content or "").strip().lower()
        score = 0
        if doc_id in text_hit_docs:
            score += 100
        for n in (4, 3, 2):
            for i in range(0, max(0, len(q) - n + 1)):
                gram = q[i : i + n]
                if gram in title:
                    score += 5 * n
                if gram in body:
                    score += 3 * n
        if RetrievalPipeline._figure_is_junk(content):
            score -= 200
        return score

    @staticmethod
    def _citation_figure_scope(
        chunks: Sequence[RetrievedChunk],
        citations: Sequence[Citation],
    ) -> tuple[dict[int, set[int]], set[int], bool, list[str]]:
        """从**模型文字引用**推导挂图范围：(doc→页码, parent_id, 是否有文字引用, 引用标题)。

        rerank 常混进语义相近的邻页（「小广告」↔「广告灯箱」）；回源必须以模型
        ``[n]`` 引用的块为准，不能把上下文里所有展开图都发出去。
        """
        by_id = {c.chunk_id: c for c in chunks}
        pages: dict[int, set[int]] = {}
        parents: set[int] = set()
        headings: list[str] = []
        has_text_cite = False

        def _add_pages(doc_id: int, lo: int | None, hi: int | None) -> None:
            if lo is None:
                return
            start = int(lo)
            end = int(hi if hi is not None else lo)
            if end < start:
                start, end = end, start
            pages.setdefault(int(doc_id), set()).update(range(start, end + 1))

        for cite in citations:
            if cite.figure_id or cite.image_path:
                continue
            has_text_cite = True
            # 扁平 800 窗：figure.parent_id 指向被引用的 child 块本身
            parents.add(int(cite.chunk_id))
            src = by_id.get(int(cite.chunk_id))
            doc_id = int(cite.doc_id or (src.doc_id if src else 0) or 0)
            lo = cite.page_from if cite.page_from is not None else (src.page_from if src else None)
            hi = cite.page_to if cite.page_to is not None else (src.page_to if src else None)
            _add_pages(doc_id, lo, hi)
            heading = str(
                getattr(cite, "heading_path", None)
                or (src.heading_path if src else "")
                or ""
            ).strip()
            if heading:
                headings.append(heading)
            if src is None:
                continue
            if src.chunk_type == "parent":
                parents.add(int(src.chunk_id))
            elif src.parent_chunk_id:
                parents.add(int(src.parent_chunk_id))
        return pages, parents, has_text_cite, headings

    @staticmethod
    def _heading_tail(heading: str) -> str:
        """去掉文档名前缀，只留章节尾巴（``手册 > 附件-6…`` → ``附件-6…``）。"""
        h = (heading or "").strip()
        for sep in (">", "·"):
            if sep in h:
                return sep.join(part.strip() for part in h.split(sep)[1:] if part.strip())
        return h

    @staticmethod
    def _heading_section_tokens(heading: str) -> set[str]:
        """章节片段 token（≥4 字整段 + jieba 分出的 ≥3 字词，丢掉「图3/表21」）。

        修复（2026-11-10）：原来只保留 ≥4 字整段，3 字专有名词（如「示例物联」）
        被丢弃，导致 Word 手册的图片题注与引用块章节无法对齐。现补充 jieba 分词
        的 ≥3 字词，覆盖专有名词，同时不引入 2 字通用词（避免「回路/清单」误匹配）。
        """
        import jieba

        tokens: set[str] = set()
        for piece in re.split(r"[>·|/／]", heading or ""):
            raw = re.sub(r"\s+", "", (piece or "").strip())
            if not raw:
                continue
            if re.fullmatch(r"(?:图|表)\d+", raw):
                continue
            if len(raw) >= 4:
                tokens.add(raw)
            for word in jieba.lcut(raw):
                word = (word or "").strip()
                if len(word) >= 3:
                    tokens.add(word)
        return tokens

    @staticmethod
    def _figure_heading_matches_cites(
        figure_heading: str, cite_headings: Sequence[str]
    ) -> bool:
        """Word 无页码时：图题注须与引用块章节相交，不能只靠同 parent。"""
        fig_toks = RetrievalPipeline._heading_section_tokens(
            RetrievalPipeline._heading_tail(figure_heading)
        )
        if not fig_toks:
            return False
        for cite_h in cite_headings:
            cite_toks = RetrievalPipeline._heading_section_tokens(
                RetrievalPipeline._heading_tail(cite_h)
            )
            if not cite_toks:
                continue
            if fig_toks & cite_toks:
                return True
            for ft in fig_toks:
                for ct in cite_toks:
                    if len(ft) >= 4 and ft in ct:
                        return True
                    if len(ct) >= 4 and ct in ft:
                        return True
        return False

    @staticmethod
    def _figure_in_citation_scope(
        *,
        doc_id: int,
        page_from: int | None,
        page_to: int | None,
        parent_id: int | None,
        cite_pages: dict[int, set[int]],
        cite_parents: set[int],
        figure_heading: str = "",
        cite_headings: Sequence[str] = (),
        query: str = "",
        figure_id: str = "",
        cite_inline_figure_ids: set[str] | None = None,
    ) -> bool:
        """图是否落在模型引用的文字块范围内（同页；无页码时同 parent + 章节对齐）。"""
        inline = cite_inline_figure_ids or set()
        fid = str(figure_id or "").strip()
        if fid and fid in inline:
            return True
        doc_pages = cite_pages.get(int(doc_id or 0))
        if doc_pages and page_from is not None:
            flo = int(page_from)
            fhi = int(page_to if page_to is not None else page_from)
            # 有页码且页不对：即使同 parent 也不发（PPT 邻页混入）
            return bool(doc_pages & set(range(min(flo, fhi), max(flo, fhi) + 1)))
        if parent_id is not None and int(parent_id) in cite_parents:
            # Word 手册大父块：同 parent 几乎等于「整篇」；必须章节标题对齐
            if cite_headings:
                if RetrievalPipeline._figure_heading_matches_cites(
                    figure_heading, cite_headings
                ):
                    return True
                # 修复（2026-11-10）：章节不对齐（分块合并导致引用块 heading 错位）时，
                # 回退用问句主题匹配图题注。这里用 jieba 分词 + 大小写不敏感，覆盖
                # 「物联网下载 app」命中「示例物联 APP … 扫描二维码下载」这类情况
                # （专有名词/大小写/用户用词与文档题注不一致）。
                if query:
                    return _figure_matches_query(figure_heading, query)
                return False
            return True
        return False

    @staticmethod
    def _figure_image_is_decorative(image_path: str) -> bool:
        """已入库装饰小图回源再挡一层（口径同 ``ekbs.ingest.figure_quality``）。"""
        from ekbs.ingest.figure_quality import is_decorative_image_path

        return is_decorative_image_path(image_path)

    #: 可提取/回源挂图硬上限（清单提示张数、展开绑图、分页取图共用）
    MAX_FIGURE_ATTACHMENTS = 50

    @staticmethod
    def _pick_figures_covering_pages(
        pool: Sequence[tuple[int, dict[str, Any], int]],
        hit_pages: dict[int, set[int]],
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        """文字引用：先每页各取最高分 1 张，再按分数把同页其余图补齐（上限 MAX_FIGURE_ATTACHMENTS）。"""
        if not pool:
            return []
        cited_keys: list[tuple[int, int]] = []
        for doc_id, pages in hit_pages.items():
            for page in sorted(pages):
                cited_keys.append((int(doc_id), int(page)))
        # 注意：不能用 len(cited_keys) 当上限，否则 5 页引用永远只发 5 张
        eff_limit = max(
            int(limit),
            int(RetrievalPipeline.MAX_FIGURE_ATTACHMENTS) if cited_keys else int(limit),
        )
        eff_limit = min(eff_limit, int(RetrievalPipeline.MAX_FIGURE_ATTACHMENTS))
        best_by_page: dict[tuple[int, int], tuple[int, dict[str, Any], int]] = {}
        for item in pool:
            _score, att, doc_id = item
            flo = att.get("page_from")
            if flo is None:
                continue
            key = (int(doc_id or 0), int(flo))
            # pool 已按分数降序；首次写入即该页最优
            if key not in best_by_page:
                best_by_page[key] = item
        picked: list[tuple[int, dict[str, Any], int]] = []
        used: set[int] = set()
        for key in cited_keys:
            item = best_by_page.get(key)
            if item is None:
                continue
            cid = int(item[1]["chunk_id"])
            if cid in used:
                continue
            used.add(cid)
            picked.append(item)
            if len(picked) >= eff_limit:
                return [att for _, att, _ in picked]
        for item in pool:
            cid = int(item[1]["chunk_id"])
            if cid in used:
                continue
            used.add(cid)
            picked.append(item)
            if len(picked) >= eff_limit:
                break
        return [att for _, att, _ in picked]

    def _collect_figure_attachments(  # noqa: C901 — 引用范围/打分/多页覆盖同路径
        self,
        chunks: Sequence[RetrievedChunk],
        citations: Sequence[Citation],
        *,
        intent: str,
        query: str = "",
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """汇总要回源的图片：优先跟模型文字引用走，再按问句排序，丢掉空白垃圾图。"""
        eff_limit = (
            int(limit)
            if limit is not None
            else int(RetrievalPipeline.MAX_FIGURE_ATTACHMENTS)
        )
        by_id = {c.chunk_id: c for c in chunks}
        text_hit_docs = {
            int(c.doc_id)
            for c in chunks
            if c.chunk_type not in {"figure"} and not c.figure_id
        }
        cite_pages, cite_parents, has_text_cite, cite_headings = (
            RetrievalPipeline._citation_figure_scope(chunks, citations)
        )
        cite_inline_figure_ids: set[str] = set()
        missing_cite_ids: list[int] = []
        for cite in citations:
            if cite.figure_id or cite.image_path:
                continue
            src = by_id.get(int(cite.chunk_id))
            if src is not None:
                cite_inline_figure_ids |= RetrievalPipeline._figure_ids_in_chunk_text(
                    src.content
                )
            else:
                missing_cite_ids.append(int(cite.chunk_id))
        if missing_cite_ids:
            for ch in self.load_chunks(missing_cite_ids).values():
                cite_inline_figure_ids |= RetrievalPipeline._figure_ids_in_chunk_text(
                    ch.content
                )
        chunk_list = list(chunks)
        if cite_inline_figure_ids and has_text_cite:
            cite_docs = {
                int(c.doc_id)
                for c in citations
                if not (c.figure_id or c.image_path) and int(getattr(c, "doc_id", 0) or 0) > 0
            }
            for fig in self._figure_chunks_for_inline_tokens(
                cite_inline_figure_ids, cite_docs
            ):
                if fig.chunk_id in by_id:
                    continue
                by_id[fig.chunk_id] = fig
                chunk_list.append(fig)
        # 有模型引用时只认引用页；无引用（找图意图常见）才退回上下文正文页
        if has_text_cite:
            hit_pages = cite_pages
        else:
            hit_pages = {}
            for chunk in chunks:
                if chunk.chunk_type == "figure" or chunk.figure_id:
                    continue
                if chunk.page_from is None:
                    continue
                lo = int(chunk.page_from)
                hi = int(chunk.page_to if chunk.page_to is not None else lo)
                hit_pages.setdefault(int(chunk.doc_id), set()).update(
                    range(min(lo, hi), max(lo, hi) + 1)
                )
        candidates: list[tuple[int, dict[str, Any], int]] = []
        seen: set[int] = set()

        def _push(
            chunk_id: int,
            figure_id: str,
            image_path: str,
            doc_title: str,
            doc_id: int,
            content: str,
            *,
            page_from: int | None,
            page_to: int | None,
            parent_id: int | None = None,
            from_citation: bool = False,
        ) -> None:
            if not image_path or chunk_id in seen:
                return
            # 迷你 logo 即使旧索引未洗净也不回源
            if RetrievalPipeline._figure_image_is_decorative(image_path):
                return
            # 有文字引用时：未落入引用范围的展开图一律不发（避免 rerank 邻页混入）
            if has_text_cite and not from_citation and not RetrievalPipeline._figure_in_citation_scope(
                doc_id=int(doc_id or 0),
                page_from=page_from,
                page_to=page_to,
                parent_id=parent_id,
                cite_pages=cite_pages,
                cite_parents=cite_parents,
                figure_heading=content,
                cite_headings=cite_headings,
                query=query,
                figure_id=figure_id,
                cite_inline_figure_ids=cite_inline_figure_ids,
            ):
                return
            # 无页码 + 非找图：同文档装饰图不得只靠「正文命中同 doc」混进回源
            if (
                intent != "figure"
                and not from_citation
                and page_from is None
                and not hit_pages
            ):
                topics = _query_topic_keys(query)
                heading_ok = bool(
                    has_text_cite
                    and RetrievalPipeline._figure_heading_matches_cites(
                        content, cite_headings
                    )
                )
                topic_ok = _figure_matches_query(content, query) or (
                    bool(topics) and _text_hits_topics(content, topics)
                )
                if not heading_ok and not topic_ok:
                    return
            seen.add(chunk_id)
            score = RetrievalPipeline._figure_query_score(
                query=query,
                doc_title=doc_title,
                content=content,
                text_hit_docs=text_hit_docs,
                doc_id=int(doc_id or 0),
            )
            if RetrievalPipeline._figure_is_junk(content):
                # 空白/水印壳即使被模型 cite 也不回源
                score = min(int(score), -1)
            else:
                if from_citation:
                    score += 20_000  # 模型直接 cite 的图块优先
                doc_pages = hit_pages.get(int(doc_id or 0))
                if doc_pages and page_from is not None:
                    flo = int(page_from)
                    fhi = int(page_to if page_to is not None else page_from)
                    if doc_pages & set(range(min(flo, fhi), max(flo, fhi) + 1)):
                        score += 10_000
            candidates.append(
                (
                    score,
                    {
                        "chunk_id": chunk_id,
                        "figure_id": figure_id or "",
                        "image_path": image_path,
                        "doc_title": doc_title or "",
                        "page_from": page_from,
                        "page_to": page_to if page_to is not None else page_from,
                    },
                    int(doc_id or 0),
                )
            )

        for cite in citations:
            path = str(getattr(cite, "image_path", None) or "").strip()
            fid = str(getattr(cite, "figure_id", None) or "").strip()
            if not path and not fid:
                continue
            src = by_id.get(int(cite.chunk_id))
            content = str(getattr(src, "content", None) or getattr(cite, "heading_path", None) or "")
            _push(
                int(cite.chunk_id),
                fid or (src.figure_id if src else ""),
                path or (str(src.image_path or "") if src else ""),
                str(getattr(cite, "doc_title", None) or (src.doc_title if src else "")),
                int(getattr(cite, "doc_id", None) or (src.doc_id if src else 0) or 0),
                content,
                page_from=cite.page_from if cite.page_from is not None else (src.page_from if src else None),
                page_to=cite.page_to if cite.page_to is not None else (src.page_to if src else None),
                parent_id=int(src.parent_chunk_id) if src and src.parent_chunk_id else None,
                from_citation=True,
            )

        # 文字引用 → 同页/同 parent 绑定图；无文字引用时（找图意图）才用上下文全部展开图
        for chunk in chunk_list:
            if chunk.chunk_type != "figure" and not chunk.figure_id:
                continue
            fid = str(chunk.figure_id or "").strip()
            inline_hit = bool(fid and fid in cite_inline_figure_ids)
            _push(
                int(chunk.chunk_id),
                fid,
                str(chunk.image_path or ""),
                str(chunk.doc_title or ""),
                int(chunk.doc_id or 0),
                str(chunk.heading_path or chunk.content or ""),
                page_from=chunk.page_from,
                page_to=chunk.page_to,
                parent_id=int(chunk.parent_chunk_id) if chunk.parent_chunk_id else None,
                from_citation=inline_hit,
            )

        if not candidates:
            return []

        candidates.sort(key=lambda item: (-item[0], item[1]["chunk_id"]))
        # 已通过引用范围闸的图可能 query 打分仍为 0（Word 无页码）；勿因此清空清单
        pool = [c for c in candidates if c[0] >= 0]
        if not pool:
            return []

        q = (query or "").strip().lower()
        title_matched_docs = {
            doc_id
            for score, att, doc_id in pool
            if doc_id
            and any(
                q[i : i + n] in (att.get("doc_title") or "").lower()
                for n in (4, 3, 2)
                for i in range(0, max(0, len(q) - n + 1))
            )
        }
        if title_matched_docs:
            pool = [c for c in pool if c[2] in title_matched_docs] or pool
        elif text_hit_docs:
            anchored = [c for c in pool if c[2] in text_hit_docs]
            if anchored:
                pool = anchored

        if hit_pages:
            same_page: list[tuple[int, dict[str, Any], int]] = []
            for item in pool:
                _score, att, doc_id = item
                doc_pages = hit_pages.get(int(doc_id or 0))
                if not doc_pages:
                    # 引用块无页码（部分 Word）：保留已通过 parent 范围的候选
                    if has_text_cite:
                        same_page.append(item)
                    continue
                flo = att.get("page_from")
                if flo is None:
                    same_page.append(item)
                    continue
                fhi = att.get("page_to")
                fhi_i = int(fhi if fhi is not None else flo)
                flo_i = int(flo)
                if doc_pages & set(range(min(flo_i, fhi_i), max(flo_i, fhi_i) + 1)):
                    same_page.append(item)
            if same_page:
                pool = same_page

        # 文字引用：按引用页覆盖取图（单页也会尽量带齐同页图，超上限由钉钉分批发）
        if has_text_cite and hit_pages:
            return RetrievalPipeline._pick_figures_covering_pages(
                pool, hit_pages, limit=eff_limit
            )
        return [att for _, att, _ in pool[:eff_limit]]

    async def _answer_entry_chat(
        self,
        question: str,
        messages: Sequence[dict[str, str]],
        perm: PermContext,
        conversation_id: str | None,
        rewrite: Any,
        *,
        caller: str = "",
        rewrite_ms: float,
        wall_started: float,
        session_ms: float,
        collect_debug: bool,
    ) -> AnswerResult:
        """入口模型直接回钉钉用户。寒暄不检索、不套资料提示词。"""
        started = time.perf_counter()
        text = str(getattr(rewrite, "direct_reply", "") or "").strip()
        model = ""
        if self.rewriter is not None:
            llm = getattr(self.rewriter, "llm", None)
            ref = getattr(llm, "ref", None)
            model = str(getattr(ref, "ident", "") or "")
            if not text:
                text = await self.rewriter.reply_to_user(question, messages, caller=caller)
        if not text:
            text = "在的。直接说你要查的制度、数据或位置就行。"
        from ekbs.session import with_entry_chat_disclaimer

        text = with_entry_chat_disclaimer(text)
        retrieval = RetrievalResult(
            query=question,
            timings_ms={"embed": 0.0, "recall": 0.0, "rerank": 0.0, "expand": 0.0, "total": 0.0},
        )
        result = AnswerResult(
            answer=text,
            citations=[],
            retrieval=retrieval,
            model=model,
            rewritten_query=question,
            history_used=bool(messages),
            degraded=["entry_chat"],
            mode_used=MODE_PROSE,
            intent="meta",
            total_ms=int(_ms(started)),
        )
        self._stamp_pipeline_timings(
            result,
            rewrite_ms=rewrite_ms,
            wall_started=wall_started,
            session_ms=session_ms,
            rewrite=rewrite,
        )
        if collect_debug and self.rewriter is not None:
            from ekbs.session import rewrite_debug_payload

            result.query_rewrite_debug = rewrite_debug_payload(rewrite, self.rewriter)
        await self._remember_turn(conversation_id, perm, question, result)
        return result

    def _entry_caller(self, perm: PermContext) -> str:
        """入口模型附带的今天日期和提问人。查不到人时只给日期。"""
        from ekbs.session import format_entry_caller

        nick = dept = title = ""
        try:
            with self.db.sync_connect() as conn:
                row = conn.execute(
                    "SELECT u.nick, u.title, d.name AS dept_name "
                    "FROM ekbs_user u "
                    "LEFT JOIN ekbs_dept d ON d.dept_id = u.primary_dept_id "
                    "WHERE u.user_id = ? AND u.deleted_at IS NULL",
                    (int(perm.user_id),),
                ).fetchone()
            if row is not None:
                nick = str(row["nick"] or "")
                title = str(row["title"] or "")
                dept = str(row["dept_name"] or "")
        except Exception as exc:
            log.warning(
                "entry_caller_lookup_failed",
                user_id=getattr(perm, "user_id", 0),
                error=str(exc)[:160],
            )
        return format_entry_caller(nick=nick, dept=dept, title=title)

    async def _rewrite(
        self,
        question: str,
        messages: Sequence[dict[str, str]],
        *,
        collect_debug: bool = False,
        caller: str = "",
    ) -> Any:
        if self.rewriter is None:
            from ekbs.session import QueryRewriter, RewriteResult

            # 改写关闭时仍要做意图识别，否则 mode=auto 永远落不到 numeric
            result = RewriteResult(question, question, "off", used_history=False)
            result.intent = QueryRewriter.detect_intent(question)
            if collect_debug:
                result.debug_trace = [{"step": "config", "strategy": "off", "rewriter": None}]
            return result
        out = await self.rewriter.rewrite(
            question, messages, collect_debug=collect_debug, caller=caller
        )
        return out

    # ------------------------------------------------------------------
    # 多意图检索（P0+P1+P2）
    # ------------------------------------------------------------------

    async def _retrieve_multi_intent(
        self,
        sub_questions: Sequence[SubQuestion],
        messages: Sequence[dict[str, str]],
        perm: PermContext,
        *,
        overrides: RetrievalOverrides | None = None,
        collect_debug: bool = False,
        caller: str = "",
    ) -> tuple[RetrievalResult, dict[int, set[int]], list[tuple[int, RetrievalResult]], float]:
        """多子问：每子问独立改写 + 独立召回，再合并去重 + 配额选择（P1+P2）。

        ``collect_debug`` 透传给每个子问的召回：调试台看多问句时也要能看到
        dense/sparse/rrf/rerank 各阶段（此前写死 False，导致多问句「检索过程」整块空白）。
        返回 ``(合并结果, chunk_id → 命中它的子问集合, 各子问结果)``
        —— 各子问结果供"逐子问生成"使用（见 :meth:`_answer_multi_intent`）。
        """
        per_sub: list[tuple[int, RetrievalResult]] = []
        sub_rewrite_ms = 0.0
        for sq in sub_questions:
            sub_started = time.perf_counter()
            sub_rewrite = await self._rewrite(sq.text, messages, caller=caller)
            sub_rewrite_ms += _ms(sub_started)
            sq.rewritten = str(getattr(sub_rewrite, "rewritten", sq.text) or sq.text)
            result = await self.retrieve(
                sq.rewritten, perm, overrides=overrides, collect_debug=collect_debug
            )
            per_sub.append((sq.index, result))
        merged, hit_by = self._merge_retrievals(per_sub)
        return merged, hit_by, per_sub, sub_rewrite_ms

    async def _retrieve_for_answer(
        self,
        *,
        rewrite: Any,
        sub_questions: Sequence[SubQuestion],
        multi_intent: bool,
        messages: Sequence[dict[str, str]],
        perm: PermContext,
        overrides: RetrievalOverrides | None,
        collect_debug: bool,
        caller: str = "",
    ) -> tuple[RetrievalResult, dict[int, set[int]], list[tuple[int, RetrievalResult]], float]:
        """单问走原链路（与改动前逐字节一致）；多子问走独立召回 + 配额合并。"""
        if not multi_intent:
            return (
                await self.retrieve(
                    rewrite.rewritten, perm, overrides=overrides, collect_debug=collect_debug
                ),
                {},
                [],
                0.0,
            )
        return await self._retrieve_multi_intent(
            sub_questions,
            messages,
            perm,
            overrides=overrides,
            collect_debug=collect_debug,
            caller=caller,
        )

    async def _answer_multi_intent(
        self,
        sub_questions: Sequence[SubQuestion],
        per_sub: Sequence[tuple[int, RetrievalResult]],
        merged: RetrievalResult,
        perm: PermContext,
    ) -> AnswerResult:
        """多子问：**逐子问生成**再拼接。

        为什么不是"一次生成答所有子问"：输出上限 ``models.llm.max_tokens`` 是所有
        子问**共享**的 —— 问题一多，后面的子问会被模型略过或压缩，用户看到的是只答了
        前一半。逐子问生成让每个子问独占一次输出预算，证据也更聚焦。

        引用重编号：子问内部 ``[n]`` 对应它自己的块列表；拼成一份答案前必须映射成
        全局编号，否则每个子问都从 ``[1]`` 开始、引用列表对不上。
        """
        by_index = {index: result for index, result in per_sub}
        sections: list[str] = []
        global_index: dict[int, int] = {}
        citations: list[Citation] = []
        degraded: set[str] = set()
        refused_all = True
        #: 第一个子问真正拒答的原因（用于合并结果的 refusal_reason；别再拿
        #: 检索层的 merged.refusal_reason 兜底成 no_basis_in_context —— 那会把
        #: missing_citation 之类的原因报错成"没有依据"）。
        part_reason = ""
        #: 多子问忠实度：逐子问合并（任一子问不 ok 则整体不 ok，保守口径）。
        #: 不合并的话 `AnswerResult.faithfulness` 为空 → 调试台「忠诚度」显示 0。
        faithfulness_parts: list[dict[str, Any]] = []
        #: 多子问检索阶段：合并结果本身没有 stage_debug，借用第一个子问的明细，
        #: 否则调试台「检索过程」整块空白（实测多问句一次就只剩空 stages）。
        stage_debug: dict[str, Any] = {}
        truncated = False
        model = ""
        prompt_tokens = completion_tokens = total_ms = 0
        #: 各子问的结果先收集，循环外统一合并「模型上下文」（见 _merge_prompt_context）
        context_parts: list[AnswerResult] = []

        for order, sq in enumerate(sub_questions, start=1):
            result = by_index.get(sq.index)
            if result is None or not result.chunks:
                sections.append(f"{order}. {sq.text}\n未找到可靠依据。")
                faithfulness_parts.append({"ok": False, "reason": "no_candidate"})
                continue
            if not stage_debug and result.stage_debug:
                stage_debug = dict(result.stage_debug)
            part = await self.generate(sq.text, result, perm)
            model = model or part.model
            prompt_tokens += part.prompt_tokens
            completion_tokens += part.completion_tokens
            total_ms += part.total_ms
            truncated = truncated or part.truncated
            degraded.update(part.degraded)
            if not part.refused:
                refused_all = False
            elif not part_reason:
                part_reason = part.refusal_reason

            faithfulness_parts.append(dict(part.faithfulness or {}))
            context_parts.append(part)

            local_chunks = {i + 1: chunk.chunk_id for i, chunk in enumerate(result.chunks)}

            def _renumber(match: re.Match[str], _map: dict[int, int] = local_chunks) -> str:
                chunk_id = _map.get(int(match.group(1)))
                if chunk_id is None:
                    return match.group(0)
                if chunk_id not in global_index:
                    global_index[chunk_id] = len(global_index) + 1
                return f"[{global_index[chunk_id]}]"

            text = _CITATION_RE.sub(_renumber, part.answer)
            sections.append(f"{order}. {sq.text}\n{text}")
            for cite in part.citations:
                mapped = global_index.get(cite.chunk_id)
                if mapped is not None:
                    citations.append(replace(cite, cite_index=mapped))

        citations.sort(key=lambda cite: cite.cite_index)
        answer = "\n\n".join(sections).strip() or "未找到可靠依据。"
        if stage_debug:
            merged.stage_debug = stage_debug
        context_chunks, context_chunk_ids = _merge_prompt_context(context_parts)
        return AnswerResult(
            answer=answer,
            citations=citations,
            retrieval=merged,
            model=model,
            refused=refused_all,
            refusal_reason=(
                ""
                if not refused_all
                else (part_reason or merged.refusal_reason or REFUSE_NO_BASIS)
            ),
            faithfulness=_merge_faithfulness(faithfulness_parts),
            degraded=sorted(degraded),
            truncated=truncated,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_ms=total_ms,
            context_chunks=context_chunks,
            context_chunk_ids=context_chunk_ids,
        )

    def _merge_retrievals(
        self, per_sub: Sequence[tuple[int, RetrievalResult]]
    ) -> tuple[RetrievalResult, dict[int, set[int]]]:
        """合并各子问结果：去重取最高分 + 每子问保底配额 + 全局补足 + 上限截断。"""
        cfg = self.settings.retrieval
        per_min = max(1, int(getattr(cfg.rerank, "per_question_min", 1) or 1))
        cap = max(per_min, int(getattr(cfg.rerank, "keep_cap", 15) or 15))

        pool: dict[int, RetrievedChunk] = {}
        hit_by: dict[int, set[int]] = {}
        for sub_index, result in per_sub:
            for chunk in result.chunks:
                existing = pool.get(chunk.chunk_id)
                if existing is None or (chunk.rerank_score or 0.0) > (existing.rerank_score or 0.0):
                    pool[chunk.chunk_id] = chunk
                hit_by.setdefault(chunk.chunk_id, set()).add(sub_index)

        # 每子问保底：各自 rerank 最高的 per_min 块
        selected_ids: list[int] = []
        seen: set[int] = set()
        for _sub_index, result in per_sub:
            ranked = sorted(result.chunks, key=lambda c: (c.rerank_score or 0.0), reverse=True)
            for chunk in ranked[:per_min]:
                if chunk.chunk_id not in seen:
                    seen.add(chunk.chunk_id)
                    selected_ids.append(chunk.chunk_id)

        # 剩余名额按全局 rerank 分补足
        remaining = sorted(pool.values(), key=lambda c: (c.rerank_score or 0.0), reverse=True)
        for chunk in remaining:
            if len(selected_ids) >= cap:
                break
            if chunk.chunk_id not in seen:
                seen.add(chunk.chunk_id)
                selected_ids.append(chunk.chunk_id)

        selected = [pool[cid] for cid in selected_ids[:cap]]
        top_score = max(
            (c.rerank_score for c in selected if c.rerank_score is not None), default=None
        )
        merged = RetrievalResult(
            query=" ; ".join(r.query for _, r in per_sub),
            chunks=selected,
            candidate_count=sum(r.candidate_count for _, r in per_sub),
            c5_dropped=sum(r.c5_dropped for _, r in per_sub),
            c5_pre_dropped=sum(r.c5_pre_dropped for _, r in per_sub),
            top_score=top_score,
            refused=not selected,
            refusal_reason=(
                "" if selected
                else (per_sub[0][1].refusal_reason if per_sub else REFUSE_NO_CANDIDATE)
            ),
            degraded=sorted({d for _, r in per_sub for d in r.degraded}),
            timings_ms={"total": sum(float(r.timings_ms.get("total", 0.0)) for _, r in per_sub)},
        )
        return merged, hit_by

    @staticmethod
    def _coverage(
        sub_questions: Sequence[SubQuestion],
        retrieval: RetrievalResult,
        intent_hits: dict[int, set[int]],
    ) -> dict[str, Any]:
        """统计每个子问是否被最终选中的块覆盖（P5 的前置可观测数据）。"""
        selected_ids = {c.chunk_id for c in retrieval.chunks}
        covered: list[str] = []
        uncovered: list[str] = []
        for sq in sub_questions:
            hit = any(sq.index in intent_hits.get(cid, set()) for cid in selected_ids)
            (covered if hit else uncovered).append(sq.text)
        return {
            "total": len(sub_questions),
            "covered": len(covered),
            "uncovered": uncovered,
        }

    async def _remember_turn(
        self, conversation_id: str | None, perm: PermContext, question: str, result: AnswerResult
    ) -> None:
        """把本轮问答写回会话上下文（命中缓存时也要写，两条路径共用一份实现）。"""
        if self.sessions is None or not conversation_id or result.refused:
            return
        await asyncio.to_thread(
            self.sessions.append,
            conversation_id,
            perm.dingtalk_userid,
            [
                {"role": "user", "content": question},
                {"role": "assistant", "content": result.answer},
            ],
        )

    def index_cache_revision(self) -> str:
        """数据/索引版本（进答案缓存键）：重入库/重建后自动失效，避免旧答案被缓存。"""
        import hashlib

        parts: list[str] = []
        try:
            with self.db.sync_connect() as conn:
                for row in conn.execute(
                    "SELECT shard_id, vector_count, updated_at FROM ekbs_shard ORDER BY shard_id"
                ):
                    parts.append(f"{row['shard_id']}:{row['vector_count']}:{row['updated_at']}")
                doc_row = conn.execute(
                    "SELECT MAX(updated_at) AS t FROM ekbs_document"
                ).fetchone()
                if doc_row and doc_row["t"]:
                    parts.append(f"doc:{doc_row['t']}")
        except Exception as exc:  # noqa: BLE001 - 版本计算失败只影响缓存，不应拖垮问答
            log.warning("index_cache_revision_failed", error=str(exc)[:120])
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]

    def retrieval_cache_revision(self) -> str:
        """检索配置版本（进答案缓存键）：影响答案的每一个开关都必须进来。

        漏掉任何一项，改配置后旧答案都会继续被服务到 TTL 到期 —— 这类"配置改了但
        行为没变"的排查成本极高，因此这里宁可多算几次哈希。
        """
        import hashlib

        cfg = self.settings.retrieval
        embed = getattr(self.providers.embed, "ref", None)
        rerank = getattr(self.providers.rerank, "ref", None) if self.providers.rerank else None
        llm = getattr(self.providers.llm, "ref", None)
        parts = [
            f"embed={getattr(embed, 'ident', '')}",
            f"rerank={getattr(rerank, 'ident', '')}:{int(cfg.rerank.enabled)}:{cfg.rerank.top_n}"
            f":{cfg.rerank.keep}:{cfg.rerank.min_score}"
            f":{getattr(cfg.rerank, 'per_question_min', 1)}:{getattr(cfg.rerank, 'keep_cap', 15)}",
            f"llm={getattr(llm, 'ident', '')}",
            f"k={cfg.dense_top_k}:{cfg.sparse_top_k}:{cfg.rrf_k}:{int(cfg.parent_expand)}",
            f":mq={cfg.multi_query}:{getattr(cfg, 'dense_multi_query', 1)}",
            "fusion=rrf",
            f"rw={getattr(cfg.query_rewrite, 'strategy', '')}",
            "query_invariants=1",
            f"split={int(getattr(cfg.intent_split, 'enabled', False))}"
            f":{getattr(cfg.intent_split, 'strategy', '')}"
            f":{getattr(cfg.intent_split, 'max_questions', 0)}"
            # =2：不再把「分别是多少」拆成孤儿子问
            f":v2",

            f"expand={getattr(getattr(getattr(self.rewriter, 'expand_llm', None), 'ref', None), 'ident', '')}",
            f"prompt={_answer_prompt_revision()}",
            # 标题命中优先级（④.5）会改变最终上下文块集合，但没有任何配置开关能表达它：
            # 不在这里留版本位，上线后同一问句会继续命中改动前的答案缓存（最长 1 小时），
            # 表现为「代码已修但用户仍看到旧结果」。改行为时把这里的序号 +1。
            "title_priority=1",
            # 单块阈值过滤（⑤）同样会改变上下文块集合；无配置开关能表达，改行为 +1。
            "chunk_threshold=1",
            # 结构化合计 numeric.verified 字段进答案体；旧缓存缺该键会被 UI 误判「抄写未通过」。
            # =3：户内抄表明细（费用承担对象）B 优先于大户监视 A，避免同月双计。
            # =4：多指标（用水量和用电量）分别提取，禁止量费 SUM；并让旧错答缓存失效。
            "structured_verified=5",
            # 槽位答案【小节】/列表排版（管理台 pre-wrap + 钉钉 sampleMarkdown）
            "slot_answer_layout=1",
            # 正文父进上下文后补挂 table：有主题词时丢掉零命中兄妹栏目
            "prose_parent_tables=4",
            # 绑图按问句主题页优先（PPT 大父块不再按 seq 取前 N）
            "bound_figures_theme_page=1",
            # Word/方案类改回散文 LLM，不再走槽位旁路
            "word_prose_no_slots=1",
            # 预算分月走散文；总额 printed_total；旁路准入改入库 numeric_bypass 标记
            "budget_sheet_prose=5",
            "numeric_bypass_ingest=1",
            # 旁路失败：LLM 修正规划指令，最多 5 轮
            "structured_plan_repair=5",
        ]
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]


def _ms(start: float, end: float | None = None) -> float:
    return round(((end if end is not None else time.perf_counter()) - start) * 1000, 2)
