"""推荐问答三档（`ekbs/recommend.py`）：代表问句(3) > 热门(2) > 原逻辑(1)。"""

from __future__ import annotations

import uuid

from types import SimpleNamespace
from unittest.mock import AsyncMock

from ekbs.discovery import is_recommendable_question, sanitize_recommend_question
from ekbs.recommend import (
    doc_recommend_questions,
    hot_questions,
    recommend_questions,
    upsert_doc_recommend,
    verify_doc_question,
)
from tests.conftest import user_id_of


def _doc_id(runtime, *, title: str) -> int:
    with runtime.db.sync_connect() as conn:
        row = conn.execute("SELECT doc_id FROM ekbs_document WHERE title = ?", (title,)).fetchone()
        assert row is not None, f"未找到文档 {title}"
        return int(row["doc_id"])


def _chunk_of(runtime, *, doc_id: int) -> tuple[int, str]:
    with runtime.db.sync_connect() as conn:
        row = conn.execute(
            "SELECT chunk_id, shard_id FROM ekbs_chunk WHERE doc_id = ? LIMIT 1", (doc_id,)
        ).fetchone()
        assert row is not None, f"文档 {doc_id} 无分块"
        return int(row["chunk_id"]), str(row["shard_id"])


def _insert_qa(
    runtime, *, question: str, chunk_id: int, doc_id: int, user_id: int, count: int = 1
) -> None:
    """插入 ``count`` 条同问题的已答问答（refused=0 + 引用），供 hot_questions 聚合。"""
    with runtime.db.sync_connect() as conn:
        for _ in range(count):
            session_id = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO ekbs_qa_session(session_id, user_id, channel, perm_fingerprint, clearance_at) "
                "VALUES (?, ?, 'web', 'fp', 0)",
                (session_id, user_id),
            )
            # 与 AuditService.record_turn 一致：问题+引用都挂在 assistant 行
            conn.execute(
                "INSERT INTO ekbs_qa_message(session_id, turn, role, question, answer, refused) "
                "VALUES (?, 1, 'assistant', ?, 'x', 0)",
                (session_id, question),
            )
            message_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            conn.execute(
                "INSERT INTO ekbs_qa_citation(message_id, cite_index, chunk_id, doc_id, acl_result, page_check) "
                "VALUES (?, 1, ?, ?, 'pass', 'pass')",
                (message_id, chunk_id, doc_id),
            )
        conn.commit()


def test_is_recommendable_question_rejects_commands() -> None:
    assert not is_recommendable_question("1")
    assert not is_recommendable_question("原文1")
    assert not is_recommendable_question("api")
    assert not is_recommendable_question("还有吗")
    assert not is_recommendable_question("你确定吗")
    assert not is_recommendable_question("张三")
    assert not is_recommendable_question("危险作业禁止行为内容")
    assert not is_recommendable_question("电表表号全部列出，不要遗漏")
    assert is_recommendable_question("物业工程部电气作业有哪些禁止行为？")
    assert is_recommendable_question("危险作业禁止行为有哪些要求？")
    # 用户口误进入热门池时，纠错后仍可推（展示侧会改成「登录/怎么办」）
    assert is_recommendable_question("熙物联如何注册登陆app")
    assert is_recommendable_question("物联网火灾报警怎么帮")
    assert sanitize_recommend_question("熙物联如何注册登陆app") == "熙物联如何注册登录app"
    assert sanitize_recommend_question("夜间巡查要求有些什么") == "夜间巡查要求有哪些"
    assert sanitize_recommend_question("物联网火灾报警怎么帮") == "物联网火灾报警怎么办"


async def test_hot_questions_skips_numeric_noise(seeded) -> None:
    runtime, _ = seeded
    alice = await runtime.perm_context(user_id_of(runtime.db, "demo_alice"))
    hr_doc = _doc_id(runtime, title="年假管理制度")
    hr_chunk, _ = _chunk_of(runtime, doc_id=hr_doc)
    _insert_qa(
        runtime, question="1", chunk_id=hr_chunk, doc_id=hr_doc,
        user_id=alice.user_id, count=3,
    )
    _insert_qa(
        runtime, question="年假可以结转吗？", chunk_id=hr_chunk, doc_id=hr_doc,
        user_id=alice.user_id, count=2,
    )
    hot = [h["question"] for h in hot_questions(runtime, alice, limit=10)]
    assert "1" not in hot
    assert "年假可以结转吗？" in hot


