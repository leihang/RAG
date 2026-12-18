"""SQLite Schema 的版本化迁移；``001_init.sql`` 只负责 v1 基线。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ekbs.errors import SchemaError


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    run: Callable[[sqlite3.Connection], None]


@dataclass(frozen=True)
class MigrationResult:
    previous_version: int
    current_version: int
    applied: tuple[str, ...]


REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "ekbs_document": ("deleted_at", "parse_ms", "metadata_json"),
    "ekbs_chunk": ("table_group",),
    "ekbs_qa_citation": ("source_chunk_id",),
    "ekbs_qa_message": ("context_chunk_ids", "wall_ms", "rewrite_prompts"),
    "ekbs_policy_version": (
        "org_sync_enabled",
        "org_sync_interval_hours",
        "org_sync_armed_at",
        "org_sync_running_at",
    ),
}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    if column not in _columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _document_soft_delete(conn: sqlite3.Connection) -> None:
    _add_column(conn, "ekbs_document", "deleted_at", "TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_doc_deleted "
        "ON ekbs_document(deleted_at) WHERE deleted_at IS NOT NULL"
    )


def _document_parse_ms(conn: sqlite3.Connection) -> None:
    _add_column(conn, "ekbs_document", "parse_ms", "INTEGER")


def _chunk_table_group(conn: sqlite3.Connection) -> None:
    _add_column(conn, "ekbs_chunk", "table_group", "TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_chunk_table_group ON ekbs_chunk(doc_id, table_group)"
    )


def _document_metadata(conn: sqlite3.Connection) -> None:
    _add_column(conn, "ekbs_document", "metadata_json", "TEXT")


def _citation_source_chunk(conn: sqlite3.Connection) -> None:
    _add_column(conn, "ekbs_qa_citation", "source_chunk_id", "INTEGER")


def _message_context_chunks(conn: sqlite3.Connection) -> None:
    _add_column(conn, "ekbs_qa_message", "context_chunk_ids", "TEXT")


def _message_wall_ms(conn: sqlite3.Connection) -> None:
    # 端到端墙钟（提问→出答）；与 total_ms/generate_ms（生成段）区分
    _add_column(conn, "ekbs_qa_message", "wall_ms", "REAL")


def _policy_org_sync(conn: sqlite3.Connection) -> None:
    for name, ddl in (
        ("org_sync_enabled", "INTEGER NOT NULL DEFAULT 0"),
        ("org_sync_interval_hours", "INTEGER NOT NULL DEFAULT 24"),
        ("org_sync_armed_at", "TEXT"),
        ("org_sync_running_at", "TEXT"),
    ):
        _add_column(conn, "ekbs_policy_version", name, ddl)


def _doc_recommend(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ekbs_doc_recommend ("
        " doc_id INTEGER PRIMARY KEY REFERENCES ekbs_document(doc_id) ON DELETE CASCADE,"
        " question TEXT NOT NULL,"
        " rerank_score REAL,"
        " status TEXT NOT NULL DEFAULT 'verified',"
        " created_by INTEGER,"
        " created_at TEXT NOT NULL DEFAULT (datetime('now', '+8 hours')),"
        " updated_at TEXT NOT NULL DEFAULT (datetime('now', '+8 hours'))"
        ")"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_doc_recommend_status ON ekbs_doc_recommend(status)"
    )


def _table_observation(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ekbs_table_observation ("
        " obs_id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " doc_id INTEGER NOT NULL REFERENCES ekbs_document(doc_id) ON DELETE CASCADE,"
        " shard_id TEXT NOT NULL,"
        " table_id TEXT NOT NULL DEFAULT '',"
        " table_type TEXT NOT NULL,"
        " entity_key TEXT NOT NULL DEFAULT '',"
        " entity_label TEXT NOT NULL DEFAULT '',"
        " period TEXT NOT NULL DEFAULT '',"
        " metric TEXT NOT NULL DEFAULT '',"
        " value REAL,"
        " value_surface TEXT NOT NULL DEFAULT '',"
        " line_role TEXT NOT NULL DEFAULT 'normal',"
        " source_row INTEGER,"
        " chunk_id INTEGER,"
        " attrs_json TEXT NOT NULL DEFAULT '{}',"
        " created_at TEXT NOT NULL DEFAULT (datetime('now', '+8 hours'))"
        ")"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_obs_shard_type_period "
        "ON ekbs_table_observation(shard_id, table_type, period)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_obs_doc_table ON ekbs_table_observation(doc_id, table_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_obs_entity ON ekbs_table_observation(entity_key)"
    )


def _seed_clock_is_beijing(conn: sqlite3.Connection) -> bool:
    """新库的策略行默认已经是北京时间；升级旧库时这行还是 UTC，离北京现在约 8 小时。"""
    row = conn.execute(
        "SELECT updated_at FROM ekbs_policy_version WHERE id = 1"
    ).fetchone()
    if row is None or not row[0]:
        return False
    delta = conn.execute(
        "SELECT abs(strftime('%s', ?) - strftime('%s','now','+8 hours'))",
        (row[0],),
    ).fetchone()[0]
    return delta is not None and int(delta) < 600


def _shift_wall_clocks(conn: sqlite3.Connection) -> None:
    """把 ``YYYY-MM-DD HH:MM:SS`` 墙钟加 8 小时。日期列和整数时间戳不动。

    问答和审计表有 BEFORE UPDATE 触发器，平时禁止改历史。这次只改时间戳，
    所以在同一个事务里先摘掉这些触发器，改完立刻建回去。
    """
    if _seed_clock_is_beijing(conn):
        return
    guards = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND sql LIKE '%BEFORE UPDATE%'"
    ).fetchall()
    for name, _sql in guards:
        conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
    try:
        _shift_wall_clock_rows(conn)
    finally:
        for _name, sql in guards:
            if sql:
                conn.execute(sql)


def _shift_wall_clock_rows(conn: sqlite3.Connection) -> None:
    tables = [
        str(item[0])
        for item in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name LIKE 'ekbs%' AND name NOT LIKE 'ekbs_chunk_fts%'"
        )
    ]
    for table in tables:
        for col in conn.execute(f"PRAGMA table_info({table})"):
            name = str(col[1])
            decl = str(col[2] or "").upper()
            if not name.replace("_", "").isalnum():
                continue
            if "INT" in decl or "REAL" in decl or "BLOB" in decl:
                continue
            if not (name.endswith("_at") or name == "locked_until"):
                continue
            conn.execute(
                f'UPDATE "{table}" SET "{name}" = datetime("{name}", \'+8 hours\') '
                f"WHERE \"{name}\" GLOB '????-??-?? ??:??:??'"
            )


def _rewrite_clock_defaults(conn: sqlite3.Connection) -> None:
    """已建库的列默认值改不了 ALTER，只能改 sqlite_master 里的建表语句。

    只替换恰好是 ``datetime('now')`` 的默认值。新库的语句里已经带 ``+8 hours``，不会再改。
    """
    rows = conn.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE sql LIKE '%datetime(''now'')%' AND sql NOT LIKE '%+8 hours%'"
    ).fetchall()
    pending = []
    for typ, name, sql in rows:
        updated = str(sql).replace("datetime('now')", "datetime('now', '+8 hours')")
        if updated != sql:
            pending.append((updated, typ, name))
    if not pending:
        return
    conn.execute("PRAGMA writable_schema=ON")
    try:
        for updated, typ, name in pending:
            conn.execute(
                "UPDATE sqlite_master SET sql = ? WHERE type = ? AND name = ?",
                (updated, typ, name),
            )
        version = int(conn.execute("PRAGMA schema_version").fetchone()[0])
        conn.execute(f"PRAGMA schema_version={version + 1}")
    finally:
        conn.execute("PRAGMA writable_schema=OFF")


def _org_person_change(conn: sqlite3.Connection) -> None:
    """组织同步的人员差异：入职、调岗、职位、离职。手机号和邮箱不进这张表。"""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ekbs_org_person_change ("
        " change_id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " user_id INTEGER,"
        " dingtalk_userid TEXT,"
        " nick TEXT,"
        " change_type TEXT NOT NULL,"
        " field TEXT NOT NULL,"
        " old_value TEXT,"
        " new_value TEXT,"
        " reason TEXT,"
        " created_at TEXT NOT NULL DEFAULT (datetime('now', '+8 hours'))"
        ")"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_org_person_change_time "
        "ON ekbs_org_person_change(created_at DESC)"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_org_person_change_no_update "
        "BEFORE UPDATE ON ekbs_org_person_change "
        "BEGIN SELECT RAISE(ABORT, 'audit table ekbs_org_person_change is append-only "
        "(UPDATE denied)'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_org_person_change_no_delete "
        "BEFORE DELETE ON ekbs_org_person_change "
        "BEGIN SELECT RAISE(ABORT, 'audit table ekbs_org_person_change is append-only "
        "(DELETE denied)'); END"
    )


def _qa_rewrite_prompts(conn: sqlite3.Connection) -> None:
    """问答日志回看改写模型当时收到的 system / user。旧行保持 NULL。"""
    _add_column(conn, "ekbs_qa_message", "rewrite_prompts", "TEXT")


def _beijing_clock(conn: sqlite3.Connection) -> None:
    _shift_wall_clocks(conn)
    _rewrite_clock_defaults(conn)
    check = conn.execute("PRAGMA integrity_check").fetchone()
    if check is None or str(check[0]) != "ok":
        raise SchemaError(f"改成北京时间后 integrity_check 失败：{check}")


def _doc_recommend_multi(conn: sqlite3.Connection) -> None:
    """一文档多代表问：doc_id 主键 → recommend_id 自增主键。"""
    tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if "ekbs_doc_recommend" not in tables:
        _doc_recommend(conn)
        # 旧 _doc_recommend 仍是单行主键；继续落到重建逻辑
    cols = _columns(conn, "ekbs_doc_recommend")
    if "recommend_id" in cols:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_doc_recommend_doc ON ekbs_doc_recommend(doc_id)"
        )
        return
    conn.execute(
        "CREATE TABLE ekbs_doc_recommend__multi ("
        " recommend_id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " doc_id INTEGER NOT NULL REFERENCES ekbs_document(doc_id) ON DELETE CASCADE,"
        " question TEXT NOT NULL,"
        " rerank_score REAL,"
        " status TEXT NOT NULL DEFAULT 'verified',"
        " created_by INTEGER,"
        " created_at TEXT NOT NULL DEFAULT (datetime('now', '+8 hours')),"
        " updated_at TEXT NOT NULL DEFAULT (datetime('now', '+8 hours'))"
        ")"
    )
    conn.execute(
        "INSERT INTO ekbs_doc_recommend__multi"
        "(doc_id, question, rerank_score, status, created_by, created_at, updated_at) "
        "SELECT doc_id, question, rerank_score, status, created_by, created_at, updated_at "
        "FROM ekbs_doc_recommend"
    )
    conn.execute("DROP TABLE ekbs_doc_recommend")
    conn.execute("ALTER TABLE ekbs_doc_recommend__multi RENAME TO ekbs_doc_recommend")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_doc_recommend_status ON ekbs_doc_recommend(status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_doc_recommend_doc ON ekbs_doc_recommend(doc_id)"
    )


MIGRATIONS: tuple[Migration, ...] = (
    Migration(2, "document_soft_delete", _document_soft_delete),
    Migration(3, "document_parse_ms", _document_parse_ms),
    Migration(4, "chunk_table_group", _chunk_table_group),
    Migration(5, "document_metadata", _document_metadata),
    Migration(6, "citation_source_chunk", _citation_source_chunk),
    Migration(7, "message_context_chunks", _message_context_chunks),
    Migration(8, "policy_org_sync", _policy_org_sync),
    Migration(9, "doc_recommend", _doc_recommend),
    Migration(10, "table_observation", _table_observation),
    Migration(11, "message_wall_ms", _message_wall_ms),
    Migration(12, "beijing_clock", _beijing_clock),
    Migration(13, "org_person_change", _org_person_change),
    Migration(14, "qa_rewrite_prompts", _qa_rewrite_prompts),
    Migration(15, "doc_recommend_multi", _doc_recommend_multi),
)
SCHEMA_VERSION = MIGRATIONS[-1].version


def pending_migrations(current_version: int) -> tuple[Migration, ...]:
    if current_version < 1:
        raise SchemaError(
            f"数据库 Schema 尚未初始化：user_version={current_version}；请先运行 ekbs.tools.init_db"
        )
    if current_version > SCHEMA_VERSION:
        raise SchemaError(
            f"数据库 Schema 版本 {current_version} 高于应用支持版本 {SCHEMA_VERSION}；"
            "请升级应用或恢复到匹配版本的备份"
        )
    return tuple(item for item in MIGRATIONS if item.version > current_version)


def migrate(conn: sqlite3.Connection, path: Path) -> MigrationResult:
    """在单个写事务中升级，四服务同时启动也只会有一个迁移执行者。"""
    previous = int(conn.execute("PRAGMA user_version").fetchone()[0])
    pending_migrations(previous)
    current = previous
    applied: list[str] = []
    step = "begin"
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
        for migration in pending_migrations(current):
            step = f"{migration.version}:{migration.name}"
            migration.run(conn)
            conn.execute(f"PRAGMA user_version = {migration.version}")
            current = migration.version
            applied.append(step)
        conn.commit()
    except Exception as exc:
        conn.rollback()
        raise SchemaError(f"数据库迁移失败：path={path} step={step}：{exc}") from exc
    return MigrationResult(previous, current, tuple(applied))
