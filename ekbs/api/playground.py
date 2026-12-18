"""检索调试台（`05` §8.2 的 ``/api/v1/rag/debug/*``）—— 一期 SLO 的验收工具。

存在的理由：`00` §4 要求 **Recall@10 ≥0.85**、检索 P95 ≤2s，`00` §11 的 M3 还要求
「rerank 有/无的 Recall@5 差异」。这些都必须**用真实查询逐环节看清召回**才能调，
所以调试台不是彩蛋，是验收手段。

| 端点 | 权限点 |
|---|---|
| ``POST /api/v1/rag/debug/rewrite`` | ``rag:playground:run`` |
| ``POST /api/v1/rag/debug/retrieve`` | ``rag:playground:run`` |
| ``POST /api/v1/rag/debug/query`` | ``rag:playground:run`` |
| ``POST /api/v1/rag/debug/simulate`` | ``rag:playground:simulate``（**仅 super_admin**） |
| ``GET /api/v1/rag/debug/history`` | ``rag:playground:run`` |

两条硬约束：

1. **调参只作用于本次请求**（``RetrievalOverrides``），绝不改全局配置 ——
   配置是进程级单例，per-request 改写会串到并发请求上；
2. **``simulate`` 是跨权限操作**（以别人身份检索）：必须 ``rag:playground:simulate``、
   **落安全事件与审计**、并在响应里回显被模拟者与操作者（`05` 称之为"高危"）。

⚠️ Schema 里**没有调试历史表**（31 张表已冻结），因此 ``history`` 用 ``ekbs_cache``
做环形缓冲（TTL 7 天、最多 50 条）—— 它是**临时排障数据**。

``POST /rag/debug/query``（完整作答）会**额外**写入 ``ekbs_qa_*`` 审计表
（``channel='playground'``），与正式 ``/qa/chat`` 同口径，便于持续改进与分析；
仅改写/仅检索仍只进环形缓冲，避免刷爆审计。
参数模板（``/rag/param-presets``）与反馈（``/debug/feedback``）同样缺表，
本实现**不做**并在 README 的待确认里列出（新增表需先改 `01` §5 与 `00` §9.1）。
"""

from __future__ import annotations

import time
from typing import Any, Mapping

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ekbs.api.auth import INTERNAL_TOKEN_HEADER, INTERNAL_USER_HEADER
from ekbs.api.qa import _authenticate
from ekbs.audit import AuditService, TurnRecord
from ekbs.errors import PermissionDenied
from ekbs.ingest.chunker import count_tokens
from ekbs.logging import get_logger, trace_id_var
from ekbs.permission.console import is_console_role, widen_for_console
from ekbs.retrieval.pipeline import Citation, RetrievalOverrides
from ekbs.session import rewrite_debug_payload

router = APIRouter(tags=["playground"])
log = get_logger(component="api.playground")

HISTORY_KEY = "ekbs:rag:debug_history"
HISTORY_LIMIT = 50
HISTORY_TTL = 7 * 86400


def _principal(request: Request, headers: dict[str, str | None], code: str) -> tuple[Any, Any]:
    runtime = request.app.state.runtime
    user = _authenticate(request, headers)
    try:
        principal = runtime.authz.require(user.user_id, code)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return user, principal


def _h(authorization: str | None, token: str | None, user_id: str | None) -> dict[str, str | None]:
    return {
        "authorization": authorization,
        INTERNAL_TOKEN_HEADER.lower(): token,
        INTERNAL_USER_HEADER.lower(): user_id,
    }


class DebugRequest(BaseModel):
    query: str = Field(min_length=1)
    conversation_id: str | None = None
    #: 调参覆盖（都不给就用配置值）
    dense_top_k: int | None = Field(default=None, ge=1, le=500)
    sparse_top_k: int | None = Field(default=None, ge=1, le=500)
    rrf_k: int | None = Field(default=None, ge=1, le=1000)
    rerank_enabled: bool | None = None
    rerank_top_n: int | None = Field(default=None, ge=1, le=100)
    rerank_keep: int | None = Field(default=None, ge=1, le=100)
    rerank_min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    parent_expand: bool | None = None
    #: 作答模式：prose（默认）| numeric（取数模式，见 ekbs/retrieval/numeric.py）
    #: 管理台手动切换：仅 prose / numeric（不用 auto，避免调试时意图路由干扰对照）
    mode: str = Field(default="prose", pattern="^(prose|numeric)$")

    def overrides(self) -> RetrievalOverrides:
        return RetrievalOverrides(
            dense_top_k=self.dense_top_k, sparse_top_k=self.sparse_top_k, rrf_k=self.rrf_k,
            rerank_enabled=self.rerank_enabled, rerank_top_n=self.rerank_top_n,
            rerank_keep=self.rerank_keep, rerank_min_score=self.rerank_min_score,
            parent_expand=self.parent_expand,
        )


