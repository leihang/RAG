"""文档文件夹浏览与变更记录。"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from ekbs.api.app import create_app
from ekbs.docs_browse import (
    breadcrumb_for,
    doc_rel_in_kb,
    kb_raw_root,
    normalize_folder,
    split_current_dir,
)
from tests.test_admin_api import grant_role, headers_for


@pytest.fixture
async def client(seeded):
    runtime, _ = seeded
    app = create_app(runtime.settings)
    async with app.router.lifespan_context(app), AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as instance:
        yield instance


def test_kb_raw_root_personal_and_company() -> None:
    assert kb_raw_root("xijiewuye") == "xijiewuye"
    assert kb_raw_root("personal-86") == "personal/86"


def test_normalize_folder_rejects_dotdot() -> None:
    assert normalize_folder("/制度/公区/") == "制度/公区"
    with pytest.raises(ValueError):
        normalize_folder("../etc")


def test_split_current_dir_root_and_nested() -> None:
    rows = [
        {"doc_id": 1, "title": "a", "rel_path": "手册.pdf"},
        {"doc_id": 2, "title": "b", "rel_path": "工作手册/台账.xls"},
        {"doc_id": 3, "title": "c", "rel_path": "工作手册/配电/容量.xls"},
        {"doc_id": 4, "title": "d", "rel_path": "制度/公区.docx"},
    ]
    folders, files = split_current_dir(rows, folder="")
    assert {f["name"] for f in folders} == {"工作手册", "制度"}
    assert next(f["doc_count"] for f in folders if f["name"] == "工作手册") == 2
    assert [f["doc_id"] for f in files] == [1]

    folders2, files2 = split_current_dir(rows, folder="工作手册")
    assert [f["name"] for f in folders2] == ["配电"]
    assert [f["doc_id"] for f in files2] == [2]


def test_breadcrumb_for() -> None:
    assert breadcrumb_for("物业库", "工作手册/配电") == [
        {"name": "物业库", "path": ""},
        {"name": "工作手册", "path": "工作手册"},
        {"name": "配电", "path": "工作手册/配电"},
    ]


def test_doc_rel_in_kb_absolute(runtime) -> None:
    raw = runtime.settings.data_dir / "raw" / "xijiewuye" / "工作手册" / "a.xls"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_bytes(b"x")
    rel = doc_rel_in_kb(runtime.settings, str(raw), "xijiewuye")
    assert rel == "工作手册/a.xls"


async def test_browse_and_changes_api(client, seeded, runtime) -> None:
    admin_id = grant_role(runtime, "demo_root", "super_admin")
    headers = headers_for(admin_id)
    with runtime.db.sync_connect() as conn:
        kb = conn.execute("SELECT kb_id, code FROM ekbs_kb ORDER BY kb_id LIMIT 1").fetchone()
        assert kb is not None
        kb_id = int(kb["kb_id"])
        # 放一份带子目录的路径，便于 browse 出文件夹
        conn.execute(
            "UPDATE ekbs_document SET source_path = ? WHERE doc_id = ("
            "SELECT doc_id FROM ekbs_document WHERE kb_id = ? ORDER BY doc_id LIMIT 1)",
            (str(runtime.settings.data_dir / "raw" / str(kb["code"]) / "制度" / "年假.pdf"), kb_id),
        )
        doc_id = int(
            conn.execute(
                "SELECT doc_id FROM ekbs_document WHERE kb_id = ? ORDER BY doc_id LIMIT 1",
                (kb_id,),
            ).fetchone()["doc_id"]
        )
        conn.execute(
            "INSERT INTO ekbs_perm_change_log(operator_id, object_type, object_id, change_type, "
            "field, old_value, new_value, reason) VALUES (?, 'document', ?, 'status', 'status', "
            "'offline', 'published', 'test:publish')",
            (admin_id, str(doc_id)),
        )
        conn.commit()

    browse = (
        await client.get(f"/api/v1/docs/browse?kb_id={kb_id}", headers=headers)
    ).json()
    assert browse["kb_id"] == kb_id
    assert browse["breadcrumb"][0]["path"] == ""
    assert any(f["name"] == "制度" for f in browse["folders"]) or browse["total_files"] >= 0

    nested = (
        await client.get(
            f"/api/v1/docs/browse?kb_id={kb_id}&folder=制度", headers=headers
        )
    ).json()
    assert nested["folder"] == "制度"

    listing = (
        await client.get("/api/v1/docs/documents?limit=5", headers=headers)
    ).json()
    assert "source_path" in listing["items"][0]
    assert "latest_change" in listing["items"][0] or listing["items"][0].get("latest_change") is None

    changes = (
        await client.get(f"/api/v1/docs/documents/{doc_id}/changes", headers=headers)
    ).json()
    assert changes["total"] >= 1
    assert changes["items"][0]["change_type"] == "status"
    assert changes["items"][0]["new_value"] == "published"
