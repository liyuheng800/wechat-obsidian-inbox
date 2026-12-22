"""Durable menu notification receipts, per version, channel and destination.

A claim commits "unknown" *before* transport. A crash after sending must not cause
a second notification. Only an explicit rejection reopens a claim.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from contextlib import contextmanager
from datetime import date
from typing import Optional

from .wx_broadcaster import FamilyBroadcaster, Target


_SCHEMA = """
CREATE TABLE IF NOT EXISTS menu_push_attempts (
    id INTEGER PRIMARY KEY, household_id TEXT NOT NULL,
    channel TEXT NOT NULL, purpose TEXT NOT NULL,
    status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS menu_tts_attempts (
    id INTEGER PRIMARY KEY, household_id TEXT NOT NULL,
    status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS menu_deliveries (
    household_id TEXT NOT NULL, plan_id TEXT NOT NULL, revision INTEGER NOT NULL,
    purpose TEXT NOT NULL, day TEXT NOT NULL, channel TEXT NOT NULL, target_key TEXT NOT NULL,
    status TEXT NOT NULL, attempts INTEGER NOT NULL, attempt_id INTEGER NOT NULL,
    token_hash TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(household_id, plan_id, revision, purpose, day, channel, target_key),
    FOREIGN KEY(attempt_id) REFERENCES menu_push_attempts(id)
);
CREATE INDEX IF NOT EXISTS menu_token ON menu_deliveries(household_id,token_hash);
"""
_STATUS = {"accepted": "已受理", "failed": "明确失败", "unknown": "状态未知", "pending": "未发起"}
_CHANNEL = {"uid": "微信订阅", "topic": "微信主题", "pushplus": "PushPlus"}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class MenuDelivery:
    def __init__(self, kitchen, broadcaster: FamilyBroadcaster):
        self.db, self.hid = kitchen.db, kitchen.hid
        self.kitchen, self.broadcaster = kitchen, broadcaster
        with self.db.tx() as conn:
            conn.executescript(_SCHEMA)
            key = f"delivery_key:{self.hid}"
            conn.execute("INSERT OR IGNORE INTO schema_meta(key,value) VALUES(?,?)",
                         (key, secrets.token_hex(32)))
            # Recipient hashes must survive household share-token rotation for deduplication.
            self.secret = conn.execute("SELECT value FROM schema_meta WHERE key=?", (key,)).fetchone()[0].encode()

    @contextmanager
    def audit_tts(self):
        with self.db.tx() as conn:
            now = self.db.now_iso()
            attempt = conn.execute("""INSERT INTO menu_tts_attempts
                (household_id,status,created_at,updated_at) VALUES(?,'unknown',?,?)""",
                                   (self.hid, now, now)).lastrowid
        status = "failed"
        try:
            yield
            status = "success"
        finally:
            with self.db.tx() as conn:
                conn.execute("UPDATE menu_tts_attempts SET status=?,updated_at=? WHERE id=?",
                             (status, self.db.now_iso(), attempt))

    def _key(self, target: Target) -> str:
        return hmac.new(self.secret, json.dumps(target).encode(), "sha256").hexdigest()

    def _targets(self, conn):
        rows = conn.execute("SELECT wxpusher_uid,display_name FROM members WHERE household_id=?",
                            (self.hid,))
        names = {r[0].strip(): r[1] for r in rows if r[0]}
        return {self._key(t): (t, names.get(t[1], "") if t[0] == "uid" else "")
                for t in self.broadcaster.targets(list(names))}

    def _token(self, conn, key: tuple) -> str:
        root = conn.execute("SELECT share_token FROM households WHERE id=?", (self.hid,)).fetchone()
        if not root or not root[0]:
            return ""
        return hmac.new(root[0].encode(), json.dumps(key).encode(), "sha256").hexdigest()

    def _scope(self, bundle: dict, day: Optional[date]) -> tuple:
        return (self.hid, bundle["id"], bundle["revision"], "day" if day else "week",
                day.isoformat() if day else bundle["week_start"])

    def _current(self, conn, scope: tuple) -> bool:
        hid, pid, rev, purpose, day = scope
        row = conn.execute("""SELECT id,revision,week_start,week_end FROM meal_plans
            WHERE household_id=? AND status='published' AND week_start<=? AND week_end>=?
            ORDER BY published_at DESC LIMIT 1""", (hid, day, day)).fetchone()
        if not row or row["id"] != pid or row["revision"] != rev:
            return False
        if purpose == "week":
            return row["week_start"] == day and row["week_end"] >= date.today().isoformat()
        return bool(conn.execute("SELECT 1 FROM meal_plan_items WHERE plan_id=? AND meal_date=?",
                                 (pid, day)).fetchone())

    def _claim(self, scope, target: Target, retry_only: bool, *, shopping_check=None, schedule_version=None):
        key = scope + (target[0], self._key(target))
        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if key[-1] not in self._targets(conn):
                return None
            if schedule_version is not None:
                row = conn.execute("SELECT schedule_ver FROM households WHERE id=?", (self.hid,)).fetchone()
                if not row or row[0] != schedule_version:
                    return None
            if scope[3] == "shopping":
                if target[0] != "uid" or not shopping_check or not shopping_check(conn, target):
                    return None
            elif not self._current(conn, scope):
                return None
            old = conn.execute("""SELECT status,attempts FROM menu_deliveries
                WHERE household_id=? AND plan_id=? AND revision=? AND purpose=? AND day=?
                AND channel=? AND target_key=?""", key).fetchone()
            if old:
                if old["status"] != "failed" or (not retry_only and old["attempts"] >= 3):
                    return None
            elif retry_only:
                return None
            token = self._token(conn, key) if scope[3] != "shopping" else ""
            now = self.db.now_iso()
            attempt = conn.execute("""INSERT INTO menu_push_attempts
                (household_id,channel,purpose,status,created_at,updated_at)
                VALUES(?,?,?,'unknown',?,?)""", (self.hid, target[0], scope[3], now, now)).lastrowid
            conn.execute("""INSERT INTO menu_deliveries
                (household_id,plan_id,revision,purpose,day,channel,target_key,
                 status,attempts,attempt_id,token_hash,updated_at)
                VALUES(?,?,?,?,?,?,?,'unknown',1,?,?,?)
                ON CONFLICT DO UPDATE SET status='unknown',attempts=attempts+1,
                attempt_id=excluded.attempt_id,token_hash=excluded.token_hash,updated_at=excluded.updated_at""",
                         key + (attempt, _digest(token), now))
            return attempt, token

    def _finish(self, attempt: int, status: str):
        with self.db.tx() as conn:
            now = self.db.now_iso()
            conn.execute("UPDATE menu_push_attempts SET status=?,updated_at=? WHERE id=?",
                         (status, now, attempt))
            conn.execute("UPDATE menu_deliveries SET status=?,updated_at=? WHERE attempt_id=?",
                         (status, now, attempt))

    def dispatch(self, bundle: dict, day: Optional[date], mobile_url: str, *, retry_only=False) -> int:
        """For daily sends, day is the scheduler's local date. Weekly sends target an exact week."""
        if bundle.get("household_id") != self.hid or bundle.get("status") != "published":
            return 0
        scope = self._scope(bundle, day)
        meals = [m for m in bundle["items"] if day is None or m["meal_date"] == scope[4]]
        schedule_version = self.kitchen.identity.get_schedule_version()
        if not meals or self.kitchen.validate_bundle(bundle):
            return 0
        title = f"{day or bundle['week_key']} {'今日' if day else '一周'}菜单 · 第{scope[2]}版"
        lines = [title]
        for item in meals:
            dishes = "、".join(d["name"] for d in item["dishes"])
            lines.append(f"{item['weekday_cn']}{item['meal_cn']} {dishes}")
        with self.db.read() as conn:
            targets = self._targets(conn)
        attempts = 0
        for target, _ in targets.values():
            claim = self._claim(scope, target, retry_only, schedule_version=schedule_version)
            if claim is None:
                continue
            attempt, token = claim
            url = mobile_url.rsplit("/", 1)[0] + "/" + token if mobile_url and token else ""
            video = bundle.get("video_path") if target[0] == "uid" and day is None and url else ""
            status = self.broadcaster.send_target(target, title, lines, url, f"{url}/media/{video}" if video else "")
            self._finish(attempt, status)
            attempts += 1
        return attempts

    def send_shopping(self, day: date, fingerprint: str, targets: list, lines: list, check) -> bool:
        """A shopping dispatch can cover multiple weeks. Use the content digest as its plan key."""
        scope = (self.hid, "shopping:" + fingerprint, 1, "shopping", day.isoformat())
        for target in targets:
            claim = self._claim(scope, target, False, shopping_check=check)
            if claim:
                status = self.broadcaster.send_target(target, "家庭采购提醒", lines)
                self._finish(claim[0], status)
        with self.db.read() as conn:
            accepted = {r[0] for r in conn.execute("""SELECT target_key FROM menu_deliveries
                WHERE household_id=? AND plan_id=? AND revision=? AND purpose=? AND day=?
                AND status='accepted'""", scope)}
        return bool(targets) and all(self._key(t) in accepted for t in targets)

    def results(self, bundle: dict, day: Optional[date]) -> list:
        """Return only current subscriptions. Historical rows remain in the audit tables."""
        scope = self._scope(bundle, day)
        with self.db.read() as conn:
            if not self._current(conn, scope):
                return []
            records = {r["target_key"]: r for r in conn.execute("""SELECT * FROM menu_deliveries
                WHERE household_id=? AND plan_id=? AND revision=? AND purpose=? AND day=?""", scope)}
            result = []
            for key, (target, name) in self._targets(conn).items():
                row = records.get(key)
                label = f"{_CHANNEL[target[0]]} {name or key[:6]}"
                result.append((label, row["status"] if row else "pending", row["attempts"] if row else 0))
            return result

    def report(self, bundle: dict, day: Optional[date]) -> str:
        rows = self.results(bundle, day)
        title = f"{day or bundle['week_key']} {'晨推' if day else '周通知'} 第{bundle['revision']}版"
        if not rows:
            return title + " · 无可推送餐次或订阅"
        lines = [title]
        for label, status, attempts in rows:
            lines.append(f"{label} {_STATUS[status]}（{attempts}次）")
        return "\n".join(lines)

    def resolve_link(self, token: str) -> Optional[dict]:
        """Re-evaluate subscription, date and publication on every page and media request."""
        if len(token) != 64:
            return None
        with self.db.read() as conn:
            conn.execute("BEGIN")
            row = conn.execute("""SELECT * FROM menu_deliveries WHERE household_id=? AND token_hash=?
                AND purpose IN ('week','day') AND status IN ('accepted','unknown')""", (self.hid, _digest(token))).fetchone()
            if not row or row["target_key"] not in self._targets(conn):
                return None
            scope = (self.hid, row["plan_id"], row["revision"], row["purpose"], row["day"])
            key = scope + (row["channel"], row["target_key"])
            if not self._current(conn, scope) or not hmac.compare_digest(token, self._token(conn, key)):
                return None
            daily = row["purpose"] == "day"
            if daily and row["day"] != date.today().isoformat():
                return None
            plan = conn.execute("SELECT * FROM meal_plans WHERE id=?", (row["plan_id"],)).fetchone()
            bundle = self.kitchen._hydrate_bundle(conn, plan)
        if self.kitchen.validate_bundle(bundle):
            return None
        if daily:
            bundle["items"] = [m for m in bundle["items"] if m["meal_date"] == row["day"]]
            bundle["video_path"] = ""
        if row["channel"] != "uid":
            # Group channels have no individual access guarantees. Do not expose
            # diners, personal instructions, household media or recipe details.
            bundle["video_path"] = ""
            for item in bundle["items"]:
                item.update(diners=[], spec="", elder_kid_tip="", image_path="", audio_path="",
                            dishes=[{"name": dish["name"]} for dish in item["dishes"]])
        return bundle
