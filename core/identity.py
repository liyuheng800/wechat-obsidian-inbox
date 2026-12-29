"""V3.1 统一身份认证、一次性 Magic Ticket、设备会话 Cookie 与安全审计层。"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Set

from storage.db import Database

ROLE_DEFAULT_SCOPES: Dict[str, List[str]] = {
    "admin": [
        "home", "kitchen", "menu", "shopping", "inventory",
        "ledger_mine", "ledger_shared", "study", "elder", "admin", "ops",
    ],
    "co_admin": [
        "home", "kitchen", "menu", "shopping", "inventory",
        "ledger_mine", "ledger_shared", "study", "elder",
    ],
    "elder": ["elder"],
    "helper": ["shopping", "menu", "study"],
}

ALLOWED_HELPER_SCOPES = ("shopping", "menu", "study")

_IDENTITY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS device_sessions (
    session_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL DEFAULT '',
    household_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    role TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    device_label TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL,
    revoked_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS magic_tickets (
    ticket_hash TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    role TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    device_label TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL,
    used_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS security_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT NOT NULL,
    actor_member TEXT NOT NULL,
    role TEXT NOT NULL,
    channel TEXT NOT NULL,
    trace_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    status_code INTEGER NOT NULL DEFAULT 200,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS household_helper_policy (
    household_id TEXT PRIMARY KEY,
    scopes_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dev_sess_hid ON device_sessions(household_id, revoked_at);
CREATE INDEX IF NOT EXISTS idx_audit_hid_time ON security_audit_logs(household_id, created_at);
"""


