"""V3 的操作者从已验证的渠道账号解析。成员档案 ID 不充当登录凭证。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Optional

from storage import Database


def digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class Actor:
    household: str
    member: str
    channel: str
    account: str
    owner: bool

    def message_id(self, mid: str) -> str:
        return digest(self.household, self.channel, self.account, mid)


class FamilyIdentity:
    """每个机器人实例服务一个家庭。额外成员只能访问自己的流水与已共享摘要。"""

    def __init__(self, db: Database, hid: str, channel: str, cfg: dict):
        self.db, self.hid, self.channel = db, hid, channel
        self.owner_id = str(cfg.get("owner_member_id", "me")).strip()
        self.bindings = dict(cfg.get("bindings") or {})
        if not self.owner_id or channel not in ("weixin", "wecom"):
            raise ValueError("未指定有效的渠道和家庭主人档案")
        if self.owner_id in self.bindings.values() or len(set(self.bindings.values())) != len(self.bindings):
            raise ValueError("同一渠道不允许重复绑定成员")
        with db.tx() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS family_accounts(
                household_id TEXT NOT NULL, member_id TEXT NOT NULL, channel TEXT NOT NULL,
                account TEXT NOT NULL, owner INTEGER NOT NULL, bound_at TEXT NOT NULL,
                PRIMARY KEY (household_id,channel,account),
                UNIQUE (household_id,channel,member_id),
                FOREIGN KEY(household_id,member_id) REFERENCES members(household_id,id)
            )""")
            conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_family_primary
                ON family_accounts(household_id,channel) WHERE owner=1""")

    def resolve(self, uid: str, owner_uid: str, instance: str) -> Optional[Actor]:
        if not uid or not owner_uid or not instance:
            return None
        owner = uid == owner_uid
        member = self.owner_id if owner else self.bindings.get(uid)
        if not member:
            return None
        actor = Actor(self.hid, member, self.channel, digest(instance, uid), owner)
        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._profile_allowed(conn, actor):
                return None
            conn.execute("""INSERT OR IGNORE INTO family_accounts
                (household_id,member_id,channel,account,owner,bound_at) VALUES (?,?,?,?,?,?)""",
                (self.hid, member, actor.channel, actor.account, int(owner), self.db.now_iso()))
            return actor if self.valid(conn, actor) else None

    def _profile_allowed(self, conn, actor: Actor) -> bool:
        row = conn.execute("SELECT role,age_group FROM members WHERE household_id=? AND id=?",
                           (self.hid, actor.member)).fetchone()
        return bool(row and row["age_group"] != "child" and
                    (row["role"] == "admin" if actor.owner else row["role"] in ("member", "admin")))

    def valid(self, conn, actor: Actor) -> bool:
        if actor.household != self.hid or actor.channel != self.channel or not self._profile_allowed(conn, actor):
            return False
        return bool(conn.execute("""SELECT 1 FROM family_accounts
            WHERE household_id=? AND member_id=? AND channel=? AND account=? AND owner=?""",
            (self.hid, actor.member, actor.channel, actor.account, int(actor.owner))).fetchone())
