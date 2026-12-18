"""管理台只读接口与 RBAC（路径/权限点取自 `05` §8.2 的权威映射表）。

三条最要紧的断言：

* **权限点必须真的拦得住** —— 每个角色对每个端点 200/403 都要对（不是"有 token 就放行"）；
* **无凭证 401、权限不足 403** 两者语义分开（前者是没登录，后者是登录了但不够格）；
* ``super_admin`` 是**通配**（`00` §3.3），新增权限点不需要每次都去改授权数据。
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from ekbs.api.app import create_app
from ekbs.db import EXPECTED_TABLES
from tests.conftest import TEST_INTERNAL_TOKEN, user_id_of

#: `05` §8.2 的权威映射：端点 → 权限点
ENDPOINTS = {
    "/api/v1/logs/qa/sessions": "audit:qa:read",
    "/api/v1/audit/security-events": "audit:qa:read_all",
    "/api/v1/logs/doc-access": "audit:trace:read",
    "/api/v1/dashboard/overview": "sys:dashboard:read",
    "/api/v1/system/health": "sys:health:read",
    "/api/v1/system/shards": "sys:health:read",
    "/api/v1/system/alert-rules": "sys:health:read",
    "/api/v1/docs/documents": "doc:document:read",
    "/api/v1/docs/recommends": "doc:document:read",
}


def grant_role(runtime, dingtalk_userid: str, role_code: str) -> int:
    """把某个内置角色授予某演示用户，并返回其 user_id。"""
    user_id = user_id_of(runtime.db, dingtalk_userid)
    with runtime.db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_user_role(user_id, role_id, scope_type, scope_id, granted_at) "
            "SELECT ?, role_id, 'global', 0, datetime('now', '+8 hours') FROM ekbs_role WHERE code = ? "
            "ON CONFLICT DO NOTHING",
            (user_id, role_code),
        )
        conn.commit()
    return user_id


@pytest.fixture
async def client(seeded):
    runtime, _ = seeded
    app = create_app(runtime.settings)
    async with app.router.lifespan_context(app), AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as instance:
        instance.runtime = runtime  # type: ignore[attr-defined]
        yield instance


def headers_for(user_id: int) -> dict[str, str]:
    return {"X-Internal-Token": TEST_INTERNAL_TOKEN, "X-Internal-User-Id": str(user_id)}


async def test_endpoints_require_credentials(client) -> None:
    for path in ENDPOINTS:
        response = await client.get(path)
        assert response.status_code == 401, path


async def test_end_user_is_forbidden_everywhere(client, seeded) -> None:
    """end_user 没有任何**管理**权限点：所有运维只读接口都必须 403（而不是 200）。

    （它按方案 03 §3.2 只有「发起问答」与「查看目录」两个**业务**点，不含任何管理台点位。）
    """
    runtime, _ = seeded
    user_id = user_id_of(runtime.db, "demo_alice")
    for path in ENDPOINTS:
        response = await client.get(path, headers=headers_for(user_id))
        assert response.status_code == 403, f"{path} 应 403，实际 {response.status_code}"


async def test_auditor_can_read_audit_but_not_documents(client, seeded) -> None:
    runtime, _ = seeded
    auditor_id = grant_role(runtime, "demo_alice", "auditor")
    for path in ("/api/v1/logs/qa/sessions", "/api/v1/audit/security-events",
                 "/api/v1/logs/doc-access", "/api/v1/dashboard/overview"):
        assert (await client.get(path, headers=headers_for(auditor_id))).status_code == 200, path
    # auditor 不该能看文档清单
    assert (
        await client.get("/api/v1/docs/documents", headers=headers_for(auditor_id))
    ).status_code == 403


async def test_kb_admin_can_read_documents_but_not_security_events(client, seeded) -> None:
    runtime, _ = seeded
    admin_id = grant_role(runtime, "demo_bob", "kb_admin")
    assert (
        await client.get("/api/v1/docs/documents", headers=headers_for(admin_id))
    ).status_code == 200
    assert (
        await client.get("/api/v1/audit/security-events", headers=headers_for(admin_id))
    ).status_code == 403


async def test_super_admin_is_wildcard(client, seeded) -> None:
    """`00` §3.3：super_admin 含全部权限 —— 通配兜底，避免每加一个权限点都要改授权。"""
    runtime, _ = seeded
    root_id = grant_role(runtime, "demo_carol", "super_admin")
    for path in ENDPOINTS:
        assert (await client.get(path, headers=headers_for(root_id))).status_code == 200, path


async def test_documents_list_filters_and_pagination(client, seeded) -> None:
    runtime, _ = seeded
    # 用超管：列表已行级 ACL，L1 的 carol 看不到 L2/L3 语料
    admin_id = grant_role(runtime, "demo_root", "super_admin")
    headers = headers_for(admin_id)
    body = (await client.get("/api/v1/docs/documents", headers=headers)).json()
    assert body["total"] >= 3
    titles = {item["title"] for item in body["items"]}
    assert "年假管理制度" in titles
    assert body["items"][0]["chunk_count"] >= 1
    assert body["items"][0]["shard_id"]

    filtered = (
        await client.get("/api/v1/docs/documents?level=3", headers=headers)
    ).json()
    assert all(item["level"] == 3 for item in filtered["items"])

    searched = (
        await client.get("/api/v1/docs/documents?q=年假", headers=headers)
    ).json()
    assert [item["title"] for item in searched["items"]] == ["年假管理制度"]

    # 分页护栏：limit 再大也不超过 200
    big = (await client.get("/api/v1/docs/documents?limit=100000", headers=headers)).json()
    assert big["limit"] == 200


async def test_documents_list_hides_higher_clearance(client, seeded) -> None:
    """行级 ACL：低密级用户即使有 doc:document:read 也看不到更高密级标题。"""
    runtime, _ = seeded
    # carol clearance=1；授予 kb_admin 以获得 document:read
    admin_id = grant_role(runtime, "demo_carol", "kb_admin")
    headers = headers_for(admin_id)
    body = (await client.get("/api/v1/docs/documents", headers=headers)).json()
    levels = {int(item["level"]) for item in body["items"]}
    assert levels <= {1}
    titles = {item["title"] for item in body["items"]}
    assert "年假管理制度" not in titles  # L2
    assert "财务保密制度" not in titles  # L3


async def test_document_detail_and_404(client, seeded) -> None:
    runtime, _ = seeded
    admin_id = grant_role(runtime, "demo_carol", "kb_admin")
    headers = headers_for(admin_id)
    listing = (await client.get("/api/v1/docs/documents", headers=headers)).json()
    doc_id = listing["items"][0]["doc_id"]
    detail = (await client.get(f"/api/v1/docs/documents/{doc_id}", headers=headers)).json()
    assert detail["document"]["doc_id"] == doc_id
    assert detail["chunks"].get("child", 0) >= 1
    assert detail["shards"]
    assert (await client.get("/api/v1/docs/documents/999999", headers=headers)).status_code == 404


async def test_qa_session_log_exposes_audit_without_snippet_text(client, seeded) -> None:
    """审计接口回耗时拆解与引用，但**不回片段全文**（01 §5.4 的设计意图）。"""
    runtime, _ = seeded
    runtime.settings.limits = {"global_qps": 0, "per_user_qps": 0, "per_conversation_qps": 0}
    alice_id = user_id_of(runtime.db, "demo_alice")
    asked = await client.post(
        "/api/v1/qa/chat", json={"question": "年假有多少天"},
        headers=headers_for(alice_id),
    )
    session_id = asked.json()["session_id"]

    auditor_id = grant_role(runtime, "demo_bob", "auditor")
    headers = headers_for(auditor_id)
    sessions = (await client.get("/api/v1/logs/qa/sessions", headers=headers)).json()
    assert sessions["total"] >= 1
    assert len(sessions["items"][0]["perm_fingerprint"]) == 12, "指纹只回前 12 位"
    assert "user_title" in sessions["items"][0]
    assert "dept_name" in sessions["items"][0]
    assert "last_answer" in sessions["items"][0]

    detail = (
        await client.get(f"/api/v1/logs/qa/sessions/{session_id}", headers=headers)
    ).json()
    assert detail["messages"] and detail["messages"][0]["question"] == "年假有多少天"
    assert detail["citations"] and detail["citations"][0]["chunk_id"] > 0
    # 引用行里只有 hash 与页码，没有正文
    citation = detail["citations"][0]
    assert citation.get("snippet_hash")
    assert "content" not in citation and "text" not in citation
    assert isinstance(detail["user"], dict)
    assert detail["user"]["user_id"] == alice_id


async def test_system_health_and_shards_expose_gates(client, seeded) -> None:
    runtime, _ = seeded
    # 显式设定三个闸门并断言接口如实透出 —— 不依赖配置文件默认值
    # （2026-10-09 测试期配置已全开；配置无关的断言才不会被配置变更打破）
    runtime.settings.permission.corpus_egress_ack = False
    runtime.settings.permission.l3_ingest_enabled = False
    runtime.settings.permission.l4_enabled = False
    admin_id = grant_role(runtime, "demo_carol", "kb_admin")
    headers = headers_for(admin_id)
    health = (await client.get("/api/v1/system/health", headers=headers)).json()
    assert health["schema"]["ok"] is True and health["schema"]["tables"] == EXPECTED_TABLES
    assert health["embedding"]["fingerprint_match"] is True
    assert health["gates"] == {
        "corpus_egress_ack": False, "l3_ingest_enabled": False, "l4_enabled": False,
    }
    # 打开后同样如实透出（闸门是配置驱动，不是硬编码）
    runtime.settings.permission.corpus_egress_ack = True
    runtime.settings.permission.l3_ingest_enabled = True
    runtime.settings.permission.l4_enabled = True
    health_open = (await client.get("/api/v1/system/health", headers=headers)).json()
    assert health_open["gates"] == {
        "corpus_egress_ack": True, "l3_ingest_enabled": True, "l4_enabled": True,
    }
    shards = (await client.get("/api/v1/system/shards", headers=headers)).json()
    assert shards["count"] == 3
    assert all(item["self_check_ok"] for item in shards["items"])
    assert all(len(item["embedding_fingerprint"]) == 12 for item in shards["items"])


async def test_dashboard_overview_window_respects_dates_and_refusal_text(client, seeded) -> None:
    """区间只数用户问答；拒答看答案正文；探针渠道和区间外的轮次不进统计。"""
    runtime, _ = seeded
    admin_id = grant_role(runtime, "demo_carol", "kb_admin")
    headers = headers_for(admin_id)

    def seed(
        session_id: str,
        channel: str,
        answer: str,
        created_at: str,
        wall_ms: float,
        *,
        retrieve_ms: float = 100,
        cite_doc_id: int | None = None,
    ) -> None:
        with runtime.db.sync_connect() as conn:
            conn.execute(
                "INSERT INTO ekbs_qa_session(session_id, user_id, channel, perm_fingerprint, "
                "clearance_at, started_at) VALUES (?, ?, ?, 'fp', 1, ?)",
                (session_id, admin_id, channel, created_at),
            )
            conn.execute(
                "INSERT INTO ekbs_qa_message(session_id, turn, role, question, answer, "
                "refused, wall_ms, retrieve_ms, rerank_ms, generate_ms, ttft_ms, created_at) "
                "VALUES (?, 1, 'assistant', 'q', ?, 0, ?, ?, 40, 200, 80, ?)",
                (session_id, answer, wall_ms, retrieve_ms, created_at),
            )
            if cite_doc_id is not None:
                message_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
                conn.execute(
                    "INSERT INTO ekbs_qa_citation(message_id, cite_index, chunk_id, doc_id, "
                    "heading_path, rerank_score) VALUES (?, 1, 1, ?, '节', 0.9)",
                    (message_id, cite_doc_id),
                )
            conn.commit()

    with runtime.db.sync_connect() as conn:
        doc_id = int(
            conn.execute(
                "SELECT doc_id FROM ekbs_document WHERE status = 'published' ORDER BY doc_id LIMIT 1"
            ).fetchone()[0]
        )
        doc_title = str(
            conn.execute("SELECT title FROM ekbs_document WHERE doc_id = ?", (doc_id,)).fetchone()[0]
        )

    seed(
        "win-in",
        "dingtalk_robot",
        "未找到可靠依据。",
        "2026-12-01 09:00:00",
        800,
        cite_doc_id=doc_id,
    )
    seed("win-out", "web", "正常回答", "2026-12-03 09:00:00", 5000)
    seed("win-probe", "canary", "探针回答", "2026-12-01 10:00:00", 10)
    seed(
        "win-chat",
        "dingtalk_robot",
        "以上为闲聊，未查询企业知识库，不作为制度或数据依据。",
        "2026-12-01 11:00:00",
        200,
        retrieve_ms=0,
    )

    body = (
        await client.get(
            "/api/v1/dashboard/overview?since=2026-12-01&until=2026-12-02",
            headers=headers,
        )
    ).json()
    window = body["qa_window"]
    assert window["since"] == "2026-12-01"
    assert window["until"] == "2026-12-02"
    assert window["turns"] == 2
    assert window["refused"] == 1
    assert window["latency"]["wall_p50"] == 500.0
    assert window["by_channel"] == [{"channel": "dingtalk_robot", "turns": 2, "refused": 1}]
    assert window["top_users"] == [
        {
            "user_id": admin_id,
            "nick": "Carol",
            "dept_name": "总部",
            "turns": 1,
            "refused": 1,
        }
    ]
    assert window["top_docs"] == [
        {"doc_id": doc_id, "title": doc_title, "turns": 1, "cites": 1}
    ]
    assert isinstance(body["documents"]["published"], int)
    # 累计卡与区间同一口径：答案正文算拒答，探针不进分母。四条种子里三条用户问答。
    assert body["qa_total"] == 3
    assert body["refused_total"] == 1
    assert body["refusal_rate"] == pytest.approx(1 / 3, rel=1e-3)

    bad = await client.get("/api/v1/dashboard/overview?since=not-a-date", headers=headers)
    assert bad.status_code == 400


async def test_dashboard_overview_reports_alerts_and_counts(client, seeded) -> None:
    runtime, _ = seeded
    admin_id = grant_role(runtime, "demo_carol", "kb_admin")
    body = (await client.get("/api/v1/dashboard/overview", headers=headers_for(admin_id))).json()
    assert body["documents"]["published"] >= 3
    assert body["shards"]["active"] == 3 and body["shards"]["vectors"] >= 3
    assert isinstance(body["active_alerts"], list)
    assert isinstance(body["disk_used_pct"], float)
    assert isinstance(body["data_dir_bytes"], int) and body["data_dir_bytes"] >= 0


async def test_me_returns_permissions_for_menu_filtering(client, seeded) -> None:
    """`05` §2.1：前端用 ``permissions[]`` 动态生成菜单。"""
    runtime, _ = seeded
    auditor_id = grant_role(runtime, "demo_alice", "auditor")
    body = (await client.get("/api/v1/auth/me", headers=headers_for(auditor_id))).json()
    assert "audit:qa:read" in body["permissions"]
    assert "auditor" in body["roles"]
    assert len(body["perm_fingerprint"]) == 64
    assert body["policy_version"] >= 1

    end_user = user_id_of(runtime.db, "demo_bob")
    plain = (await client.get("/api/v1/auth/me", headers=headers_for(end_user))).json()
    # 方案 03 §3.2：end_user = 发起问答 + 查看目录；两者都不授予任何管理接口
    assert sorted(plain["permissions"]) == ["audit:qa:chat"]


async def test_documents_list_hides_incomplete_documents(client, seeded) -> None:
    """文档管理/分块预览默认只展示已完成解析+清洗+分块+向量的文档。"""
    runtime, summary = seeded
    admin_id = grant_role(runtime, "demo_root", "super_admin")
    headers = headers_for(admin_id)
    docs = summary["documents"]
    with runtime.db.sync_connect() as conn:
        conn.execute("UPDATE ekbs_document SET status='pending' WHERE doc_id=?", (int(docs[0]["doc_id"]),))
        conn.execute("UPDATE ekbs_document SET status='review' WHERE doc_id=?", (int(docs[1]["doc_id"]),))
        conn.commit()
    body = (await client.get("/api/v1/docs/documents", headers=headers)).json()
    statuses = {item["status"] for item in body["items"]}
    assert statuses <= {"published", "offline"}
    titles = {item["title"] for item in body["items"]}
    assert docs[0]["title"] not in titles
    assert docs[1]["title"] not in titles
    assert docs[2]["title"] in titles
    # 明确按状态查仍可拿到（供清洗解析/运维使用），但默认列表不展示
    review = (await client.get("/api/v1/docs/documents?status=review", headers=headers)).json()
    assert [item["doc_id"] for item in review["items"]] == [int(docs[1]["doc_id"])]


async def test_doc_recommends_list_and_filters(client, seeded) -> None:
    """代表问句工作台列表：可读、可按状态筛、缺问句可查。"""
    from ekbs.recommend import upsert_doc_recommend

    runtime, _ = seeded
    admin_id = grant_role(runtime, "demo_root", "super_admin")
    headers = headers_for(admin_id)
    with runtime.db.sync_connect() as conn:
        hr = conn.execute(
            "SELECT doc_id FROM ekbs_document WHERE title = ?", ("年假管理制度",)
        ).fetchone()
    assert hr is not None
    hr_id = int(hr["doc_id"])
    upsert_doc_recommend(
        runtime, doc_id=hr_id, question="年假有多少天？", status="verified", rerank_score=0.9
    )

    body = (await client.get("/api/v1/docs/recommends", headers=headers)).json()
    assert body["total"] >= 1
    assert any(int(item["doc_id"]) == hr_id for item in body["items"])
    verified = (
        await client.get("/api/v1/docs/recommends?status=verified", headers=headers)
    ).json()
    # 按文档聚合：筛 verified 时文档入列，items 含该文档全部问句
    assert any(
        any(
            (x.get("question") == "年假有多少天？" and x.get("status") == "verified")
            for x in (item.get("items") or [])
        )
        or item.get("question") == "年假有多少天？"
        for item in verified["items"]
    )
    assert all(
        any(x.get("status") == "verified" for x in (item.get("items") or []))
        or item.get("status") == "verified"
        for item in verified["items"]
    )

    # 删掉代表问后：默认列表仍应露出该文档；missing=true 也能捞到
    with runtime.db.sync_connect() as conn:
        conn.execute("DELETE FROM ekbs_doc_recommend WHERE doc_id = ?", (hr_id,))
        conn.commit()
    after_delete = (await client.get("/api/v1/docs/recommends", headers=headers)).json()
    assert any(
        int(item["doc_id"]) == hr_id and not item.get("question")
        for item in after_delete["items"]
    )
    by_title = (
        await client.get(
            "/api/v1/docs/recommends",
            headers=headers,
            params={"q": "年假管理制度"},
        )
    ).json()
    assert any(int(item["doc_id"]) == hr_id for item in by_title["items"])
    missing = (
        await client.get("/api/v1/docs/recommends?missing=true", headers=headers)
    ).json()
    assert any(int(item["doc_id"]) == hr_id and not item.get("question") for item in missing["items"])


async def test_doc_recommends_total_is_not_capped_at_first_fetch(client, seeded) -> None:
    """代表问句列表的总数按全部可见文档计，翻到后面仍能看到。"""
    runtime, _ = seeded
    admin_id = grant_role(runtime, "demo_root", "super_admin")
    headers = headers_for(admin_id)
    with runtime.db.sync_connect() as conn:
        kb_id = int(conn.execute("SELECT kb_id FROM ekbs_kb ORDER BY kb_id LIMIT 1").fetchone()[0])
        conn.executemany(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, status) "
            "VALUES (?, ?, ?, 1, 'published')",
            [(kb_id, f"分页文档{i}", f"/tmp/page-{i}.md") for i in range(210)],
        )
        conn.commit()
        expected = int(
            conn.execute(
                "SELECT COUNT(*) FROM ekbs_document WHERE deleted_at IS NULL"
            ).fetchone()[0]
        )
    first = (await client.get("/api/v1/docs/recommends?limit=50&offset=0", headers=headers)).json()
    later = (await client.get("/api/v1/docs/recommends?limit=50&offset=200", headers=headers)).json()
    assert first["total"] == expected
    assert later["total"] == expected
    assert later["items"]


async def test_dashboard_hides_askers_and_invisible_docs_from_reviewer(client, seeded) -> None:
    """文档审核员能看看板，但不能看到提问人和自己无权查看的文档标题。"""
    runtime, _ = seeded
    reviewer_id = grant_role(runtime, "demo_alice", "doc_reviewer")
    with runtime.db.sync_connect() as conn:
        conn.execute("UPDATE ekbs_user SET clearance = 1 WHERE user_id = ?", (reviewer_id,))
        hr_id = int(
            conn.execute(
                "SELECT doc_id FROM ekbs_document WHERE title = ?", ("年假管理制度",)
            ).fetchone()[0]
        )
        conn.execute(
            "INSERT INTO ekbs_qa_session(session_id, user_id, channel, perm_fingerprint, "
            "clearance_at, started_at) VALUES ('rev-win', ?, 'web', 'fp', 1, '2026-12-01 09:00:00')",
            (reviewer_id,),
        )
        conn.execute(
            "INSERT INTO ekbs_qa_message(session_id, turn, role, question, answer, "
            "refused, wall_ms, retrieve_ms, created_at) "
            "VALUES ('rev-win', 1, 'assistant', 'q', '正常回答', 0, 100, 50, '2026-12-01 09:00:00')"
        )
        message_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_qa_citation(message_id, cite_index, chunk_id, doc_id, "
            "heading_path, rerank_score) VALUES (?, 1, 1, ?, '节', 0.9)",
            (message_id, hr_id),
        )
        conn.commit()
    body = (
        await client.get("/api/v1/dashboard/overview", headers=headers_for(reviewer_id))
    ).json()
    window = body["qa_window"]
    assert window["top_users"] == []
    assert all(item["title"] != "年假管理制度" for item in window["top_docs"])