async def test_hot_questions_filters_by_frequency_and_permission(seeded) -> None:
    runtime, _ = seeded
    alice = await runtime.perm_context(user_id_of(runtime.db, "demo_alice"))

    hr_doc = _doc_id(runtime, title="年假管理制度")
    hr_chunk, hr_shard = _chunk_of(runtime, doc_id=hr_doc)
    assert hr_shard in alice.visible_shard_ids

    # 热门：同问题出现 2 次（近 90 天、refused=0、命中可见分片）→ 上榜
    _insert_qa(
        runtime, question="年假可以结转吗？", chunk_id=hr_chunk, doc_id=hr_doc,
        user_id=alice.user_id, count=2,
    )
    # 低频：只出现 1 次 → 被 min_count=2 过滤
    _insert_qa(
        runtime, question="年假最多几天？", chunk_id=hr_chunk, doc_id=hr_doc,
        user_id=alice.user_id, count=1,
    )
    hot = [h["question"] for h in hot_questions(runtime, alice, limit=10)]
    assert "年假可以结转吗？" in hot
    assert "年假最多几天？" not in hot

    # 权限：finance 分片的问题（出现 3 次）对 alice 不可见，不应上榜
    fin_doc = _doc_id(runtime, title="财务保密制度")
    fin_chunk, fin_shard = _chunk_of(runtime, doc_id=fin_doc)
    assert fin_shard not in alice.visible_shard_ids
    _insert_qa(
        runtime, question="财务专用章由谁保管？", chunk_id=fin_chunk, doc_id=fin_doc,
        user_id=alice.user_id, count=3,
    )
    hot2 = [h["question"] for h in hot_questions(runtime, alice, limit=10)]
    assert "财务专用章由谁保管？" not in hot2


async def test_doc_recommend_fetch_respects_visibility(seeded) -> None:
    runtime, _ = seeded
    alice = await runtime.perm_context(user_id_of(runtime.db, "demo_alice"))

    hr_doc = _doc_id(runtime, title="年假管理制度")
    fin_doc = _doc_id(runtime, title="财务保密制度")

    upsert_doc_recommend(runtime, doc_id=hr_doc, question="年假怎么算？", rerank_score=0.8)
    upsert_doc_recommend(runtime, doc_id=fin_doc, question="财务章谁管？", rerank_score=0.9)

    questions = [r["question"] for r in doc_recommend_questions(runtime, alice, limit=10)]
    assert "年假怎么算？" in questions
    assert "财务章谁管？" not in questions


async def test_recommend_questions_orders_doc_then_hot(seeded) -> None:
    runtime, _ = seeded
    alice = await runtime.perm_context(user_id_of(runtime.db, "demo_alice"))

    hr_doc = _doc_id(runtime, title="年假管理制度")
    hr_chunk, _ = _chunk_of(runtime, doc_id=hr_doc)

    _insert_qa(
        runtime, question="年假可以结转吗？", chunk_id=hr_chunk, doc_id=hr_doc,
        user_id=alice.user_id, count=2,
    )
    upsert_doc_recommend(runtime, doc_id=hr_doc, question="年假怎么算？", rerank_score=0.8)

    recs = recommend_questions(runtime, alice, limit=5, focus_doc_ids=[hr_doc])
    questions = [r["question"] for r in recs]
    assert "年假怎么算？" in questions, "相关段应有代表问"
    assert "年假可以结转吗？" in questions, "热门段应有热门问"
    # 相关代表问必须排在全局热门之前（前 3 / 后 2）
    assert questions.index("年假怎么算？") < questions.index("年假可以结转吗？")


