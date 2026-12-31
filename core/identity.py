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
    "member": ["ledger_mine", "ledger_shared"],
    "elder": ["elder"],
    "helper": ["shopping", "menu", "study"],
}

ALLOWED_HELPER_SCOPES = ("shopping", "menu", "study")

# 通用角色可配置模块定义（前端按此动态渲染，绝不写死具体人名）
ROLE_EDITABLE_SCOPES: Dict[str, List[Dict[str, str]]] = {
    "helper": [
        {"key": "shopping", "label": "超市买菜打勾"},
        {"key": "menu", "label": "今日菜单只读"},
        {"key": "study", "label": "学习清单勾选"},
    ],
    "co_admin": [
        {"key": "kitchen", "label": "菜与购（菜单/采购/库存）"},
        {"key": "study", "label": "学习清单"},
        {"key": "ledger_shared", "label": "家庭公共记录"},
        {"key": "ledger_mine", "label": "个人私密记录"},
    ],
    "member": [
        {"key": "ledger_mine", "label": "个人私密记录"},
        {"key": "ledger_shared", "label": "家庭公共记录"},
    ],
}

# 展开复合权限键（如 co_admin 的 kitchen 同步控制菜单/采购/库存）
_COMPOSITE_SCOPE_EXPANSION: Dict[str, List[str]] = {
    "kitchen": ["kitchen", "menu", "shopping", "inventory"],
}


def expand_role_scopes(role: str, requested: Sequence[str]) -> List[str]:
    """根据角色白名单安全归一化与展开模块权限，严格防止越权赋权。"""
    clean_role = str(role or "").strip()
    if clean_role == "admin":
        return list(ROLE_DEFAULT_SCOPES["admin"])
    if clean_role == "elder":
        return list(ROLE_DEFAULT_SCOPES["elder"])
    editable = ROLE_EDITABLE_SCOPES.get(clean_role)
    if not editable:
        return []
    allowed_keys = {item["key"] for item in editable}
    allowed_full = set(ROLE_DEFAULT_SCOPES.get(clean_role, []))
    out: List[str] = []
    # co_admin 始终保留首页总览与老人做法查看基础能力
    if clean_role == "co_admin":
        out.extend(["home", "elder"])
    for raw in requested:
        key = str(raw or "").strip()
        if key in allowed_keys:
            for exp in _COMPOSITE_SCOPE_EXPANSION.get(key, [key]):
                if exp in allowed_full or exp in allowed_keys:
                    out.append(exp)
        elif key in allowed_full:
            out.append(key)
    return list(dict.fromkeys(out))

