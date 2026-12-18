"""问答运营日报：按自然日汇总 ``ekbs_qa_*``，经告警通道推钉钉（非告警、无冷却）。

每天早上 9:00 由 scheduler 触发，默认统计**上一自然日**（应用时区），避免 9 点
只看到当日凌晨零散数据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ekbs.db import Database
from ekbs.logging import get_logger
from ekbs.observability.notify import AlertNotifier

log = get_logger(component="daily_qa_report")

_EXCLUDED_CHANNELS = ("synthetic_probe", "canary")

_CHANNEL_CN: dict[str, str] = {
    "dingtalk_robot": "钉钉机器人",
    "dingtalk_h5": "钉钉 H5",
    "web": "管理台",
    "api": "API",
}


@dataclass
class QaDailyStats:
    report_day: date
    timezone: str
    qa_turns: int = 0
    qa_users: int = 0
    qa_sessions: int = 0
    refused: int = 0
    answered: int = 0
    refusal_rate: float = 0.0
    avg_total_ms: float | None = None
    by_channel: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "report_day": self.report_day.isoformat(),
            "timezone": self.timezone,
            "qa_turns": self.qa_turns,
            "qa_users": self.qa_users,
            "qa_sessions": self.qa_sessions,
            "refused": self.refused,
            "answered": self.answered,
            "refusal_rate": self.refusal_rate,
            "avg_total_ms": self.avg_total_ms,
            "by_channel": dict(self.by_channel),
        }


def report_calendar_day(*, now: datetime | None, tz_name: str) -> date:
    """日报覆盖的日期：调度时刻所在时区的「上一自然日」。"""
    tz = ZoneInfo(tz_name)
    moment = now.astimezone(tz) if now and now.tzinfo else datetime.now(tz)
    return moment.date() - timedelta(days=1)


def _local_day_bounds(report_day: date, tz_name: str) -> tuple[str, str]:
    """自然日边界，和库里的北京墙钟 ``created_at`` 同一口径。"""
    tz = ZoneInfo(tz_name)
    lo = datetime.combine(report_day, time.min, tzinfo=tz)
    hi = lo + timedelta(days=1)
    return lo.strftime("%Y-%m-%d %H:%M:%S"), hi.strftime("%Y-%m-%d %H:%M:%S")


def collect_qa_daily_stats(
    db: Database, *, report_day: date, tz_name: str = "Asia/Shanghai"
) -> QaDailyStats:
    """聚合指定自然日的问答指标（assistant 轮次口径）。"""
    lo, hi = _local_day_bounds(report_day, tz_name)
    placeholders = ",".join("?" for _ in _EXCLUDED_CHANNELS)
    base_filter = (
        "m.role = 'assistant' "
        "AND m.created_at >= ? AND m.created_at < ? "
        f"AND s.channel NOT IN ({placeholders})"
    )
    params: list[Any] = [lo, hi, *_EXCLUDED_CHANNELS]

    stats = QaDailyStats(report_day=report_day, timezone=tz_name)
    with db.sync_connect() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS turns, "
            f"SUM(CASE WHEN m.refused = 1 THEN 1 ELSE 0 END) AS refused, "
            f"AVG(m.total_ms) AS avg_ms "
            f"FROM ekbs_qa_message m "
            f"JOIN ekbs_qa_session s ON s.session_id = m.session_id "
            f"WHERE {base_filter}",
            params,
        ).fetchone()
        stats.qa_turns = int(row["turns"] or 0)
        stats.refused = int(row["refused"] or 0)
        stats.answered = stats.qa_turns - stats.refused
        if stats.qa_turns:
            stats.refusal_rate = round(stats.refused / stats.qa_turns, 4)
        avg_ms = row["avg_ms"]
        if avg_ms is not None:
            stats.avg_total_ms = round(float(avg_ms), 1)

        stats.qa_users = int(
            conn.execute(
                f"SELECT COUNT(DISTINCT s.user_id) FROM ekbs_qa_message m "
                f"JOIN ekbs_qa_session s ON s.session_id = m.session_id "
                f"WHERE {base_filter}",
                params,
            ).fetchone()[0]
            or 0
        )
        stats.qa_sessions = int(
            conn.execute(
                f"SELECT COUNT(DISTINCT m.session_id) FROM ekbs_qa_message m "
                f"JOIN ekbs_qa_session s ON s.session_id = m.session_id "
                f"WHERE {base_filter}",
                params,
            ).fetchone()[0]
            or 0
        )
        for ch_row in conn.execute(
            f"SELECT s.channel AS ch, COUNT(*) AS n FROM ekbs_qa_message m "
            f"JOIN ekbs_qa_session s ON s.session_id = m.session_id "
            f"WHERE {base_filter} GROUP BY s.channel ORDER BY n DESC",
            params,
        ).fetchall():
            key = str(ch_row["ch"] or "unknown")
            stats.by_channel[key] = int(ch_row["n"])
    return stats


def format_daily_report_text(stats: QaDailyStats) -> tuple[str, str]:
    """纯中文标题 + 正文（与告警推送同形，不用 markdown）。"""
    title = f"知识库问答日报（{stats.report_day.isoformat()}）"
    rate_pct = stats.refusal_rate * 100
    lines = [
        f"统计日期：{stats.report_day.isoformat()}（{stats.timezone} 自然日）",
        f"问答轮次：{stats.qa_turns}（成功 {stats.answered}，拒答 {stats.refused}）",
        f"拒答率：{rate_pct:.1f}%",
        f"使用人数：{stats.qa_users}（会话 {stats.qa_sessions}）",
    ]
    if stats.avg_total_ms is not None:
        lines.append(f"平均端到端耗时：{stats.avg_total_ms:.0f} ms")
    if stats.by_channel:
        parts = [
            f"{_CHANNEL_CN.get(ch, ch)} {n}"
            for ch, n in stats.by_channel.items()
        ]
        lines.append("渠道分布：" + "，".join(parts))
    if stats.qa_turns == 0:
        lines.append("说明：当日无问答记录（或仅为探针渠道）。")
    lines.append(f"生成时间：{datetime.now(ZoneInfo(stats.timezone)).strftime('%Y年%m月%d日 %H时%M分')}")
    return title, "\n".join(lines)


def send_daily_qa_report(notifier: AlertNotifier, stats: QaDailyStats) -> bool:
    title, text = format_daily_report_text(stats)
    return notifier.push_operations(title, text)


def run_daily_qa_report(db: Database, notifier: AlertNotifier, *, tz_name: str) -> QaDailyStats:
    day = report_calendar_day(now=None, tz_name=tz_name)
    stats = collect_qa_daily_stats(db, report_day=day, tz_name=tz_name)
    ok = send_daily_qa_report(notifier, stats)
    log.info("daily_qa_report", delivered=ok, **stats.as_dict())
    return stats