async def test_recommend_five_related_then_hot(seeded) -> None:
    """默认 5 条：前 3 相关（引用文档代表问优先），后 2 全局热门。"""
    runtime, _ = seeded
    alice = await runtime.perm_context(user_id_of(runtime.db, "demo_alice"))

    hr_doc = _doc_id(runtime, title="年假管理制度")
    handbook = _doc_id(runtime, title="员工手册（总则）")
    hr_chunk, _ = _chunk_of(runtime, doc_id=hr_doc)
    hb_chunk, _ = _chunk_of(runtime, doc_id=handbook)

    upsert_doc_recommend(runtime, doc_id=hr_doc, question="年假怎么算？", rerank_score=0.8)
    upsert_doc_recommend(runtime, doc_id=handbook, question="考勤怎么打卡？", rerank_score=0.9)
    _insert_qa(
        runtime,
        question="年假可以结转吗？",
        chunk_id=hr_chunk,
        doc_id=hr_doc,
        user_id=alice.user_id,
        count=2,
    )
    _insert_qa(
        runtime,
        question="手册总则有哪些？",
        chunk_id=hb_chunk,
        doc_id=handbook,
        user_id=alice.user_id,
        count=2,
    )
    _insert_qa(
        runtime,
        question="产假怎么休？",
        chunk_id=hr_chunk,
        doc_id=hr_doc,
        user_id=alice.user_id,
        count=2,
    )

    recs = recommend_questions(runtime, alice, focus_doc_ids=[hr_doc])
    assert 1 <= len(recs) <= 5
    questions = [r["question"] for r in recs]
    assert questions[0] == "年假怎么算？"
    # 相关段最多 3；其后才是全局热门槽
    related = questions[:3]
    assert "年假怎么算？" in related
    # 手册热门不在 focus 文档上，应落在后 2 条热门槽（若相关已占满）
    if "手册总则有哪些？" in questions:
        assert questions.index("手册总则有哪些？") >= min(3, len(related))


async def test_recommend_focus_doc_ids_prefer_cited_doc(seeded) -> None:
    """成功作答：相关槽只围绕 focus 文档，不被更新更「新」的其它文档代表问挤占。"""
    runtime, _ = seeded
    alice = await runtime.perm_context(user_id_of(runtime.db, "demo_alice"))

    handbook = _doc_id(runtime, title="员工手册（总则）")
    hr_doc = _doc_id(runtime, title="年假管理制度")
    upsert_doc_recommend(runtime, doc_id=handbook, question="考勤怎么打卡？", rerank_score=0.9)
    upsert_doc_recommend(runtime, doc_id=hr_doc, question="年假怎么算？", rerank_score=0.8)
    with runtime.db.sync_connect() as conn:
        conn.execute(
            "UPDATE ekbs_document SET updated_at = datetime('now', '+8 hours', '+1 day') WHERE doc_id = ?",
            (handbook,),
        )
        conn.commit()

    focused = recommend_questions(
        runtime, alice, limit=5, focus_doc_ids=[hr_doc]
    )
    questions = [r["question"] for r in focused]
    assert questions[0] == "年假怎么算？"
    # 相关槽不再用全局代表问回填；手册问句不应仅因 updated_at 更新挤进前 3
    related = questions[:3]
    assert "考勤怎么打卡？" not in related


async def test_recommend_related_slots_not_filled_by_unrelated_global(seeded) -> None:
    """focus 文档代表问（含无「？」词条）可进相关槽；无关全库 verified 仍不回填。"""
    runtime, _ = seeded
    alice = await runtime.perm_context(user_id_of(runtime.db, "demo_alice"))

    hr_doc = _doc_id(runtime, title="年假管理制度")
    handbook = _doc_id(runtime, title="员工手册（总则）")
    # 本篇词条形代表问：人工确认后应能进相关槽（source=doc 不卡问句形态）
    upsert_doc_recommend(runtime, doc_id=hr_doc, question="年假，天数对照", rerank_score=0.99)
    upsert_doc_recommend(runtime, doc_id=handbook, question="考勤怎么打卡？", rerank_score=0.5)

    recs = recommend_questions(
        runtime,
        alice,
        limit=5,
        query="年假可以请几天",
        focus_doc_ids=[hr_doc],
    )
    related = [r["question"] for r in recs[:3]]
    assert "年假，天数对照" in related
    assert "考勤怎么打卡？" not in related