class SimulateRequest(DebugRequest):
    user_id: int = Field(gt=0, description="被模拟用户的 user_id")
    reason: str = Field(min_length=1, max_length=200, description="模拟原因（写审计）")


def _chunk_view(chunk: Any) -> dict[str, Any]:
    return {
        "chunk_id": chunk.chunk_id,
        "doc_id": chunk.doc_id,
        "shard_id": chunk.shard_id,
        "doc_title": chunk.doc_title,
        "chunk_type": chunk.chunk_type,
        "heading_path": chunk.heading_path,
        "page_from": chunk.page_from,
        "page_to": chunk.page_to,
        "dense_rank": chunk.dense_rank,
        "sparse_rank": chunk.sparse_rank,
        "rrf_score": round(chunk.rrf_score, 8),
        "rerank_score": chunk.rerank_score,
        "figure_id": getattr(chunk, "figure_id", None),
        "image_path": getattr(chunk, "image_path", None),
        # 父块/整表扩展来的上下文块：记录它由哪个精排候选扩展而来（None = 自己就是候选）
        "expanded_from": getattr(chunk, "expanded_from", None),
    }


def _prompt_view(answer: Any) -> dict[str, Any] | None:
    """**发给模型的提示词全文**（system 已内联资料段 + user），供调试台逐字核对。

    ``context_chunks`` 只给"用了哪几块"的元数据；这里给的是**逐字发出的字符串**，
    与 ``generate()`` 里构造的 ``messages`` 是同一份快照（不是事后重建，避免漂移）。
    正常问答不采集，命中缓存也无法重建 —— 此时返回 ``None``，前端显示"本次未采集"。
    """
    messages = list(getattr(answer, "prompt_messages", None) or [])
    if not messages:
        return None
    system = next((m.get("content") or "" for m in messages if m.get("role") == "system"), "")
    user = next((m.get("content") or "" for m in reversed(messages) if m.get("role") == "user"), "")
    return {
        "messages": messages,
        "system": system,
        "user": user,
        "system_tokens": count_tokens(system),
        "user_tokens": count_tokens(user),
        "history_count": max(0, len(messages) - 2),
    }

def _rerank_rank_map(result: Any) -> dict[int, int]:
    """``chunk_id → 1-based 精排名次``。

    ``stage_debug['rerank']['scores']`` 已按 rerank 降序，序号即名次；精排被关闭/
    降级时该字段为空，此时名次一律 ``None``（不伪造）。
    """
    scores = ((getattr(result, "stage_debug", None) or {}).get("rerank") or {}).get("scores") or []
    ranks: dict[int, int] = {}
    for index, item in enumerate(scores, start=1):
        chunk_id = item.get("chunk_id") if isinstance(item, dict) else None
        if chunk_id is not None:
            ranks[int(chunk_id)] = index
    return ranks


def _chunk_views_with_source_rank(result: Any) -> list[dict[str, Any]]:
    """最终上下文块视图 + ``source_rerank_rank``（扩展块看来源块的名次）。"""
    ranks = _rerank_rank_map(result)
    views: list[dict[str, Any]] = []
    for chunk in result.chunks:
        view = _chunk_view(chunk)
        source_id = (
            chunk.expanded_from if getattr(chunk, "expanded_from", None) is not None
            else chunk.chunk_id
        )
        view["source_rerank_rank"] = ranks.get(int(source_id))
        views.append(view)
    return views


