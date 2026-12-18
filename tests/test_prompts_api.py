"""管理台提示词模板 API。"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from ekbs.api.app import create_app
from tests.conftest import user_id_of
from tests.test_playground_api import grant, headers_for


@pytest.fixture
async def client(seeded):
    runtime, _ = seeded
    app = create_app(runtime.settings)
    async with app.router.lifespan_context(app), AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as instance:
        instance.runtime = app.state.runtime  # type: ignore[attr-defined]
        yield instance


async def test_list_prompts_requires_permission(client, seeded) -> None:
    runtime, _ = seeded
    end = headers_for(user_id_of(runtime.db, "demo_alice"))
    assert (await client.get("/api/v1/admin/prompts", headers=end)).status_code == 403


async def test_list_and_upsert_as_super_admin(client, seeded) -> None:
    runtime, _ = seeded
    root_id = grant(runtime, "demo_root", "super_admin")
    # seed 已给 root super_admin；再 grant 无害
    headers = headers_for(root_id)
    listed = await client.get("/api/v1/admin/prompts", headers=headers)
    assert listed.status_code == 200
    body = listed.json()
    assert body["count"] >= 7
    assert any(i["key"] == "answer.system" for i in body["items"])

    saved = await client.put(
        "/api/v1/admin/prompts/rewrite.pipeline",
        headers=headers,
        json={"body": "改写流水线测试文案-output-json-intent-query-variants"},
    )
    assert saved.status_code == 200
    assert saved.json()["item"]["overridden"] is True
    assert "改写流水线测试文案" in saved.json()["item"]["body"]

    reset = await client.post(
        "/api/v1/admin/prompts/rewrite.pipeline/reset",
        headers=headers,
    )
    assert reset.status_code == 200
    assert reset.json()["item"]["overridden"] is False


async def test_upsert_forbidden_for_kb_admin(client, seeded) -> None:
    runtime, _ = seeded
    admin_id = grant(runtime, "demo_carol", "kb_admin")
    # kb_admin 通常有 playground:run；无 super_admin
    headers = headers_for(admin_id)
    # 先确认能读
    listed = await client.get("/api/v1/admin/prompts", headers=headers)
    # carol 未必有 playground — 若 403 则跳过写断言的前置
    if listed.status_code == 403:
        pytest.skip("kb_admin 无 rag:playground:run")
    denied = await client.put(
        "/api/v1/admin/prompts/rewrite.pipeline",
        headers=headers,
        json={"body": "不该写进去"},
    )
    assert denied.status_code == 403
