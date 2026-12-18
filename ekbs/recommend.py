"""推荐问答：默认 5 条——前 3 条与本轮问答相关，后 2 条热门。

相关池（按序凑满 related_slots）：
* 本轮引用文档的代表问（``ekbs_doc_recommend``，按引用顺序）
* 本轮引用文档上的热门问
* 仍不够：仅围绕引用文档 / 问句相关度的 ``suggested_questions``（不再用无关全库代表问占槽）

热门池（凑满 hot_slots）：权限内近 90 天、成功答过 ≥2 次的真实问题（与相关去重）。
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, NamedTuple, Sequence

from ekbs.discovery import (
    is_recommendable_question,
    list_visible_published_docs,
    sanitize_recommend_question,
    suggested_questions,
)
from ekbs.logging import get_logger
from ekbs.permission.context import PermContext

log = get_logger(component="recommend")

#: 文字/数字证据门禁随措辞抖动；检索已过阈值且绑定本篇时，不自动 verified，
#: 改为 ``needs_manual_confirm``，由管理台人工核对答案后再点「手动确认」。
_EVIDENCE_SOFT_PASS_REASONS = frozenset(
    {
        "answer_text_evidence_missing",
        "answer_number_evidence_missing",
    }
)
#: 软条件满足时的拒绝码（落库 pending，等人工确认）
NEEDS_MANUAL_CONFIRM = "needs_manual_confirm"


class DocRecommendVerifyResult(NamedTuple):
    """真实问答验证结果：score 非空=通过；answer 供管理台核对。"""

    score: float | None
    refusal_reason: str
    answer: str = ""
    refused: bool = False
    top_score: float | None = None
    citations: tuple[dict[str, Any], ...] = ()
    bound_to_doc: bool = False

    @property
    def needs_manual_confirm(self) -> bool:
        return self.refusal_reason == NEEDS_MANUAL_CONFIRM


def recommend_status_from_verify(result: DocRecommendVerifyResult) -> str:
    """验证落库状态：硬通过 verified；需人工确认 pending；其余 rejected。"""
    if result.score is not None:
        return "verified"
    if result.needs_manual_confirm:
        return "pending"
    return "rejected"

#: 热门问答的默认窗口与最小频次
HOT_DAYS = 90
HOT_MIN_COUNT = 2
#: 默认展示：前 N 条相关 + 后 M 条热门
RELATED_SLOTS = 3
HOT_SLOTS = 2
DEFAULT_LIMIT = RELATED_SLOTS + HOT_SLOTS


def _normalize_recommend_question(text: str) -> str:
    """推荐去重用：去空白与常见标点，大小写不敏感。"""
    q = (text or "").strip().lower()
    q = re.sub(r"[\s\?？!！。．，,、；;：:\"'“”‘’]+", "", q)
    return q


def hot_questions(
    runtime: Any,
    perm: PermContext,
    *,
    days: int = HOT_DAYS,
    min_count: int = HOT_MIN_COUNT,
    limit: int = 10,
    focus_doc_ids: Sequence[int] | None = None,
) -> list[dict[str, Any]]:
    """权限内热门问题：近 ``days`` 天、refused=0、出现 ≥ ``min_count`` 次的用户问题。

    落库口径：``AuditService.record_turn`` 把问题写在 ``role='assistant'`` 行上，
    引用也挂在同一 ``message_id``（并不写单独的 user 行）。热点必须按 assistant 聚合，
    否则库里永远匹配不到、推荐只会落到种子/代表问。

    权限口径：该问题的历史引用（``ekbs_qa_citation`` → chunk → shard）必须落在用户可见分片内，
    避免把「你看不到的文档」的热门问题推给你。
    ``focus_doc_ids``：若给定，只保留引用命中这些文档的热门问（仍过可见分片）。
    """
    if not perm.visible_shard_ids:
        return []
    focus = [int(d) for d in (focus_doc_ids or ()) if int(d) > 0]
    shard_ph = ",".join("?" for _ in perm.visible_shard_ids)
    sql = (
        "SELECT m.question AS question, COUNT(*) AS cnt, MAX(m.created_at) AS last_at "
        "FROM ekbs_qa_message m "
        "JOIN ekbs_qa_citation qc ON qc.message_id = m.message_id "
        "JOIN ekbs_chunk c ON c.chunk_id = qc.chunk_id "
        f"WHERE m.role = 'assistant' AND m.refused = 0 AND c.shard_id IN ({shard_ph}) "
        "AND m.question IS NOT NULL AND TRIM(m.question) <> '' "
        "AND length(trim(m.question)) >= 4 "
        "AND trim(m.question) NOT GLOB '[0-9]*' "
        "AND m.created_at >= datetime('now', '+8 hours', ?) "
    )
    params: list[Any] = [*perm.visible_shard_ids, f"-{days} days"]
    if focus:
        doc_ph = ",".join("?" for _ in focus)
        sql += f"AND qc.doc_id IN ({doc_ph}) "
        params.extend(focus)
    sql += "GROUP BY m.question HAVING COUNT(*) >= ? ORDER BY cnt DESC, last_at DESC LIMIT ?"
    params.extend([min_count, limit])
    with runtime.db.sync_connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        q = sanitize_recommend_question(str(row["question"]))
        if not is_recommendable_question(q, require_question_shape=True):
            continue
        out.append({"question": q, "source": "hot", "count": int(row["cnt"])})
    return out


def upsert_doc_recommend(
    runtime: Any,
    *,
    doc_id: int,
    question: str,
    rerank_score: float | None = None,
    status: str = "verified",
    operator_id: int | None = None,
    recommend_id: int | None = None,
) -> int:
    """写入代表问句（tier-3）。

    - 有 ``recommend_id``：更新该条
    - 无 ``recommend_id``：**新增**一条（一文档可多问句）
    返回 ``recommend_id``。
    """
    with runtime.db.sync_connect() as conn:
        if recommend_id is not None:
            cur = conn.execute(
                "UPDATE ekbs_doc_recommend SET question = ?, rerank_score = ?, status = ?, "
                "updated_at = datetime('now', '+8 hours') "
                "WHERE recommend_id = ? AND doc_id = ?",
                (question, rerank_score, status, int(recommend_id), int(doc_id)),
            )
            if cur.rowcount <= 0:
                raise ValueError(f"代表问句不存在: recommend_id={recommend_id} doc_id={doc_id}")
            conn.commit()
            return int(recommend_id)
        cur = conn.execute(
            "INSERT INTO ekbs_doc_recommend(doc_id, question, rerank_score, status, created_by, updated_at) "
            "VALUES (?, ?, ?, ?, ?, datetime('now', '+8 hours'))",
            (doc_id, question, rerank_score, status, operator_id),
        )
        new_id = int(cur.lastrowid)
        conn.commit()
        return new_id


def delete_doc_recommend(runtime: Any, *, doc_id: int, recommend_id: int) -> bool:
    """删除一条代表问句；不属于该文档则 False。"""
    with runtime.db.sync_connect() as conn:
        cur = conn.execute(
            "DELETE FROM ekbs_doc_recommend WHERE recommend_id = ? AND doc_id = ?",
            (int(recommend_id), int(doc_id)),
        )
        conn.commit()
        return cur.rowcount > 0


def list_doc_recommends_for_doc(runtime: Any, doc_id: int) -> list[dict[str, Any]]:
    """某文档全部代表问句（按更新时间新→旧）。"""
    with runtime.db.sync_connect() as conn:
        rows = conn.execute(
            "SELECT recommend_id, doc_id, question, status, rerank_score, updated_at, created_at "
            "FROM ekbs_doc_recommend WHERE doc_id = ? ORDER BY updated_at DESC, recommend_id DESC",
            (int(doc_id),),
        ).fetchall()
    return [
        {
            "recommend_id": int(row["recommend_id"]),
            "doc_id": int(row["doc_id"]),
            "question": str(row["question"] or "").strip(),
            "status": str(row["status"]) if row["status"] is not None else None,
            "rerank_score": row["rerank_score"],
            "updated_at": row["updated_at"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def doc_recommend_questions(
    runtime: Any,
    perm: PermContext,
    *,
    limit: int = 10,
    focus_doc_ids: Sequence[int] | None = None,
) -> list[dict[str, Any]]:
    """用户可见文档的已验证代表问句（tier-3）。

    ``focus_doc_ids``：若给定，只取可见文档与这些 id 的交集（越权 id 自动丢掉），
    并按 focus 顺序（本轮引用先后）优先，同文档内按 rerank_score 高→低。
    """
    # 可见池放大：focus 引用文档若落在 limit 外会被误丢，相关槽就会漂到无关全库问
    docs = list_visible_published_docs(runtime, perm, limit=500)
    visible = {int(d["doc_id"]) for d in docs}
    if not visible:
        return []
    if focus_doc_ids is not None:
        focus_order = [int(d) for d in focus_doc_ids if int(d) > 0]
        doc_ids = [d for d in focus_order if d in visible]
        # 去重但保序
        seen_d: set[int] = set()
        ordered: list[int] = []
        for d in doc_ids:
            if d not in seen_d:
                seen_d.add(d)
                ordered.append(d)
        doc_ids = ordered
    else:
        doc_ids = list(visible)
    if not doc_ids:
        return []
    placeholders = ",".join("?" for _ in doc_ids)
    fetch_cap = max(int(limit) * 5, 40)
    with runtime.db.sync_connect() as conn:
        rows = conn.execute(
            "SELECT r.recommend_id, r.doc_id, r.question, r.rerank_score, d.title AS doc_title "
            "FROM ekbs_doc_recommend r JOIN ekbs_document d ON d.doc_id = r.doc_id "
            f"WHERE r.status = 'verified' AND r.doc_id IN ({placeholders}) "
            "ORDER BY CASE WHEN r.rerank_score IS NULL THEN 1 ELSE 0 END, "
            "r.rerank_score DESC, r.updated_at DESC LIMIT ?",
            (*doc_ids, fetch_cap),
        ).fetchall()
    items = [
        {
            "question": str(row["question"]).strip(),
            "source": "doc",
            "doc_id": int(row["doc_id"]),
            "recommend_id": int(row["recommend_id"]),
            "doc_title": str(row["doc_title"] or ""),
            "rerank_score": row["rerank_score"],
        }
        for row in rows
    ]
    if focus_doc_ids is not None:
        rank = {d: i for i, d in enumerate(doc_ids)}

        def _key(item: dict[str, Any]) -> tuple[int, float]:
            score = item.get("rerank_score")
            try:
                score_v = -float(score) if score is not None else 0.0
            except (TypeError, ValueError):
                score_v = 0.0
            return (rank.get(int(item["doc_id"]), 10_000), score_v)

        items.sort(key=_key)
    return items[:limit]


async def generate_doc_question(runtime: Any, *, title: str, summary: str) -> str | None:
    """LLM 按标题+摘要生成一条口语化代表问句（仅生成，不验证）。"""
    items = await generate_doc_questions(runtime, title=title, summary=summary, count=1)
    return items[0] if items else None


async def generate_doc_questions(
    runtime: Any,
    *,
    title: str,
    summary: str,
    count: int = 3,
    existing: Sequence[str] | None = None,
) -> list[str]:
    """一次生成多条互不重复的口语化代表问句（仅生成，不验证）。

    严格基于本篇标题+正文摘录，禁止漂到全库/兄弟文档话题。
    """
    n = max(1, min(int(count), 8))
    avoid = [str(q).strip() for q in (existing or []) if str(q).strip()]
    avoid_block = ""
    if avoid:
        avoid_block = "\n已有问句（不要重复或近义改写）：\n- " + "\n- ".join(avoid[:20])
    excerpt = (summary or "").strip() or title
    messages = [
        {
            "role": "system",
            "content": (
                "你是单篇文档的导览助手。只根据给定的「本篇」标题与正文摘录出题，"
                "生成用户最可能问到、且必须仅凭这篇文档就能回答的代表问题。"
                f"请生成 {n} 条互不相同的口语化问句。"
                "硬约束：禁止全库泛问；禁止问摘录未出现的设备/流程/政策；"
                "禁止把目录路径或兄弟文档当成内容；实体名必须来自摘录。"
                "只输出问句本身，每行一条，不要编号、不要解释、不要加引号。"
            ),
        },
        {
            "role": "user",
            "content": (
                f"本篇标题：{title}\n"
                f"本篇正文摘录（唯一出题依据）：\n{excerpt}{avoid_block}"
            ),
        },
    ]
    try:
        result = await runtime.providers.llm.generate(messages)
    except Exception as exc:
        log.warning(
            "doc_recommend_llm_failed",
            title=str(title or "")[:120],
            error=str(exc)[:200],
            count=n,
        )
        return []
    raw = str(result.text or "").strip()
    if not raw:
        return []
    seen = {sanitize_recommend_question(q).casefold() for q in avoid}
    out: list[str] = []
    for line in raw.splitlines():
        q = sanitize_recommend_question(line.strip().lstrip("0123456789.-、）) ").strip())
        if not q or not is_recommendable_question(q):
            continue
        key = q.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(q)
        if len(out) >= n:
            break
    return out


def _citation_preview(answer: Any, *, limit: int = 5) -> tuple[dict[str, Any], ...]:
    out: list[dict[str, Any]] = []
    for cite in list(getattr(answer, "citations", None) or [])[:limit]:
        out.append(
            {
                "doc_id": getattr(cite, "doc_id", None),
                "title": getattr(cite, "title", None)
                or getattr(cite, "doc_title", None),
                "rerank_score": getattr(cite, "rerank_score", None),
                "page": getattr(cite, "page", None),
            }
        )
    return tuple(out)


def _answer_bound_to_doc(
    answer: Any, doc_id: int
) -> tuple[bool, float | None]:
    """代表问必须能回源到本篇：引用或进入生成上下文的块含 ``doc_id``。

    返回 ``(bound, bound_score)``；``bound_score`` 优先取本篇引用/块的最高 rerank。
    """
    target = int(doc_id)
    best: float | None = None

    def _note_score(raw: Any) -> None:
        nonlocal best
        if raw is None:
            return
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return
        best = val if best is None else max(best, val)

    for cite in list(getattr(answer, "citations", None) or []):
        if getattr(cite, "doc_id", None) is None:
            continue
        if int(cite.doc_id) != target:
            continue
        _note_score(getattr(cite, "rerank_score", None))
        if best is None:
            best = 0.0
    if best is not None:
        return True, best

    for chunk in list(getattr(answer, "context_chunks", None) or []):
        if getattr(chunk, "doc_id", None) is None:
            continue
        if int(chunk.doc_id) != target:
            continue
        _note_score(
            getattr(chunk, "rerank_score", None) or getattr(chunk, "score", None)
        )
        if best is None:
            best = 0.0
    if best is not None:
        return True, best
    return False, None


async def verify_doc_question(
    runtime: Any, perm: PermContext, *, question: str, doc_id: int
) -> DocRecommendVerifyResult:
    """真实问答验证：跑 ``pipeline.answer``，且答案必须绑定本篇 ``doc_id``。

    与终端用户同路径（检索+生成+门禁）；通过条件：
    1) 未拒答（或证据门禁软通过）且有正文；
    2) 引用/上下文命中本篇（防止挂在 A 文档的问句其实答的是 B）。
    ``answer`` / ``citations`` 始终回传，供管理台核对。
    """
    target_doc_id = int(doc_id)
    answer = await runtime.pipeline.answer(
        question,
        perm,
        use_cache=False,
        allow_generation=True,
    )
    top = answer.retrieval.top_score if answer.retrieval is not None else None
    threshold = float(runtime.settings.retrieval.rerank.min_score)
    text = str(answer.answer or "")
    cites = _citation_preview(answer)
    bound, bound_score = _answer_bound_to_doc(answer, target_doc_id)
    base = {
        "answer": text,
        "refused": bool(answer.refused),
        "top_score": float(top) if top is not None else None,
        "citations": cites,
        "bound_to_doc": bound,
    }

    def _pass(score: float, reason: str = "") -> DocRecommendVerifyResult:
        return DocRecommendVerifyResult(score=score, refusal_reason=reason, **base)

    def _fail(reason: str) -> DocRecommendVerifyResult:
        return DocRecommendVerifyResult(score=None, refusal_reason=reason, **base)

    if answer.refused:
        reason = str(answer.refusal_reason or "refused")
        soft_ok = (
            reason in _EVIDENCE_SOFT_PASS_REASONS
            and top is not None
            and float(top) >= threshold
        )
        if soft_ok and bound:
            if not is_recommendable_question(question):
                return _fail("not_question_shape")
            # 证据门禁抖动时答案常已可用，但也可能是错答/空话；不自动进推荐池
            log.warning(
                "doc_recommend_verify_needs_manual_confirm",
                soft_reason=reason,
                doc_id=target_doc_id,
                top_score=top,
                bound_score=bound_score,
                threshold=threshold,
                degraded=list(answer.degraded or []),
            )
            return _fail(NEEDS_MANUAL_CONFIRM)
        if soft_ok and not bound:
            log.info(
                "doc_recommend_verify_unbound",
                reason="doc_not_bound",
                soft_reason=reason,
                doc_id=target_doc_id,
                cited_doc_ids=[c.get("doc_id") for c in cites],
            )
            return _fail("doc_not_bound")
        log.info(
            "doc_recommend_verify_refused",
            reason=reason,
            doc_id=target_doc_id,
            top_score=top,
            degraded=list(answer.degraded or []),
        )
        return _fail(reason)
    if not text.strip():
        return _fail("empty_answer")
    if not bound:
        log.info(
            "doc_recommend_verify_unbound",
            reason="doc_not_bound",
            doc_id=target_doc_id,
            cited_doc_ids=[c.get("doc_id") for c in cites],
        )
        return _fail("doc_not_bound")
    # 通过验证仍须是可点的追问句，避免「设备，表头」碎片进推荐池后被形态过滤、相关槽被掏空
    if not is_recommendable_question(question):
        return _fail("not_question_shape")
    return _pass(float(bound_score if bound_score is not None else (top if top is not None else 0.0)))


def _chunk_excerpt_for_recommend(runtime: Any, doc_id: int) -> str:
    """本篇 chunk 摘录（含 parent_id 为空的 child；不扫其它文档）。"""
    from ekbs.ingest.retrievable import RETRIEVABLE_PREDICATE

    with runtime.db.sync_connect() as conn:
        rows = conn.execute(
            "SELECT substr(c.content, 1, 400) AS s FROM ekbs_chunk c "
            "WHERE c.doc_id = ? AND c.content IS NOT NULL AND TRIM(c.content) != '' "
            f"AND {RETRIEVABLE_PREDICATE} "
            "ORDER BY c.seq LIMIT 16",
            (int(doc_id),),
        ).fetchall()
    parts = [str(r["s"]).strip() for r in rows if r and r["s"] and str(r["s"]).strip()]
    return "\n".join(parts).strip()


def _doc_summary_for_recommend(
    runtime: Any, doc_id: int, title: str, *, max_chars: int = 2400
) -> str:
    """取本篇正文作代表问句生成上下文（只读当前 doc_id，不扫全库）。

    复核稿与本篇 chunk 取更充实的一份（短壳页复核稿不能压过正文块）。
    旧实现只取 ``parent_id IS NOT NULL``，表格类 child(parent=NULL) 会退化成标题，
    LLM 就漂到全库话题。
    """
    review = ""
    try:
        from ekbs.ingest.scan_review import load_review_markdown

        review = (load_review_markdown(runtime.settings.data_dir, int(doc_id)) or "").strip()
    except FileNotFoundError:
        pass
    except Exception as exc:
        log.warning(
            "doc_recommend_summary_review_failed",
            doc_id=int(doc_id),
            error=str(exc)[:160],
        )

    chunks = _chunk_excerpt_for_recommend(runtime, int(doc_id))
    # 选信息量更大的本篇材料；两者都空才退回标题
    candidates = [t for t in (review, chunks) if t]
    if not candidates:
        return str(title or "").strip()[:max_chars]
    text = max(candidates, key=len)
    return text[:max_chars]


def _perm_for_doc(runtime: Any, doc_id: int) -> PermContext | None:
    """用文档自身分片构造可见权限（个人库/本篇兜底）。"""
    with runtime.db.sync_connect() as conn:
        shards = [
            str(row[0])
            for row in conn.execute(
                "SELECT DISTINCT shard_id FROM ekbs_chunk WHERE doc_id = ? AND shard_id IS NOT NULL",
                (doc_id,),
            ).fetchall()
            if row[0]
        ]
        kb_row = conn.execute(
            "SELECT kb_id FROM ekbs_document WHERE doc_id = ?", (doc_id,)
        ).fetchone()
    if not shards or kb_row is None:
        return None
    return PermContext(
        user_id=0,
        dingtalk_userid="system:doc_recommend",
        clearance=4,
        dept_chain=(),
        visible_shard_ids=tuple(shards),
        visible_kb_ids=(int(kb_row["kb_id"]),),
        policy_version=0,
        acl_allow_shards=frozenset(shards),
    )


def _company_kb_ids(runtime: Any) -> tuple[int, ...]:
    """公司知识库（排除 personal-*）；C5 按 visible_kb_ids 严格过滤，缺了会误杀。"""
    with runtime.db.sync_connect() as conn:
        rows = conn.execute(
            "SELECT kb_id, code FROM ekbs_kb WHERE status IN (1, '1', 'active')"
        ).fetchall()
    out: list[int] = []
    for row in rows:
        code = str(row["code"] or "")
        if code.startswith("personal-"):
            continue
        out.append(int(row["kb_id"]))
    return tuple(sorted(set(out)))


def _perm_for_recommend_verify(runtime: Any, doc_id: int) -> PermContext | None:
    """真实问答验证权限：公司分片 + 公司知识库 ∪ 本篇分片/库（含个人库）。

    ``widen_for_console`` 只扩分片不扩 ``visible_kb_ids``；这里补齐公司 KB，
    否则 C5 ``reason=kb`` 会挡掉公共库等可见文档，和 Root 管理台问答不一致。
    """
    from ekbs.permission.console import widen_for_console

    doc_perm = _perm_for_doc(runtime, doc_id)
    if doc_perm is None:
        return None
    seed = PermContext(
        user_id=0,
        dingtalk_userid="system:doc_recommend",
        clearance=4,
        dept_chain=(),
        visible_shard_ids=(),
        visible_kb_ids=_company_kb_ids(runtime),
        policy_version=0,
        acl_allow_shards=frozenset(),
    )
    wide = widen_for_console(seed, runtime.db)
    shards = tuple(sorted(set(wide.visible_shard_ids) | set(doc_perm.visible_shard_ids)))
    kbs = tuple(
        sorted(
            set(wide.visible_kb_ids)
            | set(doc_perm.visible_kb_ids)
            | set(_company_kb_ids(runtime))
        )
    )
    return PermContext(
        user_id=0,
        dingtalk_userid="system:doc_recommend",
        clearance=4,
        dept_chain=wide.dept_chain,
        visible_shard_ids=shards,
        visible_kb_ids=kbs,
        policy_version=0,
        acl_allow_shards=frozenset(shards),
        matched_dept_codes=wide.matched_dept_codes,
        dept_subjects=wide.dept_subjects,
    )


async def perm_for_operator_recommend_verify(
    runtime: Any, *, user_id: int, roles: Any, doc_id: int
) -> PermContext | None:
    """管理台验证代表问句时的检索权限。

    超级管理员沿用全库验证口径，以便核对任意文档。其他人保持本人密级，
    只补本篇分片；验证返回答案时不能带出其无权查看的内容。
    """
    from ekbs.authz import SUPER_ADMIN
    from ekbs.permission.console import is_console_role, widen_for_console

    role_set = set(roles or ())
    if SUPER_ADMIN in role_set:
        return _perm_for_recommend_verify(runtime, doc_id)

    doc_perm = _perm_for_doc(runtime, doc_id)
    if doc_perm is None:
        return None
    perm = await runtime.perm_context(user_id)
    if is_console_role(role_set):
        perm = widen_for_console(perm, runtime.db)
    shards = tuple(sorted(set(perm.visible_shard_ids) | set(doc_perm.visible_shard_ids)))
    kbs = tuple(sorted(set(perm.visible_kb_ids) | set(doc_perm.visible_kb_ids)))
    return replace(
        perm,
        visible_shard_ids=shards,
        visible_kb_ids=kbs,
        acl_allow_shards=frozenset(set(perm.acl_allow_shards) | set(doc_perm.visible_shard_ids)),
    )


async def ensure_doc_recommend_after_publish(
    runtime: Any,
    doc_id: int,
    *,
    operator_id: int | None = None,
) -> dict[str, Any]:
    """发布后自动生成并验证代表问句（tier-3）；已 verified 则跳过。

    电子表格等免复核文档没有复核页入口，必须在入库成功后补这一步，
    否则推荐问答会退回「「标题」主要讲了什么？」弱兜底。
    """
    qa_cfg = getattr(runtime.settings, "qa", None) or {}
    if isinstance(qa_cfg, dict):
        enabled = bool(qa_cfg.get("auto_doc_recommend", True))
    else:
        enabled = bool(getattr(qa_cfg, "auto_doc_recommend", True))
    if not enabled:
        return {"doc_id": doc_id, "skipped": True, "reason": "disabled"}

    with runtime.db.sync_connect() as conn:
        doc = conn.execute(
            "SELECT doc_id, title, status FROM ekbs_document WHERE doc_id = ?",
            (doc_id,),
        ).fetchone()
        verified = conn.execute(
            "SELECT recommend_id, question FROM ekbs_doc_recommend "
            "WHERE doc_id = ? AND status = 'verified' ORDER BY updated_at DESC LIMIT 1",
            (doc_id,),
        ).fetchone()
        pending = conn.execute(
            "SELECT recommend_id, question, status, rerank_score FROM ekbs_doc_recommend "
            "WHERE doc_id = ? ORDER BY updated_at DESC LIMIT 1",
            (doc_id,),
        ).fetchone()
    if doc is None or str(doc["status"]) != "published":
        return {"doc_id": doc_id, "skipped": True, "reason": "not_published"}
    if verified is not None:
        return {
            "doc_id": doc_id,
            "skipped": True,
            "reason": "already_verified",
            "question": str(verified["question"]),
            "recommend_id": int(verified["recommend_id"]),
        }

    title = str(doc["title"] or f"doc-{doc_id}")
    recommend_id: int | None = (
        int(pending["recommend_id"]) if pending is not None else None
    )
    question = (
        str(pending["question"]).strip()
        if pending is not None and str(pending["question"] or "").strip()
        else ""
    )
    if not question:
        question = await generate_doc_question(
            runtime, title=title, summary=_doc_summary_for_recommend(runtime, doc_id, title)
        ) or ""
    if not question:
        return {"doc_id": doc_id, "ok": False, "reason": "generate_failed"}

    recommend_id = upsert_doc_recommend(
        runtime,
        doc_id=doc_id,
        question=question,
        status="pending",
        operator_id=operator_id,
        recommend_id=recommend_id,
    )
    perm = _perm_for_recommend_verify(runtime, doc_id)
    if perm is None:
        return {
            "doc_id": doc_id,
            "ok": False,
            "reason": "no_shard",
            "question": question,
            "status": "pending",
            "recommend_id": recommend_id,
        }
    result = await verify_doc_question(
        runtime, perm, question=question, doc_id=doc_id
    )
    score = result.score
    refuse_reason = result.refusal_reason
    status = recommend_status_from_verify(result)
    if status == "pending" and score is None and result.top_score is not None:
        score = float(result.top_score)
    upsert_doc_recommend(
        runtime,
        doc_id=doc_id,
        question=question,
        rerank_score=score,
        status=status,
        operator_id=operator_id,
        recommend_id=recommend_id,
    )
    log.info(
        "doc_recommend_ensured",
        doc_id=doc_id,
        status=status,
        rerank_score=score,
        question_len=len(question),
        recommend_id=recommend_id,
        refusal_reason=refuse_reason or None,
    )
    return {
        "doc_id": doc_id,
        "ok": score is not None,
        "question": question,
        "status": status,
        "rerank_score": score,
        "recommend_id": recommend_id,
        "refusal_reason": refuse_reason or None,
        "answer": result.answer,
        "top_score": result.top_score,
    }


def _extend_recommendations(
    out: list[dict[str, Any]],
    seen: set[str],
    items: Sequence[dict[str, Any]],
    *,
    query_norm: str,
    limit: int,
) -> bool:
    """把 ``items`` 去重追加进 ``out``；已满返回 True。"""
    for item in items:
        raw = str(item.get("question") or "").strip()
        q = sanitize_recommend_question(raw)
        # 管理台已 verified 的代表问（source=doc）放开形态；热门/种子仍要求像追问
        shape_required = str(item.get("source") or "") != "doc"
        if (
            not q
            or q in seen
            or not is_recommendable_question(q, require_question_shape=shape_required)
        ):
            continue
        if query_norm and _normalize_recommend_question(q) == query_norm:
            continue
        seen.add(q)
        # 展示纠错后的句子，避免把用户错别字原样推给下一位
        cleaned = dict(item)
        cleaned["question"] = q
        out.append(cleaned)
        if len(out) >= limit:
            return True
    return False


def recommend_questions(
    runtime: Any,
    perm: PermContext,
    *,
    query: str = "",
    limit: int = DEFAULT_LIMIT,
    related_slots: int = RELATED_SLOTS,
    hot_slots: int = HOT_SLOTS,
    for_refusal: bool = False,
    focus_doc_ids: Sequence[int] | None = None,
) -> list[dict[str, Any]]:
    """默认 5 条：前 ``related_slots`` 与本轮相关，后 ``hot_slots`` 热门。

    ``focus_doc_ids``：本轮引用文档。相关段只围绕这些文档（代表问→文档热门），
    不够再用 ``suggested_questions(query=…)`` 按问句相关度回填——**不再**用
    「全库按文档更新时间」的代表问去占相关槽（否则 1–3 条会漂到无关文档）。
    热门段仍用全局热门（与相关去重）。与 ``query`` 相同的问句剔除。
    """
    limit = max(1, int(limit))
    related_cap = max(0, min(int(related_slots), limit))
    hot_cap = max(0, min(int(hot_slots), limit - related_cap))
    # 若调用方把 limit 压到小于 related+hot，优先保相关槽，剩余给热门
    if related_cap + hot_cap < limit:
        hot_cap = min(int(hot_slots), limit - related_cap)

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    query_norm = _normalize_recommend_question(query)
    focus = [int(d) for d in (focus_doc_ids or ()) if int(d) > 0]
    fetch_n = max(limit, related_cap, hot_cap, 5)

    # —— 相关段 ——
    if related_cap > 0:
        if focus:
            _extend_recommendations(
                out,
                seen,
                doc_recommend_questions(
                    runtime, perm, limit=fetch_n, focus_doc_ids=focus
                ),
                query_norm=query_norm,
                limit=related_cap,
            )
            _extend_recommendations(
                out,
                seen,
                hot_questions(runtime, perm, limit=fetch_n, focus_doc_ids=focus),
                query_norm=query_norm,
                limit=related_cap,
            )
            # focus 代表问若因「不像问句」被滤掉：只围绕引用文档做种子/标题派生，
            # 避免无关全库代表问（按 updated_at）挤占 1–3 相关槽
            focus_set = set(focus)
            focus_docs = [
                d
                for d in list_visible_published_docs(runtime, perm, limit=500)
                if int(d.get("doc_id") or 0) in focus_set
            ]
            _extend_recommendations(
                out,
                seen,
                suggested_questions(
                    runtime,
                    perm,
                    limit=fetch_n,
                    query=query,
                    for_refusal=for_refusal,
                    documents=focus_docs or None,
                ),
                query_norm=query_norm,
                limit=related_cap,
            )
        else:
            # 拒答/无引用：按问句相关度推，再弱回填可见代表问
            _extend_recommendations(
                out,
                seen,
                suggested_questions(
                    runtime,
                    perm,
                    limit=fetch_n,
                    query=query,
                    for_refusal=for_refusal,
                ),
                query_norm=query_norm,
                limit=related_cap,
            )
            _extend_recommendations(
                out,
                seen,
                doc_recommend_questions(runtime, perm, limit=fetch_n),
                query_norm=query_norm,
                limit=related_cap,
            )

    # —— 热门段（全局，不按 focus 收窄，避免「后两条」仍全是本轮文档）——
    if hot_cap > 0:
        target = len(out) + hot_cap
        _extend_recommendations(
            out,
            seen,
            hot_questions(runtime, perm, limit=fetch_n),
            query_norm=query_norm,
            limit=target,
        )

    return out[:limit]