def _context_chunk_views(answer: Any) -> list[dict[str, Any]]:
    """**模型实际看到的上下文**（``_fit_prompt`` 裁剪后进 prompt 的块，按 ``[n]`` 顺序）。

    为什么需要：``citations`` 只说明模型引用了哪几块，不等于它看到了哪几块。
    实测 doc 205 的 prompt 有 3 块、答案只引用 2 块，用户因此误判第三块「没发给模型」。
    ``index`` 是 1-based 的 prompt 编号（= 引用编号），``cited`` 由引用集合反推。
    """
    ranks = _rerank_rank_map(getattr(answer, "retrieval", None))
    cited_indices = {int(c.cite_index) for c in (getattr(answer, "citations", None) or [])}
    views: list[dict[str, Any]] = []
    for index, chunk in enumerate(getattr(answer, "context_chunks", None) or [], start=1):
        expanded_from = getattr(chunk, "expanded_from", None)
        source_id = expanded_from if expanded_from is not None else chunk.chunk_id
        views.append(
            {
                "index": index,
                "chunk_id": chunk.chunk_id,
                "chunk_type": chunk.chunk_type,
                "doc_title": chunk.doc_title,
                "heading_path": chunk.heading_path,
                "token_count": count_tokens(chunk.content or ""),
                "rerank_score": chunk.rerank_score,
                # 上下文块 ← 精排来源块：父块/表容器不在精排候选里，必须显式给出溯源
                "source_chunk_id": expanded_from,
                "source_rerank_rank": ranks.get(int(source_id)),
                "cited": index in cited_indices,
            }
        )
    return views


def _citation_views(runtime: Any, citations: list[Any]) -> list[dict[str, Any]]:
    """调试台引用：补 doc_id / 多模态索引标识，便于直达看块。"""
    figure_ids = [
        int(c.chunk_id)
        for c in citations
        if getattr(c, "figure_id", None) or getattr(c, "image_path", None)
    ]
    indexed: set[int] = set()
    figure_index = getattr(runtime, "figure_index", None)
    if figure_ids and figure_index is not None:
        try:
            indexed = figure_index.contains(figure_ids)
        except Exception as exc:  # noqa: BLE001
            log.warning("figure_mm_contains_failed", error=str(exc)[:160])
    views: list[dict[str, Any]] = []
    for c in citations:
        is_figure = bool(getattr(c, "figure_id", None) or getattr(c, "image_path", None))
        views.append(
            {
                "cite_index": c.cite_index,
                "chunk_id": c.chunk_id,
                "doc_id": c.doc_id,
                "doc_title": c.doc_title,
                "page_from": c.page_from,
                "heading_path": getattr(c, "heading_path", None),
                "acl_result": c.acl_result,
                "page_check": c.page_check,
                # ⚠️ 图片字段不能省：前端靠 chunk_id 取 `GET /assets/figure/{chunk_id}`
                "figure_id": c.figure_id,
                "image_path": c.image_path,
                "figure_mm_indexed": (int(c.chunk_id) in indexed) if is_figure else False,
                # chunk_id = 上下文块；source_chunk_id = 精排来源块（扩展过才有值）
                "source_chunk_id": getattr(c, "source_chunk_id", None),
            }
        )
    return views


#: 耗时条次要信息（管理台折叠面板页脚）
_PIPELINE_MONITOR_STEPS: tuple[tuple[str, str], ...] = (
    ("session", "会话加载"),
    ("rewrite", "查询改写"),
    ("rewrite_context_llm", "上下文改写 LLM"),
    ("rewrite_polish", "单轮润色 LLM"),
    ("query_expand", "扩写变体 LLM"),
    ("embed", "向量化"),
    ("recall", "召回"),
    ("rerank", "精排"),
    ("expand", "扩展"),
    ("retrieve_total", "检索合计"),
    ("generate", "答案生成"),
    ("ttft", "首字 TTFT"),
    ("output_gate", "输出门禁"),
    ("wall", "端到端墙钟"),
)


def _answer_timings_ms(answer: Any) -> dict[str, float]:
    """调试台统一耗时口径：以 ``pipeline_timings_ms`` 为准（提问 → 作答墙钟）。"""
    stamp = dict(getattr(answer, "pipeline_timings_ms", None) or {})
    if stamp:
        return stamp
    retrieval = getattr(answer, "retrieval", None)
    retrieve = dict(getattr(retrieval, "timings_ms", None) or {})
    return {
        "session": 0.0,
        "rewrite": 0.0,
        "embed": float(retrieve.get("embed") or 0),
        "recall": float(retrieve.get("recall") or 0),
        "rerank": float(retrieve.get("rerank") or 0),
        "expand": float(retrieve.get("expand") or 0),
        "retrieve_total": float(retrieve.get("total") or 0),
        "generate": float(getattr(answer, "total_ms", 0) or 0),
        "ttft": float(getattr(answer, "ttft_ms", 0) or 0),
        "output_gate": 0.0,
        "wall": float(getattr(answer, "total_ms", 0) or 0),
    }