async def test_recommend_focus_drops_invisible_docs(seeded) -> None:
    """focus 里塞不可见文档 id 也不能越权出现。"""
    runtime, _ = seeded
    alice = await runtime.perm_context(user_id_of(runtime.db, "demo_alice"))

    hr_doc = _doc_id(runtime, title="年假管理制度")
    fin_doc = _doc_id(runtime, title="财务保密制度")
    upsert_doc_recommend(runtime, doc_id=hr_doc, question="年假怎么算？", rerank_score=0.8)
    upsert_doc_recommend(runtime, doc_id=fin_doc, question="财务章谁管？", rerank_score=0.9)

    recs = recommend_questions(
        runtime, alice, limit=5, focus_doc_ids=[fin_doc, hr_doc]
    )
    questions = [r["question"] for r in recs]
    assert "年假怎么算？" in questions
    assert "财务章谁管？" not in questions


async def test_recommend_dedupes_current_query(seeded) -> None:
    """与当前问句相同的推荐要剔除。"""
    runtime, _ = seeded
    alice = await runtime.perm_context(user_id_of(runtime.db, "demo_alice"))

    hr_doc = _doc_id(runtime, title="年假管理制度")
    upsert_doc_recommend(runtime, doc_id=hr_doc, question="年假怎么算？", rerank_score=0.8)

    recs = recommend_questions(
        runtime,
        alice,
        limit=5,
        query="年假怎么算？",
        focus_doc_ids=[hr_doc],
    )
    questions = [r["question"] for r in recs]
    assert "年假怎么算？" not in questions


