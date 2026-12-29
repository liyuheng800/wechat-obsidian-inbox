"""V3.1 收件日志、草稿存储与僵尸单自动作废（修复过期清理跨租户隔离，支持家庭共享草稿协同）。"""
from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import List

from domains.family_identity import Actor, FamilyIdentity
from storage import Database

_SCHEMA = """
CREATE TABLE IF NOT EXISTS family_receipts(
    source TEXT PRIMARY KEY, household TEXT NOT NULL, member TEXT NOT NULL,
    request_id TEXT NOT NULL, received TEXT NOT NULL, status TEXT NOT NULL,
    modality TEXT NOT NULL, transcription TEXT NOT NULL DEFAULT '',
    updated TEXT NOT NULL, action_count INTEGER NOT NULL DEFAULT 0,
    reply_status TEXT NOT NULL DEFAULT 'none'
);
CREATE INDEX IF NOT EXISTS family_receipts_by_member ON family_receipts(household,member,received);
CREATE TABLE IF NOT EXISTS family_features(
    source TEXT NOT NULL REFERENCES family_receipts(source),
    feature TEXT NOT NULL, PRIMARY KEY(source,feature)
);
CREATE TABLE IF NOT EXISTS family_pending(
    source TEXT PRIMARY KEY REFERENCES family_receipts(source), household TEXT NOT NULL,
    member TEXT NOT NULL, account TEXT NOT NULL, actions TEXT NOT NULL, expires TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS family_audit(
    id INTEGER PRIMARY KEY, household TEXT NOT NULL, created TEXT NOT NULL,
    decision TEXT NOT NULL, request_id TEXT NOT NULL
);
"""


