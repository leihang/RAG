"""管理台**只读**运维接口 —— 路径与权限点严格取自 `05` §8.1/§8.2 的权威映射表。

为什么先做只读的那几条：没有它们，运维只能靠 SQL 直连生产库（`01` §16 的运维命令清单就是
这么写的），既容易误改、又无法按角色授权。有了这几条，「看审计 / 看趋势 / 看分片健康」
就能交给 auditor 角色去做，而不用给他数据库账号。

| 端点 | 权限点（`05` §8.2） |
|---|---|
| ``GET /api/v1/logs/qa/sessions`` | ``audit:qa:read`` |
| ``GET /api/v1/logs/qa/sessions/{session_id}`` | ``audit:qa:read`` |
| ``GET /api/v1/audit/security-events`` | ``audit:qa:read_all`` |
| ``GET /api/v1/dashboard/overview`` | ``sys:dashboard:read`` |
| ``GET /api/v1/system/health`` | ``sys:health:read`` |
| ``GET /api/v1/system/shards`` | ``sys:health:read`` |
| ``GET /api/v1/docs/documents`` | ``doc:document:read`` |
| ``GET /api/v1/docs/recommends`` | ``doc:document:read`` |

**两条安全约束**（都在实现里）：

* 审计与文档接口**不接受调用方指定「以谁的身份看」** —— 管理台看到的是**全量**审计，
  因此必须由服务端按权限点判定，而不是按请求参数；
* 审计内容**不回传片段全文**（`ekbs_qa_citation` 只存 hash 与页码，`01` §5.4 的设计意图），
  本模块照此返回，不做"顺手查一下 chunk 正文"这种事。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from ekbs.api.auth import INTERNAL_TOKEN_HEADER, INTERNAL_USER_HEADER
from ekbs.api.qa import _authenticate
from ekbs.authz import SUPER_ADMIN
from ekbs.errors import PermissionDenied
from ekbs.logging import get_logger
from ekbs.permission.console import is_console_role, widen_for_console
from ekbs.observability.alerts import ALERT_RULES, evaluate_all
from ekbs.observability.qa_window import (
    EXCLUDED_QA_CHANNELS,
    parse_window_bounds,
    summarize_qa_window,
)
import contextlib

router = APIRouter(tags=["admin"])
log = get_logger(component="api.admin")

#: 分页护栏：再大也不许一次拉全库
MAX_PAGE_SIZE = 200

#: 拒答按答案正文判定，与问答日志、区间看板同一句 SQL。
#: 历史 ``refused=1`` 有一批误判，不能直接数标记。
_REFUSAL_ANSWER_SQL = (
    "m.answer IS NULL OR TRIM(m.answer) = '' "
    "OR ltrim(TRIM(m.answer), '*#>-—・ 「『') LIKE '未找到可靠依据%' "
    "OR ltrim(TRIM(m.answer), '*#>-—・ 「『') LIKE '对不起%' "
    "OR ltrim(TRIM(m.answer), '*#>-—・ 「『') LIKE '没有找到%'"
)


def _rewrite_prompts(raw: Any) -> list[Any] | None:
    """审计列是 JSON 文本。NULL 表示这条记录早于该列，空数组表示没调用改写模型。"""
    if raw is None or raw == "":
        return None
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, list) else None


def _principal(request: Request, headers: dict[str, str | None], code: str) -> Any:
    """鉴权（401）→ 授权（403）→ 返回 ``Principal``。"""
    runtime = request.app.state.runtime
    user = _authenticate(request, headers)
    try:
        return runtime.authz.require(user.user_id, code)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _page(limit: int, offset: int) -> tuple[int, int]:
    return max(1, min(int(limit), MAX_PAGE_SIZE)), max(0, int(offset))


# ---------------------------------------------------------------------------
# 问答日志与审计（05 §8.1 的 /logs/qa/*）
# ---------------------------------------------------------------------------


@router.get("/logs/qa/sessions")
async def list_qa_sessions(
    request: Request,
    user_id: int | None = Query(default=None),
    channel: str | None = Query(default=None),
    since: str | None = Query(default=None, description="YYYY-MM-DD"),
    limit: int = Query(default=50),
    offset: int = Query(default=0),
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """问答会话列表（审计只读）。"""
    principal = _principal(
        request,
        {
            "authorization": authorization,
            INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
            INTERNAL_USER_HEADER.lower(): x_internal_user_id,
        },
        "audit:qa:read",
    )
    runtime = request.app.state.runtime
    limit, offset = _page(limit, offset)
    where = ["1=1"]
    params: list[Any] = []
    if user_id is not None:
        where.append("s.user_id = ?")
        params.append(int(user_id))
    if channel:
        where.append("s.channel = ?")
        params.append(str(channel))
    if since:
        where.append("s.started_at >= ?")
        params.append(f"{since} 00:00:00")
    # 按**最后活动时间**排序：同一会话可以持续很久（多轮追问），按 started_at 排会把
    # "刚问完、但会话开得早"的记录压到列表底部，用户会以为"最新的问答没进日志"。
    # 同时把逐轮问题/拒答从 ekbs_qa_message 汇总上来（会话表本身没有这两列），
    # 并 JOIN 用户表带出昵称 —— 只给数字 user_id 时运维分不清是钉钉用户还是管理台本地账号。
    #
    # 拒答按**答案内容**判定，不直接数 `refused=1`：历史记录里有一批旧版
    # `missing_citation` 硬拒留下的误判（refused=1 但答案正常），照搬标记会把
    # 正常回答算成拒答（实测「部分拒答 1/13」里那 1 轮其实是正常回答）。
    refusal_cond = _REFUSAL_ANSWER_SQL
    sql = (
        "SELECT s.session_id, s.user_id, s.dt_userid, u.nick AS user_nick, u.title AS user_title, "
        "u.auth_source, d.name AS dept_name, "
        "s.channel, s.conversation_id, "
        "s.perm_fingerprint, s.clearance_at, s.started_at, s.ended_at, s.message_count, "
        "(SELECT COUNT(*) FROM ekbs_qa_message m WHERE m.session_id = s.session_id "
        f" AND m.role = 'assistant' AND ({refusal_cond})) AS refused_count, "
        "(SELECT COUNT(*) FROM ekbs_qa_message m WHERE m.session_id = s.session_id "
        " AND m.role = 'assistant') AS turn_count, "
        "(SELECT m.question FROM ekbs_qa_message m WHERE m.session_id = s.session_id "
        " AND m.role = 'assistant' ORDER BY m.message_id DESC LIMIT 1) AS last_question, "
        "(SELECT substr(m.answer, 1, 180) FROM ekbs_qa_message m WHERE m.session_id = s.session_id "
        " AND m.role = 'assistant' ORDER BY m.message_id DESC LIMIT 1) AS last_answer, "
        # 最新一轮是否拒答：行上展示的是「最新问题」，拒答状态也必须取**最新一轮**——
        # 否则 22 轮里第 9 轮因问题太模糊被拒，最新一问回答正常，整行仍显示「部分拒答 1/22」。
        "(SELECT CASE WHEN "
        f"({refusal_cond}) THEN 1 ELSE 0 END "
        "FROM ekbs_qa_message m WHERE m.session_id = s.session_id "
        " AND m.role = 'assistant' ORDER BY m.message_id DESC LIMIT 1) AS last_refused, "
        # 最新一轮墙钟：优先 wall_ms（端到端）；旧行无列时回退 total_ms（生成段）
        "(SELECT COALESCE(m.wall_ms, m.total_ms) FROM ekbs_qa_message m "
        "WHERE m.session_id = s.session_id "
        " AND m.role = 'assistant' ORDER BY m.message_id DESC LIMIT 1) AS last_total_ms "
        "FROM ekbs_qa_session s "
        "LEFT JOIN ekbs_user u ON u.user_id = s.user_id "
        "LEFT JOIN ekbs_dept d ON d.dept_id = u.primary_dept_id "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY COALESCE(s.ended_at, s.started_at) DESC LIMIT ? OFFSET ?"
    )
    with runtime.db.sync_connect() as conn:
        rows = [dict(r) for r in conn.execute(sql, (*params, limit, offset)).fetchall()]
        total = int(
            conn.execute(
                f"SELECT COUNT(*) FROM ekbs_qa_session s WHERE {' AND '.join(where)}",
                tuple(params),
            ).fetchone()[0]
        )
    # 指纹只回前 12 位：它是缓存分区键，完整值对审计无用但可用于关联
    for row in rows:
        row["perm_fingerprint"] = str(row["perm_fingerprint"])[:12]
    return JSONResponse(
        {
            "items": rows,
            "total": total,
            "limit": limit,
            "offset": offset,
            "requested_by": principal.user_id,
        }
    )


@router.get("/logs/qa/sessions/{session_id}")
async def get_qa_session(
    session_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """会话详情：消息（含耗时拆解）与引用。"""
    _principal(
        request,
        {
            "authorization": authorization,
            INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
            INTERNAL_USER_HEADER.lower(): x_internal_user_id,
        },
        "audit:qa:read",
    )
    runtime = request.app.state.runtime
    with runtime.db.sync_connect() as conn:
        session = conn.execute(
            "SELECT * FROM ekbs_qa_session WHERE session_id = ?", (session_id,)
        ).fetchone()
        if session is None:
            raise HTTPException(status_code=404, detail="not_found")
        messages = [
            dict(r)
            for r in conn.execute(
                "SELECT message_id, turn, role, question, rewritten_query, answer, model, "
                "prompt_tokens, completion_tokens, ttft_ms, total_ms, wall_ms, retrieve_ms, "
                "rerank_ms, generate_ms, candidate_count, rerank_top_score, refused, trace_id, "
                "context_chunk_ids, rewrite_prompts, created_at "
                "FROM ekbs_qa_message WHERE session_id = ? ORDER BY turn, message_id",
                (session_id,),
            ).fetchall()
        ]
        for message in messages:
            message["rewrite_prompts"] = _rewrite_prompts(message.get("rewrite_prompts"))
        citations = [
            dict(r)
            for r in conn.execute(
                "SELECT c.*, doc.title AS doc_title "
                "FROM ekbs_qa_citation c JOIN ekbs_qa_message m "
                "ON m.message_id = c.message_id "
                "LEFT JOIN ekbs_document doc ON doc.doc_id = c.doc_id "
                "WHERE m.session_id = ? ORDER BY c.message_id, c.cite_index",
                (session_id,),
            ).fetchall()
        ]
        user_row = conn.execute(
            "SELECT u.user_id, u.nick, u.title, u.auth_source, d.name AS dept_name "
            "FROM ekbs_user u LEFT JOIN ekbs_dept d ON d.dept_id = u.primary_dept_id "
            "WHERE u.user_id = ?",
            (session["user_id"],),
        ).fetchone()
        user = dict(user_row) if user_row is not None else None
    body = dict(session)
    body["perm_fingerprint"] = str(body["perm_fingerprint"])[:12]
    return JSONResponse(
        {
            "session": body,
            "user": user,
            "messages": messages,
            "citations": citations,
        }
    )


@router.get("/audit/security-events")
async def list_security_events(
    request: Request,
    event_type: str | None = Query(default=None),
    limit: int = Query(default=50),
    offset: int = Query(default=0),
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """安全事件（越权尝试 / 幻觉引用 / 内容拦截 / 指标告警）。

    权限点是 ``audit:qa:read_all``（`05` §8.2）—— 比普通审计更高一档，
    因为它包含越权与注入尝试的细节。
    """
    _principal(
        request,
        {
            "authorization": authorization,
            INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
            INTERNAL_USER_HEADER.lower(): x_internal_user_id,
        },
        "audit:qa:read_all",
    )
    runtime = request.app.state.runtime
    limit, offset = _page(limit, offset)
    where = ["1=1"]
    params: list[Any] = []
    if event_type:
        where.append("event_type = ?")
        params.append(str(event_type))
    with runtime.db.sync_connect() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT event_id, event_type, user_id, severity, detail, created_at "
                f"FROM ekbs_security_event WHERE {' AND '.join(where)} "
                "ORDER BY event_id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        ]
    return JSONResponse({"items": rows, "limit": limit, "offset": offset})


@router.get("/logs/doc-access")
async def list_doc_access(
    request: Request,
    doc_id: int | None = Query(default=None),
    limit: int = Query(default=50),
    offset: int = Query(default=0),
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """文档访问日志（权限点 ``audit:trace:read``）。"""
    _principal(
        request,
        {
            "authorization": authorization,
            INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
            INTERNAL_USER_HEADER.lower(): x_internal_user_id,
        },
        "audit:trace:read",
    )
    runtime = request.app.state.runtime
    limit, offset = _page(limit, offset)
    where = ["1=1"]
    params: list[Any] = []
    if doc_id is not None:
        where.append("doc_id = ?")
        params.append(int(doc_id))
    with runtime.db.sync_connect() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT log_id, user_id, doc_id, action, channel, ip, ua, result, created_at "
                f"FROM ekbs_doc_access_log WHERE {' AND '.join(where)} "
                "ORDER BY log_id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        ]
    return JSONResponse({"items": rows, "limit": limit, "offset": offset})


# ---------------------------------------------------------------------------
# 看板与系统健康
# ---------------------------------------------------------------------------


@router.get("/dashboard/overview")
async def dashboard_overview(
    request: Request,
    since: str | None = Query(default=None, description="YYYY-MM-DD，含当天"),
    until: str | None = Query(default=None, description="YYYY-MM-DD，含当天"),
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """核心指标卡（权限点 ``sys:dashboard:read``）。

    数据来源是 ``ekbs_metric``（采集作业每 60s 写入）+ 实时聚合。
    ``since`` / ``until`` 只收窄 ``qa_window``（问答运行），文档、分片、磁盘仍是当前快照。
    """
    principal = _principal(
        request,
        {
            "authorization": authorization,
            INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
            INTERNAL_USER_HEADER.lower(): x_internal_user_id,
        },
        "sys:dashboard:read",
    )
    runtime = request.app.state.runtime
    perm = await runtime.perm_context(principal.user_id)
    admin_bypass = SUPER_ADMIN in principal.roles
    if is_console_role(principal.roles) and not admin_bypass:
        perm = widen_for_console(perm, runtime.db)
    # 提问人身份属于问答审计；只有能读问答日志的角色才看得到。
    can_see_askers = principal.has("audit:qa:read")
    try:
        lo, hi = parse_window_bounds(since, until)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    window_where = [
        "m.role = 'assistant'",
        "(s.channel IS NULL OR s.channel NOT IN ("
        + ",".join("?" for _ in EXCLUDED_QA_CHANNELS)
        + "))",
    ]
    window_params: list[Any] = list(EXCLUDED_QA_CHANNELS)
    if lo:
        window_where.append("m.created_at >= ?")
        window_params.append(lo)
    if hi:
        window_where.append("m.created_at < ?")
        window_params.append(hi)
    with runtime.db.sync_connect() as conn:
        latest = {
            str(r["name"]): float(r["value"])
            for r in conn.execute(
                "SELECT name, value FROM ekbs_metric WHERE metric_id IN "
                "(SELECT MAX(metric_id) FROM ekbs_metric GROUP BY name)"
            ).fetchall()
        }
        snapshot_where = (
            "m.role = 'assistant' AND (s.channel IS NULL OR s.channel NOT IN ("
            + ",".join("?" for _ in EXCLUDED_QA_CHANNELS)
            + "))"
        )
        snapshot_from = (
            "FROM ekbs_qa_message m JOIN ekbs_qa_session s ON s.session_id = m.session_id "
            f"WHERE {snapshot_where}"
        )
        qa_total = int(
            conn.execute(
                f"SELECT COUNT(*) {snapshot_from}",
                tuple(EXCLUDED_QA_CHANNELS),
            ).fetchone()[0]
        )
        refused = int(
            conn.execute(
                f"SELECT COUNT(*) {snapshot_from} AND ({_REFUSAL_ANSWER_SQL})",
                tuple(EXCLUDED_QA_CHANNELS),
            ).fetchone()[0]
        )
        docs_published = int(
            conn.execute("SELECT COUNT(*) FROM ekbs_document WHERE status = 'published'").fetchone()[0]
        )
        docs_failed = int(
            conn.execute("SELECT COUNT(*) FROM ekbs_document WHERE status = 'failed'").fetchone()[0]
        )
        pending_review = int(
            conn.execute("SELECT COUNT(*) FROM ekbs_document WHERE status = 'pending'").fetchone()[0]
        )
        recent_alerts = [
            dict(r)
            for r in conn.execute(
                "SELECT event_id, event_type, severity, detail, created_at "
                "FROM ekbs_security_event WHERE event_type = 'metric_alert' "
                "ORDER BY event_id DESC LIMIT 10"
            ).fetchall()
        ]
        window_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT s.user_id, s.channel, m.session_id, "
                "substr(m.created_at, 1, 10) AS day, "
                "m.wall_ms AS wall_ms, "
                "m.retrieve_ms, m.rerank_ms, m.generate_ms, m.ttft_ms, "
                "m.prompt_tokens, m.completion_tokens, "
                f"CASE WHEN ({_REFUSAL_ANSWER_SQL}) THEN 1 ELSE 0 END AS refused, "
                "CASE WHEN EXISTS (SELECT 1 FROM ekbs_qa_citation c "
                "WHERE c.message_id = m.message_id) THEN 1 ELSE 0 END AS cited "
                "FROM ekbs_qa_message m "
                "JOIN ekbs_qa_session s ON s.session_id = m.session_id "
                f"WHERE {' AND '.join(window_where)}",
                tuple(window_params),
            ).fetchall()
        ]
        # 有检索的轮次：闲聊 retrieve_ms=0，不进检索量排名。
        top_users = []
        if can_see_askers:
            top_users = [
                {
                    "user_id": int(r["user_id"]),
                    "nick": str(r["nick"] or "") or None,
                    "dept_name": str(r["dept_name"] or "") or None,
                    "turns": int(r["turns"]),
                    "refused": int(r["refused"]),
                }
                for r in conn.execute(
                    "SELECT s.user_id, u.nick, d.name AS dept_name, "
                    "COUNT(*) AS turns, "
                    f"SUM(CASE WHEN ({_REFUSAL_ANSWER_SQL}) THEN 1 ELSE 0 END) AS refused "
                    "FROM ekbs_qa_message m "
                    "JOIN ekbs_qa_session s ON s.session_id = m.session_id "
                    "LEFT JOIN ekbs_user u ON u.user_id = s.user_id "
                    "LEFT JOIN ekbs_dept d ON d.dept_id = u.primary_dept_id "
                    f"WHERE {' AND '.join(window_where)} AND IFNULL(m.retrieve_ms, 0) > 0 "
                    "GROUP BY s.user_id "
                    "ORDER BY turns DESC, s.user_id ASC "
                    "LIMIT 10",
                    tuple(window_params),
                ).fetchall()
            ]
        # 热门知识：先取出窗口内被引用的文档，再按调用方可见性过滤，避免标题越权。
        cited_docs = [
            dict(r)
            for r in conn.execute(
                "SELECT c.doc_id, doc.title AS title, doc.kb_id, doc.level, doc.status, "
                "doc.visible_dept_ids, doc.effective_date, doc.expire_date, doc.doc_version, "
                "(SELECT ch.shard_id FROM ekbs_chunk ch WHERE ch.doc_id = c.doc_id LIMIT 1) "
                "AS shard_id, "
                "COUNT(DISTINCT c.message_id) AS turns, "
                "COUNT(*) AS cites "
                "FROM ekbs_qa_citation c "
                "JOIN ekbs_qa_message m ON m.message_id = c.message_id "
                "JOIN ekbs_qa_session s ON s.session_id = m.session_id "
                "LEFT JOIN ekbs_document doc ON doc.doc_id = c.doc_id "
                f"WHERE {' AND '.join(window_where)} AND c.doc_id IS NOT NULL "
                "GROUP BY c.doc_id "
                "ORDER BY turns DESC, cites DESC, c.doc_id ASC",
                tuple(window_params),
            ).fetchall()
            if r["kb_id"] is not None and r["level"] is not None
        ]
        visible_cited = _filter_visible_docs(
            runtime, perm, cited_docs, allow_deleted=False, admin_bypass=admin_bypass
        )
        top_docs = [
            {
                "doc_id": int(r["doc_id"]),
                "title": str(r["title"] or "") or f"文档 #{int(r['doc_id'])}",
                "turns": int(r["turns"]),
                "cites": int(r["cites"]),
            }
            for r in visible_cited[:10]
        ]
    active_alerts = [hit.as_dict() for hit in evaluate_all(runtime.db)]
    qa_window = summarize_qa_window(
        window_rows,
        since=(since or "").strip() or None,
        until=(until or "").strip() or None,
    )
    qa_window["top_users"] = top_users
    qa_window["top_docs"] = top_docs
    return JSONResponse(
        {
            "qa_total": qa_total,
            "refused_total": refused,
            "refusal_rate": round(refused / qa_total, 4) if qa_total else 0.0,
            "documents": {
                "published": docs_published,
                "failed": docs_failed,
                "pending": pending_review,
            },
            "shards": {
                "active": runtime.shards.count_active(),
                "vectors": runtime.shards.total_vectors(),
            },
            "disk_used_pct": runtime.disk_used_pct(),
            "data_dir_bytes": runtime.data_dir_bytes(),
            "metrics": latest,
            "active_alerts": active_alerts,
            "recent_alert_events": recent_alerts,
            "qa_window": qa_window,
        }
    )


@router.get("/system/health")
async def system_health(
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """系统健康（含 SQLite / 磁盘水位）—— 权限点 ``sys:health:read``。

    注意：这是**管理台视图**，与 ``/healthz`` ``/readyz`` 的探针语义不同
    （那三个是给编排系统用的，不出网、不查库统计）。
    """
    _principal(
        request,
        {
            "authorization": authorization,
            INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
            INTERNAL_USER_HEADER.lower(): x_internal_user_id,
        },
        "sys:health:read",
    )
    runtime = request.app.state.runtime
    schema = runtime.db.verify_schema()
    checks = runtime.shards.self_check()
    return JSONResponse(
        {
            "schema": {
                "ok": schema.ok,
                "tables": schema.tables,
                "triggers": schema.triggers,
                "policy_version": schema.policy_version,
                "schema_version": schema.schema_version,
                "journal_mode": schema.journal_mode,
                "problems": schema.problems(),
            },
            "db_reachable": await runtime.db.ping(),
            "data_dir_writable": runtime.data_dir_writable(),
            "disk_used_pct": runtime.disk_used_pct(),
            "data_dir_bytes": runtime.data_dir_bytes(),
            "embedding": {
                "model": runtime.providers.embed.ref.ident,
                "fingerprint": runtime.providers.embed.ref.fingerprint[:12],
                "fingerprint_match": runtime.fingerprint_match(),
            },
            "shards": [
                {"shard_id": c.shard_id, "ok": c.ok, "detail": c.detail} for c in checks
            ],
            "gates": {
                "corpus_egress_ack": runtime.settings.permission.corpus_egress_ack,
                "l3_ingest_enabled": runtime.settings.permission.l3_ingest_enabled,
                "l4_enabled": runtime.settings.permission.l4_enabled,
            },
        }
    )


@router.get("/system/shards")
async def system_shards(
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """分片清单（向量数/维度/指纹/状态）—— 权限点 ``sys:health:read``。"""
    _principal(
        request,
        {
            "authorization": authorization,
            INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
            INTERNAL_USER_HEADER.lower(): x_internal_user_id,
        },
        "sys:health:read",
    )
    runtime = request.app.state.runtime
    checks = {c.shard_id: c for c in runtime.shards.self_check()}
    items = []
    for row in runtime.shards.registry():
        check = checks.get(row.shard_id)
        items.append(
            {
                "shard_id": row.shard_id,
                "dept_code": row.dept_code,
                "level": row.level,
                "dim": row.dim,
                "vector_count": row.vector_count,
                "index_type": row.index_type,
                "status": row.status,
                "embedding_fingerprint": row.embedding_fingerprint[:12],
                "self_check_ok": bool(check and check.ok),
                "self_check_detail": check.detail if check else "",
            }
        )
    from ekbs.personal import attach_personal_owners

    with runtime.db.sync_connect() as conn:
        attach_personal_owners(conn, items)
    return JSONResponse({"items": items, "count": len(items)})


# ---------------------------------------------------------------------------
# 文档只读
# ---------------------------------------------------------------------------


def _documents_where(
    *, kb_id: int | None, status: str | None, include_chunked: bool,
    level: int | None, q: str | None,
) -> tuple[list[str], list[Any]]:
    where = ["1=1"]
    params: list[Any] = []
    if kb_id is not None:
        where.append("d.kb_id = ?")
        params.append(int(kb_id))
    if status:
        where.append("d.status = ?")
        params.append(str(status))
    elif include_chunked:
        # 分块预览：已分块待入库也要能看块（但文档管理默认仍不显示）。
        where.append("d.status IN ('chunked', 'published', 'offline')")
    else:
        # 文档管理默认只展示"完成解析+清洗+分块+向量"的文档；
        # 未完成的 pending/parsing/review/indexing/failed 只在「清洗解析」页处理。
        where.append("d.status IN ('published', 'offline')")
    if level is not None:
        where.append("d.level = ?")
        params.append(int(level))
    if q:
        where.append("d.title LIKE ?")
        params.append(f"%{q}%")
    return where, params


_DOC_LIST_SELECT = (
    "SELECT d.doc_id, d.kb_id, k.code AS kb_code, k.name AS kb_name, d.title, d.level, d.status, "
    "d.visible_dept_ids, d.page_count, d.doc_version, d.effective_date, d.expire_date, "
    "d.source_path, d.created_at, d.updated_at, d.deleted_at, "
    "(SELECT c.shard_id FROM ekbs_chunk c WHERE c.doc_id = d.doc_id LIMIT 1) AS shard_id, "
    "(SELECT COUNT(*) FROM ekbs_chunk c WHERE c.doc_id = d.doc_id) AS chunk_count "
    "FROM ekbs_document d LEFT JOIN ekbs_kb k ON k.kb_id = d.kb_id "
)


def _apply_perm_scope(
    where: list[str], params: list[Any], perm, *, admin_bypass: bool,
) -> bool:
    """SQL 先收窄：密级 + 可见知识库（超管跳过，否则跨部门运维看不到库）。

    返回 False 表示用户没有任何可见知识库（调用方直接给空结果）。
    """
    if admin_bypass:
        return True
    where.append("d.level <= ?")
    params.append(int(perm.clearance))
    if not perm.visible_kb_ids:
        return False
    placeholders = ",".join("?" for _ in perm.visible_kb_ids)
    where.append(f"d.kb_id IN ({placeholders})")
    params.extend(int(k) for k in perm.visible_kb_ids)
    return True


def _filter_visible_docs(
    runtime, perm, raw_rows: list[dict[str, Any]], *,
    allow_deleted: bool, admin_bypass: bool,
) -> list[dict[str, Any]]:
    """逐行 ACL（行级可见性）。"""
    import json as _json

    from ekbs.permission.acl import DocumentFacts

    doc_ids = [int(r["doc_id"]) for r in raw_rows]
    acl_map = runtime.gate.load_document_acl(doc_ids)
    visible: list[dict[str, Any]] = []
    for record in raw_rows:
        try:
            record["visible_dept_ids"] = _json.loads(record.get("visible_dept_ids") or "[]")
        except ValueError:
            record["visible_dept_ids"] = []
        facts = DocumentFacts.from_row(record)
        decision = runtime.gate.can_see_document(
            perm, facts, acl_map.get(int(record["doc_id"]), []),
            for_retrieval=False, allow_deleted=allow_deleted, admin_bypass=admin_bypass,
        )
        if decision.allowed:
            visible.append(record)
    return visible


def _count_visible_docs(
    runtime, conn, perm, where: list[str], params: list[Any], *,
    allow_deleted: bool, admin_bypass: bool,
) -> int:
    """若触顶仍可能漏计：再做一次全量精滤计数（试点文档量可接受）。"""
    from ekbs.permission.acl import DocumentFacts

    count_sql = (
        "SELECT d.doc_id, d.kb_id, d.title, d.level, d.status, d.visible_dept_ids, "
        "d.effective_date, d.expire_date, d.doc_version, "
        "(SELECT c.shard_id FROM ekbs_chunk c WHERE c.doc_id = d.doc_id LIMIT 1) AS shard_id "
        f"FROM ekbs_document d WHERE {' AND '.join(where)}"
    )
    all_rows = conn.execute(count_sql, tuple(params)).fetchall()
    all_ids = [int(r["doc_id"]) for r in all_rows]
    all_acl = runtime.gate.load_document_acl(all_ids)
    total = 0
    for row in all_rows:
        facts = DocumentFacts.from_row(row)
        if runtime.gate.can_see_document(
            perm, facts, all_acl.get(int(row["doc_id"]), []),
            for_retrieval=False, allow_deleted=allow_deleted, admin_bypass=admin_bypass,
        ):
            total += 1
    return total


@router.get("/docs/documents")
async def list_documents(
    request: Request,
    kb_id: int | None = Query(default=None),
    status: str | None = Query(default=None),
    include_chunked: bool = Query(default=False, description="分块预览：同时返回已分块待入库"),
    level: int | None = Query(default=None),
    q: str | None = Query(default=None, description="标题模糊匹配"),
    folder: str | None = Query(default=None, description="相对知识库根的文件夹前缀；需配合 kb_id"),
    limit: int = Query(default=50),
    offset: int = Query(default=0),
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """文档列表（分页/过滤）—— 权限点 ``doc:document:read`` + **行级可见性**。"""
    headers = {
        "authorization": authorization,
        INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
        INTERNAL_USER_HEADER.lower(): x_internal_user_id,
    }
    runtime = request.app.state.runtime
    user = _authenticate(request, headers)
    try:
        principal = runtime.authz.require(user.user_id, "doc:document:read")
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    perm = await runtime.perm_context(user.user_id)
    admin_bypass = SUPER_ADMIN in principal.roles
    if is_console_role(principal.roles) and not admin_bypass:
        perm = widen_for_console(perm, runtime.db)
    limit, offset = _page(limit, offset)
    allow_deleted = str(status or "") == "deleted"
    from ekbs.docs_browse import (
        attach_latest_changes,
        doc_rel_in_kb,
        normalize_folder,
        split_current_dir,
    )

    try:
        folder_norm = normalize_folder(folder)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if folder_norm and kb_id is None:
        raise HTTPException(status_code=422, detail="folder 需配合 kb_id 使用")
    where, params = _documents_where(
        kb_id=kb_id, status=status, include_chunked=include_chunked, level=level, q=q
    )
    if not _apply_perm_scope(where, params, perm, admin_bypass=admin_bypass):
        return JSONResponse({"items": [], "total": 0, "limit": limit, "offset": offset})

    # 试点规模：先取足够候选再精滤分页（避免 total 与可见行不一致）
    fetch_cap = min(max(offset + limit * 5, 200), 2000)
    sql = (
        f"{_DOC_LIST_SELECT}"
        f"WHERE {' AND '.join(where)} ORDER BY d.doc_id DESC LIMIT ?"
    )

    with runtime.db.sync_connect() as conn:
        raw_rows = [dict(r) for r in conn.execute(sql, (*params, fetch_cap)).fetchall()]
        visible = _filter_visible_docs(
            runtime, perm, raw_rows, allow_deleted=allow_deleted, admin_bypass=admin_bypass
        )
        from ekbs.personal import attach_personal_owners

        attach_personal_owners(conn, visible)
        if folder_norm or kb_id is not None:
            scoped: list[dict[str, Any]] = []
            for row in visible:
                rel = doc_rel_in_kb(runtime.settings, str(row.get("source_path") or ""), row.get("kb_code"))
                if rel is None:
                    continue
                row["rel_path"] = rel
                scoped.append(row)
            if folder_norm:
                _folders, files = split_current_dir(scoped, folder=folder_norm)
                visible = files
            else:
                visible = scoped
        total = len(visible)
        if len(raw_rows) >= fetch_cap and not folder_norm:
            total = _count_visible_docs(
                runtime, conn, perm, where, params,
                allow_deleted=allow_deleted, admin_bypass=admin_bypass,
            )
        page = visible[offset : offset + limit]
        attach_latest_changes(conn, page)
    return JSONResponse({"items": page, "total": total, "limit": limit, "offset": offset})


@router.get("/docs/browse")
async def browse_documents(
    request: Request,
    kb_id: int = Query(..., description="知识库 ID"),
    folder: str | None = Query(default=None, description="相对知识库根的文件夹；空=库根"),
    status: str | None = Query(default=None),
    include_chunked: bool = Query(default=False),
    level: int | None = Query(default=None),
    q: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """文件夹浏览：当前目录下的子文件夹 + 文件（含最近变更）。"""
    headers = {
        "authorization": authorization,
        INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
        INTERNAL_USER_HEADER.lower(): x_internal_user_id,
    }
    runtime = request.app.state.runtime
    user = _authenticate(request, headers)
    try:
        principal = runtime.authz.require(user.user_id, "doc:document:read")
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    perm = await runtime.perm_context(user.user_id)
    admin_bypass = SUPER_ADMIN in principal.roles
    if is_console_role(principal.roles) and not admin_bypass:
        perm = widen_for_console(perm, runtime.db)
    from ekbs.docs_browse import (
        attach_latest_changes,
        breadcrumb_for,
        doc_rel_in_kb,
        normalize_folder,
        split_current_dir,
    )

    try:
        folder_norm = normalize_folder(folder)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    where, params = _documents_where(
        kb_id=int(kb_id), status=status, include_chunked=include_chunked, level=level, q=q
    )
    if not _apply_perm_scope(where, params, perm, admin_bypass=admin_bypass):
        return JSONResponse(
            {
                "kb_id": int(kb_id),
                "folder": folder_norm,
                "breadcrumb": [],
                "folders": [],
                "files": [],
                "total_files": 0,
            }
        )

    # 文件夹树要按全部可见文档聚合；截断会让较早的文档从目录里消失。
    sql = f"{_DOC_LIST_SELECT}WHERE {' AND '.join(where)} ORDER BY d.doc_id DESC"
    allow_deleted = str(status or "") == "deleted"
    with runtime.db.sync_connect() as conn:
        kb_row = conn.execute(
            "SELECT kb_id, code, name FROM ekbs_kb WHERE kb_id = ?", (int(kb_id),)
        ).fetchone()
        if kb_row is None:
            raise HTTPException(status_code=404, detail="knowledge_base_not_found")
        raw_rows = [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
        visible = _filter_visible_docs(
            runtime, perm, raw_rows, allow_deleted=allow_deleted, admin_bypass=admin_bypass
        )
        from ekbs.personal import attach_personal_owners

        attach_personal_owners(conn, visible)
        scoped: list[dict[str, Any]] = []
        for row in visible:
            rel = doc_rel_in_kb(runtime.settings, str(row.get("source_path") or ""), row.get("kb_code"))
            if rel is None:
                continue
            row["rel_path"] = rel
            scoped.append(row)
        folders, files = split_current_dir(scoped, folder=folder_norm)
        attach_latest_changes(conn, files)
        kb_name = str(kb_row["name"] or kb_row["code"] or f"#{kb_id}")
    return JSONResponse(
        {
            "kb_id": int(kb_id),
            "kb_code": str(kb_row["code"] or ""),
            "kb_name": kb_name,
            "folder": folder_norm,
            "breadcrumb": breadcrumb_for(kb_name, folder_norm),
            "folders": folders,
            "files": files,
            "total_files": len(files),
        }
    )


@router.get("/docs/documents/{doc_id}/changes")
async def document_changes(
    doc_id: int,
    request: Request,
    limit: int = Query(default=50),
    offset: int = Query(default=0),
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """单文档入库/修改记录（``ekbs_perm_change_log``）。"""
    headers = {
        "authorization": authorization,
        INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
        INTERNAL_USER_HEADER.lower(): x_internal_user_id,
    }
    runtime = request.app.state.runtime
    user = _authenticate(request, headers)
    try:
        principal = runtime.authz.require(user.user_id, "doc:document:read")
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    perm = await runtime.perm_context(user.user_id)
    admin_bypass = SUPER_ADMIN in principal.roles
    if is_console_role(principal.roles) and not admin_bypass:
        perm = widen_for_console(perm, runtime.db)
    limit, offset = _page(limit, offset)
    with runtime.db.sync_connect() as conn:
        row = conn.execute(
            "SELECT d.doc_id, d.kb_id, d.title, d.level, d.status, d.visible_dept_ids, "
            "d.effective_date, d.expire_date, d.doc_version, "
            "(SELECT c.shard_id FROM ekbs_chunk c WHERE c.doc_id = d.doc_id LIMIT 1) AS shard_id "
            "FROM ekbs_document d WHERE d.doc_id = ?",
            (doc_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="not_found")
        from ekbs.permission.acl import DocumentFacts

        facts = DocumentFacts.from_row(row)
        entries = runtime.gate.load_document_acl([doc_id]).get(doc_id, [])
        if not runtime.gate.can_see_document(
            perm, facts, entries, for_retrieval=False, allow_deleted=True,
            admin_bypass=admin_bypass,
        ):
            raise HTTPException(status_code=404, detail="not_found")
        items = [
            dict(r)
            for r in conn.execute(
                "SELECT c.change_id, c.operator_id, c.object_type, c.object_id, c.change_type, "
                "c.field, c.old_value, c.new_value, c.reason, "
                "c.policy_version_before, c.policy_version_after, c.created_at, "
                "u.nick AS operator_nick "
                "FROM ekbs_perm_change_log c "
                "LEFT JOIN ekbs_user u ON u.user_id = c.operator_id "
                "WHERE c.object_type = 'document' AND c.object_id = ? "
                "ORDER BY c.change_id DESC LIMIT ? OFFSET ?",
                (str(doc_id), limit, offset),
            ).fetchall()
        ]
        total = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM ekbs_perm_change_log "
                "WHERE object_type = 'document' AND object_id = ?",
                (str(doc_id),),
            ).fetchone()["c"]
        )
    return JSONResponse({"items": items, "total": total, "limit": limit, "offset": offset})


@router.get("/docs/documents/{doc_id}")
async def get_document(
    doc_id: int,
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """文档详情（含分块统计与所属分片）；越权返回 404 防枚举。"""
    headers = {
        "authorization": authorization,
        INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
        INTERNAL_USER_HEADER.lower(): x_internal_user_id,
    }
    runtime = request.app.state.runtime
    user = _authenticate(request, headers)
    try:
        principal = runtime.authz.require(user.user_id, "doc:document:read")
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    perm = await runtime.perm_context(user.user_id)
    admin_bypass = SUPER_ADMIN in principal.roles
    if is_console_role(principal.roles) and not admin_bypass:
        perm = widen_for_console(perm, runtime.db)
    with runtime.db.sync_connect() as conn:
        row = conn.execute(
            "SELECT d.*, k.code AS kb_code, k.name AS kb_name, "
            "(SELECT c.shard_id FROM ekbs_chunk c WHERE c.doc_id = d.doc_id "
            " ORDER BY c.chunk_id LIMIT 1) AS shard_id "
            "FROM ekbs_document d "
            "LEFT JOIN ekbs_kb k ON k.kb_id = d.kb_id WHERE d.doc_id = ?",
            (doc_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="not_found")
        from ekbs.permission.acl import DocumentFacts

        facts = DocumentFacts.from_row(row)
        entries = runtime.gate.load_document_acl([doc_id]).get(doc_id, [])
        if not runtime.gate.can_see_document(
            perm, facts, entries, for_retrieval=False, allow_deleted=False,
            admin_bypass=admin_bypass,
        ):
            raise HTTPException(status_code=404, detail="not_found")
        chunks = {
            str(r["chunk_type"]): int(r["c"])
            for r in conn.execute(
                "SELECT chunk_type, COUNT(*) AS c FROM ekbs_chunk WHERE doc_id = ? "
                "GROUP BY chunk_type",
                (doc_id,),
            ).fetchall()
        }
        shards = [
            str(r["shard_id"])
            for r in conn.execute(
                "SELECT DISTINCT shard_id FROM ekbs_chunk WHERE doc_id = ?", (doc_id,)
            ).fetchall()
        ]
        citations = int(
            conn.execute(
                "SELECT COUNT(*) FROM ekbs_qa_citation WHERE doc_id = ?", (doc_id,)
            ).fetchone()[0]
        )
    import json as _json

    item = dict(row)
    with contextlib.suppress(ValueError):
        item["visible_dept_ids"] = _json.loads(item.get("visible_dept_ids") or "[]")
    from ekbs.personal import attach_personal_owners

    with runtime.db.sync_connect() as conn:
        attach_personal_owners(conn, [item])
    return JSONResponse(
        {"document": item, "chunks": chunks, "shards": shards, "citation_count": citations}
    )


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 代表问句工作台（推荐问答 tier-3，人工检查/改写）
# ---------------------------------------------------------------------------


def _recommend_rollup_status(qs: list[dict[str, Any]]) -> str | None:
    statuses = {str(x.get("status") or "") for x in qs if x.get("status")}
    if not qs:
        return None
    if statuses == {"verified"}:
        return "verified"
    if "pending" in statuses:
        return "pending"
    if statuses == {"rejected"}:
        return "rejected"
    return "pending"


def _group_recommends_by_doc(
    visible: list[dict[str, Any]],
) -> tuple[dict[int, dict[str, Any]], list[int]]:
    """把问句行聚成「一行一文档」，问句放进 items。"""
    by_doc: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    for row in visible:
        doc_id = int(row["doc_id"])
        if doc_id not in by_doc:
            order.append(doc_id)
            by_doc[doc_id] = {
                "doc_id": doc_id,
                "title": row.get("title"),
                "doc_status": row.get("status"),
                "kb_id": row.get("kb_id"),
                "kb_code": row.get("kb_code"),
                "kb_name": row.get("kb_name"),
                "updated_at": row.get("recommend_updated_at") or row.get("doc_updated_at"),
                "items": [],
            }
        entry = by_doc[doc_id]
        rec_updated = row.get("recommend_updated_at") or row.get("doc_updated_at")
        if rec_updated and (
            not entry.get("updated_at") or str(rec_updated) > str(entry["updated_at"])
        ):
            entry["updated_at"] = rec_updated
        if row.get("recommend_id") is not None:
            entry["items"].append(
                {
                    "recommend_id": int(row["recommend_id"]),
                    "doc_id": doc_id,
                    "question": row.get("question"),
                    "status": row.get("recommend_status"),
                    "rerank_score": row.get("rerank_score"),
                    "updated_at": row.get("recommend_updated_at"),
                }
            )
    return by_doc, order


def _fill_all_recommend_items(
    runtime: Any, by_doc: dict[int, dict[str, Any]]
) -> None:
    """入列文档补全全部问句（含尚无代表问的文档 → items=[]）。"""
    need_full = list(by_doc.keys())
    if not need_full:
        return
    ph = ",".join("?" for _ in need_full)
    with runtime.db.sync_connect() as conn:
        full_rows = conn.execute(
            "SELECT recommend_id, doc_id, question, status, rerank_score, updated_at "
            f"FROM ekbs_doc_recommend WHERE doc_id IN ({ph}) "
            "ORDER BY updated_at DESC, recommend_id DESC",
            need_full,
        ).fetchall()
    grouped: dict[int, list[dict[str, Any]]] = {d: [] for d in need_full}
    for fr in full_rows:
        did = int(fr["doc_id"])
        grouped[did].append(
            {
                "recommend_id": int(fr["recommend_id"]),
                "doc_id": did,
                "question": fr["question"],
                "status": fr["status"],
                "rerank_score": fr["rerank_score"],
                "updated_at": fr["updated_at"],
            }
        )
    for doc_id, items_full in grouped.items():
        by_doc[doc_id]["items"] = items_full
        if items_full:
            latest = items_full[0].get("updated_at")
            if latest and (
                not by_doc[doc_id].get("updated_at")
                or str(latest) > str(by_doc[doc_id]["updated_at"])
            ):
                by_doc[doc_id]["updated_at"] = latest


def _serialize_recommend_doc_page(
    docs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for entry in docs:
        qs = entry["items"]
        primary = qs[0] if qs else None
        items.append(
            {
                "doc_id": entry["doc_id"],
                "title": entry.get("title"),
                "doc_status": entry.get("doc_status"),
                "kb_id": entry.get("kb_id"),
                "kb_code": entry.get("kb_code"),
                "kb_name": entry.get("kb_name"),
                "question_count": len(qs),
                "question": primary["question"] if primary else None,
                "status": _recommend_rollup_status(qs),
                "rerank_score": primary["rerank_score"] if primary else None,
                "recommend_id": primary["recommend_id"] if primary else None,
                "updated_at": entry.get("updated_at"),
                "items": qs,
            }
        )
    return items


@router.get("/docs/recommends")
async def list_doc_recommends(
    request: Request,
    status: str | None = Query(
        default=None,
        description="代表问状态：verified / pending / rejected；空=全部",
    ),
    doc_status: str | None = Query(
        default=None, description="文档状态过滤，如 published"
    ),
    q: str | None = Query(default=None, description="标题或问句模糊匹配"),
    missing: bool = Query(
        default=False,
        description="True 时只列已发布且尚无代表问句的文档（忽略 status）；"
        "默认列表已包含无代表问的文档",
    ),
    limit: int = Query(default=50),
    offset: int = Query(default=0),
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """代表问句列表 —— 权限点 ``doc:document:read`` + 行级可见性。

    供管理台「处理流程 / 代表问句」人工检查与改写；写入见
    ``PUT/POST /docs/documents/{id}/recommend*``。
    """
    headers = {
        "authorization": authorization,
        INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
        INTERNAL_USER_HEADER.lower(): x_internal_user_id,
    }
    runtime = request.app.state.runtime
    user = _authenticate(request, headers)
    try:
        principal = runtime.authz.require(user.user_id, "doc:document:read")
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    perm = await runtime.perm_context(user.user_id)
    admin_bypass = SUPER_ADMIN in principal.roles
    if is_console_role(principal.roles) and not admin_bypass:
        perm = widen_for_console(perm, runtime.db)
    limit, offset = _page(limit, offset)

    where: list[str] = ["d.deleted_at IS NULL"]
    params: list[Any] = []
    if doc_status:
        where.append("d.status = ?")
        params.append(str(doc_status))
    q_term = (q or "").strip()
    if q_term:
        # 标题或任一条代表问命中即可；无代表问的文档仍可按标题搜到
        where.append(
            "(d.title LIKE ? OR EXISTS ("
            "SELECT 1 FROM ekbs_doc_recommend rq "
            "WHERE rq.doc_id = d.doc_id AND IFNULL(rq.question, '') LIKE ?"
            "))"
        )
        like = f"%{q_term}%"
        params.extend([like, like])

    # ACL 行级判定需要 level / visible_dept_ids / 日期等字段
    doc_acl_cols = (
        "d.doc_id, d.title, d.status, d.kb_id, d.level, d.visible_dept_ids, "
        "d.effective_date, d.expire_date, d.doc_version, "
        "k.code AS kb_code, k.name AS kb_name, d.updated_at AS doc_updated_at"
    )
    if missing:
        where.append("d.status = 'published'")
        where.append(
            "NOT EXISTS (SELECT 1 FROM ekbs_doc_recommend r0 WHERE r0.doc_id = d.doc_id)"
        )
    elif status:
        # 状态筛决定「哪些文档入列」；入列后仍补全该文档全部问句
        where.append(
            "EXISTS (SELECT 1 FROM ekbs_doc_recommend rs "
            "WHERE rs.doc_id = d.doc_id AND rs.status = ?)"
        )
        params.append(str(status))

    # 默认从文档表出发：无代表问的文档也进列表（一行一文档，问句后补）
    sql = (
        f"SELECT {doc_acl_cols}, "
        "NULL AS recommend_id, NULL AS question, NULL AS recommend_status, "
        "NULL AS rerank_score, NULL AS recommend_updated_at "
        "FROM ekbs_document d "
        "LEFT JOIN ekbs_kb k ON k.kb_id = d.kb_id "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY COALESCE(("
        "SELECT MAX(r2.updated_at) FROM ekbs_doc_recommend r2 WHERE r2.doc_id = d.doc_id"
        "), d.updated_at) DESC"
    )

    # 先取全部候选再做行级过滤，总数和翻页才不会被截断窗口带着变。
    with runtime.db.sync_connect() as conn:
        raw_rows = [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
    visible = _filter_visible_docs(
        runtime, perm, raw_rows, allow_deleted=False, admin_bypass=admin_bypass
    )

    by_doc, order = _group_recommends_by_doc(visible)
    if not missing:
        _fill_all_recommend_items(runtime, by_doc)

    docs = [by_doc[doc_id] for doc_id in order]
    total = len(docs)
    items = _serialize_recommend_doc_page(docs[offset : offset + limit])
    return JSONResponse({"items": items, "total": total, "limit": limit, "offset": offset})


# 告警阈值（只读展示，便于运维核对）
# ---------------------------------------------------------------------------


@router.get("/system/alert-rules")
async def alert_rules(
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """当前生效的告警阈值表（`04` §7.7 的唯一权威定义在代码里，这里只读展示）。"""
    _principal(
        request,
        {
            "authorization": authorization,
            INTERNAL_TOKEN_HEADER.lower(): x_internal_token,
            INTERNAL_USER_HEADER.lower(): x_internal_user_id,
        },
        "sys:health:read",
    )
    return JSONResponse({"items": [rule.as_dict() for rule in ALERT_RULES]})
