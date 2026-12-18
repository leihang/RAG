"""库内墙钟是北京时间（UTC+8），不是 SQLite 默认的 UTC。"""

from __future__ import annotations

import sqlite3

from ekbs.schema_migrations import _shift_wall_clocks


def test_beijing_now_is_eight_hours_ahead_of_utc() -> None:
    conn = sqlite3.connect(":memory:")
    hours = conn.execute(
        "SELECT round((julianday(datetime('now', '+8 hours')) - julianday(datetime('now'))) * 24)"
    ).fetchone()[0]
    assert int(hours) == 8


def test_shift_wall_clock_adds_eight_hours() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE ekbs_policy_version(id INTEGER PRIMARY KEY, updated_at TEXT)")
    conn.execute("INSERT INTO ekbs_policy_version VALUES (1, '2020-01-01 00:00:00')")
    conn.execute("CREATE TABLE ekbs_qa_message(message_id INTEGER, created_at TEXT)")
    conn.execute("INSERT INTO ekbs_qa_message VALUES (1, '2026-12-09 13:44:29')")
    _shift_wall_clocks(conn)
    assert conn.execute("SELECT created_at FROM ekbs_qa_message").fetchone()[0] == (
        "2026-12-09 21:44:29"
    )


def test_shift_wall_clock_bypasses_append_only_trigger() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE ekbs_policy_version(id INTEGER PRIMARY KEY, updated_at TEXT)")
    conn.execute("INSERT INTO ekbs_policy_version VALUES (1, '2020-01-01 00:00:00')")
    conn.execute("CREATE TABLE ekbs_qa_message(message_id INTEGER, created_at TEXT)")
    conn.execute("INSERT INTO ekbs_qa_message VALUES (1, '2026-12-09 13:44:29')")
    conn.execute(
        "CREATE TRIGGER trg_qa_message_no_update BEFORE UPDATE ON ekbs_qa_message "
        "BEGIN SELECT RAISE(ABORT, 'append-only'); END"
    )
    _shift_wall_clocks(conn)
    assert conn.execute("SELECT created_at FROM ekbs_qa_message").fetchone()[0] == (
        "2026-12-09 21:44:29"
    )
    # 触发器要留在库里，以后的改写仍然被拒
    try:
        conn.execute("UPDATE ekbs_qa_message SET created_at = '2020-01-01 00:00:00'")
    except sqlite3.IntegrityError as exc:
        assert "append-only" in str(exc)
    else:
        raise AssertionError("append-only trigger was not restored")


def test_shift_skips_database_already_on_beijing_clock() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE ekbs_policy_version(id INTEGER PRIMARY KEY, updated_at TEXT)")
    conn.execute(
        "INSERT INTO ekbs_policy_version VALUES (1, datetime('now', '+8 hours'))"
    )
    conn.execute("CREATE TABLE ekbs_qa_message(message_id INTEGER, created_at TEXT)")
    conn.execute("INSERT INTO ekbs_qa_message VALUES (1, '2026-12-09 13:44:29')")
    _shift_wall_clocks(conn)
    assert conn.execute("SELECT created_at FROM ekbs_qa_message").fetchone()[0] == (
        "2026-12-09 13:44:29"
    )


def test_new_schema_defaults_to_beijing(db) -> None:
    with db.sync_connect() as conn:
        sql = str(
            conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'ekbs_qa_message'"
            ).fetchone()[0]
        )
    assert "datetime('now', '+8 hours')" in sql
    assert "datetime('now')" not in sql.replace("datetime('now', '+8 hours')", "")