def _hash_secret(raw: str) -> str:
    return hashlib.sha256(str(raw).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SessionPrincipal:
    session_id: str
    device_id: str
    household_id: str
    member_id: str
    role: str
    scopes: Set[str]
    device_label: str
    expires_at: str

    def has_scope(self, scope: str) -> bool:
        return self.role == "admin" or scope in self.scopes


class SessionManager:
    """管理 Magic Ticket 签发兑换、HttpOnly 设备会话 Cookie 校验、管理员秒级吊销与审计日志。"""

    def __init__(self, db: Database, household_id: str = "home_default"):
        self.db = db
        self.household_id = household_id
        with db.tx() as conn:
            conn.executescript(_IDENTITY_SCHEMA_SQL)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(device_sessions)").fetchall()}
            if "device_id" not in cols:
                conn.execute("ALTER TABLE device_sessions ADD COLUMN device_id TEXT NOT NULL DEFAULT ''")
            # 为历史记录回填非敏感 device_id（基于 session_id 单向哈希截断，绝不泄漏原凭证）
            for r in conn.execute("SELECT session_id FROM device_sessions WHERE device_id = ''").fetchall():
                dev_id = "dev_" + _hash_secret(str(r["session_id"]))[:16]
                conn.execute("UPDATE device_sessions SET device_id = ? WHERE session_id = ?", (dev_id, r["session_id"]))

    def get_helper_scopes(self, household_id: Optional[str] = None) -> List[str]:
        hid = household_id or self.household_id
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT scopes_json FROM household_helper_policy WHERE household_id = ?",
                (hid,),
            ).fetchone()
        if not row:
            return list(ROLE_DEFAULT_SCOPES["helper"])
        try:
            raw = json.loads(row["scopes_json"])
            return [s for s in raw if s in ALLOWED_HELPER_SCOPES]
        except Exception:
            return list(ROLE_DEFAULT_SCOPES["helper"])

    def set_helper_scopes(self, scopes: Sequence[str], *, household_id: Optional[str] = None) -> List[str]:
        """管理员动态调整帮手细粒度模块开关（shopping/menu/study），并实时同步到所有未吊销帮手会话。"""
        hid = household_id or self.household_id
        clean = [s for s in dict.fromkeys(str(x).strip() for x in scopes) if s in ALLOWED_HELPER_SCOPES]
        now_iso = datetime.now().isoformat(timespec="seconds")
        scopes_json = json.dumps(clean, ensure_ascii=False)
        with self.db.tx() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO household_helper_policy(household_id, scopes_json, updated_at)
                   VALUES (?, ?, ?)""",
                (hid, scopes_json, now_iso),
            )
            conn.execute(
                """UPDATE device_sessions SET scopes_json = ?
                   WHERE household_id = ? AND role = 'helper' AND revoked_at = ''""",
                (scopes_json, hid),
            )
        return clean

    def issue_magic_ticket(
        self,
        member_id: str,
        role: str,
        *,
        device_label: str = "",
        scopes: Optional[Sequence[str]] = None,
        ticket_ttl_seconds: int = 60,
        household_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """签发一次性 60 秒 Magic Ticket（数据库仅存 SHA-256 哈希，绝不落盘明文票据）。"""
        hid = household_id or self.household_id
        clean_role = role if role in ROLE_DEFAULT_SCOPES else "elder"
        if scopes is not None:
            if clean_role == "helper":
                final_scopes = [s for s in scopes if s in ALLOWED_HELPER_SCOPES]
            else:
                allowed = set(ROLE_DEFAULT_SCOPES[clean_role])
                final_scopes = [s for s in scopes if s in allowed]
        elif clean_role == "helper":
            final_scopes = self.get_helper_scopes(hid)
        else:
            final_scopes = list(ROLE_DEFAULT_SCOPES[clean_role])

        raw_ticket = secrets.token_urlsafe(32)
        t_hash = _hash_secret(raw_ticket)
        now = datetime.now()
        expires = now + timedelta(seconds=max(10, int(ticket_ttl_seconds)))

        with self.db.tx() as conn:
            conn.execute(
                """INSERT INTO magic_tickets(
                   ticket_hash, household_id, member_id, role, scopes_json,
                   device_label, expires_at, used_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)""",
                (
                    t_hash,
                    hid,
                    str(member_id),
                    clean_role,
                    json.dumps(final_scopes, ensure_ascii=False),
                    str(device_label or f"{member_id} 的设备")[:64],
                    expires.isoformat(timespec="seconds"),
                    now.isoformat(timespec="seconds"),
                ),
            )
        return {
            "ticket": raw_ticket,
            "member_id": str(member_id),
            "role": clean_role,
            "scopes": final_scopes,
            "expires_at": expires.isoformat(timespec="seconds"),
        }

    def redeem_magic_ticket(
        self,
        raw_ticket: str,
        *,
        device_label_override: str = "",
    ) -> Optional[SessionPrincipal]:
        """原子消费一次性 Magic Ticket 并签发长期设备会话（admin/co_admin/elder 30天，helper 7天）。"""
        if not raw_ticket or len(raw_ticket) < 16:
            return None
        t_hash = _hash_secret(raw_ticket.strip())
        now = datetime.now()
        now_iso = now.isoformat(timespec="seconds")

        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM magic_tickets WHERE ticket_hash = ? AND household_id = ?",
                (t_hash, self.household_id),
            ).fetchone()
            if not row:
                return None
            if row["used_at"]:
                return None
            if str(row["expires_at"]) < now_iso:
                return None
            # 原子标记票据已使用，彻底防止重放攻击
            cur = conn.execute(
                "UPDATE magic_tickets SET used_at = ? WHERE ticket_hash = ? AND household_id = ? AND used_at = ''",
                (now_iso, t_hash, self.household_id),
            )
            if cur.rowcount != 1:
                return None

            role = str(row["role"])
            ttl_days = 7 if role == "helper" else 30
            sess_expires = (now + timedelta(days=ttl_days)).isoformat(timespec="seconds")
            session_id = secrets.token_urlsafe(32)
            device_id = "dev_" + secrets.token_hex(8)
            label = (device_label_override or row["device_label"] or f"{row['member_id']} 的设备")[:64]
            scopes_list = json.loads(row["scopes_json"] or "[]")
            if role == "helper":
                pol = conn.execute(
                    "SELECT scopes_json FROM household_helper_policy WHERE household_id = ?",
                    (row["household_id"],),
                ).fetchone()
                if pol:
                    scopes_list = [s for s in json.loads(pol["scopes_json"]) if s in ALLOWED_HELPER_SCOPES]

            conn.execute(
                """INSERT INTO device_sessions(
                   session_id, device_id, household_id, member_id, role, scopes_json,
                   device_label, expires_at, revoked_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?)""",
                (
                    session_id,
                    device_id,
                    row["household_id"],
                    row["member_id"],
                    role,
                    json.dumps(scopes_list, ensure_ascii=False),
                    label,
                    sess_expires,
                    now_iso,
                ),
            )
            return SessionPrincipal(
                session_id=session_id,
                device_id=device_id,
                household_id=str(row["household_id"]),
                member_id=str(row["member_id"]),
                role=role,
                scopes=set(scopes_list),
                device_label=label,
                expires_at=sess_expires,
            )

    def authenticate_session(self, session_id: str) -> Optional[SessionPrincipal]:
        """校验设备会话 Cookie：必须存在、属于当前家庭、未吊销且未过期。"""
        if not session_id or len(session_id) < 16:
            return None
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM device_sessions WHERE session_id = ? AND household_id = ?",
                (session_id.strip(), self.household_id),
            ).fetchone()
        if not row:
            return None
        if row["revoked_at"] or str(row["expires_at"]) < now_iso:
            return None
        if not hmac.compare_digest(str(row["session_id"]), session_id.strip()):
            return None
        role = str(row["role"])
        scopes = set(json.loads(row["scopes_json"] or "[]"))
        return SessionPrincipal(
            session_id=str(row["session_id"]),
            device_id=str(row["device_id"] or ""),
            household_id=str(row["household_id"]),
            member_id=str(row["member_id"]),
            role=role,
            scopes=scopes,
            device_label=str(row["device_label"] or ""),
            expires_at=str(row["expires_at"]),
        )

    def revoke_session(self, device_or_session_id: str, *, household_id: Optional[str] = None) -> bool:
        """管理员一键秒级吊销指定设备会话（支持传非敏感 device_id 或兼容传 session_id）。"""
        hid = household_id or self.household_id
        now_iso = datetime.now().isoformat(timespec="seconds")
        key = str(device_or_session_id or "").strip()
        if not key:
            return False
        with self.db.tx() as conn:
            cur = conn.execute(
                """UPDATE device_sessions SET revoked_at = ?
                   WHERE (device_id = ? OR session_id = ?) AND household_id = ? AND revoked_at = ''""",
                (now_iso, key, key, hid),
            )
            return cur.rowcount > 0

    def list_sessions(self, *, household_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """返回设备会话列表（绝不暴露活跃 session_id 凭证，仅暴露非敏感 device_id 用于展示与吊销）。"""
        hid = household_id or self.household_id
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self.db.read() as conn:
            rows = conn.execute(
                """SELECT device_id, household_id, member_id, role, scopes_json,
                          device_label, expires_at, revoked_at, created_at
                   FROM device_sessions
                   WHERE household_id = ?
                   ORDER BY created_at DESC LIMIT 50""",
                (hid,),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            active = (not r["revoked_at"]) and (str(r["expires_at"]) >= now_iso)
            out.append({
                "device_id": str(r["device_id"]),
                "member_id": str(r["member_id"]),
                "role": str(r["role"]),
                "scopes": json.loads(r["scopes_json"] or "[]"),
                "device_label": str(r["device_label"] or ""),
                "expires_at": str(r["expires_at"]),
                "revoked_at": str(r["revoked_at"]),
                "created_at": str(r["created_at"]),
                "active": active,
            })
        return out

    def log_audit(
        self,
        actor_member: str,
        role: str,
        channel: str,
        action: str,
        status_code: int = 200,
        *,
        trace_id: str = "",
        detail: str = "",
        household_id: Optional[str] = None,
    ) -> None:
        hid = household_id or self.household_id
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self.db.tx() as conn:
            conn.execute(
                """INSERT INTO security_audit_logs(
                   household_id, actor_member, role, channel, trace_id, action, status_code, detail, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (hid, str(actor_member), str(role), str(channel), str(trace_id), str(action),
                 int(status_code), str(detail)[:300], now_iso),
            )

    def list_audit_logs(self, *, household_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        hid = household_id or self.household_id
        with self.db.read() as conn:
            rows = conn.execute(
                """SELECT * FROM security_audit_logs
                   WHERE household_id = ?
                   ORDER BY id DESC LIMIT ?""",
                (hid, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]
