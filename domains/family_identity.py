"""V3.1 渠道操作者身份解析。支持 admin(我) 与 co_admin(妻子) 共用微信家庭协作入口，严格隔离私密数据。"""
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
    role: str = "member"

    @property
    def can_collaborate_family(self) -> bool:
        """admin（我）与 co_admin（妻子）均可使用共享厨房、学习清单与家庭公共账协作。"""
        return bool(self.owner or self.role in ("admin", "co_admin"))

    def message_id(self, mid: str) -> str:
        return digest(self.household, self.channel, self.account, mid)


class FamilyIdentity:
    """每个机器人实例服务一个家庭。支持 admin + co_admin 家庭协作、member 仅本人私账与共享摘要。"""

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
        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT role, age_group FROM members WHERE household_id=? AND id=?",
                (self.hid, member),
            ).fetchone()
            if not row or row["age_group"] == "child":
                return None
            role = row["role"]
            if owner and role != "admin":
                return None
            if not owner and role not in ("admin", "co_admin", "member"):
                return None
            actor = Actor(self.hid, member, self.channel, digest(instance, uid), owner, role=role)
            conn.execute(
                """INSERT OR IGNORE INTO family_accounts
                   (household_id,member_id,channel,account,owner,bound_at) VALUES (?,?,?,?,?,?)""",
                (self.hid, member, actor.channel, actor.account, int(owner), self.db.now_iso()),
            )
            return actor if self.valid(conn, actor) else None

    def _profile_allowed(self, conn, actor: Actor) -> bool:
        row = conn.execute(
            "SELECT role, age_group FROM members WHERE household_id=? AND id=?",
            (self.hid, actor.member),
        ).fetchone()
        return bool(
            row
            and row["age_group"] != "child"
            and (row["role"] == "admin" if actor.owner else row["role"] in ("member", "co_admin", "admin"))
        )

    def valid(self, conn, actor: Actor) -> bool:
        if actor.household != self.hid or actor.channel != self.channel or not self._profile_allowed(conn, actor):
            return False
        return bool(conn.execute(
            """SELECT 1 FROM family_accounts
               WHERE household_id=? AND member_id=? AND channel=? AND account=? AND owner=?""",
            (self.hid, actor.member, actor.channel, actor.account, int(actor.owner)),
        ).fetchone())

    def rebind_owner(self, new_owner_uid: str, instance: str) -> Actor:
        """CLI 换绑主人账号：解除旧主人绑定并原子切换到新的 (instance, uid)。"""
        uid = (new_owner_uid or "").strip()
        inst = (instance or "").strip()
        if not uid or not inst:
            raise ValueError("换绑主人需要提供非空的 new_owner_uid 与 instance")
        actor = Actor(self.hid, self.owner_id, self.channel, digest(inst, uid), True, role="admin")
        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._profile_allowed(conn, actor):
                raise ValueError(f"主人档案 {self.owner_id} 不存在或角色/年龄组非法，无法换绑")
            conn.execute(
                "DELETE FROM family_accounts WHERE household_id=? AND channel=? AND (owner=1 OR member_id=?)",
                (self.hid, self.channel, self.owner_id),
            )
            conn.execute(
                """INSERT INTO family_accounts(household_id,member_id,channel,account,owner,bound_at)
                   VALUES (?,?,?,?,1,?)""",
                (self.hid, self.owner_id, self.channel, actor.account, self.db.now_iso()),
            )
        return actor

    def migrate_instance(self, new_owner_uid: str, new_instance: str,
                         bindings: Optional[dict] = None) -> int:
        """CLI 迁移机器人实例（微信重扫 ilink_bot_id 变化或企微重建机器人后重建全家绑定）。"""
        uid = (new_owner_uid or "").strip()
        inst = (new_instance or "").strip()
        if not uid or not inst:
            raise ValueError("实例迁移需要提供有效的 owner_uid 与 new_instance")
        bind_map = dict(self.bindings if bindings is None else bindings)
        now = self.db.now_iso()
        migrated = 0
        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            owner_actor = Actor(self.hid, self.owner_id, self.channel, digest(inst, uid), True, role="admin")
            if not self._profile_allowed(conn, owner_actor):
                raise ValueError(f"主人档案 {self.owner_id} 不合法，已中止迁移")
            conn.execute(
                "DELETE FROM family_accounts WHERE household_id=? AND channel=?",
                (self.hid, self.channel),
            )
            conn.execute(
                """INSERT INTO family_accounts(household_id,member_id,channel,account,owner,bound_at)
                   VALUES (?,?,?,?,1,?)""",
                (self.hid, self.owner_id, self.channel, owner_actor.account, now),
            )
            migrated += 1
            for member_uid, member_id in bind_map.items():
                if not member_uid or not member_id or member_id == self.owner_id:
                    continue
                m_actor = Actor(self.hid, member_id, self.channel, digest(inst, str(member_uid)), False)
                if not self._profile_allowed(conn, m_actor):
                    continue
                conn.execute(
                    """INSERT OR REPLACE INTO family_accounts(household_id,member_id,channel,account,owner,bound_at)
                       VALUES (?,?,?,?,0,?)""",
                    (self.hid, member_id, self.channel, m_actor.account, now),
                )
                migrated += 1
        return migrated