class FamilyStore:
    def __init__(self, db: Database, identity: FamilyIdentity):
        self.db = db
        self.identity = identity
        with db.tx() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def write(self, actor: Actor):
        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self.identity.valid(conn, actor):
                raise PermissionError("账号未绑定或权限已经变更")
            yield conn

    def audit(self, decision: str, trace: str = ""):
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO family_audit(household,created,decision,request_id) VALUES (?,?,?,?)",
                (self.identity.hid, self.db.now_iso(), decision, trace),
            )

    def receive(self, actor: Actor, source: str, modality: str, now: datetime) -> dict:
        stamp = now.isoformat(timespec="seconds")
        with self.write(actor) as conn:
            conn.execute(
                """INSERT OR IGNORE INTO family_receipts
                   (source, household, member, request_id, received, status, modality, updated)
                   VALUES(?,?,?,?,?,'received',?,?)""",
                (source, actor.household, actor.member, uuid.uuid4().hex, stamp, modality, stamp),
            )
            row = conn.execute("SELECT * FROM family_receipts WHERE source=?", (source,)).fetchone()
            if row["household"] != actor.household or row["member"] != actor.member:
                raise PermissionError("收件来源不匹配")
            # 修复跨租户清理 Bug：严格限制仅清理当前 household 的过期草稿
            expired = conn.execute(
                "SELECT source FROM family_pending WHERE household=? AND expires<=?",
                (actor.household, stamp),
            ).fetchall()
            conn.executemany("UPDATE family_receipts SET status='expired' WHERE source=?", expired)
            conn.execute(
                "DELETE FROM family_pending WHERE household=? AND expires<=?",
                (actor.household, stamp),
            )
            return dict(row)

    def status(self, conn, source, status, count=0, trace=None):
        conn.execute(
            """UPDATE family_receipts SET status=?, updated=?, action_count=?,
               request_id=COALESCE(?,request_id) WHERE source=?""",
            (status, self.db.now_iso(), count, trace, source),
        )

    def mark(self, actor: Actor, source: str, status: str):
        with self.write(actor) as conn:
            self.require_received(conn, actor, source)
            self.status(conn, source, status)

    def update_voice(self, source: str, origin: str):
        with self.db.tx() as conn:
            conn.execute("UPDATE family_receipts SET transcription=? WHERE source=?", (origin, source))

    def delivery(self, source: str, status: str):
        with self.db.tx() as conn:
            conn.execute("UPDATE family_receipts SET reply_status=? WHERE source=?", (status, source))

    def features(self, source: str, names):
        with self.db.tx() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO family_features VALUES(?,?)",
                [(source, name) for name in names if name in ("流水", "厨房", "学习", "知识库")],
            )

    def draft(self, actor: Actor, source: str, actions, now: datetime):
        with self.write(actor) as conn:
            self.require_received(conn, actor, source)
            self.status(conn, source, "pending")
            conn.execute(
                "INSERT INTO family_pending VALUES(?,?,?,?,?,?)",
                (
                    source,
                    actor.household,
                    actor.member,
                    actor.account,
                    json.dumps(actions, ensure_ascii=False),
                    (now + timedelta(minutes=15)).isoformat(timespec="seconds"),
                ),
            )

    def pending(self, actor: Actor, now: datetime) -> List[dict]:
        with self.db.read() as conn:
            return [dict(r) for r in conn.execute(
                """SELECT p.*, r.request_id
                   FROM family_pending p JOIN family_receipts r USING(source)
                   WHERE p.household=? AND p.member=? AND p.account=? AND p.expires>?
                   ORDER BY p.rowid DESC""",
                (actor.household, actor.member, actor.account, now.isoformat(timespec="seconds")),
            )]

    def pending_for_pwa(self, member_id: str, role: str, now: datetime) -> List[dict]:
        """PWA 首页草稿读取：本人所有草稿 +（若为 admin/co_admin）家庭共享草稿，严禁暴露配偶私账草稿。"""
        with self.db.read() as conn:
            rows = [dict(r) for r in conn.execute(
                """SELECT p.*, r.request_id, m.display_name AS member_name
                   FROM family_pending p
                   JOIN family_receipts r USING(source)
                   LEFT JOIN members m ON m.household_id=p.household AND m.id=p.member
                   WHERE p.household=? AND p.expires>?
                   ORDER BY p.rowid DESC""",
                (self.identity.hid, now.isoformat(timespec="seconds")),
            )]
        visible = []
        for r in rows:
            actions = json.loads(r["actions"] or "[]")
            if r["member"] == member_id:
                visible.append(r)
            elif role in ("admin", "co_admin") and actions:
                # 仅当草稿中全部动作均为家庭共享域（非个人私账/日记）时才对配偶可见
                is_all_shared = all(
                    a.get("kind") in ("inventory", "shopping", "attendance", "study_add", "study_toggle", "study_edit", "publish_menu")
                    or (a.get("kind") == "expense" and a.get("visibility") == "shared")
                    for a in actions
                )
                if is_all_shared:
                    visible.append(r)
        return visible

    def get_pending_for_pwa(self, draft_key: str, member_id: str, role: str, now: datetime) -> Optional[dict]:
        """按 source 或 request_id 查找当前用户有权确认的草稿。"""
        for d in self.pending_for_pwa(member_id, role, now):
            if d.get("source") == draft_key or d.get("request_id") == draft_key:
                return d
        return None

    def cancel_pending_for_pwa(self, draft_key: str, member_id: str, role: str, now: datetime) -> bool:
        target = self.get_pending_for_pwa(draft_key, member_id, role, now)
        if not target:
            return False
        with self.db.tx() as conn:
            conn.execute("UPDATE family_receipts SET status='cancelled', updated=? WHERE source=?",
                         (self.db.now_iso(), target["source"]))
            cur = conn.execute("DELETE FROM family_pending WHERE source=?", (target["source"],))
            return cur.rowcount > 0

    def consume(self, conn, actor: Actor, draft: dict, now: datetime):
        n = conn.execute(
            """DELETE FROM family_pending WHERE source=? AND household=? AND
               member=? AND account=? AND actions=? AND expires>?""",
            (
                draft["source"],
                actor.household,
                actor.member,
                actor.account,
                draft["actions"],
                now.isoformat(timespec="seconds"),
            ),
        ).rowcount
        if n != 1:
            raise ValueError("确认单已处理、被修改或已过期，请核对后重发。")

    def mark_stale(self, actor: Actor, draft: dict, now: datetime) -> None:
        """僵尸单自动作废：提交因版本冲突回滚后，在独立事务中移除陈旧单并标记 stale，防止卡死后续确认。"""
        with self.write(actor) as conn:
            conn.execute(
                "DELETE FROM family_pending WHERE source=? AND household=? AND member=?",
                (draft["source"], actor.household, actor.member),
            )
            self.status(conn, draft["source"], "stale")

    def revise(self, actor: Actor, source: str, draft: dict, actions, now: datetime):
        with self.write(actor) as conn:
            self.require_received(conn, actor, source)
            self.consume(conn, actor, draft, now)
            conn.execute(
                "INSERT INTO family_pending VALUES(?,?,?,?,?,?)",
                (
                    draft["source"],
                    actor.household,
                    actor.member,
                    actor.account,
                    json.dumps(actions, ensure_ascii=False),
                    draft["expires"],
                ),
            )
            self.status(conn, source, "followup", trace=draft["request_id"])

    def report(self, actor: Actor, now: datetime, days: int) -> str:
        since = (now.date() - timedelta(days=days - 1)).isoformat()
        with self.db.read() as conn:
            messages = conn.execute(
                """SELECT request_id,status,modality,transcription,action_count,
                          reply_status,substr(received,1,10) AS day
                   FROM family_receipts
                   WHERE household=? AND member=? AND received>=? AND status NOT IN ('stats','received')
                   ORDER BY rowid""",
                (actor.household, actor.member, since),
            ).fetchall()
            features = conn.execute(
                """SELECT feature, count(DISTINCT request_id) AS n
                   FROM family_features JOIN family_receipts USING(source)
                   WHERE household=? AND member=? AND received>=? GROUP BY feature ORDER BY n DESC,feature""",
                (actor.household, actor.member, since),
            ).fetchall()
        rows = [r for r in messages if r["status"] != "followup"]
        if not rows:
            return "当前时段还没有可统计的使用记录。"
        requests = {r["request_id"] for r in rows}
        active_days = len({r["day"] for r in rows})
        detail = "、".join(f"{r['feature']} {r['n']}" for r in features) or "暂无"
        voice = [r["transcription"] for r in messages if r["modality"] == "voice"]
        typed = {r["request_id"] for r in messages if r["modality"] == "text"}
        completed = {r["request_id"] for r in rows if r["status"] == "done" and r["action_count"]}
        followed = sum(r["status"] == "followup" and r["request_id"] in requests for r in messages)
        return (
            f"最近{days}天本人发起 {len(requests)} 次，生效动作 {sum(r['action_count'] for r in rows)} 项，"
            f"待确认 {sum(r['status']=='pending' for r in rows)} 次，"
            f"待核对 {sum(r['status'] in ('failed','legacy_started') for r in rows)} 次。\n"
            f"活跃 {active_days} 天。按涉及功能计次，{detail}。\n"
            f"结构化写入全程无文字输入 {len(completed - typed)}/{len(completed)}，确认或补充消息 {followed} 条。\n"
            f"语音 {len(voice)} 条，微信转写 {voice.count('weixin')}，"
            f"本地补转成功 {voice.count('local')}，补转失败 {voice.count('failed')}。"
            f"图片 {sum(r['modality']=='image' for r in rows)}，视频 {sum(r['modality']=='video' for r in rows)}。\n"
            f"回复状态未知 {sum(r['reply_status']=='unknown' for r in messages)} 次。"
        )

    def require_received(self, conn, actor: Actor, source: str):
        if not conn.execute(
            """SELECT 1 FROM family_receipts
               WHERE household=? AND member=? AND source=? AND status='received'""",
            (actor.household, actor.member, source),
        ).fetchone():
            raise ValueError("这条消息已被处理。")

    def external_report(self, actor: Actor, now: datetime, days: int) -> str:
        since = (now.date() - timedelta(days=days - 1)).isoformat()
        lines = [f"最近 {days} 天本机外部模型调用尝试和本家庭通知记录"]
        with self.db.read() as conn:
            for r in conn.execute(
                """SELECT channel,provider,task_name,status,count(*) n FROM ai_attempts
                   WHERE usage_day>=? AND channel IN ('cli','api')
                   GROUP BY channel,provider,task_name,status""",
                (since,),
            ):
                lines.append(f"{r['channel']} {r['provider']} {r['task_name']} {r['status']} × {r['n']}")
            for table, label in [("menu_push_attempts", "菜单通知"), ("menu_tts_attempts", "在线语音")]:
                cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
                if {"household_id", "status", "created_at"} <= cols:
                    for r in conn.execute(
                        f"""SELECT status,count(*) n FROM {table}
                            WHERE household_id=? AND created_at>=? GROUP BY status""",
                        (actor.household, since),
                    ):
                        lines.append(f"{label} {r['status']} × {r['n']}")
        return "\n".join(lines if len(lines) > 1 else lines + ["无记录。"])