async def test_verify_doc_question_uses_real_answer(seeded, monkeypatch) -> None:
    """验证口径：跑真实 answer；未拒答且引用本篇才通过。"""
    runtime, _ = seeded
    hr_doc = _doc_id(runtime, title="年假管理制度")
    fin_doc = _doc_id(runtime, title="财务保密制度")

    monkeypatch.setattr(
        runtime.pipeline,
        "answer",
        AsyncMock(
            return_value=SimpleNamespace(
                refused=True,
                refusal_reason="no_evidence",
                answer="",
                citations=[],
                context_chunks=[],
                degraded=[],
                retrieval=SimpleNamespace(top_score=0.9),
            )
        ),
    )
    q = "年假怎么算？"
    result = await verify_doc_question(
        runtime, SimpleNamespace(), question=q, doc_id=hr_doc
    )
    assert result.score is None and result.refusal_reason == "no_evidence"

    # 有答案但引用别的文档 → 未绑定本篇，不通过
    monkeypatch.setattr(
        runtime.pipeline,
        "answer",
        AsyncMock(
            return_value=SimpleNamespace(
                refused=False,
                refusal_reason="",
                answer="财务章由专人保管。",
                citations=[SimpleNamespace(doc_id=fin_doc, title="财务", rerank_score=0.91, page=1)],
                context_chunks=[],
                degraded=[],
                retrieval=SimpleNamespace(top_score=0.91),
            )
        ),
    )
    result = await verify_doc_question(
        runtime, SimpleNamespace(), question=q, doc_id=hr_doc
    )
    assert result.score is None and result.refusal_reason == "doc_not_bound"
    assert result.bound_to_doc is False

    monkeypatch.setattr(
        runtime.pipeline,
        "answer",
        AsyncMock(
            return_value=SimpleNamespace(
                refused=False,
                refusal_reason="",
                answer="年假按工龄计算。",
                citations=[
                    SimpleNamespace(
                        doc_id=hr_doc, title="年假", rerank_score=0.88, page=1
                    )
                ],
                context_chunks=[],
                degraded=[],
                retrieval=SimpleNamespace(top_score=0.88),
            )
        ),
    )
    result = await verify_doc_question(
        runtime, SimpleNamespace(), question=q, doc_id=hr_doc
    )
    assert result.score == 0.88 and result.refusal_reason == ""
    assert result.bound_to_doc is True
    assert "年假" in result.answer

    # 证据门禁拒答 + 检索已过阈值 + 引用本篇 → 需人工确认（不自动 verified）
    monkeypatch.setattr(
        runtime.pipeline,
        "answer",
        AsyncMock(
            return_value=SimpleNamespace(
                refused=True,
                refusal_reason="answer_text_evidence_missing",
                answer="资料中没有可核对的文字依据",
                citations=[
                    SimpleNamespace(
                        doc_id=hr_doc, title="年假", rerank_score=0.99, page=1
                    )
                ],
                context_chunks=[],
                degraded=["answer_text_evidence_missing"],
                retrieval=SimpleNamespace(top_score=0.99),
            )
        ),
    )
    result = await verify_doc_question(
        runtime, SimpleNamespace(), question=q, doc_id=hr_doc
    )
    assert result.score is None
    assert result.refusal_reason == "needs_manual_confirm"
    assert result.needs_manual_confirm is True
    assert result.refused is True
    assert result.bound_to_doc is True
    from ekbs.recommend import recommend_status_from_verify

    assert recommend_status_from_verify(result) == "pending"

    # 证据门禁软条件满足但不绑本篇 → 仍失败
    monkeypatch.setattr(
        runtime.pipeline,
        "answer",
        AsyncMock(
            return_value=SimpleNamespace(
                refused=True,
                refusal_reason="answer_number_evidence_missing",
                answer="资料中没有可直接引用的数字依据",
                citations=[
                    SimpleNamespace(
                        doc_id=fin_doc, title="财务", rerank_score=0.95, page=1
                    )
                ],
                context_chunks=[],
                degraded=["answer_number_evidence_missing"],
                retrieval=SimpleNamespace(top_score=0.95),
            )
        ),
    )
    result = await verify_doc_question(
        runtime, SimpleNamespace(), question=q, doc_id=hr_doc
    )
    assert result.score is None and result.refusal_reason == "doc_not_bound"

    # 绑定本篇但问句不像追问 → 不进推荐池
    monkeypatch.setattr(
        runtime.pipeline,
        "answer",
        AsyncMock(
            return_value=SimpleNamespace(
                refused=False,
                refusal_reason="",
                answer="年假按工龄计算。",
                citations=[
                    SimpleNamespace(
                        doc_id=hr_doc, title="年假", rerank_score=0.9, page=1
                    )
                ],
                context_chunks=[],
                degraded=[],
                retrieval=SimpleNamespace(top_score=0.9),
            )
        ),
    )
    result = await verify_doc_question(
        runtime, SimpleNamespace(), question="年假，天数对照", doc_id=hr_doc
    )
    assert result.score is None and result.refusal_reason == "not_question_shape"


async def test_operator_recommend_verify_keeps_caller_clearance(seeded) -> None:
    """非超管验证代表问句时，检索密级跟本人走，不抬到 L4。"""
    from ekbs.recommend import perm_for_operator_recommend_verify
    from tests.conftest import set_clearance, user_id_of

    runtime, _ = seeded
    hr_doc = _doc_id(runtime, title="年假管理制度")
    carol = user_id_of(runtime.db, "demo_carol")
    set_clearance(runtime, carol, 2)
    perm = await perm_for_operator_recommend_verify(
        runtime, user_id=carol, roles=("kb_admin",), doc_id=hr_doc
    )
    assert perm is not None
    assert perm.clearance == 2
    assert perm.user_id == carol

    root = user_id_of(runtime.db, "demo_root")
    root_perm = await perm_for_operator_recommend_verify(
        runtime, user_id=root, roles=("super_admin",), doc_id=hr_doc
    )
    assert root_perm is not None
    assert root_perm.clearance == 4
    assert root_perm.dingtalk_userid == "system:doc_recommend"


