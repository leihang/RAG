"""告警阈值与判定（`04` §7.7）—— **阈值只有一处定义**。

文档明确：单机不部署 Alertmanager，判定写在 ``collect_metrics`` 作业里，
采集后逐条比对阈值，命中即写 ``ekbs_security_event``（P1/P2）并在管理台顶部显示红色横幅。
好处是「不会出现文档写一套阈值、告警规则文件里写另一套」这种典型的运维漂移。

因此 :data:`ALERT_RULES` 就是那张表，一条规则一行、阈值与级别都在这里，代码别处不再写死判断。

判定种类（覆盖表里全部规则）：

| kind | 含义 | 阈值比较 |
|---|---|---|
| ``sum_window`` | 窗口内计数**增量之和** | ``value > / >= threshold``（可 ``business_hours_only``、可 ``per_label_max``） |
| ``rate_window`` | 两个计数之比（失败率） | ``value > threshold``（可给标签过滤） |
| ``gauge`` | 仪表量当前值；``sustained=True`` 时要求窗口内**每个采样**都越界 | ``value > / < / == threshold`` |
| ``p95_window`` | 直方图 ``<name>_p95`` 在窗口内持续越界 | ``value > threshold`` |
| ``growth_window`` | 当前窗口之和 ÷ 上一窗口之和 | ``value > threshold``（突增倍数） |

窗口的实现方式：读 ``ekbs_metric`` 的历史行（`01` §5.5 的那张表），
因此不需要在进程内再存一份时间序列 —— 采集本身就是持久化。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from typing import Any, Literal

from ekbs.clock import now_naive
from ekbs.db import Database
from ekbs.logging import get_logger
from ekbs.observability import metrics as m

log = get_logger(component="alerts")

Comparison = Literal[">", ">=", "<", "<=", "=="]
Kind = Literal["sum_window", "rate_window", "gauge", "p95_window", "growth_window", "stale"]

#: 业务时段（用于「业务时段 5 分钟内 = 0」这类规则；`04` §7.7）
BUSINESS_HOURS = (time(9, 0), time(18, 0))
BUSINESS_DAYS = (0, 1, 2, 3, 4)  # 周一到周五
SHANGHAI = timezone(timedelta(hours=8))

#: 依赖语料的质量规则：空库时评估无意义（清库/重导期间会一直误报 P1）
QUALITY_RULES: frozenset[str] = frozenset({m.QUALITY_DEGRADED, m.QUALITY_REFUSAL_RATE})


@dataclass(frozen=True)
class AlertRule:
    name: str
    kind: Kind
    threshold: float
    window_seconds: int
    severity: str
    description: str
    comparison: Comparison = ">"
    numerator: str = ""
    denominator: str = ""
    numerator_labels: dict[str, str] = field(default_factory=dict)
    denominator_labels: dict[str, str] = field(default_factory=dict)
    sustained: bool = False
    business_hours_only: bool = False
    per_label_max: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "threshold": self.threshold,
            "window_seconds": self.window_seconds,
            "severity": self.severity,
            "comparison": self.comparison,
            "description": self.description,
            "sustained": self.sustained,
            "business_hours_only": self.business_hours_only,
        }


#: `04` §7.7 阈值表（**唯一权威定义**；改这里就等于改文档那张表）
ALERT_RULES: tuple[AlertRule, ...] = (
    AlertRule(
        m.STREAM_CONNECTED, "gauge", 0, 60, "P1",
        "Stream 未连接持续 60s", comparison="==", sustained=True,
    ),
    AlertRule(
        m.RECONNECT_TOTAL, "sum_window", 5, 3600, "P2",
        "1 小时内重连 > 5 次",
    ),
    AlertRule(
        m.MESSAGE_FAILED, "rate_window", 0.02, 300, "P2",
        "消息处理失败率 > 2%（持续 5 分钟窗口）",
        numerator=m.MESSAGE_FAILED, denominator=m.MESSAGE_PROCESSED,
    ),
    AlertRule(
        m.MESSAGE_LATENCY, "p95_window", 10.0, 300, "P2",
        "端到端处理耗时 P95 > 10s 持续 5 分钟",
    ),
    AlertRule(
        m.FIRST_TOKEN, "p95_window", 5.0, 600, "P2",
        "首字延迟 P95 > 5s 持续 10 分钟",
    ),
    AlertRule(
        m.CARD_SEND, "rate_window", 0.03, 300, "P2",
        "卡片发送失败率 > 3%",
        numerator=m.CARD_SEND, denominator=m.CARD_SEND,
        numerator_labels={"result": "failure"}, denominator_labels={},
    ),
    AlertRule(
        m.CARD_STREAMING, "sum_window", 200, 3600, "P3",
        "单卡片流式更新 > 200 次", per_label_max=True,
    ),
    AlertRule(
        m.RATELIMIT_HIT, "sum_window", 100, 3600, "P3",
        "1 小时内限流命中 > 100",
    ),
    AlertRule(
        m.TOKEN_REFRESH_FAILED, "sum_window", 1, 60, "P2",
        "钉钉 token 刷新失败", comparison=">=",
    ),
    AlertRule(
        m.TOKEN_EXPIRE, "gauge", 300, 60, "P3",
        "token 剩余有效期 < 300s", comparison="<",
    ),
    AlertRule(
        m.AUTH_LOGIN, "rate_window", 0.05, 300, "P2",
        "免登失败率 > 5%",
        numerator=m.AUTH_LOGIN, denominator=m.AUTH_LOGIN,
        numerator_labels={"result": "failure"}, denominator_labels={},
    ),
    AlertRule(
        m.AUTH_REPLAY, "sum_window", 10, 300, "P2",
        "防重放拦截 ≥ 10 次（安全）", comparison=">=",
    ),
    AlertRule(
        m.IDEMPOTENT_HIT, "growth_window", 10.0, 300, "P3",
        "重复消息拦截数突增 10 倍",
    ),
    AlertRule(
        m.ORG_SYNC_DURATION, "gauge", 1800, 300, "P3",
        "全量同步耗时 > 1800s",
    ),
    AlertRule(
        m.ORG_SYNC_FAILED, "sum_window", 1, 60, "P2",
        "组织同步失败", comparison=">=",
    ),
    AlertRule(
        m.PERM_REVOKE_LAG, "gauge", 300, 60, "P1",
        "权限回收滞后 > 300s（安全）",
    ),
    # ---- 质量哨兵（00 v4.0 D21）：窗口 25h，覆盖每日一次的产生节奏 ----
    AlertRule(
        m.QUALITY_DEGRADED, "gauge", 1, 90000, "P1",
        "质量哨兵劣化：支撑率相对 7 日基线降 >0.03 或拒答率 >15%",
        comparison=">=",
    ),
    AlertRule(
        m.QUALITY_REFUSAL_RATE, "gauge", 0.15, 90000, "P2",
        "质量哨兵：拒答率 >15%（知识覆盖度预警）",
        comparison=">",
    ),
    # ---- 服务存活心跳（窗口内无采样 = 判死）----
    # 为什么不看 launchd：launchd 显示 not running 只代表「不是它拉起的」，
    # 实测 worker 手动启动时进程正常干活却会被判「停止」，这是误报源头。
    AlertRule(
        m.WORKER_HEARTBEAT, "stale", 0, 180, "P1",
        "worker 心跳缺失 > 180s（进程可能已死或卡死）",
    ),
    AlertRule(
        m.SCHEDULER_HEARTBEAT, "stale", 0, 180, "P1",
        "scheduler 心跳缺失 > 180s（定时任务可能已停）",
    ),
    # ---- SQLite 空洞（删数据只标空闲页，文件不缩）----
    AlertRule(
        m.DB_FREELIST_PCT, "gauge", 40, 86400, "P2",
        "SQLite 空洞占比 > 40%（日维护的增量回收可能未生效）",
    ),
)


@dataclass
class AlertHit:
    rule: AlertRule
    value: float
    samples: int

    @property
    def severity(self) -> str:
        return self.rule.severity

    def as_dict(self) -> dict[str, Any]:
        return {
            "metric": self.rule.name,
            "kind": self.rule.kind,
            "value": round(self.value, 4),
            "threshold": self.rule.threshold,
            "comparison": self.rule.comparison,
            "severity": self.severity,
            "window_seconds": self.rule.window_seconds,
            "samples": self.samples,
            "description": self.rule.description,
        }


# ---------------------------------------------------------------------------
# 窗口读取
# ---------------------------------------------------------------------------


def _labels_of(raw: str | None) -> dict[str, str]:
    import json

    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in (data or {}).items()} if isinstance(data, dict) else {}


def load_window(
    database: Database,
    name: str,
    window_seconds: int,
    *,
    offset_seconds: int = 0,
    labels: dict[str, str] | None = None,
) -> list[tuple[float, datetime]]:
    """读 ``ekbs_metric`` 里某个指标在窗口内的采样（按时间升序）。"""
    start = -int(window_seconds) - int(offset_seconds)
    end = -int(offset_seconds)
    sql = (
        "SELECT value, labels, created_at FROM ekbs_metric WHERE name = ? "
        "AND created_at > datetime('now', '+8 hours', ?) AND created_at <= datetime('now', '+8 hours', ?) "
        "ORDER BY created_at"
    )
    with database.sync_connect() as conn:
        rows = conn.execute(sql, (name, f"{start} seconds", f"{end} seconds")).fetchall()
    out: list[tuple[float, datetime]] = []
    for row in rows:
        if labels and not all(_labels_of(row["labels"]).get(k) == v for k, v in labels.items()):
            continue
        out.append((float(row["value"]), datetime.fromisoformat(str(row["created_at"]))))
    return out


def _evaluate_stale(database: Database, rule: AlertRule) -> AlertHit | None:
    """窗口内没有任何心跳采样 → 判死。

    但**从没写过的指标不报**：新部署/未启用的服务没有历史行，与「曾经活着、
    现在停了」是两回事（前者不该在首日就 P1 轰炸）。
    """
    if load_window(database, rule.name, rule.window_seconds):
        return None
    with database.sync_connect() as conn:
        ever = conn.execute(
            "SELECT 1 FROM ekbs_metric WHERE name = ? LIMIT 1", (rule.name,)
        ).fetchone()
    if not ever:
        return None
    return AlertHit(rule, float(rule.window_seconds), 0)


def _sum_per_label(
    database: Database, name: str, window_seconds: int
) -> dict[tuple[tuple[str, str], ...], float]:
    """按标签组合分组求和（用于 ``per_label_max`` 规则）。"""
    sql = (
        "SELECT value, labels FROM ekbs_metric WHERE name = ? "
        "AND created_at > datetime('now', '+8 hours', ?) ORDER BY created_at"
    )
    with database.sync_connect() as conn:
        rows = conn.execute(sql, (name, f"-{int(window_seconds)} seconds")).fetchall()
    grouped: dict[tuple[tuple[str, str], ...], float] = {}
    for row in rows:
        key = tuple(sorted(_labels_of(row["labels"]).items()))
        grouped[key] = grouped.get(key, 0.0) + float(row["value"])
    return grouped


def _compare(value: float, comparison: Comparison, threshold: float) -> bool:
    if comparison == ">":
        return value > threshold
    if comparison == ">=":
        return value >= threshold
    if comparison == "<":
        return value < threshold
    if comparison == "<=":
        return value <= threshold
    return value == threshold


def in_business_hours(now: datetime | None = None) -> bool:
    moment = (now or datetime.now(timezone.utc)).astimezone(SHANGHAI)
    return moment.weekday() in BUSINESS_DAYS and BUSINESS_HOURS[0] <= moment.time() < BUSINESS_HOURS[1]


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------


def _evaluate_rate_window(database: Database, rule: AlertRule) -> AlertHit | None:
    numerator = sum(
        value
        for value, _ in load_window(
            database, rule.numerator, rule.window_seconds, labels=rule.numerator_labels
        )
    )
    denominator = sum(
        value
        for value, _ in load_window(
            database, rule.denominator, rule.window_seconds, labels=rule.denominator_labels
        )
    )
    # 分母为 0 时**不告警**：那是「没有流量」，不是「失败率高」
    if denominator <= 0:
        return None
    value = numerator / denominator
    if _compare(value, rule.comparison, rule.threshold):
        return AlertHit(rule, value, 1)
    return None


def _evaluate_growth_window(database: Database, rule: AlertRule) -> AlertHit | None:
    current = sum(value for value, _ in load_window(database, rule.name, rule.window_seconds))
    previous = sum(
        value
        for value, _ in load_window(
            database, rule.name, rule.window_seconds, offset_seconds=rule.window_seconds
        )
    )
    if previous <= 0:
        return None
    value = current / previous
    if _compare(value, rule.comparison, rule.threshold):
        return AlertHit(rule, value, 2)
    return None


def _sample_value(database: Database, rule: AlertRule, metric_name: str, samples: list) -> float:
    if not samples:
        return 0.0
    if rule.per_label_max:
        # 「单卡片流式更新 > 200 次」要按标签（card_id）分组，取**每组之和的最大值**。
        # 早先的实现把所有值加在一起，等于把「多个卡片各 50 次」误报成「一张卡片 200 次」。
        grouped = _sum_per_label(database, metric_name, rule.window_seconds)
        return max(grouped.values(), default=0.0)
    if rule.kind == "sum_window":
        return sum(item[0] for item in samples)
    # p95/gauge：采集时已算好，取窗口内最近一次
    return samples[-1][0]


def _sustained_ok(rule: AlertRule, samples: list) -> bool:
    if rule.kind not in {"gauge", "p95_window"} or not rule.sustained:
        return True
    return all(_compare(item[0], rule.comparison, rule.threshold) for item in samples)


def evaluate_rule(database: Database, rule: AlertRule, *, now: datetime | None = None) -> AlertHit | None:
    if rule.business_hours_only and not in_business_hours(now):
        return None

    if rule.kind == "stale":
        return _evaluate_stale(database, rule)
    if rule.kind == "rate_window":
        return _evaluate_rate_window(database, rule)
    if rule.kind == "growth_window":
        return _evaluate_growth_window(database, rule)

    metric_name = f"{rule.name}_p95" if rule.kind == "p95_window" else rule.name
    samples = load_window(database, metric_name, rule.window_seconds)
    if not samples and rule.kind != "sum_window":
        # 仪表量/直方图没有采样 = 「无法判定」，不能当成 0
        return None
    # 而 sum_window 没有采样就是**和为零**（早先在这里提前 return 会漏报零流量类规则）。
    value = _sample_value(database, rule, metric_name, samples)
    if not _sustained_ok(rule, samples):
        return None
    if _compare(value, rule.comparison, rule.threshold):
        return AlertHit(rule, value, len(samples))
    return None


def evaluate_all(
    database: Database, rules: tuple[AlertRule, ...] = ALERT_RULES, *, now: datetime | None = None
) -> list[AlertHit]:
    hits: list[AlertHit] = []
    for rule in rules:
        try:
            hit = evaluate_rule(database, rule, now=now)
        except Exception as exc:  # 单条规则出错不该影响其它规则
            log.error("alert_rule_failed", metric=rule.name, error=str(exc))
            continue
        if hit is not None:
            hits.append(hit)
    return _suppress_quality_without_corpus(database, hits)


def _published_docs(database: Database) -> int:
    with database.sync_connect() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM ekbs_document WHERE status = 'published'"
            ).fetchone()["n"]
        )


def _suppress_quality_without_corpus(
    database: Database, hits: list[AlertHit]
) -> list[AlertHit]:
    """空库时抑制依赖语料的质量告警。

    为什么：清库/重导期间 ``quality_degraded`` / ``quality_refusal_rate`` 会因历史 QA
    样本或哨兵上一次写入的 gauge 一直命中，报 P1 却没有可修的东西 —— 这是"数据缺失"，
    不是"质量劣化"。等语料重新发布后自然恢复评估。
    """
    quality = [hit for hit in hits if hit.rule.name in QUALITY_RULES]
    if not quality or _published_docs(database) > 0:
        return hits
    log.info("alerts_suppressed_no_corpus", rules=[hit.rule.name for hit in quality])
    return [hit for hit in hits if hit.rule.name not in QUALITY_RULES]


@dataclass
class AlertChange:
    """一次告警判定带来的状态变化（调度器据此决定推不推送）。"""

    opened: list[AlertHit] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    active: int = 0


def _open_rules(database: Database, *, scan: int = 200) -> set[str]:
    """从事件流推出**当前未恢复**的规则集合。

    为什么不单独建状态表：``ekbs_security_event`` 就是唯一事实来源，再加一张表反而要
    保证两者一致（`01 §5` 的表数是硬闸，加表还会触发 schema 自检失败）。
    状态化之后告警量很小（每天最多几条），扫最近 200 条足够。
    """
    with database.sync_connect() as conn:
        rows = conn.execute(
            "SELECT detail FROM ekbs_security_event WHERE event_type='metric_alert' "
            "ORDER BY event_id DESC LIMIT ?",
            (int(scan),),
        ).fetchall()
    seen: set[str] = set()
    open_rules: set[str] = set()
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        rule_name = str(detail.get("metric") or "")
        if not rule_name or rule_name in seen:
            continue
        seen.add(rule_name)
        if not detail.get("recovered"):
            open_rules.add(rule_name)
    return open_rules


def record_alerts(
    database: Database, hits: list[AlertHit], *, now: datetime | None = None
) -> AlertChange:
    """按**状态变化**写事件：首次命中写 fired、恢复写 recovered，持续期间不重复写。

    为什么不能"命中一次写一条"：采集作业每 60s 跑一次，任何持续命中的规则一天能写
    上千条重复事件（实测 ``quality_*`` 两条各 1428 条），把 UI「最近告警」刷屏、
    真正的告警被淹没。P3 只记日志、不进事件表（`04` §7.7）。
    """
    stamp = now_naive(now).strftime("%Y-%m-%d %H:%M:%S")
    p1p2 = [hit for hit in hits if hit.severity in {"P1", "P2"}]
    for hit in hits:
        if hit.severity not in {"P1", "P2"}:
            log.warning("alert_p3", **hit.as_dict())

    open_rules = _open_rules(database)
    current = {hit.rule.name for hit in p1p2}
    opened = [hit for hit in p1p2 if hit.rule.name not in open_rules]
    closed = sorted(open_rules - current)

    with database.sync_connect() as conn:
        for hit in opened:
            conn.execute(
                "INSERT INTO ekbs_security_event(event_type, user_id, severity, detail) "
                "VALUES ('metric_alert', NULL, ?, ?)",
                (
                    "high" if hit.severity == "P1" else "medium",
                    json.dumps(hit.as_dict(), ensure_ascii=False),
                ),
            )
        for rule_name in closed:
            conn.execute(
                "INSERT INTO ekbs_security_event(event_type, user_id, severity, detail) "
                "VALUES ('metric_alert', NULL, 'low', ?)",
                (
                    json.dumps(
                        {"metric": rule_name, "recovered": True, "at": stamp},
                        ensure_ascii=False,
                    ),
                ),
            )
        conn.commit()

    if opened:
        log.warning(
            "alerts_fired",
            count=len(opened),
            p1=sum(1 for hit in opened if hit.severity == "P1"),
        )
    if closed:
        log.info("alerts_recovered", rules=closed)
    return AlertChange(opened=opened, closed=closed, active=len(current))
