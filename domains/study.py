"""Family study plans. Parsing is read-only; apply uses the caller's transaction.

The caller authenticates the parent, associates media with a message and handles
confirmation. Only parsed candidates and reviewed suggestions enter this service.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import date, datetime
from typing import Optional

from storage import Database
from . import study_language as language
from . import study_schedule as schedule


_SCHEMA = """
CREATE TABLE IF NOT EXISTS study_versions (
    household_id TEXT NOT NULL, child_id TEXT NOT NULL, day TEXT NOT NULL,
    version INTEGER NOT NULL, body TEXT NOT NULL,
    actor_id TEXT NOT NULL, source_id TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY(household_id, child_id, day, version),
    FOREIGN KEY(household_id, child_id) REFERENCES members(household_id,id),
    FOREIGN KEY(household_id, actor_id) REFERENCES members(household_id,id)
);
CREATE INDEX IF NOT EXISTS study_day ON study_versions(household_id,day,child_id,version);
CREATE TABLE IF NOT EXISTS study_goals (
    household_id TEXT NOT NULL, child_id TEXT NOT NULL, version INTEGER NOT NULL,
    goal TEXT NOT NULL, actor_id TEXT NOT NULL, source_id TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY(household_id, child_id, version),
    FOREIGN KEY(household_id, child_id) REFERENCES members(household_id,id),
    FOREIGN KEY(household_id, actor_id) REFERENCES members(household_id,id)
);
CREATE TABLE IF NOT EXISTS study_receipts (
    household_id TEXT NOT NULL, actor_id TEXT NOT NULL, source_id TEXT NOT NULL,
    child_id TEXT NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL,
    reply TEXT NOT NULL, created_at TEXT NOT NULL, action_hash TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(household_id, actor_id, source_id),
    FOREIGN KEY(household_id, child_id) REFERENCES members(household_id,id),
    FOREIGN KEY(household_id, actor_id) REFERENCES members(household_id,id)
);
CREATE TABLE IF NOT EXISTS study_busy (
    household_id TEXT NOT NULL, member_id TEXT NOT NULL, day TEXT NOT NULL,
    start_min INTEGER NOT NULL, end_min INTEGER NOT NULL,
    PRIMARY KEY(household_id, member_id, day, start_min),
    FOREIGN KEY(household_id, member_id) REFERENCES members(household_id,id)
);
"""


def _day(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("请提供 YYYY-MM-DD 格式的有效日期。")


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _lock(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


class StudyService:
    """One household per instance, one immutable plan snapshot per revision."""

    def __init__(self, db: Database, household_id: str, *, start_minute: int = 1140,
                 end_minute: int = 1260, rest_minutes: int = 5):
        self.db, self.hid = db, household_id
        if not (0 <= start_minute < end_minute <= 1440 and 0 <= rest_minutes <= 60):
            raise ValueError("请检查家庭学习窗口和休息间隔。")
        self.defaults = dict(start=start_minute, end=end_minute, latest=end_minute, rest=rest_minutes, paused=False)
        with db.tx() as conn:
            conn.executescript(_SCHEMA)
            _lock(conn)
            if "action_hash" not in {r["name"] for r in conn.execute("PRAGMA table_info(study_receipts)")}:
                # Historical replies do not include the full action. Never infer
                # a fingerprint from a replay supplied after the migration.
                conn.execute("ALTER TABLE study_receipts ADD COLUMN action_hash TEXT NOT NULL DEFAULT ''")

    def _members(self, conn):
        rows = conn.execute("""SELECT id,display_name,age_group,role FROM members
            WHERE household_id=?""", (self.hid,))
        return {r["id"]: r for r in rows}

    @staticmethod
    def _admin(members, member_id: str) -> None:
        row = members.get(member_id)
        if not row or row["age_group"] not in ("adult", "elder") or row["role"] != "admin":
            raise PermissionError("学习计划仅限获授权的家长管理。")

    def _snapshot(self, conn, child: str, day: str):
        row = conn.execute("""SELECT version,body FROM study_versions
            WHERE household_id=? AND child_id=? AND day=? ORDER BY version DESC LIMIT 1""",
                           (self.hid, child, day)).fetchone()
        if row:
            return row["version"], json.loads(row["body"])
        return 0, {"tasks": [], "window": dict(self.defaults)}

    def _goal(self, conn, child: str):
        row = conn.execute("""SELECT version,goal FROM study_goals
            WHERE household_id=? AND child_id=? ORDER BY version DESC LIMIT 1""",
                           (self.hid, child)).fetchone()
        return (row["version"], json.loads(row["goal"])) if row else (0, None)

    @staticmethod
    def _applies(goal, day: str) -> bool:
        if not goal or day < goal["since"]:
            return False
        repeat = goal["repeat"]
        return repeat == "daily" or ((_day(day).weekday() < 5) == (repeat == "weekday"))

    def parse(self, text: str, now: datetime, *, source: str = "parent",
              notice_date=None, child_id: Optional[str] = None) -> list[dict]:
        """Return no action for unrelated input, or one serializable day-level candidate."""
        if source not in ("parent", "ocr", "ai"):
            raise ValueError("不支持的学习材料来源。")
        text = text.strip()
        with self.db.read() as conn:
            members = self._members(conn)
            children = {k: v["display_name"] for k, v in members.items()
                        if v["age_group"] == "child"}
            matched = [k for k, name in children.items() if name and name != "孩子" and name in text]
            if source != "ai" and not language.matches_study(
                    text, source, bool(matched or child_id)):
                return []
            try:
                if not children:
                    raise ValueError("请先在家庭成员中添加孩子档案。")
                if not child_id and len(children) == 1:
                    child_id = next(iter(children))
                if not child_id and len(matched) == 1:
                    child_id = matched[0]
                if child_id not in children or any(k != child_id for k in matched):
                    raise ValueError("这是给哪个孩子的学习安排？请带上孩子的称呼。")
                if source == "ai":
                    item = language.ai_item(text)
                    action = dict(kind="study_plan", day=now.date().isoformat(), items=[item],
                                  window={}, skip=[], needs_confirmation=True,
                                  summary=f"可选 AI 活动：{item['title']}（{item['minutes']} 分钟）")
                else:
                    names = {}
                    for mid, row in members.items():
                        if row["age_group"] != "child":
                            name = row["display_name"]
                            names[name] = mid if name not in names else ""
                    action = language.extract(text, now.date(), source, _day(notice_date) if notice_date else None,
                                              children[child_id], names)
                if not action:
                    return []
                day = action["day"]
                version, state = self._snapshot(conn, child_id, day)
                if action["kind"] == "study_move" and action["needs_confirmation"]:
                    schedule.find(state["tasks"], action["target"])
                goal_ver, goal = self._goal(conn, child_id)
                if (source == "ai" or action.get("generate")) and not self._applies(goal, day):
                    raise ValueError("这一天没有已启用的目标。可以说“孩子每天读绘本十分钟”。")
                if any(t.get("companion") == "" for t in action.get("items", [])):
                    raise ValueError("陪学人称呼不唯一，请先核对。")
                action.update(household_id=self.hid, child_id=child_id,
                              version=version, goal_version=goal_ver, source=source)
                if notice_date:
                    action["notice_date"] = _day(notice_date).isoformat()
                action["summary"] = f"{children[child_id]} {day} " + action["summary"]
                return [action]
            except ValueError as err:
                return [dict(kind="study_clarify", summary=str(err), needs_confirmation=False,
                             household_id=self.hid, child_id=child_id or "", day=now.date().isoformat())]

    def suggest(self, text: str, now: datetime, *, child_id: str = "") -> list[dict]:
        """An AI candidate remains optional, tied to the current approved goal revision."""
        return self.parse(text, now, source="ai", child_id=child_id)

    def _busy(self, conn, child: str, day: str) -> dict:
        busy = {}
        rows = conn.execute("""SELECT * FROM study_busy WHERE household_id=? AND day=?""",
                            (self.hid, day))
        for r in rows:
            busy.setdefault(r["member_id"], []).append((r["start_min"], r["end_min"]))
        # Only current plans reserve time. Prior versions are retained for audit.
        rows = conn.execute("""SELECT s.body FROM study_versions s
            WHERE s.household_id=? AND s.child_id<>? AND s.day=?
            AND s.version=(SELECT MAX(v.version) FROM study_versions v
               WHERE v.household_id=s.household_id AND v.child_id=s.child_id AND v.day=s.day)""",
                            (self.hid, child, day))
        for row in rows:
            for task in json.loads(row["body"])["tasks"]:
                if task.get("companion") and task["start"] is not None:
                    busy.setdefault(task["companion"], []).append(
                        (task["start"], task["start"] + task["minutes"]))
        return busy

    def set_busy(self, conn, member_id: str, subject_id: str, day: date,
                 intervals: list[tuple[int, int]], now: datetime) -> None:
        """Replace the member's known busy intervals and re-plan affected children."""
        _lock(conn)
        members = self._members(conn)
        self._admin(members, member_id)
        if subject_id not in members or any(not (0 <= a < b <= 1440) for a, b in intervals):
            raise ValueError("忙碌时段或成员无效。")
        stamp = _day(day).isoformat()
        conn.execute("DELETE FROM study_busy WHERE household_id=? AND member_id=? AND day=?",
                     (self.hid, subject_id, stamp))
        conn.executemany("INSERT INTO study_busy VALUES(?,?,?,?,?)",
                         [(self.hid, subject_id, stamp, lo, hi) for lo, hi in intervals])
        for child, row in members.items():
            if row["age_group"] != "child":
                continue
            version, state = self._snapshot(conn, child, stamp)
            if not version or (child != subject_id and not any(
                    t.get("companion") == subject_id for t in state["tasks"])):
                continue
            schedule.allocate(state, stamp, child, now, self._busy(conn, child, stamp))
            self._save(conn, member_id, "busy", child, stamp, version, state, now)

    def _save(self, conn, member_id, source_id, child, day, version, state, now):
        conn.execute("""INSERT INTO study_versions
            (household_id,child_id,day,version,body,actor_id,source_id,created_at)
            VALUES (?,?,?,?,?,?,?,?)""",
                     (self.hid, child, day, version + 1, _json(state), member_id,
                      source_id, now.isoformat()))

    def _add_goal(self, state: dict, goal: dict, day: str) -> bool:
        if not self._applies(goal, day):
            return False
        item = dict(goal)
        if "读" in item["title"] or "绘本" in item["title"]:
            item["title"] += "，说说读到的内容"
        return schedule.add(state, item)

    def _revise(self, conn, action: dict, state: dict, goal: dict, members, now):
        child, day, kind = action["child_id"], action["day"], action["kind"]
        if kind == "study_progress":
            for report in action["reports"]:
                task = schedule.find(state["tasks"], report["target"])
                schedule.update_progress(task, report)
            return
        if kind == "study_move":
            schedule.allocate(state, day, child, now, self._busy(conn, child, day), move=action)
            return
        if kind != "study_plan":
            raise ValueError("不支持的学习操作。")
        if action.get("generate") or action["source"] == "ai":
            if not self._applies(goal, day):
                raise ValueError("尚无当天已确认的家庭学习目标。")
        if action.get("generate"):
            self._add_goal(state, goal, day)
        schedule.change_window(state, action["window"])
        for item in action["items"]:
            if "companion" in item:
                profile = members.get(item["companion"])
                if not profile or profile["age_group"] not in ("adult", "elder"):
                    raise ValueError("陪学人不在本家庭成人档案内。")
            if action["source"] == "ai" and (item["required"] or item["source"] != "ai"):
                raise ValueError("AI 只能补充可选活动。")
            schedule.add(state, item)
        for target in action["skip"]:
            for task in state["tasks"]:
                if target in task["title"] and task["done"] < task["target"]:
                    task["skip"] = True
        schedule.allocate(state, day, child, now, self._busy(conn, child, day))

    def apply(self, conn: sqlite3.Connection, member_id: str, action: dict,
              source_id: str, now: datetime) -> str:
        """Validate the original candidate again under a lock; never commit here."""
        kind = action.get("kind")
        if kind == "study_clarify":
            raise ValueError("学习安排需要先补充信息。")
        if kind != "study_query":
            _lock(conn)
        members = self._members(conn)
        self._admin(members, member_id)
        child = action.get("child_id")
        if (action.get("household_id") != self.hid or child not in members
                or members[child]["age_group"] != "child"):
            raise PermissionError("孩子档案已变化或不属于本家庭。")
        name = members[child]["display_name"]
        day = _day(action.get("day")).isoformat()
        version, state = self._snapshot(conn, child, day)
        goal_ver, goal = self._goal(conn, child)
        if kind == "study_query":
            preview = False
            if not version and day >= now.date().isoformat() and self._add_goal(state, goal, day):
                schedule.allocate(state, day, child, now, self._busy(conn, child, day))
                preview = True
            reply = schedule.report(state, day, name)
            if preview:
                reply += "\n目标建议，未启用。说“按目标安排今天的学习”可确认当天计划。"
            return reply
        if not source_id:
            raise ValueError("学习变更缺少可靠的来源标识。")
        action_hash = hashlib.sha256(_json(action).encode("utf-8")).hexdigest()
        receipt = conn.execute("""SELECT * FROM study_receipts
            WHERE household_id=? AND actor_id=? AND source_id=?""",
                               (self.hid, member_id, source_id)).fetchone()
        if receipt:
            if not receipt["action_hash"]:
                raise ValueError("旧版学习记录缺少原始参数，无法核对重复请求。请查看当天计划。")
            if (receipt["action_hash"] != action_hash or
                    (child, day, kind) != (receipt["child_id"], receipt["day"], receipt["kind"])):
                raise ValueError("同一来源不能用于不同学习安排。")
            return receipt["reply"]
        if version != action.get("version") or goal_ver != action.get("goal_version"):
            raise ValueError("学习安排或目标已有变化，请查看最新计划后再试。")
        if kind != "study_progress" and day < now.date().isoformat():
            raise ValueError("日期已过，请明确新的学习日期。")
        if action.get("source") in ("ocr", "ai") and kind != "study_plan":
            raise PermissionError("图片和 AI 建议只能形成待确认任务。")
        if kind == "study_goal":
            new_goal = action["goal"]
            if new_goal:
                new_goal = dict(new_goal, since=day)
            conn.execute("""INSERT INTO study_goals
                (household_id,child_id,version,goal,actor_id,source_id,created_at)
                VALUES (?,?,?,?,?,?,?)""", (self.hid, child, goal_ver + 1, _json(new_goal),
                                             member_id, source_id, now.isoformat()))
            reply = (f"{name} 已更新学习目标：{new_goal['title']}。可查看当天计划。"
                     if new_goal else f"{name} 的学习目标已暂停，已有任务保留。")
        else:
            before = _json(state)
            self._revise(conn, action, state, goal, members, now)
            if before != _json(state):
                self._save(conn, member_id, source_id, child, day, version, state, now)
            reply = schedule.report(state, day, name)
        conn.execute("""INSERT INTO study_receipts
            (household_id,actor_id,source_id,child_id,day,kind,reply,created_at,action_hash)
            VALUES (?,?,?,?,?,?,?,?,?)""", (self.hid, member_id, source_id, child, day,
                                           kind, reply, now.isoformat(), action_hash))
        return reply