def test_perm_for_recommend_verify_includes_doc_shards(seeded) -> None:
    """验证权限至少覆盖本篇分片（并 widen 公司分片）。"""
    from ekbs.recommend import _perm_for_recommend_verify

    runtime, _ = seeded
    hr_doc = _doc_id(runtime, title="年假管理制度")
    _, shard_id = _chunk_of(runtime, doc_id=hr_doc)

    perm = _perm_for_recommend_verify(runtime, hr_doc)
    assert perm is not None
    assert shard_id in perm.visible_shard_ids
    assert shard_id in perm.acl_allow_shards


async def test_generate_doc_questions_parses_multiline(seeded, monkeypatch) -> None:
    from ekbs.recommend import generate_doc_questions

    runtime, _ = seeded
    captured: list[list[dict]] = []

    class _R:
        text = "年假怎么算？\n1. 年假最多请几天？\n- 病假怎么请\n你确定吗"

    async def _gen(messages):
        captured.append(messages)
        return _R()

    monkeypatch.setattr(runtime.providers.llm, "generate", _gen)
    qs = await generate_doc_questions(
        runtime, title="年假制度", summary="年假按工龄", count=3, existing=["年假怎么算？"]
    )
    assert "年假怎么算？" not in qs
    assert any("最多" in q for q in qs)
    assert all("你确定吗" not in q for q in qs)
    assert captured and "本篇正文摘录" in captured[0][1]["content"]
    assert "禁止全库" in captured[0][0]["content"]


def test_doc_summary_for_recommend_uses_current_doc_chunks(seeded) -> None:
    """摘要只取本篇 chunk；parent_id 为空的 child 也要纳入（避免退化成标题漂全库）。"""
    from ekbs.recommend import _doc_summary_for_recommend

    runtime, _ = seeded
    with runtime.db.sync_connect() as conn:
        kb = conn.execute("SELECT kb_id FROM ekbs_kb LIMIT 1").fetchone()
        assert kb is not None
        cur = conn.execute(
            "INSERT INTO ekbs_document(title, source_path, status, kb_id, level, visible_dept_ids) "
            "VALUES ('表格样例-仅orphan-child', 'demo://orphan-child', 'published', ?, 2, '[]')",
            (int(kb["kb_id"]),),
        )
        doc_id = int(cur.lastrowid)
        # 表格类常见：只有 parent_id 为空的 child，旧 SQL 会取不到
        conn.execute(
            "INSERT INTO ekbs_chunk(doc_id, chunk_type, parent_id, seq, content, shard_id) "
            "VALUES (?, 'child', NULL, 0, ?, 'shard-orphan')",
            (doc_id, "表名: 年假天数对照\n工龄满1年享5天，满10年享15天"),
        )
        conn.commit()
    summary = _doc_summary_for_recommend(runtime, doc_id, "表格样例-仅orphan-child")
    assert "年假天数对照" in summary
    assert "工龄" in summary
    assert summary != "表格样例-仅orphan-child"


def test_doc_recommend_allows_multiple_per_doc(seeded) -> None:
    """一文档可挂多条代表问；删除按 recommend_id。"""
    from ekbs.recommend import delete_doc_recommend, list_doc_recommends_for_doc

    runtime, _ = seeded
    hr_doc = _doc_id(runtime, title="年假管理制度")
    a = upsert_doc_recommend(runtime, doc_id=hr_doc, question="年假怎么算？", rerank_score=0.8)
    b = upsert_doc_recommend(runtime, doc_id=hr_doc, question="年假最多请几天？", rerank_score=0.7)
    assert a != b
    items = list_doc_recommends_for_doc(runtime, hr_doc)
    assert {x["question"] for x in items} >= {"年假怎么算？", "年假最多请几天？"}
    assert delete_doc_recommend(runtime, doc_id=hr_doc, recommend_id=a)
    left = list_doc_recommends_for_doc(runtime, hr_doc)
    assert all(x["recommend_id"] != a for x in left)
    assert any(x["recommend_id"] == b for x in left)