def _analysis_citations(answer: Any) -> list[Citation]:
    """输出门禁清空引用后，用门禁前快照供调试台分析。"""
    if answer.citations:
        return list(answer.citations)
    raw = (getattr(answer, "output_gate_debug", None) or {}).get("citations_before_gates") or []
    out: list[Citation] = []
    for item in raw:
        if isinstance(item, dict):
            out.append(Citation(**item))
    return out


def _analysis_faithfulness(answer: Any) -> dict[str, Any]:
    fg = dict(getattr(answer, "faithfulness", None) or {})
    if fg:
        return fg
    pre = (getattr(answer, "output_gate_debug", None) or {}).get("faithfulness_before_gates")
    return dict(pre) if isinstance(pre, dict) else fg


def _model_output_for_analysis(answer: Any) -> str | None:
    """用户可见答案可能被门禁模板替换；调试台需要模型原文。"""
    pre = (getattr(answer, "answer_before_gates", None) or "").strip()
    if pre:
        return pre
    refused = bool(getattr(answer, "refused", False))
    reason = str(getattr(answer, "refusal_reason", "") or "")
    if refused and reason not in {
        "answer_text_evidence_missing",
        "answer_number_evidence_missing",
    }:
        body = (getattr(answer, "answer", None) or "").strip()
        return body or None
    return None


def _rewrite_prompts_for_monitor(rewrite_dbg: Mapping[str, Any] | None) -> dict[str, str]:
    """管理台「查询改写」必须能看见提示词；调试字段缺失时回落 session 静态模板。"""
    raw = dict((rewrite_dbg or {}).get("prompts") or {})
    if raw.get("rewrite_pipeline_system") or raw.get("context_rewrite_system"):
        return {str(k): str(v) for k, v in raw.items() if v is not None}
    from ekbs.session import RewriteResult, rewrite_debug_payload

    fallback = rewrite_debug_payload(
        RewriteResult(
            original=str((rewrite_dbg or {}).get("original") or ""),
            rewritten=str((rewrite_dbg or {}).get("rewritten") or ""),
            strategy=str((rewrite_dbg or {}).get("strategy") or "heuristic"),
        ),
        None,
    )
    out = dict(fallback.get("prompts") or {})
    out.update({str(k): str(v) for k, v in raw.items() if v is not None})
    return out


def _query_rewrite_debug_view(answer: Any) -> dict[str, Any]:
    """序列化 ``query_rewrite_debug``，保证 ``prompts`` 始终非空。"""
    dbg = dict(getattr(answer, "query_rewrite_debug", None) or {})
    dbg["prompts"] = _rewrite_prompts_for_monitor(dbg)
    return dbg


