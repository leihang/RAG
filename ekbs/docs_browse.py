"""文档管理「文件夹浏览」：从 source_path 还原知识库内相对路径，并拆当前目录下的子文件夹/文件。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ekbs.personal import personal_raw_rel_from_code


def kb_raw_root(code: str | None) -> str:
    """知识库在 raw 下的相对根：个人库 ``personal/<uid>``，部门库用 code。"""
    personal = personal_raw_rel_from_code(code)
    if personal:
        return personal
    return str(code or "").strip().strip("/")


def normalize_folder(folder: str | None) -> str:
    """规范化文件夹前缀：去首尾斜杠，禁止 ``.`` / ``..``。"""
    text = str(folder or "").replace("\\", "/").strip().strip("/")
    if not text:
        return ""
    parts = [p for p in text.split("/") if p]
    if any(p in {".", ".."} for p in parts):
        raise ValueError("folder 不能包含 . 或 ..")
    return "/".join(parts)


def source_rel_under_raw(settings: Any, source_path: str) -> str | None:
    """把文档 source_path 变成 raw 下相对路径；demo:// 与越界路径返回 None。"""
    raw = str(source_path or "").strip()
    if not raw:
        return None
    if raw.startswith("demo://"):
        return None
    from ekbs.ingest.dir_import import ImportPathError, raw_root, to_rel

    try:
        path = Path(raw)
        if path.is_absolute():
            return to_rel(settings, path)
        # 相对路径：按已在 raw 下处理
        cleaned = raw.replace("\\", "/").lstrip("/")
        # 若以 trash/ 开头，不当作库内路径
        if cleaned.startswith("trash/"):
            return None
        root = raw_root(settings).resolve()
        target = (root / cleaned).resolve()
        if target != root and root not in target.parents:
            return None
        return cleaned
    except (ImportPathError, OSError, ValueError):
        return None


def doc_rel_in_kb(settings: Any, source_path: str, kb_code: str | None) -> str | None:
    """文档相对知识库根的路径（``制度/公区.pdf``）；不在该库 raw 树下则 None。"""
    kb_root = kb_raw_root(kb_code)
    if not kb_root:
        return None
    rel = source_rel_under_raw(settings, source_path)
    if rel is None:
        # demo:// 或无法解析：落到库根，用文件名占位
        name = Path(str(source_path or "").rstrip("/")).name
        return name or None
    if rel == kb_root:
        return ""
    prefix = kb_root + "/"
    if not rel.startswith(prefix):
        return None
    return rel[len(prefix) :]


def split_current_dir(
    entries: list[dict[str, Any]],
    *,
    folder: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把带 ``rel_path`` 的文档列表拆成当前目录的子文件夹与文件。

    ``rel_path`` 为相对 kb 根路径。``folder`` 为空表示库根。
    返回 ``(folders, files)``：
    - folders: ``{name, path, doc_count}``
    - files: 原条目（仍带 rel_path）
    """
    prefix = normalize_folder(folder)
    prefix_slash = f"{prefix}/" if prefix else ""
    folder_counts: dict[str, int] = {}
    files: list[dict[str, Any]] = []
    for item in entries:
        rel = str(item.get("rel_path") or "").replace("\\", "/").strip("/")
        if prefix:
            if rel == prefix:
                # 路径恰好等于文件夹本身（极少见），不当文件
                continue
            if not rel.startswith(prefix_slash):
                continue
            rest = rel[len(prefix_slash) :]
        else:
            rest = rel
        if not rest:
            continue
        if "/" in rest:
            name = rest.split("/", 1)[0]
            folder_counts[name] = folder_counts.get(name, 0) + 1
        else:
            files.append(item)
    folders = [
        {
            "name": name,
            "path": f"{prefix}/{name}" if prefix else name,
            "doc_count": count,
        }
        for name, count in sorted(folder_counts.items(), key=lambda x: x[0])
    ]
    files.sort(key=lambda row: str(row.get("title") or row.get("rel_path") or "").lower())
    return folders, files


def breadcrumb_for(kb_name: str, folder: str) -> list[dict[str, str]]:
    """面包屑：库名 → 各级文件夹。"""
    items = [{"name": kb_name or "知识库", "path": ""}]
    acc = ""
    for part in normalize_folder(folder).split("/") if folder else []:
        if not part:
            continue
        acc = f"{acc}/{part}" if acc else part
        items.append({"name": part, "path": acc})
    return items


def attach_latest_changes(conn: Any, docs: list[dict[str, Any]]) -> None:
    """就地挂上 ``latest_change``（每文档一条最新 perm_change）。"""
    if not docs:
        return
    ids = [str(int(d["doc_id"])) for d in docs if d.get("doc_id") is not None]
    if not ids:
        return
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        "SELECT change_id, operator_id, object_id, change_type, field, "
        "old_value, new_value, reason, created_at "
        "FROM ekbs_perm_change_log "
        f"WHERE object_type = 'document' AND object_id IN ({placeholders}) "
        "ORDER BY change_id DESC",
        tuple(ids),
    ).fetchall()
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        oid = str(row["object_id"])
        if oid in latest:
            continue
        latest[oid] = {
            "change_id": int(row["change_id"]),
            "operator_id": row["operator_id"],
            "change_type": row["change_type"],
            "field": row["field"],
            "old_value": row["old_value"],
            "new_value": row["new_value"],
            "reason": row["reason"],
            "created_at": row["created_at"],
        }
    for doc in docs:
        doc["latest_change"] = latest.get(str(int(doc["doc_id"])))
