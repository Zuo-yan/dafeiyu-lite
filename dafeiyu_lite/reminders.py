"""主人私聊提醒。SQLite 管理排期与投递租约，网络请求绝不跨越事务。"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
import re
import secrets
import sqlite3
from zoneinfo import ZoneInfo

from .companionship import bound_scopes, qq_push_authorized
from .private_notebook import safe_private_text
from .reminder_text import (
    EXAMPLE, REPEATS, Schedule, checked_content, command, minutes, new_request, next_occurrence, schedule,
)
from .storage import LiteStore

_MAX_OPEN = 50
_MAX_HISTORY = 30
_LEASE_SEC = 90
_PUSH_INTERVAL = 60
_CARE_LIFETIME = 36 * 3600
_STATES = {"pending": "等待提醒", "notified": "已提醒", "done": "已完成", "cancelled": "已取消"}


@dataclass(frozen=True)
class Dispatch:
    key: str
    text: str
    proactive: bool


def _local(row, field="due_at") -> datetime:
    return datetime.fromtimestamp(row[field], ZoneInfo(row["timezone"]))


def _next(row, after: float) -> float:
    return next_occurrence(_local(row, "anchor_at"), row["repeat"], after).timestamp()


def _brief(row) -> str:
    label = REPEATS[row["repeat"]] if row["repeat"] != "once" else ""
    stamp = _local(row).strftime("%Y-%m-%d %H:%M")
    return f"#{row['id']} {label} {stamp} · {row['content']}".replace("  ", " ", 1)


def _digest(rows: list[sqlite3.Row]) -> str:
    lines = []
    for row in rows:
        text = row["content"]
        if row["kind"] == "auto":
            lines.append(text)
        elif row["kind"] == "care":
            lines.append(f"你让我来问问，{text.rstrip('。？！?')}？")
        else:
            lines.append(f"#{row['id']} {_local(row):%m-%d %H:%M} · {text}")
    return ("你交代的小事，到时间啦。\n" if any(r["kind"] == "reminder" for r in rows) else "") + "\n".join(lines)


class Reminders:
    def __init__(self, store: LiteStore):
        self.store = store

    @staticmethod
    def _owner() -> str:
        scope = bound_scopes()[0]
        if not scope:
            raise ValueError("请先绑定 QQ 私聊主人。")
        return scope

    @staticmethod
    def _settings(db, scope: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM reminder_options WHERE scope_key=?", (scope,)).fetchone()
        if row is None:
            db.execute("INSERT OR IGNORE INTO reminder_options(scope_key,revision) VALUES(?,?)",
                       (scope, secrets.token_hex(12)))
            row = db.execute("SELECT * FROM reminder_options WHERE scope_key=?", (scope,)).fetchone()
        return row

    @staticmethod
    def _touch(db, scope: str) -> None:
        db.execute("UPDATE reminder_options SET revision=? WHERE scope_key=?", (secrets.token_hex(12), scope))
        db.execute("""DELETE FROM reminder_tasks WHERE id IN (
                      SELECT id FROM reminder_tasks WHERE scope_key=? AND state IN ('cancelled','done')
                      ORDER BY updated_at DESC,id DESC LIMIT -1 OFFSET ?)""", (scope, _MAX_HISTORY))

    @staticmethod
    def _expire(db, scope: str, ts: float) -> None:
        # 很久以前的关心不适合在下一次聊天里突然提起。明确设定的提醒没有这个期限。
        if db.execute("""DELETE FROM reminder_tasks WHERE scope_key=? AND kind='auto' AND state='pending'
                         AND due_at<? AND lease_until<=?""", (scope, ts - _CARE_LIFETIME, ts)).rowcount:
            Reminders._touch(db, scope)

    def snapshot(self, now: datetime, *, ready: bool = False) -> dict:
        if not bound_scopes()[0]:
            return {"bound": False}
        scope = self._owner()
        ts = now.timestamp()
        with closing(self.store._connect()) as db, db:
            self._expire(db, scope, ts)
            settings = self._settings(db, scope)
            rows = db.execute(
                """SELECT * FROM reminder_tasks WHERE scope_key=?
                   ORDER BY CASE state WHEN 'pending' THEN 0 WHEN 'notified' THEN 1 ELSE 2 END,
                   CASE WHEN state='pending' THEN due_at ELSE -updated_at END, id DESC""", (scope,)
            ).fetchall()
        tasks = []
        for row in rows:
            pending = row["state"] == "pending"
            busy = pending and row["lease_until"] > ts
            label = _STATES[row["state"]]
            if busy:
                label = "正在发送"
            elif pending and row["due_at"] <= ts:
                label = "待私聊带出" if row["push_attempted"] or not (settings["push_enabled"] and qq_push_authorized()) else "已到时间"
            anchor = _local(row, "anchor_at")
            prefix = {"daily": "每天", "weekdays": "工作日", "weekly": "每周" + "一二三四五六日"[anchor.weekday()]}
            edit_time = (prefix[row["repeat"]] + anchor.strftime("%H:%M") if row["repeat"] != "once"
                         else _local(row).strftime("%Y-%m-%d %H:%M"))
            tasks.append({
                "id": row["id"], "kind": row["kind"], "content": row["content"], "repeat": row["repeat"],
                "edit_time": edit_time,
                "state": row["state"], "label": label, "busy": busy, "due": _local(row).strftime("%Y-%m-%d %H:%M"),
                "timezone": row["timezone"], "overdue": pending and row["due_at"] <= ts,
                "delivered": _local(row, "delivered_at").strftime("%m-%d %H:%M") if row["delivered_at"] else "",
                "via": row["delivered_via"], "attempted": bool(row["push_attempted"]),
            })
        return {
            "bound": True, "revision": settings["revision"], "tasks": tasks,
            "timezone": getattr(now.tzinfo, "key", ""), "push_enabled": bool(settings["push_enabled"]),
            "care_enabled": bool(settings["care_enabled"]), "authorized": qq_push_authorized(), "ready": bool(ready),
        }

    def list_text(self, now: datetime, page: int = 1) -> str:
        rows = [r for r in self.snapshot(now)["tasks"] if r["state"] in ("pending", "notified")]
        if not rows:
            return "现在没有待办。试试「明早八点提醒我带伞」。"
        pages = (len(rows) + 2) // 3
        if not 1 <= page <= pages:
            return f"当前有 {pages} 页，可以说「提醒列表 1」。"
        lines = [f"私聊提醒 · {page}/{pages}"]
        for row in rows[3 * (page - 1):3 * page]:
            cycle = "" if row["repeat"] == "once" else REPEATS[row["repeat"]]
            lines.append(f"#{row['id']} {row['due']} {cycle}{row['label']} · {row['content']}")
        if page < pages:
            lines.append(f"下一页说「提醒列表 {page + 1}」。")
        lines.append("按各项设定时区显示。说「提醒帮助」查看操作。")
        return "\n".join(lines)

    @staticmethod
    def _insert(db, scope: str, plan: Schedule, kind: str, ts: float) -> tuple[int, bool]:
        due = plan.when.timestamp()
        prev = db.execute(
            """SELECT id FROM reminder_tasks WHERE scope_key=? AND kind=? AND content=? AND repeat=?
               AND state='pending' AND ABS(due_at-?)<30""", (scope, kind, plan.content, plan.repeat, due)
        ).fetchone()
        if prev:
            return prev["id"], False
        count = db.execute(
            "SELECT COUNT(*) FROM reminder_tasks WHERE scope_key=? AND state IN ('pending','notified')", (scope,)
        ).fetchone()[0]
        if count >= _MAX_OPEN:
            raise ValueError("已有 50 项待办，先完成或取消一些吧。")
        task_id = db.execute(
            """INSERT INTO reminder_tasks(scope_key,kind,content,due_at,anchor_at,timezone,repeat,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""", (scope, kind, plan.content, due, due, plan.when.tzinfo.key, plan.repeat, ts)
        ).lastrowid
        return task_id, True

    def change(self, data: dict, now: datetime, *, chat_scope: str = "") -> str:
        """控制台必须校验版本，QQ 调用方必须传入已经验证的私聊范围。"""
        scope = self._owner()
        ts = now.timestamp()
        op = data.get("op")
        if chat_scope:
            if chat_scope != scope or op == "options":
                raise ValueError("仅限已绑定主人的私聊。")
        elif op == "create":
            text = data.get("value")
            parsed = command(text) if isinstance(text, str) and len(text) <= 180 else None
            if not parsed or parsed.get("op") != "create":
                raise ValueError(EXAMPLE)
            data = {**parsed, "revision": data.get("revision")}
        with closing(self.store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, scope, ts)
            settings = self._settings(db, scope)
            if not chat_scope and data.get("revision") != settings["revision"]:
                raise ValueError("提醒或绑定已变化，请刷新后再操作。")
            if op == "options":
                push, care = data.get("push_enabled"), data.get("care_enabled")
                if type(push) is not bool or type(care) is not bool:
                    raise ValueError("请检查提醒开关。")
                if push and not qq_push_authorized():
                    raise ValueError("管理员尚未确认 QQ 官方主动消息权限，先使用私聊带出吧。")
                if not care:
                    db.execute("DELETE FROM reminder_tasks WHERE scope_key=? AND kind='auto' AND state='pending'",
                               (scope,))
                db.execute("UPDATE reminder_options SET push_enabled=?,care_enabled=? WHERE scope_key=?",
                           (push, care, scope))
                result = "提醒设置已保存。"
            elif op == "create":
                plan = new_request(data, now)
                tid, added = self._insert(db, scope, plan, data["kind"], ts)
                result = "记下啦。" if added else "已经有这一条啦。"
            else:
                tid = data.get("id")
                if type(tid) is not int or not 0 < tid < 2**63:
                    raise ValueError("请用「提醒列表」确认编号。")
                value = data.get("value", "")
                if not isinstance(value, str) or len(value) > 180:
                    raise ValueError(EXAMPLE)
                result = self._update(db, scope, tid, op, value, now)
            if op in ("create", "edit", "snooze", "skip"):
                row = db.execute("SELECT * FROM reminder_tasks WHERE scope_key=? AND id=?", (scope, tid)).fetchone()
                mode = ("到时尝试 QQ 主动私信，未获确认就留到私聊。"
                        if settings["push_enabled"] and qq_push_authorized()
                        else "到点后等你下次私聊时再提，无法保证准时叫到你。")
                result += f"\n{_brief(row)}（{row['timezone']}）\n{mode}"
            self._touch(db, scope)
            return result

    @staticmethod
    def _update(db, scope: str, tid: int, op: str, value: str, now: datetime) -> str:
        ts = now.timestamp()
        row = db.execute("SELECT * FROM reminder_tasks WHERE scope_key=? AND id=?", (scope, tid)).fetchone()
        if not row:
            raise ValueError("这项提醒不存在。可以说「提醒列表」查一下编号。")
        if row["lease_until"] > ts:
            raise ValueError("提醒正在发送，稍后再试。")
        if op == "delete":
            db.execute("DELETE FROM reminder_tasks WHERE scope_key=? AND id=?", (scope, tid))
            return f"已删除提醒 #{tid}。"
        if row["state"] not in ("pending", "notified"):
            raise ValueError("这项提醒已经结束。")
        if op in ("cancel", "complete"):
            state = "cancelled" if op == "cancel" else "done"
            db.execute("""UPDATE reminder_tasks SET state=?, updated_at=?, claim='', lease_until=0
                          WHERE scope_key=? AND id=?""", (state, ts, scope, tid))
            return f"{_STATES[state]}提醒 #{tid}，不再继续提醒。"
        if op == "snooze":
            due = max(ts, row["due_at"]) + minutes(value or "10分钟") * 60
            result = "已推迟。"
        elif op == "skip":
            due = _next(row, max(ts, row["due_at"]))
            result = "已跳过本次。"
        elif op == "edit":
            if row["kind"] == "auto":
                raise ValueError("自动关心可以取消或推迟。如需改写，请另设提醒。")
            plan = schedule(value, now)
            if row["repeat"] != "once" and plan.repeat == "once":
                raise ValueError("请写出重复周期，例如「每天早上九点」。只调整这次可以用推迟。")
            due = plan.when.timestamp()
            db.execute("""UPDATE reminder_tasks SET content=?,anchor_at=?,timezone=?,repeat=?
                          WHERE scope_key=? AND id=?""",
                       (checked_content(plan.content or row["content"]), due, plan.when.tzinfo.key, plan.repeat, scope, tid))
            result = "已修改。"
        else:
            raise ValueError("不支持这项提醒操作。")
        db.execute("""UPDATE reminder_tasks SET due_at=?,state='pending',updated_at=?,push_attempted=0,
                      claim='',lease_until=0 WHERE scope_key=? AND id=?""", (due, ts, scope, tid))
        return result


    def observe(self, scope: str, text: str, now: datetime, *, allow_create: bool = True) -> None:
        """可选的轻量关心。仅保留固定问候，不提取原文，也不从别人或假设的经历推断。"""
        if (not scope or scope != bound_scopes()[0] or not isinstance(now.tzinfo, ZoneInfo)
                or len(text) > 100 or not safe_private_text(text)):
            return
        raw = text.strip().rstrip("。！!~～")
        resolved = re.fullmatch(
            r"(?:我)?(?:已经|现在)?(?:好多了|没事了|缓过来了|没那么累了|不用再?问(?:我)?了|不用再?关心(?:我)?了|"
            r"(?:面试|考试|答辩)(?:已经)?(?:结束了|过了|取消了|考完了|改期了))", raw
        )
        tomorrow = re.fullmatch(
            r"(?:我)?明天(?:早上|上午|下午)?(?:我)?(?:有(?:个|一场)?|要(?:去|参加)?|就要|得)?(面试|考试|答辩)(?:了)?"
            r"(?:[，, ]*(?:我)?(?:有点|好|特别|很)?(?:紧张|担心|焦虑)(?:啊|呀|了)?)?", raw,
        )
        tired = re.fullmatch(
            r"(?:我)?(?:今天|最近)?(?:我)?(?:又)?(?:加班|上班|工作|赶作业|忙了一天)?[，, ]*(?:真的|感觉)?"
            r"(?:有点累|好累|太累了|累坏了|累死了|好疲惫|累瘫了)(?:啊|呀|哦|了)?", raw,
        )
        if not (resolved or (allow_create and (tomorrow or tired))):
            return
        ts = now.timestamp()
        day = now.date().isoformat()
        with closing(self.store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            settings = self._settings(db, scope)
            if not settings["care_enabled"]:
                return
            if resolved:
                if db.execute("""DELETE FROM reminder_tasks WHERE scope_key=? AND kind='auto' AND state='pending'
                                 AND lease_until<=?""", (scope, ts)).rowcount:
                    self._touch(db, scope)
                return
            self._expire(db, scope, ts)
            if settings["last_care_day"] == day or db.execute(
                "SELECT 1 FROM reminder_tasks WHERE scope_key=? AND kind='auto' AND state='pending'", (scope,)
            ).fetchone():
                return
            if tomorrow:
                when = (now + timedelta(days=1)).replace(hour=18, minute=30, second=0, microsecond=0)
                line = f"还惦记着你说的{tomorrow[1]}呢，后来怎么样啦？"
            else:
                when = (now + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
                line = "上次听你说有点累，后来休息得怎么样？"
            try:
                self._insert(db, scope, Schedule(when, "once", line), "auto", ts)
            except ValueError:  # 主人明确设置的任务优先，不因自动关心挤占已有任务。
                return
            db.execute("UPDATE reminder_options SET last_care_day=? WHERE scope_key=?", (day, scope))
            self._touch(db, scope)

    def claim(self, scope: str, now: datetime, *, proactive: bool) -> Dispatch | None:
        """同一批次只准一个通道发送。先持久化主动尝试标志，进程崩溃也不会主动重发。"""
        if not scope or scope != bound_scopes()[0] or (proactive and not qq_push_authorized()):
            return None
        ts = now.timestamp()
        with closing(self.store._connect()) as db, db:
            if not db.execute("""SELECT 1 FROM reminder_tasks WHERE scope_key=? AND state='pending'
                                 AND due_at<=? LIMIT 1""", (scope, ts)).fetchone():
                return None
            db.execute("BEGIN IMMEDIATE")
            settings = self._settings(db, scope)
            if proactive and (not settings["push_enabled"] or ts - settings["last_push_at"] < _PUSH_INTERVAL):
                return None
            self._expire(db, scope, ts)
            if db.execute("SELECT 1 FROM reminder_tasks WHERE scope_key=? AND lease_until>?", (scope, ts)).fetchone():
                return None
            rows = db.execute(
                """SELECT * FROM reminder_tasks WHERE scope_key=? AND state='pending' AND due_at<=?
                   AND (kind!='auto' OR ?) AND (?=0 OR push_attempted=0)
                   ORDER BY (kind='auto'),due_at,id LIMIT 3""",
                (scope, ts, bool(settings["care_enabled"] and 9 <= now.hour < 22), proactive)
            ).fetchall()
            if not rows:
                return None
            # 避免在重要事项后拼接一段不相干的寒暄。
            if rows[0]["kind"] != "auto":
                rows = [r for r in rows if r["kind"] != "auto"]
            key = secrets.token_hex(16)
            db.executemany(
                """UPDATE reminder_tasks SET claim=?,lease_until=?,push_attempted=MAX(push_attempted,?)
                   WHERE scope_key=? AND id=?""",
                [(key, ts + _LEASE_SEC, proactive, scope, r["id"]) for r in rows],
            )
            if proactive:
                db.execute("UPDATE reminder_options SET last_push_at=? WHERE scope_key=?", (ts, scope))
            return Dispatch(key, _digest(rows), proactive)

    def finish(self, scope: str, dispatch: Dispatch, now: datetime, *, confirmed: bool) -> None:
        """收到本次完整文本回执才核销。过期租约的旧回执不能覆盖重新认领的任务。"""
        ts = now.timestamp()
        with closing(self.store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT * FROM reminder_tasks WHERE scope_key=? AND state='pending' AND claim=?""",
                              (scope, dispatch.key)).fetchall()
            if not rows:
                return
            for row in rows:
                if not confirmed:
                    db.execute("UPDATE reminder_tasks SET claim='',lease_until=0 WHERE scope_key=? AND id=?",
                               (scope, row["id"]))
                    continue
                repeat = row["repeat"] != "once"
                due = _next(row, max(ts, row["due_at"])) if repeat else row["due_at"]
                state = "pending" if repeat else "notified" if row["kind"] == "reminder" else "done"
                db.execute(
                    """UPDATE reminder_tasks SET claim='',lease_until=0,push_attempted=0,updated_at=?,
                       delivered_at=?,delivered_via=?,state=?,due_at=? WHERE scope_key=? AND id=?""",
                    (ts, ts, "push" if dispatch.proactive else "reply", state, due, scope, row["id"])
                )
            self._touch(db, scope)