_IDENTITY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS device_sessions (
    session_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL DEFAULT '',
    household_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    role TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    device_label TEXT NOT NULL DEFAULT '',
    user_agent_hint TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT NOT NULL DEFAULT '',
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
    session_ttl_days INTEGER NOT NULL DEFAULT 0,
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

CREATE TABLE IF NOT EXISTS member_module_scopes (
    household_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (household_id, member_id)
);

CREATE INDEX IF NOT EXISTS idx_dev_sess_hid ON device_sessions(household_id, revoked_at);
CREATE INDEX IF NOT EXISTS idx_audit_hid_time ON security_audit_logs(household_id, created_at);
"""


def _hash_secret(raw: str) -> str:
    return hashlib.sha256(str(raw).encode("utf-8")).hexdigest()


def parse_device_ua(user_agent: str, *, is_internal: bool = False) -> str:
    """将 HTTP User-Agent 解析为一眼看懂的设备与浏览器短名（如 macOS · Chrome（本机） / iPhone · Safari）。"""
    ua = (user_agent or "").strip()
    low = ua.lower()
    if "ipad" in low:
        os_name = "iPad"
    elif "iphone" in low:
        os_name = "iPhone"
    elif "harmonyos" in low or "huawei" in low:
        os_name = "华为手机"
    elif "android" in low:
        os_name = "安卓手机"
    elif "mac os x" in low or "macintosh" in low:
        os_name = "macOS"
    elif "windows" in low:
        os_name = "Windows"
    elif "linux" in low:
        os_name = "Linux"
    else:
        os_name = "浏览器"

    if "micromessenger" in low:
        browser = "微信内置"
    elif "edg/" in low or "edga/" in low or "edgios/" in low:
        browser = "Edge"
    elif "crios/" in low or ("chrome/" in low and "edg" not in low):
        browser = "Chrome"
    elif "firefox/" in low or "fxios/" in low:
        browser = "Firefox"
    elif "safari/" in low and "chrome" not in low:
        browser = "Safari"
    elif "python-urllib" in low or "curl/" in low:
        browser = "客户端"
    else:
        browser = "Web"

    suffix = "（本机内网）" if is_internal and os_name in ("macOS", "Windows", "Linux") else ""
    return f"{os_name} · {browser}{suffix}"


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
            if "user_agent_hint" not in cols:
                conn.execute("ALTER TABLE device_sessions ADD COLUMN user_agent_hint TEXT NOT NULL DEFAULT ''")
            if "last_seen_at" not in cols:
                conn.execute("ALTER TABLE device_sessions ADD COLUMN last_seen_at TEXT NOT NULL DEFAULT ''")
            t_cols = {r["name"] for r in conn.execute("PRAGMA table_info(magic_tickets)").fetchall()}
            if "session_ttl_days" not in t_cols:
                conn.execute("ALTER TABLE magic_tickets ADD COLUMN session_ttl_days INTEGER NOT NULL DEFAULT 0")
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

    def get_member_scopes(
        self,
        member_id: str,
        role: str,
        *,
        household_id: Optional[str] = None,
    ) -> List[str]:
        """获取指定成员当前生效的模块权限：优先读成员独立配置，helper 无独立配置时兼容回退全局帮手策略。"""
        hid = household_id or self.household_id
        mid = str(member_id or "").strip()
        clean_role = str(role or "").strip()
        if clean_role == "admin":
            return list(ROLE_DEFAULT_SCOPES["admin"])
        if clean_role == "elder":
            return list(ROLE_DEFAULT_SCOPES["elder"])
        if clean_role not in ROLE_EDITABLE_SCOPES:
            return []
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT scopes_json FROM member_module_scopes WHERE household_id = ? AND member_id = ?",
                (hid, mid),
            ).fetchone()
        if row:
            try:
                return expand_role_scopes(clean_role, json.loads(row["scopes_json"] or "[]"))
            except Exception:
                pass
        if clean_role == "helper":
            return self.get_helper_scopes(hid)
        return list(ROLE_DEFAULT_SCOPES.get(clean_role, []))

    def set_member_scopes(
        self,
        member_id: str,
        role: str,
        scopes: Sequence[str],
        *,
        household_id: Optional[str] = None,
    ) -> List[str]:
        """按成员粒度实时更新模块权限并立即同步到该成员名下全部活跃设备会话。"""
        hid = household_id or self.household_id
        mid = str(member_id or "").strip()
        clean_role = str(role or "").strip()
        if clean_role == "admin":
            return list(ROLE_DEFAULT_SCOPES["admin"])
        if clean_role not in ROLE_EDITABLE_SCOPES:
            raise ValueError("当前成员角色不支持自定义模块权限")
        final_scopes = expand_role_scopes(clean_role, scopes)
        now_iso = datetime.now().isoformat(timespec="seconds")
        scopes_json = json.dumps(final_scopes, ensure_ascii=False)
        with self.db.tx() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO member_module_scopes(household_id, member_id, scopes_json, updated_at)
                   VALUES (?, ?, ?, ?)""",
                (hid, mid, scopes_json, now_iso),
            )
            # 严格限定仅同步到 role 一致的活跃设备会话，严防角色变更后旧会话跨角色提权
            conn.execute(
                """UPDATE device_sessions SET scopes_json = ?
                   WHERE household_id = ? AND member_id = ? AND role = ? AND revoked_at = ''""",
                (scopes_json, hid, mid, clean_role),
            )
        return final_scopes

    def revoke_mismatched_role_sessions(
        self,
        member_id: str,
        current_role: str,
        *,
        household_id: Optional[str] = None,
    ) -> int:
        """成员角色发生变更时，秒级吊销该成员名下与新角色不匹配的旧会话并清理旧自定义权限，防止跨角色提权。"""
        hid = household_id or self.household_id
        mid = str(member_id or "").strip()
        role_now = str(current_role or "").strip()
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self.db.tx() as conn:
            conn.execute(
                "DELETE FROM member_module_scopes WHERE household_id = ? AND member_id = ?",
                (hid, mid),
            )
            cur = conn.execute(
                """UPDATE device_sessions SET revoked_at = ?
                   WHERE household_id = ? AND member_id = ? AND role != ? AND revoked_at = ''""",
                (now_iso, hid, mid, role_now),
            )
            return int(cur.rowcount or 0)

    def set_helper_scopes(self, scopes: Sequence[str], *, household_id: Optional[str] = None) -> List[str]:
        """管理员动态调整帮手细粒度模块开关（shopping/menu/study），并实时同步到所有未吊销帮手会话（兼容旧接口）。"""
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
            # 同步更新已有 helper 成员的 member_module_scopes 记录，避免旧接口调用后被旧独立记录覆盖
            conn.execute(
                """UPDATE member_module_scopes SET scopes_json = ?, updated_at = ?
                   WHERE household_id = ? AND member_id IN (
                       SELECT id FROM members WHERE household_id = ? AND role = 'helper'
                   )""",
                (scopes_json, now_iso, hid, hid),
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
        session_ttl_days: int = 0,
        household_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """签发一次性 60 秒 Magic Ticket（数据库仅存 SHA-256 哈希，绝不落盘明文票据）。"""
        hid = household_id or self.household_id
        clean_role = role if role in ROLE_DEFAULT_SCOPES else "elder"
        if scopes is not None:
            final_scopes = expand_role_scopes(clean_role, scopes)
        else:
            final_scopes = self.get_member_scopes(str(member_id), clean_role, household_id=hid)

        raw_ticket = secrets.token_urlsafe(32)
        t_hash = _hash_secret(raw_ticket)
        now = datetime.now()
        expires = now + timedelta(seconds=max(10, int(ticket_ttl_seconds)))
        ttl_days = max(0, min(90, int(session_ttl_days or 0)))

        with self.db.tx() as conn:
            conn.execute(
                """INSERT INTO magic_tickets(
                   ticket_hash, household_id, member_id, role, scopes_json,
                   device_label, session_ttl_days, expires_at, used_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?)""",
                (
                    t_hash,
                    hid,
                    str(member_id),
                    clean_role,
                    json.dumps(final_scopes, ensure_ascii=False),
                    str(device_label or "")[:64],
                    ttl_days,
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

    def peek_magic_ticket(self, raw_ticket: str) -> Optional[Dict[str, Any]]:
        """只读校验一次性票据是否仍有效（用于 GET 确认页展示，绝不消费票据，彻底防微信复制/预抓取误烧）。"""
        if not raw_ticket or len(raw_ticket) < 16:
            return None
        t_hash = _hash_secret(raw_ticket.strip())
        now = datetime.now()
        now_iso = now.isoformat(timespec="seconds")
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM magic_tickets WHERE ticket_hash = ? AND household_id = ?",
                (t_hash, self.household_id),
            ).fetchone()
        if not row or row["used_at"] or str(row["expires_at"]) < now_iso:
            return None
        try:
            rem_s = max(1, int((datetime.fromisoformat(str(row["expires_at"])) - now).total_seconds()))
        except Exception:
            rem_s = 30
        return {
            "member_id": str(row["member_id"]),
            "role": str(row["role"]),
            "device_label": str(row["device_label"] or ""),
            "expires_at": str(row["expires_at"]),
            "remaining_seconds": rem_s,
            "session_ttl_days": int(row["session_ttl_days"] or 0),
        }

    def redeem_magic_ticket(
        self,
        raw_ticket: str,
        *,
        device_label_override: str = "",
        user_agent_hint: str = "",
    ) -> Optional[SessionPrincipal]:
        """原子消费一次性 Magic Ticket 并签发长期设备会话（admin/co_admin/elder 30天，helper 默认7天可自选）。"""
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
            custom_days = int(row["session_ttl_days"] or 0)
            ttl_days = custom_days if custom_days > 0 else (7 if role == "helper" else 30)
            sess_expires = (now + timedelta(days=ttl_days)).isoformat(timespec="seconds")
            session_id = secrets.token_urlsafe(32)
            device_id = "dev_" + secrets.token_hex(8)
            base_label = (device_label_override or row["device_label"] or "").strip()
            ua_hint = (user_agent_hint or "").strip()[:64]
            if base_label and ua_hint and ua_hint not in base_label:
                label = f"{base_label} · {ua_hint}"[:64]
            elif base_label:
                label = base_label[:64]
            elif ua_hint:
                label = f"{row['member_id']} · {ua_hint}"[:64]
            else:
                label = f"{row['member_id']} 的设备"[:64]
            scopes_list = json.loads(row["scopes_json"] or "[]")
            if role in ROLE_EDITABLE_SCOPES:
                m_pol = conn.execute(
                    "SELECT scopes_json FROM member_module_scopes WHERE household_id = ? AND member_id = ?",
                    (row["household_id"], row["member_id"]),
                ).fetchone()
                if m_pol:
                    scopes_list = expand_role_scopes(role, json.loads(m_pol["scopes_json"] or "[]"))
                elif role == "helper":
                    pol = conn.execute(
                        "SELECT scopes_json FROM household_helper_policy WHERE household_id = ?",
                        (row["household_id"],),
                    ).fetchone()
                    if pol:
                        scopes_list = [s for s in json.loads(pol["scopes_json"]) if s in ALLOWED_HELPER_SCOPES]

            conn.execute(
                """INSERT INTO device_sessions(
                   session_id, device_id, household_id, member_id, role, scopes_json,
                   device_label, user_agent_hint, last_seen_at, expires_at, revoked_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)""",
                (
                    session_id,
                    device_id,
                    row["household_id"],
                    row["member_id"],
                    role,
                    json.dumps(scopes_list, ensure_ascii=False),
                    label,
                    ua_hint,
                    now_iso,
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

    def revoke_member_sessions(self, member_id: str, *, household_id: Optional[str] = None) -> int:
        """移除成员时一并秒级吊销该成员名下全部活跃设备会话。"""
        hid = household_id or self.household_id
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self.db.tx() as conn:
            cur = conn.execute(
                """UPDATE device_sessions SET revoked_at = ?
                   WHERE household_id = ? AND member_id = ? AND revoked_at = ''""",
                (now_iso, hid, str(member_id).strip()),
            )
            return int(cur.rowcount or 0)

    def rename_session(self, device_id: str, new_label: str, *, household_id: Optional[str] = None) -> bool:
        """允许管理员修改已授权设备备注名（如“Mac mini 书房”“妈妈的红米”）。"""
        hid = household_id or self.household_id
        did = str(device_id or "").strip()
        label = str(new_label or "").strip()[:64]
        if not did or not label:
            return False
        with self.db.tx() as conn:
            cur = conn.execute(
                """UPDATE device_sessions SET device_label = ?
                   WHERE device_id = ? AND household_id = ?""",
                (label, did, hid),
            )
            return cur.rowcount > 0

    def touch_session(self, device_id: str, *, household_id: Optional[str] = None) -> None:
        hid = household_id or self.household_id
        now_iso = datetime.now().isoformat(timespec="seconds")
        try:
            with self.db.tx() as conn:
                conn.execute(
                    "UPDATE device_sessions SET last_seen_at = ? WHERE device_id = ? AND household_id = ?",
                    (now_iso, device_id, hid),
                )
        except Exception:
            pass

    def list_sessions(
        self,
        *,
        household_id: Optional[str] = None,
        current_device_id: str = "",
    ) -> List[Dict[str, Any]]:
        """返回设备会话列表（绝不暴露活跃 session_id 凭证，仅暴露非敏感 device_id 与当前设备标记）。"""
        hid = household_id or self.household_id
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self.db.read() as conn:
            rows = conn.execute(
                """SELECT device_id, household_id, member_id, role, scopes_json,
                          device_label, user_agent_hint, last_seen_at, expires_at, revoked_at, created_at
                   FROM device_sessions
                   WHERE household_id = ?
                   ORDER BY CASE WHEN revoked_at = '' THEN 0 ELSE 1 END ASC,
                            COALESCE(NULLIF(last_seen_at, ''), created_at) DESC,
                            created_at DESC
                   LIMIT 200""",
                (hid,),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            active = (not r["revoked_at"]) and (str(r["expires_at"]) >= now_iso)
            did = str(r["device_id"])
            out.append({
                "device_id": did,
                "member_id": str(r["member_id"]),
                "role": str(r["role"]),
                "scopes": json.loads(r["scopes_json"] or "[]"),
                "device_label": str(r["device_label"] or ""),
                "user_agent_hint": str(r["user_agent_hint"] or ""),
                "last_seen_at": str(r["last_seen_at"] or r["created_at"] or ""),
                "expires_at": str(r["expires_at"]),
                "revoked_at": str(r["revoked_at"]),
                "created_at": str(r["created_at"]),
                "active": active,
                "is_current": bool(current_device_id and did == current_device_id),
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
