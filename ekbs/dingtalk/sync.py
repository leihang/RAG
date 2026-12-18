"""组织与权限同步 —— `04` §4（数据映射 §4.2、闭包与 ``dept_chain`` §4.4、
权限变化一致性 §4.5、失败重试与对账 §4.6）。

为什么这件事在 RAG 里是**安全关键**：分片路由的输入是用户的部门链与密级。
用户离职或调岗后若 ``dept_chain`` 没刷新，他会继续看到原部门的知识 ——
这正是 `04` §4.5 要求「权限回收 ≤5 分钟」的原因。

四件事（都落在本模块）：

1. **全量同步** ``sync_full``：部门树 + 成员 → upsert ``ekbs_dept`` / ``ekbs_user`` /
   ``ekbs_user_dept`` → **重建闭包与 ``dept_chain``** → 全局 ``policy_version`` 自增（全量缓存失效）；
2. **离职同步** ``sync_leave_records``：用官方 ``empLeaveRecords``（`docs/spec/50` §5.5）
   把离职用户置 ``left``，并记录**权限回收滞后**（P1 告警指标）；
3. **对账** ``reconcile``：本地与钉钉的部门/用户数量差异（只报告、不写库）；
4. **审计与可观测**：每次运行写 ``ekbs_sync_log``；人员真正有差异时另写
   ``ekbs_org_person_change``（入职、复职、姓名、职位、工号、部门、离职）。
   手机号和邮箱只留在用户表，不进变更记录。并打 ``ORG_SYNC_DURATION`` /
   ``ORG_SYNC_FAILED`` / ``PERM_REVOKE_LAG`` 三个指标（阈值见 `04` §7.7）。

⚠️ **范围**：默认**不**因为「这次没拉到某个用户」就把他标成离职 ——
钉钉的可见范围会让用户合法地不出现在列表里。管理台「从钉钉更新」和定时同步会打开
``mark_absent``：只处理**这次拉到的部门**里、且不是 ``demo_`` 种子身份的人。
部门不在本次授权范围内的用户不会被标离职。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from ekbs.cache.store import CacheStore
from ekbs.config import Settings
from ekbs.db import Database
from ekbs.dingtalk.directory import Department, DingTalkDirectoryClient, DirectoryUser
from ekbs.logging import get_logger
from ekbs.observability.metrics import (
    ORG_SYNC_DURATION,
    ORG_SYNC_FAILED,
    PERM_REVOKE_LAG,
    inc,
    observe,
    set_gauge,
)
from ekbs.permission.router import bump_policy_version
from ekbs.tools.sync_org import rebuild_dept_closure, refresh_user_dept_chain

log = get_logger(component="dingtalk.sync")


@dataclass
class SyncReport:
    mode: str
    departments: int = 0
    users: int = 0
    memberships: int = 0
    created: int = 0
    updated: int = 0
    deleted: int = 0
    failed: int = 0
    policy_version: int = 0
    person_changes: int = 0
    duration_seconds: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "departments": self.departments,
            "users": self.users,
            "memberships": self.memberships,
            "created": self.created,
            "updated": self.updated,
            "deleted": self.deleted,
            "failed": self.failed,
            "person_changes": self.person_changes,
            "policy_version": self.policy_version,
            "duration_seconds": round(self.duration_seconds, 3),
            "detail": self.detail,
        }


class OrgSyncService:
    def __init__(
        self,
        *,
        db: Database,
        settings: Settings,
        directory: DingTalkDirectoryClient,
        cache: CacheStore | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.directory = directory
        self.cache = cache

    # ------------------------------------------------------------------
    # 全量同步
    # ------------------------------------------------------------------

    async def sync_full(
        self, *, mark_absent: bool = False, operator_id: int | None = None, mode: str = "full"
    ) -> SyncReport:
        started = time.perf_counter()
        report = SyncReport(mode=mode or "full")
        try:
            departments, scoped_users, scope_detail = await self._load_people()
            report.departments = len(departments)
            created_d, updated_d = self._upsert_departments(departments)

            users: dict[str, DirectoryUser] = {}
            for dept in departments:
                for user in await self.directory.list_department_users(dept.dept_id):
                    self._merge_user(users, user, extra_dept=dept.dept_id)
            for user in scoped_users:
                self._merge_user(users, user)
            report.users = len(users)
            created_u, updated_u, memberships, changed = self._upsert_users(
                users.values(), reason=mode or "full"
            )

            report.created = created_d + created_u
            report.updated = updated_d + updated_u
            report.memberships = memberships
            report.person_changes += changed
            if mark_absent:
                report.deleted = self._mark_absent(
                    set(users.keys()),
                    scope_dept_ids={str(d.dept_id) for d in departments},
                    operator_id=operator_id,
                    reason=(
                        "absent_in_schedule" if (mode or "full") == "schedule"
                        else "absent_in_full_sync"
                    ),
                )
                report.person_changes += report.deleted

            closures, refreshed, version = self._finalize("org_sync:full")
            report.policy_version = version
            report.detail = {
                "closure_rows": closures,
                "users_refreshed": refreshed,
                **scope_detail,
            }
            return report
        except Exception as exc:
            report.failed = 1
            inc(ORG_SYNC_FAILED, 1, scope="full")
            log.error("org_sync_failed", mode="full", error=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            report.duration_seconds = time.perf_counter() - started
            observe(ORG_SYNC_DURATION, report.duration_seconds)
            self._write_sync_log(report)

    async def apply_personnel_event(self, event_type: str, user_ids: list[str]) -> SyncReport:
        """按一条人员变动更新本地用户。

        ``user_add_org`` / ``user_active_org``：入职或激活，拉详情后登记。
        ``user_modify_org``：职位、部门等资料变化，拉详情后覆盖。
        ``user_leave_org``：离职，置 ``left``，不再参与问答。
        """
        started = time.perf_counter()
        kind = (event_type or "").strip()
        report = SyncReport(mode=f"event:{kind}")
        report.detail = {"user_ids": list(user_ids)}
        try:
            if kind == "user_leave_org":
                for userid in user_ids:
                    if self._mark_left(userid, reason=kind, operator_id=None):
                        report.deleted += 1
                        report.person_changes += 1
            elif kind in {"user_add_org", "user_modify_org", "user_active_org"}:
                fetched: list[DirectoryUser] = []
                departments: list[Any] = []
                for userid in user_ids:
                    user = await self.directory.get_user(userid)
                    if user is None or not user.userid:
                        log.info("org_event_user_missing", event_type=kind, userid=userid)
                        continue
                    fetched.append(user)
                    departments.extend(await self._departments_for(user))
                if departments:
                    created_d, updated_d = self._upsert_departments(departments)
                    report.created += created_d
                    report.updated += updated_d
                    report.departments = len(departments)
                if fetched:
                    created_u, updated_u, memberships, changed = self._upsert_users(
                        fetched, reason=kind
                    )
                    report.created += created_u
                    report.updated += updated_u
                    report.users = len(fetched)
                    report.memberships = memberships
                    report.person_changes += changed
            else:
                report.detail["ignored"] = True
                return report

            if report.created or report.updated or report.deleted or report.users:
                closures, refreshed, version = self._finalize(f"org_sync:{kind}")
                report.policy_version = version
                report.detail["closure_rows"] = closures
                report.detail["users_refreshed"] = refreshed
            log.info(
                "org_event_applied",
                event_type=kind,
                users=report.users,
                created=report.created,
                updated=report.updated,
                deleted=report.deleted,
            )
            return report
        except Exception as exc:
            report.failed = 1
            inc(ORG_SYNC_FAILED, 1, scope="event")
            log.error("org_sync_failed", mode=report.mode, error=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            report.duration_seconds = time.perf_counter() - started
            if not report.detail.get("ignored"):
                observe(ORG_SYNC_DURATION, report.duration_seconds)
                self._write_sync_log(report)

    async def _load_people(self) -> tuple[list[Any], list[DirectoryUser], dict[str, Any]]:
        """按授权范围拉人。

        应用只授权了部分人或部门时，不要从根部门起拉（会 50004）。
        没有这份范围信息的目录实现（测试夹具）仍走原来的整树。
        """
        fetch_scopes = getattr(self.directory, "fetch_auth_scopes", None)
        if fetch_scopes is not None:
            scopes = await fetch_scopes()
            if getattr(scopes, "limited", False):
                departments: list[Any] = []
                seen: set[int] = set()
                for dept_id in list(scopes.authed_dept_ids):
                    for dept in await self.directory.fetch_department_tree(dept_id):
                        if dept.dept_id in seen:
                            continue
                        seen.add(dept.dept_id)
                        departments.append(dept)
                extras: list[DirectoryUser] = []
                seen_users: set[str] = set()
                get_user = getattr(self.directory, "get_user", None)
                if get_user is not None:
                    for userid in list(scopes.authed_user_ids):
                        if userid in seen_users:
                            continue
                        user = await get_user(userid)
                        if user is None or not user.userid:
                            continue
                        seen_users.add(user.userid)
                        extras.append(user)
                        for dept in await self._departments_for(user):
                            if dept.dept_id in seen:
                                continue
                            seen.add(dept.dept_id)
                            departments.append(dept)
                return departments, extras, {
                    "source": "auth_scopes",
                    "authed_departments": len(scopes.authed_dept_ids),
                    "authed_users": len(scopes.authed_user_ids),
                }
        departments = await self.directory.fetch_department_tree()
        return departments, [], {"source": "department_tree"}

    async def _departments_for(self, user: DirectoryUser) -> list[Any]:
        get_dept = getattr(self.directory, "get_department", None)
        if get_dept is None:
            return []
        found = []
        for dept_id in user.dept_ids:
            dept = await get_dept(int(dept_id))
            if dept is None:
                log.warning(
                    "org_sync_dept_unresolved",
                    userid=user.userid,
                    dept_id=dept_id,
                )
                continue
            found.append(dept)
        return found

    @staticmethod
    def _merge_user(
        users: dict[str, DirectoryUser], user: DirectoryUser, *, extra_dept: int | None = None
    ) -> None:
        if not user.userid:
            return
        existing = users.get(user.userid)
        if existing is None:
            if extra_dept is not None and extra_dept not in user.dept_ids:
                user.dept_ids = sorted(set(user.dept_ids) | {extra_dept})
            users[user.userid] = user
            return
        merged = set(existing.dept_ids) | set(user.dept_ids)
        if extra_dept is not None:
            merged.add(extra_dept)
        existing.dept_ids = sorted(merged)
        if user.title and not existing.title:
            existing.title = user.title
        if user.name and (not existing.name or existing.name == existing.userid):
            existing.name = user.name

    def _finalize(self, reason: str) -> tuple[int, int, int]:
        with self.db.sync_connect() as conn:
            closures = rebuild_dept_closure(conn)
            refreshed = refresh_user_dept_chain(conn)
            version = bump_policy_version(conn, reason=reason)
            conn.commit()
        self._invalidate_perm_caches()
        return closures, refreshed, version

    # ------------------------------------------------------------------
    # 离职同步
    # ------------------------------------------------------------------

    async def sync_leave_records(self, *, days: int = 7, operator_id: int | None = None) -> SyncReport:
        started = time.perf_counter()
        report = SyncReport(mode="leave")
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=max(1, days))
        try:
            records = await self.directory.list_leave_records(
                start_time=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                end_time=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            report.detail["leave_records"] = len(records)
            for record in records:
                if self._mark_left(record.userid, reason=record.leave_reason, operator_id=operator_id):
                    report.deleted += 1
                    report.person_changes += 1
                    self._record_revoke_lag(record.leave_time)
            if report.deleted:
                with self.db.sync_connect() as conn:
                    report.policy_version = bump_policy_version(conn, reason="org_sync:leave")
                    conn.commit()
                self._invalidate_perm_caches()
            return report
        except Exception as exc:
            report.failed = 1
            inc(ORG_SYNC_FAILED, 1, scope="leave")
            log.error("org_sync_failed", mode="leave", error=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            report.duration_seconds = time.perf_counter() - started
            observe(ORG_SYNC_DURATION, report.duration_seconds)
            self._write_sync_log(report)

    # ------------------------------------------------------------------
    # 对账（只报告）
    # ------------------------------------------------------------------

    async def reconcile(self) -> dict[str, Any]:
        departments = await self.directory.fetch_department_tree()
        remote_users: set[str] = set()
        for dept in departments:
            remote_users.update(
                user.userid for user in await self.directory.list_department_users(dept.dept_id)
            )
        with self.db.sync_connect() as conn:
            local_depts = int(
                conn.execute(
                    "SELECT COUNT(*) FROM ekbs_dept WHERE status = 'active' AND deleted_at IS NULL"
                ).fetchone()[0]
            )
            local_users = {
                str(r["dingtalk_userid"])
                for r in conn.execute(
                    "SELECT dingtalk_userid FROM ekbs_user WHERE status = 'active' "
                    "AND deleted_at IS NULL"
                ).fetchall()
            }
        report = {
            "remote_departments": len(departments),
            "local_departments": local_depts,
            "remote_users": len(remote_users),
            "local_users": len(local_users),
            # 本地多出来的用户：可能是离职未同步，也可能是钉钉可见范围变了 —— 需人工判断
            "local_only_users": sorted(local_users - remote_users)[:50],
            "missing_locally": len(remote_users - local_users),
        }
        log.info("org_reconcile", **{k: v for k, v in report.items() if k != "local_only_users"})
        return report

    # ------------------------------------------------------------------
    # 落库
    # ------------------------------------------------------------------

    def _upsert_departments(self, departments: Iterable[Department]) -> tuple[int, int]:
        depts = list(departments)
        created = updated = 0
        with self.db.sync_connect() as conn:
            for dept in depts:
                conn.execute(
                    "INSERT INTO ekbs_dept(dingtalk_dept_id, name, parent_dingtalk_dept_id, "
                    "order_no, is_root, status, synced_at) "
                    "VALUES (?, ?, ?, ?, ?, 'active', datetime('now', '+8 hours')) "
                    "ON CONFLICT(dingtalk_dept_id) DO UPDATE SET name = excluded.name, "
                    "parent_dingtalk_dept_id = excluded.parent_dingtalk_dept_id, "
                    "order_no = excluded.order_no, status = 'active', synced_at = datetime('now', '+8 hours')",
                    (
                        str(dept.dept_id), dept.name,
                        str(dept.parent_id) if dept.parent_id is not None else None,
                        int(dept.order or 0), 1 if dept.parent_id is None else 0,
                    ),
                )
                updated += 1
            # 第二遍解析父子（父可能在后出现）
            for dept in depts:
                if dept.parent_id is None:
                    conn.execute(
                        "UPDATE ekbs_dept SET parent_dept_id = NULL WHERE dingtalk_dept_id = ?",
                        (str(dept.dept_id),),
                    )
                else:
                    conn.execute(
                        "UPDATE ekbs_dept SET parent_dept_id = "
                        "(SELECT dept_id FROM ekbs_dept WHERE dingtalk_dept_id = ?) "
                        "WHERE dingtalk_dept_id = ?",
                        (str(dept.parent_id), str(dept.dept_id)),
                    )
            conn.commit()
        return created, updated

    def _upsert_users(
        self, users: Iterable[DirectoryUser], *, reason: str
    ) -> tuple[int, int, int, int]:
        created = updated = memberships = changed = 0
        with self.db.sync_connect() as conn:
            for user in users:
                existing = conn.execute(
                    "SELECT user_id, nick, title, job_number, status FROM ekbs_user "
                    "WHERE dingtalk_userid = ?",
                    (user.userid,),
                ).fetchone()
                old_pairs: list[tuple[int, int]] = []
                if existing is not None:
                    old_pairs = [
                        (int(item["dept_id"]), int(item["is_primary"] or 0))
                        for item in conn.execute(
                            "SELECT dept_id, is_primary FROM ekbs_user_dept WHERE user_id = ?",
                            (int(existing["user_id"]),),
                        )
                    ]
                nick = _blank(user.name) or _blank(user.userid)
                title = _blank(user.title)
                job_number = _blank(user.job_number)
                conn.execute(
                    "INSERT INTO ekbs_user(dingtalk_userid, unionid, nick, job_number, title, "
                    "mobile_masked, email, status, hired_at, synced_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, datetime('now', '+8 hours')) "
                    "ON CONFLICT(dingtalk_userid) DO UPDATE SET unionid = excluded.unionid, "
                    "nick = excluded.nick, job_number = excluded.job_number, title = excluded.title, "
                    "mobile_masked = excluded.mobile_masked, email = excluded.email, "
                    # 复职：人还在名册里就恢复在职。从名册消失由 mark_absent / 离职记录负责。
                    "status = 'active', deleted_at = NULL, synced_at = datetime('now', '+8 hours')",
                    (
                        user.userid, user.unionid or None, nick,
                        job_number or None, title or None,
                        user.mobile or None, user.email or None, user.hired_date or None,
                    ),
                )
                if existing is None:
                    created += 1
                else:
                    updated += 1
                row = conn.execute(
                    "SELECT user_id FROM ekbs_user WHERE dingtalk_userid = ?", (user.userid,)
                ).fetchone()
                user_id = int(row["user_id"])
                if existing is None:
                    conn.execute(
                        "INSERT OR IGNORE INTO ekbs_user_role(user_id, role_id, scope_type, scope_id) "
                        "SELECT ?, role_id, 'global', 0 FROM ekbs_role WHERE code = 'end_user'",
                        (user_id,),
                    )
                primary = user.dept_ids[0] if user.dept_ids else None
                resolved: list[tuple[int, int]] = []
                for dept_ref in user.dept_ids:
                    dept_row = conn.execute(
                        "SELECT dept_id FROM ekbs_dept WHERE dingtalk_dept_id = ?",
                        (str(dept_ref),),
                    ).fetchone()
                    if dept_row is None:
                        continue
                    resolved.append((int(dept_row["dept_id"]), 1 if dept_ref == primary else 0))
                changed += self._record_user_diff(
                    conn,
                    user_id=user_id,
                    userid=user.userid,
                    nick=nick,
                    existing=existing,
                    title=title,
                    job_number=job_number,
                    old_pairs=old_pairs,
                    new_pairs=resolved,
                    reason=reason,
                )
                # 部门变动要换掉旧隶属。一个部门都对不上时保留原关系，避免授权范围
                # 看不到部门时把已有部门链抹掉。
                if resolved:
                    conn.execute("DELETE FROM ekbs_user_dept WHERE user_id = ?", (user_id,))
                    for dept_id, is_primary in resolved:
                        conn.execute(
                            "INSERT INTO ekbs_user_dept(user_id, dept_id, is_primary) "
                            "VALUES (?, ?, ?) "
                            "ON CONFLICT(user_id, dept_id) DO UPDATE SET "
                            "is_primary = excluded.is_primary",
                            (user_id, dept_id, is_primary),
                        )
                        memberships += 1
                if resolved and primary is not None:
                    conn.execute(
                        "UPDATE ekbs_user SET primary_dept_id = (SELECT dept_id FROM ekbs_dept "
                        "WHERE dingtalk_dept_id = ?) WHERE user_id = ?",
                        (str(primary), user_id),
                    )
            conn.commit()
        return created, updated, memberships, changed

    def _record_user_diff(
        self,
        conn: Any,
        *,
        user_id: int,
        userid: str,
        nick: str,
        existing: Any,
        title: str,
        job_number: str,
        old_pairs: list[tuple[int, int]],
        new_pairs: list[tuple[int, int]],
        reason: str,
    ) -> int:
        """只记有差异的字段。没有变化的重复同步不写行。"""
        written = 0
        if existing is None:
            _insert_person_change(
                conn, user_id=user_id, dingtalk_userid=userid, nick=nick,
                change_type="join", field="status", old_value=None, new_value="active",
                reason=reason,
            )
            written += 1
            if title:
                _insert_person_change(
                    conn, user_id=user_id, dingtalk_userid=userid, nick=nick,
                    change_type="join", field="title", old_value=None, new_value=title,
                    reason=reason,
                )
                written += 1
            if job_number:
                _insert_person_change(
                    conn, user_id=user_id, dingtalk_userid=userid, nick=nick,
                    change_type="join", field="job_number", old_value=None, new_value=job_number,
                    reason=reason,
                )
                written += 1
        else:
            if str(existing["status"] or "") != "active":
                _insert_person_change(
                    conn, user_id=user_id, dingtalk_userid=userid, nick=nick,
                    change_type="reactivate", field="status",
                    old_value=str(existing["status"] or "") or None, new_value="active",
                    reason=reason,
                )
                written += 1
            for field_name, old, new in (
                ("nick", _blank(existing["nick"]), _blank(nick)),
                ("title", _blank(existing["title"]), _blank(title)),
                ("job_number", _blank(existing["job_number"]), _blank(job_number)),
            ):
                if old == new:
                    continue
                _insert_person_change(
                    conn, user_id=user_id, dingtalk_userid=userid, nick=nick,
                    change_type="profile", field=field_name,
                    old_value=old or None, new_value=new or None, reason=reason,
                )
                written += 1
        if new_pairs:
            old_key, old_label = _membership_view(conn, old_pairs)
            new_key, new_label = _membership_view(conn, new_pairs)
            if old_key != new_key:
                _insert_person_change(
                    conn, user_id=user_id, dingtalk_userid=userid, nick=nick,
                    change_type="join" if existing is None else "dept", field="dept",
                    old_value=old_label or None, new_value=new_label or None, reason=reason,
                )
                written += 1
        return written

    def _mark_absent(
        self,
        seen: set[str],
        *,
        scope_dept_ids: set[str],
        operator_id: int | None,
        reason: str = "absent_in_full_sync",
    ) -> int:
        """把「**本次同步范围内**却没出现在名册里」的用户置为离职，并写入人员变更。

        范围只含这次拉到的部门。授权范围外的部门不在集合里，挂在那些部门的人不会被标离职。
        ``demo_`` 开头的是种子身份，从来不是钉钉名册里的人，也不标离职。
        """
        scope = {str(d) for d in scope_dept_ids}
        if not scope:
            return 0
        placeholders = ",".join("?" for _ in scope)
        with self.db.sync_connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT u.dingtalk_userid AS userid FROM ekbs_user u "
                "JOIN ekbs_user_dept ud ON ud.user_id = u.user_id "
                "JOIN ekbs_dept d ON d.dept_id = ud.dept_id "
                "WHERE u.status = 'active' AND u.deleted_at IS NULL "
                "AND u.dingtalk_userid NOT LIKE 'demo_%' "
                f"AND d.dingtalk_dept_id IN ({placeholders})",
                tuple(sorted(scope)),
            ).fetchall()
        absent = [str(r["userid"]) for r in rows if str(r["userid"]) not in seen]
        marked = 0
        for userid in absent:
            if self._mark_left(userid, reason=reason, operator_id=operator_id):
                marked += 1
        if absent:
            log.warning("org_sync_mark_absent", count=len(absent), sample=absent[:5])
        return marked

    def _mark_left(self, userid: str, *, reason: str, operator_id: int | None) -> bool:
        """置为离职 + 用户级版本自增 + 写权限变更审计（04 §4.5）。"""
        if not userid:
            return False
        with self.db.sync_connect() as conn:
            row = conn.execute(
                "SELECT user_id, nick, status FROM ekbs_user WHERE dingtalk_userid = ?", (userid,)
            ).fetchone()
            if row is None or str(row["status"]) != "active":
                return False
            user_id = int(row["user_id"])
            conn.execute(
                "UPDATE ekbs_user SET status = 'left', left_at = datetime('now', '+8 hours'), "
                "perm_version = perm_version + 1, synced_at = datetime('now', '+8 hours') WHERE user_id = ?",
                (user_id,),
            )
            _insert_person_change(
                conn,
                user_id=user_id,
                dingtalk_userid=userid,
                nick=str(row["nick"] or userid),
                change_type="leave",
                field="status",
                old_value="active",
                new_value="left",
                reason=reason or "left",
            )
            conn.execute(
                "INSERT INTO ekbs_perm_change_log(operator_id, object_type, object_id, "
                "change_type, field, old_value, new_value, reason) "
                "VALUES (?, 'user', ?, 'leave', 'status', 'active', 'left', ?)",
                (operator_id, str(user_id), reason or "left"),
            )
            conn.commit()
        if self.cache is not None:
            # 该用户的权限上下文缓存必须立刻失效（不能等 300s TTL）
            self.cache.invalidate(f"ekbs:perm:user:{user_id}")
        log.warning("org_user_marked_left", userid=userid, reason=reason)
        return True

    def _record_revoke_lag(self, leave_time: str) -> None:
        """记录权限回收滞后（P1 告警：> 300s，`04` §7.7）。"""
        if not leave_time:
            return
        try:
            moment = datetime.fromisoformat(str(leave_time).replace("Z", "+00:00"))
        except ValueError:
            return
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        lag = max(0.0, (datetime.now(timezone.utc) - moment).total_seconds())
        set_gauge(PERM_REVOKE_LAG, lag)
        if lag > 300:
            log.error("perm_revoke_lag_exceeded", lag_seconds=round(lag), leave_time=leave_time)

    def _invalidate_perm_caches(self) -> None:
        """组织变更后清权限缓存（正确性靠 policy_version，这里只是回收空间）。"""
        if self.cache is None:
            return
        self.cache.invalidate("ekbs:perm:")
        with self.db.sync_connect() as conn:
            conn.execute("DELETE FROM ekbs_cache WHERE cache_key LIKE 'ekbs:perm:%'")
            conn.commit()

    def _write_sync_log(self, report: SyncReport) -> None:
        with self.db.sync_connect() as conn:
            conn.execute(
                "INSERT INTO ekbs_sync_log(scope, mode, ended_at, created, updated, deleted, "
                "failed, error, detail) VALUES (?, ?, datetime('now', '+8 hours'), ?, ?, ?, ?, ?, ?)",
                (
                    "dept+user", report.mode, report.created, report.updated, report.deleted,
                    report.failed, None, json.dumps(report.as_dict(), ensure_ascii=False),
                ),
            )
            conn.commit()


def _blank(value: object) -> str:
    return str(value or "").strip()


def _insert_person_change(
    conn: Any,
    *,
    user_id: int,
    dingtalk_userid: str,
    nick: str,
    change_type: str,
    field: str,
    old_value: str | None,
    new_value: str | None,
    reason: str,
) -> None:
    """写入人员变更；去空白后无实质差异、或与上一条完全相同则跳过。"""
    old_n = _blank(old_value) or None
    new_n = _blank(new_value) or None
    if old_n == new_n:
        return
    prev = conn.execute(
        "SELECT old_value, new_value FROM ekbs_org_person_change "
        "WHERE user_id = ? AND change_type = ? AND field = ? "
        "ORDER BY change_id DESC LIMIT 1",
        (int(user_id), change_type, field),
    ).fetchone()
    if prev is not None:
        prev_old = _blank(prev["old_value"]) or None
        prev_new = _blank(prev["new_value"]) or None
        if prev_old == old_n and prev_new == new_n:
            return
    conn.execute(
        "INSERT INTO ekbs_org_person_change("
        "user_id, dingtalk_userid, nick, change_type, field, old_value, new_value, reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            user_id, dingtalk_userid, _blank(nick), change_type, field,
            old_n, new_n, reason or None,
        ),
    )


def _membership_view(conn: Any, pairs: list[tuple[int, int]]) -> tuple[str, str]:
    """(dept_id, is_primary) → 比较用的键，以及给人看的部门名。主部门排在前面。"""
    if not pairs:
        return "", ""
    placeholders = ",".join("?" for _ in pairs)
    rows = conn.execute(
        "SELECT dept_id, dingtalk_dept_id, name FROM ekbs_dept "
        f"WHERE dept_id IN ({placeholders})",
        tuple(dept_id for dept_id, _flag in pairs),
    ).fetchall()
    by_id = {int(row["dept_id"]): row for row in rows}
    keyed: list[tuple[str, int, str]] = []
    for dept_id, is_primary in pairs:
        row = by_id.get(dept_id)
        if row is None:
            continue
        keyed.append((
            str(row["dingtalk_dept_id"]),
            int(is_primary),
            str(row["name"] or row["dingtalk_dept_id"]),
        ))
    key = ",".join(f"{dept_ref}:{flag}" for dept_ref, flag, _name in sorted(keyed))
    label = "、".join(
        name for _ref, flag, name in sorted(keyed, key=lambda item: (-item[1], item[2]))
    )
    return key, label


def build_sync_service(
    db: Database,
    settings: Settings,
    secrets: Any,
    *,
    cache: CacheStore | None = None,
) -> OrgSyncService:
    """按配置装配同步服务（凭据缺失时抛 ConfigError，由调用方决定怎么提示）。"""
    from ekbs.dingtalk.token import DingTalkTokenClient

    if not (
        secrets.is_configured("DINGTALK_CLIENT_ID")
        and secrets.is_configured("DINGTALK_CLIENT_SECRET")
    ):
        from ekbs.errors import ConfigError

        raise ConfigError(
            "组织同步需要钉钉凭据（DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET，04 §2.6）；"
            "无凭据时可用 ekbs.tools.sync_org --fixture 导入 JSON"
        )
    openapi = (settings.dingtalk or {}).get("openapi") or {}
    token_client = DingTalkTokenClient.from_settings(settings, secrets, cache=cache)
    directory = DingTalkDirectoryClient(
        token_client=token_client,
        settings=settings,
        legacy_base_url=openapi.get("legacy_base_url"),
        base_url=openapi.get("base_url"),
    )
    return OrgSyncService(db=db, settings=settings, directory=directory, cache=cache)