def _pipeline_monitor(answer: Any, *, query: str, answer_text: str | None = None) -> dict[str, Any]:
    """管理台全过程监控：**内容流**（问题 → 改写 → rerank 块 → 回答）+ 次要耗时。

    前端用 Collapse 按条目折叠查看；耗时只作页脚旁注，不是主视图。
    """
    retrieval = getattr(answer, "retrieval", None)
    stage = dict(getattr(retrieval, "stage_debug", None) or {})
    rewrite_dbg = dict(getattr(answer, "query_rewrite_debug", None) or {})
    rewritten = str(
        rewrite_dbg.get("rewritten") or getattr(answer, "rewritten_query", "") or ""
    ).strip()
    original = str(rewrite_dbg.get("original") or query).strip() or query
    if not rewritten:
        rewritten = original
    query_variants = list(rewrite_dbg.get("sparse_variants") or rewrite_dbg.get("variants") or [])

    rerank_stage = dict(stage.get("rerank") or {})
    keep = rerank_stage.get("keep")
    min_score = rerank_stage.get("min_score")
    keep_n = int(keep) if isinstance(keep, (int, float)) else None
    min_s = float(min_score) if isinstance(min_score, (int, float)) else None
    # min_score：达标叶子全部进入，名次不再按 keep 标成「超 keep」
    admit_all = rerank_stage.get("admit_mode") == "min_score"
    by_id = {
        int(c.chunk_id): c
        for c in list(getattr(retrieval, "chunks", None) or [])
        if getattr(c, "chunk_id", None) is not None
    }
    for c in list(getattr(answer, "context_chunks", None) or []):
        cid = getattr(c, "chunk_id", None)
        if cid is not None and int(cid) not in by_id:
            by_id[int(cid)] = c

    rerank_chunks: list[dict[str, Any]] = []
    for index, row in enumerate(list(rerank_stage.get("scores") or [])):
        if not isinstance(row, dict):
            continue
        cid_raw = row.get("chunk_id")
        if cid_raw is None:
            continue
        cid = int(cid_raw)
        score_raw = row.get("rerank_score")
        score = float(score_raw) if isinstance(score_raw, (int, float)) else None
        chunk = by_id.get(cid)
        below = min_s is not None and score is not None and score < min_s
        over_keep = (not admit_all) and keep_n is not None and index >= keep_n
        if below:
            decision = "below_threshold"
        elif over_keep:
            decision = "over_keep"
        elif score is not None:
            decision = "kept"
        else:
            decision = "unknown"
        preview = str(row.get("preview") or "").strip()
        if not preview and chunk is not None:
            preview = (getattr(chunk, "content", None) or "").strip()[:280]
        rerank_chunks.append(
            {
                "rank": index + 1,
                "chunk_id": cid,
                "rerank_score": score,
                "doc_title": row.get("doc_title")
                or getattr(chunk, "doc_title", None)
                or "",
                "heading_path": row.get("heading_path")
                or getattr(chunk, "heading_path", None)
                or "",
                "chunk_type": row.get("chunk_type")
                or getattr(chunk, "chunk_type", None)
                or "",
                "preview": preview,
                "decision": decision,
            }
        )

    timings = _answer_timings_ms(answer)
    steps = [
        {"key": key, "label": label, "ms": float(timings[key])}
        for key, label in _PIPELINE_MONITOR_STEPS
        if key in timings
    ]
    text = answer_text if answer_text is not None else str(getattr(answer, "answer", "") or "")
    return {
        "question": query,
        "rewrite": {
            "original": original,
            "rewritten": rewritten,
            "history_used": bool(
                rewrite_dbg.get("used_history") or getattr(answer, "history_used", False)
            ),
            "strategy": rewrite_dbg.get("strategy"),
            "intent": rewrite_dbg.get("intent"),
            "variants": query_variants,
            "dense_variants": list(rewrite_dbg.get("dense_variants") or []),
            "trace": list(rewrite_dbg.get("trace") or []),
            "timings_ms": dict(rewrite_dbg.get("timings_ms") or {}),
            # 提示词模板必须下发；即使 query_rewrite_debug 缺字段也回落静态模板
            "prompts": _rewrite_prompts_for_monitor(rewrite_dbg),
        },
        "rerank_chunks": rerank_chunks,
        "rerank_meta": {
            "enabled": rerank_stage.get("enabled"),
            "keep": keep_n,
            "min_score": min_s,
            "admit_mode": "min_score" if admit_all else rerank_stage.get("admit_mode"),
            "count": len(rerank_chunks),
        },
        "answer": text,
        "refused": bool(getattr(answer, "refused", False)),
        "refusal_reason": getattr(answer, "refusal_reason", None),
        "intent": getattr(answer, "intent", None),
        "mode_used": getattr(answer, "mode_used", None),
        "model": getattr(answer, "model", None),
        "cache_hit": "answer_cache_hit" in list(getattr(answer, "degraded", None) or []),
        "prompt_tokens": int(getattr(answer, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(answer, "completion_tokens", 0) or 0),
        "steps": steps,
        "timings_ms": timings,
    }


async def _record_history(runtime: Any, entry: dict[str, Any]) -> None:
    """调试历史（`ekbs_cache` 环形缓冲；Schema 无专用表，见模块 docstring）。"""
    history = await runtime.cache.get(HISTORY_KEY)
    items = history if isinstance(history, list) else []
    items.insert(0, entry)
    await runtime.cache.set(HISTORY_KEY, items[:HISTORY_LIMIT], ttl=HISTORY_TTL)


@router.post("/rag/debug/rewrite")
async def debug_rewrite(
    payload: DebugRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """只跑查询改写（多轮指代消解），看检索到底用了什么查询。"""
    user, _ = _principal(
        request, _h(authorization, x_internal_token, x_internal_user_id), "rag:playground:run"
    )
    runtime = request.app.state.runtime
    history: list[dict[str, str]] = []
    if payload.conversation_id:
        history = runtime.sessions.load(payload.conversation_id, user.dingtalk_userid)
    rewrite = await runtime.pipeline._rewrite(  # noqa: SLF001
        payload.query, history, collect_debug=True
    )
    body = rewrite_debug_payload(rewrite, getattr(runtime.pipeline, "rewriter", None))
    body["history_turns"] = len(history)
    return JSONResponse(body)


@router.post("/rag/debug/retrieve")
async def debug_retrieve(
    payload: DebugRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """逐环节看召回：分片路由 → 稠密/稀疏召回 → RRF → rerank → C5。"""
    user, _ = _principal(
        request, _h(authorization, x_internal_token, x_internal_user_id), "rag:playground:run"
    )
    runtime = request.app.state.runtime
    perm = await runtime.perm_context(user.user_id)
    if is_console_role(runtime.authz.load(user.user_id).roles):
        perm = widen_for_console(perm, runtime.db)
    result = await runtime.pipeline.retrieve(
        payload.query, perm, overrides=payload.overrides(), collect_debug=True
    )
    body = {
        "query": payload.query,
        "operator": user.user_id,
        "perm_fingerprint": perm.fingerprint,
        "visible_shards": list(perm.visible_shard_ids),
        "clearance": perm.clearance,
        "refused": result.refused,
        "refusal_reason": result.refusal_reason,
        "candidate_count": result.candidate_count,
        "c5_dropped": result.c5_dropped,
        "top_score": result.top_score,
        "degraded": result.degraded,
        "timings_ms": result.timings_ms,
        "stages": result.stage_debug,
        "chunks": _chunk_views_with_source_rank(result),
    }
    # 上下文扩展明细优先用 pipeline 在 collect_debug 时写入的 stages.expand
    #（含 collapsed_kept_ids）。旧路径/拒答提前返回时可能没有，这里兜底补一份。
    if not (result.stage_debug or {}).get("expand"):
        ranks = _rerank_rank_map(result)
        params = (result.stage_debug.get("params") or {}) if result.stage_debug else {}
        expanded_entries: list[dict[str, Any]] = []
        for chunk in result.chunks:
            source_id = getattr(chunk, "expanded_from", None)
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
        result.stage_debug["expand"] = {
            "enabled": bool(params.get("parent_expand")),
            "deduped": result.deduped_chunks,
            "expanded": expanded_entries,
        }
    await _record_history(
        runtime,
        {
            "at": int(time.time()),
            "kind": "retrieve",
            "operator": user.user_id,
            "query": payload.query,
            "chunks": len(result.chunks),
            "refused": result.refused,
        },
    )
    return JSONResponse(body)


@router.post("/rag/debug/query")
async def debug_query(
    payload: DebugRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """完整链路（改写 → 检索 → 生成），返回各阶段结构化结果。

    传入 ``conversation_id`` 时走正式多轮：读/写 ``ekbs_session_ctx``、查询改写
    （历史只用于改写，不进生成 prompt）。不传则仍是单轮（与改前行为兼容）。
    """
    user, _ = _principal(
        request, _h(authorization, x_internal_token, x_internal_user_id), "rag:playground:run"
    )
    runtime = request.app.state.runtime
    perm = await runtime.perm_context(user.user_id)
    if is_console_role(runtime.authz.load(user.user_id).roles):
        perm = widen_for_console(perm, runtime.db)
    # 调试台必须看见 stages：关答案缓存 + collect_debug；调参仍只作用于本次
    answer = await runtime.pipeline.answer(
        payload.query,
        perm,
        conversation_id=payload.conversation_id,
        use_cache=False,
        overrides=payload.overrides(),
        collect_debug=True,
        mode=payload.mode,
    )
    result = answer.retrieval
    # 落正式审计（channel=playground），管理台「问答日志」可筛到；此前只进 cache 环形缓冲会丢
    audit: AuditService = runtime.audit
    session_id, turn = audit.resolve_session(
        perm,
        channel="playground",
        conversation_id=payload.conversation_id,
        ttl_seconds=runtime.sessions.ttl_seconds,
    )
    audit.record_turn(
        TurnRecord(
            session_id=session_id,
            user_id=perm.user_id,
            dt_userid=perm.dingtalk_userid,
            channel="playground",
            conversation_id=payload.conversation_id,
            perm_fingerprint=perm.fingerprint,
            clearance=perm.clearance,
            turn=turn,
        ),
        question=payload.query,
        answer=answer,
        trace_id=trace_id_var.get() or "",
    )
    await _record_history(
        runtime,
        {
            "at": int(time.time()),
            "kind": "query",
            "operator": user.user_id,
            "query": payload.query,
            "rewritten": answer.rewritten_query,
            "history_used": answer.history_used,
            "conversation_id": payload.conversation_id,
            "chunks": len(result.chunks),
            "refused": answer.refused,
            "session_id": session_id,
        },
    )
    answer_text = answer.answer
    suggested_questions: list[str] = []
    if answer.refused:
        from ekbs.discovery import format_refusal_hints, suggested_questions as _suggest

        hints = _suggest(runtime, perm, limit=3, query=payload.query, for_refusal=True)
        suggested_questions = [s["question"] for s in hints]
        footer = format_refusal_hints(hints)
        if footer and "你可以试试问" not in (answer_text or ""):
            answer_text = (answer_text or "未找到可靠依据。").rstrip() + footer

    # 模型实际看到的上下文（[n] 顺序）；引用只是它的子集 —— 两者分开展示才不会
    # 让人把"没被引用的上下文块"误判成"没发给模型"（doc 205 的 35281）。
    context_chunks = _context_chunk_views(answer)
    return JSONResponse(
        {
            "query": payload.query,
            "rewritten_query": answer.rewritten_query,
            "history_used": answer.history_used,
            "conversation_id": payload.conversation_id,
            "session_id": session_id,
            "turn": turn,
            "answer": answer_text,
            "refused": answer.refused,
            "refusal_reason": answer.refusal_reason,
            "suggested_questions": suggested_questions,
            "model": answer.model,
            "prompt_tokens": answer.prompt_tokens,
            "completion_tokens": answer.completion_tokens,
            # 取数模式（mode=numeric）的结构化结果：值/单位/页码/原文片段/是否通过抄写校验
            "numeric": answer.numeric,
            "mode": payload.mode,
            "mode_used": answer.mode_used,
            "intent": answer.intent,
            "citations": _citation_views(runtime, _analysis_citations(answer)),
            # 「模型上下文」：prompt 里 [1]..[N] 的块（index 即引用编号），
            # cited=false 只表示模型没引用它，不代表它没被发送。
            "context_chunks": context_chunks,
            "context_tokens": sum(item["token_count"] for item in context_chunks),
            "prompt": _prompt_view(answer),
            "available_figures": list(
                answer.available_figures or answer.figure_attachments or []
            ),
            "figure_attachments": list(
                answer.available_figures or answer.figure_attachments or []
            ),
            "faithfulness": _analysis_faithfulness(answer),
            "model_output": _model_output_for_analysis(answer),
            "output_gate_debug": dict(getattr(answer, "output_gate_debug", None) or {}),
            "query_rewrite_debug": _query_rewrite_debug_view(answer),
            "stages": result.stage_debug,
            "pipeline_monitor": _pipeline_monitor(
                answer, query=payload.query, answer_text=answer_text
            ),
            "timings_ms": _answer_timings_ms(answer),
        }
    )


@router.post("/rag/debug/simulate")
async def debug_simulate(
    payload: SimulateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """**以指定用户身份检索**（`05` 标注为高危）。

    安全处理三件事，缺一不可：

    1. 权限点是 ``rag:playground:simulate``（**仅 super_admin**）；
    2. 写 ``ekbs_security_event``（high）与 ``ekbs_perm_change_log``，让"谁模拟了谁"可回溯；
    3. 响应里同时回显 ``operator`` 与 ``simulated_user``，结果里带被模拟者的可见分片 ——
       这样排障时能直接看出"他为什么看不到/看得到"。
    """
    user, _ = _principal(
        request, _h(authorization, x_internal_token, x_internal_user_id),
        "rag:playground:simulate",
    )
    runtime = request.app.state.runtime
    try:
        target = await runtime.perm_context(payload.user_id)
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail=f"目标用户不可用：{exc}") from exc

    runtime.gate.record_security_event(
        "permission_simulated",
        user_id=user.user_id,
        severity="high",
        detail={
            "operator": user.user_id,
            "simulated_user": payload.user_id,
            "query": payload.query[:200],
            "reason": payload.reason,
        },
    )
    with runtime.db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_perm_change_log(operator_id, object_type, object_id, change_type, "
            "field, old_value, new_value, reason) "
            "VALUES (?, 'user', ?, 'simulate', 'retrieval', '', ?, ?)",
            (user.user_id, str(payload.user_id), payload.query[:100], payload.reason),
        )
        conn.commit()

    # 以被模拟用户的身份走**完整问答**（检索 + 生成），不只是检索：
    # 管理台要验证的是"他问这句会得到什么答复"，只回 chunks 验证不了拒答/引用/忠实度。
    answer = await runtime.pipeline.answer(
        payload.query,
        target,
        use_cache=False,
        overrides=payload.overrides(),
        collect_debug=True,
        mode=payload.mode,
    )
    result = answer.retrieval
    # 与 /rag/debug/query 同形：模拟作答也要能看出「模型实际看到了哪几块」
    context_chunks = _context_chunk_views(answer)
    return JSONResponse(
        {
            "operator": user.user_id,
            "simulated_user": payload.user_id,
            "reason": payload.reason,
            "simulated_perm": {
                "clearance": target.clearance,
                "dept_chain": list(target.dept_chain),
                "visible_shards": list(target.visible_shard_ids),
                "fingerprint": target.fingerprint,
            },
            "query": payload.query,
            # 与 /rag/debug/query **同形**：前端复用同一套答案/引用/阶段/忠实度渲染
            "rewritten_query": answer.rewritten_query,
            "history_used": answer.history_used,
            "answer": answer.answer,
            "refused": answer.refused,
            "refusal_reason": answer.refusal_reason,
            "model": answer.model,
            "citations": _citation_views(runtime, _analysis_citations(answer)),
            "context_chunks": context_chunks,
            "context_tokens": sum(item["token_count"] for item in context_chunks),
            "prompt": _prompt_view(answer),
            "available_figures": list(
                answer.available_figures or answer.figure_attachments or []
            ),
            "figure_attachments": list(
                answer.available_figures or answer.figure_attachments or []
            ),
            "degraded": [*result.degraded, *answer.degraded],
            "mode": payload.mode,
            "mode_used": answer.mode_used,
            "intent": answer.intent,
            "numeric": answer.numeric,
            "faithfulness": _analysis_faithfulness(answer),
            "model_output": _model_output_for_analysis(answer),
            "output_gate_debug": dict(getattr(answer, "output_gate_debug", None) or {}),
            "query_rewrite_debug": _query_rewrite_debug_view(answer),
            "stages": result.stage_debug,
            "pipeline_monitor": _pipeline_monitor(
                answer, query=payload.query, answer_text=answer.answer
            ),
            "timings_ms": _answer_timings_ms(answer),
            "chunks": [_chunk_view(chunk) for chunk in result.chunks],
        }
    )


@router.get("/rag/debug/history")
async def debug_history(
    request: Request,
    limit: int = Query(default=20, ge=1, le=50),
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """调试历史（临时排障数据，``ekbs_cache`` 里 TTL 7 天；Schema 无专用表）。"""
    _principal(
        request, _h(authorization, x_internal_token, x_internal_user_id), "rag:playground:run"
    )
    runtime = request.app.state.runtime
    items = await runtime.cache.get(HISTORY_KEY)
    items = items if isinstance(items, list) else []
    return JSONResponse(
        {
            "items": items[:limit],
            "count": len(items),
            "retention": "ekbs_cache TTL 7 天 / 最多 50 条（Schema 无调试历史表）",
        }
    )


@router.get("/rag/debug/shards")
async def debug_shards(
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """当前用户的分片路由结果与逐条原因（排障「他为什么命不中」的第一步）。"""
    user, _ = _principal(
        request, _h(authorization, x_internal_token, x_internal_user_id), "rag:playground:run"
    )
    runtime = request.app.state.runtime
    routing = await __import__("asyncio").to_thread(runtime.router.route, user.user_id)
    return JSONResponse(
        {
            "user_id": user.user_id,
            "clearance": routing.clearance,
            "dept_chain": list(routing.dept_chain),
            "visible_shards": list(routing.visible_shard_ids),
            "acl_allow_shards": sorted(routing.acl_allow_shards),
            "acl_deny_shards": sorted(routing.acl_deny_shards),
            "matched_dept_codes": sorted(routing.matched_dept_codes),
            "registered_shards": [
                {
                    "shard_id": row.shard_id, "dept_code": row.dept_code, "level": row.level,
                    "status": row.status,
                }
                for row in runtime.shards.registry()
            ],
            "warnings": list(routing.warnings),
        }
    )
