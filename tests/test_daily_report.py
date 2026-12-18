"""问答运营日报：聚合口径与推送。"""

from __future__ import annotations

from datetime import date

import pytest

from ekbs.config import Secrets
from ekbs.observability.daily_report import (
    QaDailyStats,
    collect_qa_daily_stats,
    format_daily_report_text,
    report_calendar_day,
    send_daily_qa_report,
)
from ekbs.observability.notify import AlertNotifier

WEBHOOK = "https://oapi.dingtalk.com/robot/send?access_token=test-daily"


def _seed_turn(
    runtime,
    *,
    session_id: str,
    user_id: int,
    channel: str,
    refused: int,
    created_at: str,
) -> None:
    with runtime.db.sync_connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO ekbs_qa_session(session_id, user_id, channel, "
            "perm_fingerprint, clearance_at, started_at) VALUES (?, ?, ?, 'fp', 2, ?)",
            (session_id, user_id, channel, created_at),
        )
        conn.execute(
            "INSERT INTO ekbs_qa_message(session_id, turn, role, question, answer, "
            "refused, total_ms, created_at) VALUES (?, 1, 'assistant', 'q', 'a', ?, 1200, ?)",
            (session_id, refused, created_at),
        )
        conn.commit()


def test_report_calendar_day_is_previous_local_date() -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now = datetime(2026, 11, 11, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert report_calendar_day(now=now, tz_name="Asia/Shanghai") == date(2026, 11, 10)


def test_collect_qa_daily_stats(runtime) -> None:
    day = date(2026, 11, 10)
    lo = "2026-11-10 00:30:00"  # 北京墙钟，落在 11-10 这一自然日
    mid = "2026-11-10 12:00:00"
    _seed_turn(
        runtime, session_id="s1", user_id=1, channel="dingtalk_robot",
        refused=0, created_at=lo,
    )
    _seed_turn(
        runtime, session_id="s2", user_id=2, channel="dingtalk_robot",
        refused=1, created_at=mid,
    )
    stats = collect_qa_daily_stats(runtime.db, report_day=day, tz_name="Asia/Shanghai")
    assert stats.qa_turns == 2
    assert stats.refused == 1
    assert stats.qa_users == 2
    assert stats.refusal_rate == pytest.approx(0.5)
    assert stats.by_channel.get("dingtalk_robot") == 2


def test_format_daily_report_text() -> None:
    from ekbs.observability.daily_report import QaDailyStats

    title, body = format_daily_report_text(
        QaDailyStats(
            report_day=date(2026, 11, 10),
            timezone="Asia/Shanghai",
            qa_turns=10,
            qa_users=3,
            qa_sessions=4,
            refused=2,
            answered=8,
            refusal_rate=0.2,
            by_channel={"dingtalk_robot": 10},
        )
    )
    assert "2026-11-10" in title
    assert "拒答率：20.0%" in body
    assert "使用人数：3" in body


def test_send_daily_report_via_webhook(db, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str]] = []
    notifier = AlertNotifier(db, Secrets({"EKBS_ALERT_DINGTALK_WEBHOOK": WEBHOOK}))
    monkeypatch.setattr(
        notifier, "_send_dingtalk", lambda title, text: sent.append((title, text)) or True
    )
    stats = QaDailyStats(report_day=date(2026, 11, 10), timezone="Asia/Shanghai", qa_turns=0)
    assert send_daily_qa_report(notifier, stats) is True
    assert sent and "问答日报" in sent[0][0]
