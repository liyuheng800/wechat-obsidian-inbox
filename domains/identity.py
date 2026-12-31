from __future__ import annotations

import json
import re
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from storage.db import Database

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_CN = {
    "mon": "周一",
    "tue": "周二",
    "wed": "周三",
    "thu": "周四",
    "fri": "周五",
    "sat": "周六",
    "sun": "周日",
}
CN_TO_WEEKDAY = {
    "周一": "mon", "星期一": "mon", "礼拜一": "mon", "mon": "mon",
    "周二": "tue", "星期二": "tue", "礼拜二": "tue", "tue": "tue",
    "周三": "wed", "星期三": "wed", "礼拜三": "wed", "wed": "wed",
    "周四": "thu", "星期四": "thu", "礼拜四": "thu", "thu": "thu",
    "周五": "fri", "星期五": "fri", "礼拜五": "fri", "fri": "fri",
    "周六": "sat", "星期六": "sat", "礼拜六": "sat", "sat": "sat",
    "周日": "sun", "周天": "sun", "星期日": "sun", "星期天": "sun", "礼拜天": "sun", "sun": "sun",
}

MEAL_TYPES = ("breakfast", "lunch", "dinner")
MEAL_CN = {
    "breakfast": "早餐",
    "lunch": "午餐",
    "dinner": "晚餐",
}
CN_TO_MEAL = {
    "早": "breakfast", "早餐": "breakfast", "早饭": "breakfast", "breakfast": "breakfast",
    "中": "lunch", "午": "lunch", "午餐": "lunch", "午饭": "lunch", "中餐": "lunch", "中饭": "lunch", "lunch": "lunch",
    "晚": "dinner", "晚餐": "dinner", "晚饭": "dinner", "dinner": "dinner",
}


def extract_allergies_from_notes(notes: str) -> Tuple[Optional[List[str]], str]:
    """
    分句解析饮食备注中的显式过敏原设置（修复空格截断、前缀污染与局部无过敏误清空）：
    - 支持 '过敏:花生 芒果' / '过敏：花生,芒果' / '禁食:海鲜、坚果'
    - 支持 '孩子对花生过敏' / '宝宝对牛奶和鸡蛋过敏'
    - 支持 '海鲜无过敏，花生过敏'（不因前半句“海鲜无过敏”清空后半句“花生过敏”）
    - 仅当整段备注表达清空且无任何正向过敏原时返回 ([], 原备注)
    - 未提及过敏时返回 (None, 原备注)，调用方保留已有 allergies
    """
    s = (notes or "").strip()
    if not s:
        return None, s

    found: List[str] = []
    saw_clear = False
    # 先按句号/分号/换行分大句，避免把 “过敏:花生,芒果” 的逗号误拆断
    for sentence in [c.strip() for c in re.split(r"[。；;\n]+", s) if c.strip()]:
        m_colon = re.search(r"(?:过敏原?|禁食|忌食)[：:]\s*(.+)$", sentence)
        if m_colon:
            raw_part = m_colon.group(1).strip()
            for tok in re.split(r"[,，、/\s和与及]+", raw_part):
                tok = tok.strip().rstrip("类")
                if tok and tok not in ("无", "没有", "不"):
                    found.append(tok)
            continue

        for clause in [c.strip() for c in re.split(r"[，,]+", sentence) if c.strip()]:
            if re.fullmatch(r"(?:无过敏|没有过敏|不过敏|清空过敏|取消过敏|暂无过敏)", clause):
                saw_clear = True
                continue
            if re.search(r"(?:无过敏|不过敏|没有过敏)", clause):
                continue

            m2 = re.search(r"(?:(?:孩子|宝宝|小孩|老人|我|他|她)?对)?([\u4e00-\u9fa5、和与及/\s]{1,20}?)过敏", clause)
            if m2:
                raw_part = m2.group(1).strip()
                raw_part = re.sub(r"^(?:孩子|宝宝|小孩|小朋友|老人|奶奶|爷爷|我|妻子|老婆|他|她)对?", "", raw_part)
                raw_part = re.sub(r"^对", "", raw_part).strip()
                for tok in re.split(r"[,，、/\s和与及]+", raw_part):
                    tok = tok.strip().rstrip("类")
                    if tok and tok not in ("无", "没有", "不", "食物", "任何"):
                        found.append(tok)

    if found:
        return list(dict.fromkeys(found)), s
    if saw_clear:
        return [], s
    return None, s


@dataclass
class MemberProfile:
    id: str
    household_id: str
    display_name: str
    age_group: str  # "adult" | "elder" | "child"
    role: str       # "admin" | "member" | "profile_only"
    child_age_years: Optional[int] = None
    weixin_uid: str = ""
    wxpusher_uid: str = ""
    dietary_notes: str = ""
    allergies: List[str] = field(default_factory=list)
    avoid_spicy: bool = False
    prefer_soft: bool = False

    def to_dietary_json(self) -> str:
        return json.dumps(
            {
                "dietary_notes": self.dietary_notes,
                "allergies": self.allergies,
                "avoid_spicy": self.avoid_spicy,
                "prefer_soft": self.prefer_soft,
            },
            ensure_ascii=False,
        )

    @classmethod
    def from_row(cls, row: Any) -> "MemberProfile":
        prefs = {}
        try:
            prefs = json.loads(row["dietary_prefs"] or "{}")
        except Exception:
            prefs = {}
        age_group = row["age_group"] or "adult"
        notes = prefs.get("dietary_notes", "")
        avoid_spicy = bool(
            prefs.get("avoid_spicy", age_group == "child" or "不吃辣" in notes or "免辣" in notes)
        )
        prefer_soft = bool(
            prefs.get("prefer_soft", age_group in ("elder", "child") or "软烂" in notes)
        )
        return cls(
            id=row["id"],
            household_id=row["household_id"],
            display_name=row["display_name"],
            age_group=age_group,
            role=row["role"],
            child_age_years=row["child_age_years"],
            weixin_uid=row["weixin_uid"] or "",
            wxpusher_uid=row["wxpusher_uid"] or "",
            dietary_notes=notes,
            allergies=list(prefs.get("allergies") or []),
            avoid_spicy=avoid_spicy,
            prefer_soft=prefer_soft,
        )


@dataclass
class ResolvedMealSlot:
    meal_date: str          # YYYY-MM-DD
    weekday_key: str        # mon..sun
    weekday_cn: str         # 周一..周日
    meal_type: str          # breakfast | lunch | dinner
    meal_cn: str            # 早餐 | 午餐 | 晚餐
    enabled: bool
    diners: List[MemberProfile]
    spec: str
    is_override: bool = False
    override_note: str = ""

    @property
    def has_child(self) -> bool:
        return any(m.age_group == "child" for m in self.diners)

    @property
    def has_young_child(self) -> bool:
        return any(
            m.age_group == "child" and (m.child_age_years is None or m.child_age_years <= 6)
            for m in self.diners
        )

    @property
    def needs_no_spicy(self) -> bool:
        return any(m.age_group == "child" or m.avoid_spicy for m in self.diners)

    @property
    def has_elder(self) -> bool:
        return any(m.age_group == "elder" or m.prefer_soft for m in self.diners)

    @property
    def has_adult(self) -> bool:
        return any(m.age_group == "adult" for m in self.diners)

    @property
    def diner_names(self) -> List[str]:
        return [m.display_name for m in self.diners]


def infer_meal_spec(meal_type: str, diners: Sequence[MemberProfile]) -> str:
    if not diners:
        return "不在家用餐（跳过排菜）"
    n = len(diners)
    has_kid = any(d.age_group == "child" for d in diners)
    has_elder = any(d.age_group == "elder" for d in diners)
    if meal_type == "breakfast":
        if has_kid or has_elder:
            return "营养易消化早餐（粥/软面/鸡蛋牛奶+主食）"
        return "快手营养早餐（蛋奶+主食+果蔬）"
    if n == 1:
        return "1人简餐（1道荤素合炒或一锅烩汤面/焖饭）"
    if n == 2:
        if has_kid and has_elder:
            return "1荤1素（老幼软烂清淡，或一锅烩营养餐）"
        return "1荤1素（家常快手）"
    if n <= 4:
        suffix = "（支持儿童免辣/老人软烂同源分盛）" if (has_kid or has_elder) else ""
        return f"2荤1素1汤{suffix}"
    return "3荤2素1汤（家庭聚餐标准）"


class IdentityService:
    """家庭租户、成员画像（成年人/老人/儿童）、角色权限与三层可调三餐出席排班服务。"""

    def __init__(
        self,
        db: Database,
        household_cfg: Optional[Dict[str, Any]] = None,
        members_cfg: Optional[List[Dict[str, Any]]] = None,
    ):
        self.db = db
        self.household_cfg = household_cfg or {}
        self.members_cfg = members_cfg or []
        self.household_id = str(self.household_cfg.get("id", "home_default")).strip() or "home_default"
        self.household_name = str(self.household_cfg.get("name", "幸福小家")).strip() or "幸福小家"
        self._ensure_seeded()

    def _default_members_seed(self) -> List[Dict[str, Any]]:
        if self.members_cfg:
            return self.members_cfg
        return [
            {"id": "me", "name": "我", "role": "admin", "age_group": "adult", "dietary_notes": "无特殊忌口"},
            {"id": "grandma", "name": "老人", "role": "profile_only", "age_group": "elder", "dietary_notes": "少油少盐，食材软烂易嚼，做法简洁"},
            {"id": "kid", "name": "孩子", "role": "profile_only", "age_group": "child", "child_age_years": 3, "dietary_notes": "免辣、无刺去骨、注重补钙补铁高蛋白"},
        ]

    def _build_seed_schedule_tpl(self, members_map: Dict[str, MemberProfile]) -> Dict[str, Dict[str, Any]]:
        all_ids = list(members_map.keys())
        elder_kid_ids = [mid for mid, m in members_map.items() if m.age_group in ("elder", "child")] or all_ids
        sd = self.household_cfg.get("schedule_defaults") or {}

        def _slot(cfg_entry: Any, fallback_ids: List[str], mtype: str) -> Dict[str, Any]:
            if isinstance(cfg_entry, dict):
                raw_diners = [str(x) for x in cfg_entry.get("diners", fallback_ids) if str(x) in members_map]
                enabled = bool(cfg_entry.get("enabled", len(raw_diners) > 0))
                if not raw_diners:
                    enabled = False
                spec = str(cfg_entry.get("spec") or "").strip()
                if not spec:
                    spec = infer_meal_spec(mtype, [members_map[x] for x in raw_diners])
                return {"diners": raw_diners, "spec": spec, "enabled": enabled}
            diners_objs = [members_map[x] for x in fallback_ids if x in members_map]
            return {
                "diners": [d.id for d in diners_objs],
                "spec": infer_meal_spec(mtype, diners_objs),
                "enabled": len(diners_objs) > 0,
            }

        wd_lunch_fallback = [
            str(x) for x in self.household_cfg.get("weekday_lunch_diners", elder_kid_ids)
            if str(x) in members_map
        ] or elder_kid_ids
        fam_fallback = [
            str(x) for x in self.household_cfg.get("family_meal_diners", all_ids)
            if str(x) in members_map
        ] or all_ids

        tpl: Dict[str, Dict[str, Any]] = {}
        for wk in WEEKDAYS:
            is_weekend = wk in ("sat", "sun")
            prefix = "weekend" if is_weekend else "weekday"
            tpl[wk] = {}
            for mt in MEAL_TYPES:
                fb = wd_lunch_fallback if (not is_weekend and mt == "lunch") else fam_fallback
                group_cfg = sd.get(f"{prefix}_{mt}")
                if group_cfg is None and not is_weekend and mt == "lunch" and self.household_cfg.get("weekday_lunch_spec"):
                    group_cfg = {"diners": fb, "spec": self.household_cfg["weekday_lunch_spec"]}
                elif group_cfg is None and self.household_cfg.get("family_meal_spec") and mt != "breakfast":
                    group_cfg = {"diners": fb, "spec": self.household_cfg["family_meal_spec"]}
                exact_cfg = sd.get(f"{wk}.{mt}") or (sd.get(wk) or {}).get(mt)
                tpl[wk][mt] = _slot(exact_cfg if exact_cfg is not None else group_cfg, fb, mt)
        return tpl

    def _ensure_seeded(self) -> None:
        """
        仅在家庭首次建库时播种默认成员列表（记录 seeded_key 标记），
        确保管理员在微信中 `/成员 移除` 删除某默认成员后，重启或清晨巡检绝不会把已删成员复活。
        """
        now = self.db.now_iso()
        seeded_key = f"members_seeded:{self.household_id}"
        seed_members = self._default_members_seed()

        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM households WHERE id = ?", (self.household_id,)).fetchone()
            if not row:
                conn.execute(
                    """INSERT INTO households(id, name, meal_schedule_tpl, share_token, inventory_ver, schedule_ver, updated_at)
                       VALUES (?, ?, '{}', ?, 0, 1, ?)""",
                    (self.household_id, self.household_name, self.db.new_share_token(), now),
                )

            already_seeded = conn.execute(
                "SELECT value FROM schema_meta WHERE key = ?", (seeded_key,)
            ).fetchone()

            if not already_seeded:
                for m in seed_members:
                    mid = str(m.get("id") or m.get("name") or "member").strip()
                    age_group = str(m.get("age_group", "adult")).strip().lower()
                    notes = str(m.get("dietary_notes", "")).strip()
                    parsed_alg, _ = extract_allergies_from_notes(notes)
                    cfg_alg = [str(a) for a in (m.get("allergies") or [])]
                    allergies = list(dict.fromkeys(cfg_alg + (parsed_alg or [])))
                    prof = MemberProfile(
                        id=mid,
                        household_id=self.household_id,
                        display_name=str(m.get("name", mid)).strip(),
                        age_group=age_group,
                        role=str(m.get("role", "profile_only")).strip(),
                        child_age_years=int(m["child_age_years"]) if m.get("child_age_years") is not None else None,
                        weixin_uid=str(m.get("weixin_uid", "")).strip(),
                        wxpusher_uid=str(m.get("wxpusher_uid", "")).strip(),
                        dietary_notes=notes,
                        allergies=allergies,
                        avoid_spicy=bool(m.get("avoid_spicy", age_group == "child" or "不吃辣" in notes or "免辣" in notes)),
                        prefer_soft=bool(m.get("prefer_soft", age_group in ("elder", "child") or "软烂" in notes)),
                    )
                    conn.execute(
                        """INSERT OR IGNORE INTO members(id, household_id, display_name, age_group, role, child_age_years,
                           weixin_uid, wxpusher_uid, dietary_prefs, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            prof.id,
                            self.household_id,
                            prof.display_name,
                            prof.age_group,
                            prof.role,
                            prof.child_age_years,
                            prof.weixin_uid,
                            prof.wxpusher_uid,
                            prof.to_dietary_json(),
                            now,
                        ),
                    )
                conn.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, '1')",
                    (seeded_key,),
                )
            else:
                # 仅对当前仍存在于数据库的成员同步 config.toml 中非空的 wxpusher_uid / weixin_uid（不复活已删除成员）
                for m in seed_members:
                    mid = str(m.get("id") or "").strip()
                    if not mid:
                        continue
                    if m.get("wxpusher_uid"):
                        conn.execute(
                            """UPDATE members SET wxpusher_uid = ?
                               WHERE household_id = ? AND id = ? AND (wxpusher_uid IS NULL OR wxpusher_uid = '')""",
                            (str(m["wxpusher_uid"]).strip(), self.household_id, mid),
                        )
                    if m.get("weixin_uid"):
                        conn.execute(
                            """UPDATE members SET weixin_uid = ?
                               WHERE household_id = ? AND id = ? AND (weixin_uid IS NULL OR weixin_uid = '')""",
                            (str(m["weixin_uid"]).strip(), self.household_id, mid),
                        )

            h_row = conn.execute(
                "SELECT meal_schedule_tpl FROM households WHERE id = ?", (self.household_id,)
            ).fetchone()
            cur_tpl = {}
            try:
                cur_tpl = json.loads(h_row["meal_schedule_tpl"] or "{}") if h_row else {}
            except Exception:
                cur_tpl = {}
            if not cur_tpl or not all(k in cur_tpl for k in WEEKDAYS):
                m_rows = conn.execute(
                    "SELECT * FROM members WHERE household_id = ? ORDER BY rowid", (self.household_id,)
                ).fetchall()
                m_map = {r["id"]: MemberProfile.from_row(r) for r in m_rows}
                seeded_tpl = self._build_seed_schedule_tpl(m_map)
                conn.execute(
                    "UPDATE households SET meal_schedule_tpl = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(seeded_tpl, ensure_ascii=False), now, self.household_id),
                )

    def resolve_actor_role(self, userid: str, bot_owner_uid: str = "") -> str:
        """
        将微信/企业微信发送者 userid 映射为真实的家庭角色 ('admin' | 'member' | 'guest')：
        1. 扫码绑定该机器人的主账号 (bot_owner_uid) 始终拥有 'admin' 权限；
        2. 匹配 members 表中唯一的 weixin_uid，返回对应成员的 role（profile_only 视为 guest 不可执行管理写操作）；
        3. 其他未在家庭成员表中绑定的外部 allowed_users 一律为 'guest'，拒绝敏感管理指令。
        """
        uid = (userid or "").strip()
        if not uid:
            return "guest"
        if bot_owner_uid and uid == bot_owner_uid:
            return "admin"
        matches = [m for m in self.list_members() if m.weixin_uid == uid]
        if len(matches) == 1 and matches[0].role in ("admin", "co_admin", "member") and matches[0].age_group != "child":
            return matches[0].role
        return "guest"

    def get_share_token(self) -> str:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT share_token FROM households WHERE id = ?", (self.household_id,)
            ).fetchone()
            return row["share_token"] if row else ""

    def get_schedule_version(self) -> int:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT schedule_ver FROM households WHERE id = ?", (self.household_id,)
            ).fetchone()
            return int(row["schedule_ver"] or 0) if row else 0

    def _bump_schedule_version(self, conn: Any) -> None:
        conn.execute(
            "UPDATE households SET schedule_ver = schedule_ver + 1, updated_at = ? WHERE id = ?",
            (self.db.now_iso(), self.household_id),
        )

    def list_members(self) -> List[MemberProfile]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM members WHERE household_id = ? ORDER BY rowid",
                (self.household_id,),
            ).fetchall()
        return [MemberProfile.from_row(r) for r in rows]

    def members_map(self) -> Dict[str, MemberProfile]:
        return {m.id: m for m in self.list_members()}

    def upsert_member(
        self,
        member_id: str,
        display_name: str,
        age_group: str = "adult",
        dietary_notes: str = "",
        child_age_years: Optional[int] = None,
        role: Optional[str] = None,
        allergies: Optional[List[str]] = None,
        join_default_schedule: Optional[bool] = None,
    ) -> MemberProfile:
        """新增或修改家庭成员，支持通用 4 角色分配（admin/co_admin/elder/helper/member/profile_only），保留未覆盖字段。"""
        age_map = {
            "成年": "adult", "成人": "adult", "成年人": "adult", "大人": "adult", "adult": "adult",
            "老人": "elder", "长辈": "elder", "老年": "elder", "elder": "elder",
            "小孩": "child", "儿童": "child", "孩子": "child", "宝宝": "child", "幼儿": "child", "child": "child",
        }
        norm_age = age_map.get((age_group or "adult").strip().lower(), "adult")
        valid_roles = {"admin", "co_admin", "elder", "helper", "member", "profile_only"}
        req_role = (role or "").strip().lower() if role is not None else ""
        if req_role and req_role not in valid_roles:
            raise ValueError(f"不支持的成员角色：{req_role}")
        mid = (member_id or "").strip()
        if not mid:
            prefix = req_role if req_role in ("co_admin", "elder", "helper") else ("kid" if norm_age == "child" else "member")
            mid = f"{prefix}_{secrets.token_hex(3)}"
        if not re.fullmatch(r"[A-Za-z0-9_\-]{1,32}", mid):
            raise ValueError("成员 ID 仅支持 1~32 位字母、数字、下划线或短横线。")
        if not (display_name or "").strip():
            raise ValueError("成员显示名称不能为空。")
        parsed_alg, cleaned_notes = extract_allergies_from_notes(dietary_notes)

        now = self.db.now_iso()
        with self.db.tx() as conn:
            old_row = conn.execute(
                "SELECT * FROM members WHERE household_id = ? AND id = ?",
                (self.household_id, mid),
            ).fetchone()
            old_prof = MemberProfile.from_row(old_row) if old_row else None
            if old_prof:
                if old_prof.role == "admin":
                    # 主管理员角色不可通过普通表单降权，防止系统无主
                    effective_role = "admin"
                elif req_role and req_role != "admin":
                    effective_role = req_role
                else:
                    effective_role = old_prof.role
            else:
                if req_role == "admin":
                    raise ValueError("系统仅允许保留唯一主管理员(admin)，请将其他成人设为共同管理员(co_admin)。")
                effective_role = req_role or ("elder" if norm_age == "elder" else "profile_only")

            if norm_age == "child" and (effective_role in ("admin", "co_admin") or mid == "me"):
                raise ValueError("管理员/共同管理员成员不可设为儿童(child)，以防止触发账号自锁。")

            if allergies is not None:
                final_allergies = list(allergies)
            elif parsed_alg is not None:
                final_allergies = parsed_alg
            elif old_prof is not None:
                final_allergies = list(old_prof.allergies)
            else:
                final_allergies = []

            final_notes = cleaned_notes if cleaned_notes else (old_prof.dietary_notes if old_prof else "")
            final_child_age = child_age_years if child_age_years is not None else (
                old_prof.child_age_years if (old_prof and norm_age == "child") else None
            )
            avoid_spicy = bool(
                norm_age == "child"
                or "不吃辣" in final_notes
                or "免辣" in final_notes
                or (old_prof.avoid_spicy if (old_prof and not cleaned_notes) else False)
            )
            prefer_soft = bool(
                norm_age in ("elder", "child")
                or "软烂" in final_notes
                or (old_prof.prefer_soft if (old_prof and not cleaned_notes) else False)
            )

            prof = MemberProfile(
                id=mid,
                household_id=self.household_id,
                display_name=display_name.strip(),
                age_group=norm_age,
                role=effective_role,
                child_age_years=final_child_age,
                weixin_uid=old_prof.weixin_uid if old_prof else "",
                wxpusher_uid=old_prof.wxpusher_uid if old_prof else "",
                dietary_notes=final_notes,
                allergies=final_allergies,
                avoid_spicy=avoid_spicy,
                prefer_soft=prefer_soft,
            )
            conn.execute(
                """INSERT INTO members(id, household_id, display_name, age_group, role,
                   child_age_years, weixin_uid, wxpusher_uid, dietary_prefs, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(household_id,id) DO UPDATE SET
                     display_name=excluded.display_name, age_group=excluded.age_group,
                     role=excluded.role, child_age_years=excluded.child_age_years,
                     dietary_prefs=excluded.dietary_prefs, updated_at=excluded.updated_at""",
                (
                    prof.id,
                    self.household_id,
                    prof.display_name,
                    prof.age_group,
                    prof.role,
                    prof.child_age_years,
                    prof.weixin_uid,
                    prof.wxpusher_uid,
                    prof.to_dietary_json(),
                    now,
                ),
            )
            self._bump_schedule_version(conn)
        if join_default_schedule is not None:
            self.set_member_in_default_schedule(prof.id, bool(join_default_schedule))
        return prof

    def is_member_in_default_schedule(self, member_id: str) -> bool:
        """判断指定成员是否已出现在三餐默认排班模板的任意餐次中。"""
        mid = str(member_id or "").strip()
        if not mid:
            return False
        tpl = self.get_default_schedule()
        for wk in WEEKDAYS:
            for mt in MEAL_TYPES:
                slot = tpl.get(wk, {}).get(mt) or {}
                if slot.get("enabled") and mid in (slot.get("diners") or []):
                    return True
        return False

    def set_member_in_default_schedule(self, member_id: str, include: bool) -> bool:
        """将成员一键加入或移出三餐默认排班模板（老人/儿童默认含全周三餐；成人默认含工作日早晚+周末三餐）。"""
        mid = str(member_id or "").strip()
        m_map = self.members_map()
        prof = m_map.get(mid)
        if not prof:
            return False
        tpl = self.get_default_schedule()
        changed = False
        if include:
            if self.is_member_in_default_schedule(mid):
                return False
            for wk in WEEKDAYS:
                is_weekend = wk in ("sat", "sun")
                for mt in MEAL_TYPES:
                    if not is_weekend and mt == "lunch" and prof.age_group == "adult":
                        continue
                    slot = tpl[wk][mt]
                    diners = list(slot.get("diners") or [])
                    if mid not in diners:
                        diners.append(mid)
                        slot["diners"] = diners
                        slot["enabled"] = True
                        slot["spec"] = infer_meal_spec(mt, [m_map[x] for x in diners if x in m_map])
                        changed = True
        else:
            for wk in WEEKDAYS:
                for mt in MEAL_TYPES:
                    slot = tpl[wk][mt]
                    diners = [x for x in (slot.get("diners") or []) if x != mid and x in m_map]
                    if len(diners) != len(slot.get("diners") or []):
                        slot["diners"] = diners
                        # 保留原本已关闭餐次的 disabled 状态，严禁移人时把已禁用餐次意外重新打开
                        slot["enabled"] = bool(slot.get("enabled")) and (len(diners) > 0)
                        slot["spec"] = infer_meal_spec(mt, [m_map[x] for x in diners if x in m_map])
                        changed = True
        if changed:
            self._save_default_schedule(tpl)
        return changed

    def set_member_weixin_uid(self, member_id: str, weixin_uid: str) -> bool:
        """更新成员绑定的微信 UID（多账号扫码绑定或解绑时同步写回）。"""
        now = self.db.now_iso()
        with self.db.tx() as conn:
            cur = conn.execute(
                """UPDATE members SET weixin_uid = ?, updated_at = ?
                   WHERE household_id = ? AND id = ?""",
                ((weixin_uid or "").strip(), now, self.household_id, (member_id or "").strip()),
            )
            return cur.rowcount > 0

    def remove_member(self, identifier: str, *, unbind_accounts: bool = False) -> Tuple[bool, str]:
        target = self._resolve_single_member(identifier)
        if not target:
            return False, f"未找到成员：{identifier}"
        if target.role == "admin":
            return False, "不能移除管理员成员。"
        try:
            # 仅在显式允许解绑（如管理端二次确认移除）时于同一原子事务内清理渠道绑定与自定义权限；
            # 若存在 shopping_receipts 等外键约束阻止删除，整笔事务自动回滚，绝不残留半删除状态！
            with self.db.tx() as conn:
                if unbind_accounts:
                    has_fa = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='family_accounts'"
                    ).fetchone()
                    if has_fa:
                        conn.execute(
                            "DELETE FROM family_accounts WHERE household_id = ? AND member_id = ? AND owner = 0",
                            (self.household_id, target.id),
                        )
                has_ms = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='member_module_scopes'"
                ).fetchone()
                if has_ms:
                    conn.execute(
                        "DELETE FROM member_module_scopes WHERE household_id = ? AND member_id = ?",
                        (self.household_id, target.id),
                    )
                conn.execute("DELETE FROM members WHERE household_id = ? AND id = ?",
                             (self.household_id, target.id))
        except sqlite3.IntegrityError:
            return False, "该成员已绑定账号或仍有关联记录，为保护历史数据已取消移除。"
        tpl = self.get_default_schedule()
        m_map = self.members_map()
        for wk in WEEKDAYS:
            for mt in MEAL_TYPES:
                slot = tpl[wk][mt]
                if target.id in slot["diners"]:
                    slot["diners"] = [x for x in slot["diners"] if x in m_map]
                    slot["enabled"] = bool(slot.get("enabled")) and (len(slot["diners"]) > 0)
        self._save_default_schedule(tpl)
        return True, f"已移除家庭成员：{target.display_name}（{target.id}）"

    def _resolve_single_member(self, token: str) -> Optional[MemberProfile]:
        t = token.strip()
        if not t:
            return None
        for m in self.list_members():
            if t.lower() == m.id.lower() or t == m.display_name:
                return m
        return None

    def parse_diners_expr(self, expr: str) -> Tuple[bool, List[MemberProfile], List[str]]:
        s = expr.strip()
        if s in ("不做", "无", "不排", "跳过", "外出", "关闭", "空", "0", "none", "off"):
            return False, [], []
        all_members = self.list_members()
        if s in ("全家", "全员", "全部", "所有人", "大家", "all"):
            return True, all_members, []
        tokens = [x.strip() for x in re.split(r"[,，、/+＋\s]+", s) if x.strip()]
        matched: List[MemberProfile] = []
        unknown: List[str] = []
        seen = set()
        for tok in tokens:
            m = self._resolve_single_member(tok)
            if m:
                if m.id not in seen:
                    matched.append(m)
                    seen.add(m.id)
            else:
                unknown.append(tok)
        return (len(matched) > 0), matched, unknown

    @staticmethod
    def parse_slot_selector(selector: str) -> Tuple[List[str], List[str]]:
        s = selector.strip().lower().replace(" ", "")
        # 修复吃“周”字 Bug：把“下周三/本周五”保留为“周三/周五”，再移除独立周修饰词
        s = re.sub(r"(?:本周|这周|下周|次周)(?=[一二三四五六日天])", "周", s)
        for week_prefix in ("本周", "这周", "下周", "次周"):
            s = s.replace(week_prefix, "")
        days: List[str] = []
        meals: List[str] = []

        def _add_day(wk: str) -> None:
            if wk not in days:
                days.append(wk)

        if any(k in s for k in ("每天", "全周", "整周", "所有天", "全部")):
            for wk in WEEKDAYS:
                _add_day(wk)
        else:
            if "工作日" in s or "平时" in s or "周一到周五" in s or "周一至周五" in s:
                for wk in ("mon", "tue", "wed", "thu", "fri"):
                    _add_day(wk)
            if "周末" in s or "双休" in s or "周六日" in s or "周六周日" in s:
                for wk in ("sat", "sun"):
                    _add_day(wk)
            for range_m in re.finditer(
                r"(周[一二三四五六日天]|星期[一二三四五六日天])[到至~\-](周[一二三四五六日天]|星期[一二三四五六日天])",
                s,
            ):
                d1 = CN_TO_WEEKDAY.get(range_m.group(1))
                d2 = CN_TO_WEEKDAY.get(range_m.group(2))
                if d1 and d2:
                    i1, i2 = WEEKDAYS.index(d1), WEEKDAYS.index(d2)
                    seq = list(WEEKDAYS[i1:i2 + 1]) if i1 <= i2 else (list(WEEKDAYS[i1:]) + list(WEEKDAYS[:i2 + 1]))
                    for wk in seq:
                        _add_day(wk)
            # 继续补充组合写法中的单日（如 “工作日和周六”）
            rem_days = re.sub(
                r"(周[一二三四五六日天]|星期[一二三四五六日天])[到至~\-](周[一二三四五六日天]|星期[一二三四五六日天])",
                "",
                s,
            )
            for cn_k, wk in sorted(CN_TO_WEEKDAY.items(), key=lambda x: -len(x[0])):
                if cn_k in rem_days:
                    _add_day(wk)
                    rem_days = rem_days.replace(cn_k, "")

        if "三餐" in s or "全天" in s or "早中晚" in s:
            meals = list(MEAL_TYPES)
        else:
            rem = s
            for cn_k in sorted(CN_TO_WEEKDAY.keys(), key=len, reverse=True):
                rem = rem.replace(cn_k, "")
            for wk_group in ("工作日", "平时", "周末", "双休", "周六日", "每天", "全周", "整周", "到", "至", "和", "与", "及"):
                rem = rem.replace(wk_group, "")
            for cn_m, mt in sorted(CN_TO_MEAL.items(), key=lambda x: -len(x[0])):
                if cn_m in rem and mt not in meals:
                    meals.append(mt)

        return days, meals

    def get_default_schedule(self) -> Dict[str, Dict[str, Any]]:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT meal_schedule_tpl FROM households WHERE id = ?", (self.household_id,)
            ).fetchone()
        return json.loads(row["meal_schedule_tpl"]) if row else {}

    def _save_default_schedule(self, tpl: Dict[str, Dict[str, Any]]) -> None:
        with self.db.tx() as conn:
            conn.execute(
                """UPDATE households
                   SET meal_schedule_tpl = ?, schedule_ver = schedule_ver + 1, updated_at = ?
                   WHERE id = ?""",
                (json.dumps(tpl, ensure_ascii=False), self.db.now_iso(), self.household_id),
            )

    def reset_default_schedule(self) -> str:
        tpl = self._build_seed_schedule_tpl(self.members_map())
        self._save_default_schedule(tpl)
        return "✓ 已将三餐默认排班模板恢复为初始配置。\n\n" + self.format_default_schedule()

    def update_default_schedule(self, selector: str, diners_expr: str, custom_spec: str = "") -> Tuple[bool, str]:
        days, meals = self.parse_slot_selector(selector)
        if not days or not meals:
            return (
                False,
                "未能识别要修改的餐位。示例：\n"
                "· /排班 工作日午餐 奶奶,宝宝 1荤1素\n"
                "· /排班 工作日午餐 奶奶\n"
                "· /排班 周五晚餐 全家 2荤1素1汤\n"
                "· /排班 周日晚餐 不做",
            )
        enabled, diners, unknown = self.parse_diners_expr(diners_expr)
        if unknown:
            known = "、".join(f"{m.display_name}({m.id})" for m in self.list_members())
            return False, f"未识别的家庭成员：{'、'.join(unknown)}。\n当前已配置成员：{known}"

        tpl = self.get_default_schedule()
        diner_ids = [m.id for m in diners] if enabled else []
        spec = custom_spec.strip() or infer_meal_spec(meals[0], diners if enabled else [])
        for wk in days:
            for mt in meals:
                slot_spec = custom_spec.strip() or infer_meal_spec(mt, diners if enabled else [])
                tpl.setdefault(wk, {})[mt] = {
                    "diners": diner_ids,
                    "spec": slot_spec,
                    "enabled": enabled,
                }
        self._save_default_schedule(tpl)
        day_label = "、".join(WEEKDAY_CN[d] for d in days)
        meal_label = "、".join(MEAL_CN[m] for m in meals)
        who_label = "、".join(m.display_name for m in diners) if enabled else "不在家做（跳过排菜）"
        return (
            True,
            f"✓ 已更新【长期默认排班模板】：\n"
            f"· 餐位：{day_label} · {meal_label}\n"
            f"· 用餐人员：{who_label}\n"
            f"· 菜式标准：{spec}",
        )

    def set_date_override(
        self,
        target_date: date,
        meal_type: str,
        diners_expr: str,
        custom_spec: str = "",
        note: str = "",
    ) -> Tuple[bool, str]:
        if meal_type not in MEAL_TYPES:
            return False, f"无效的餐次：{meal_type}"
        enabled, diners, unknown = self.parse_diners_expr(diners_expr)
        if unknown:
            known = "、".join(f"{m.display_name}({m.id})" for m in self.list_members())
            return False, f"未识别的家庭成员：{'、'.join(unknown)}（可选：{known}）"
        diner_ids = [m.id for m in diners] if enabled else []
        spec = custom_spec.strip() or infer_meal_spec(meal_type, diners if enabled else [])
        d_str = target_date.isoformat()
        with self.db.tx() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO meal_attendance_overrides(
                   household_id, meal_date, meal_type, diners_json, spec, enabled, note, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    self.household_id,
                    d_str,
                    meal_type,
                    json.dumps(diner_ids, ensure_ascii=False),
                    spec,
                    1 if enabled else 0,
                    note.strip(),
                    self.db.now_iso(),
                ),
            )
            self._bump_schedule_version(conn)
        wk_cn = WEEKDAY_CN[WEEKDAYS[target_date.weekday()]]
        who = "、".join(m.display_name for m in diners) if enabled else "不在家用餐（跳过排菜）"
        return True, f"✓ 已记录【临时排班变动】（仅当次生效，不改默认模板）：\n· {d_str}（{wk_cn}）{MEAL_CN[meal_type]} → {who}（{spec}）"

    def resolve_week_schedule(self, week_start: date) -> List[ResolvedMealSlot]:
        monday = week_start - timedelta(days=week_start.weekday())
        end_day = monday + timedelta(days=6)
        tpl = self.get_default_schedule()
        m_map = self.members_map()

        with self.db.read() as conn:
            ov_rows = conn.execute(
                """SELECT * FROM meal_attendance_overrides
                   WHERE household_id = ? AND meal_date BETWEEN ? AND ?""",
                (self.household_id, monday.isoformat(), end_day.isoformat()),
            ).fetchall()
        overrides = {(r["meal_date"], r["meal_type"]): r for r in ov_rows}

        slots: List[ResolvedMealSlot] = []
        for idx, wk in enumerate(WEEKDAYS):
            cur_date = monday + timedelta(days=idx)
            d_str = cur_date.isoformat()
            for mt in MEAL_TYPES:
                ov = overrides.get((d_str, mt))
                if ov is not None:
                    diner_ids = json.loads(ov["diners_json"] or "[]")
                    diners = [m_map[x] for x in diner_ids if x in m_map]
                    enabled = bool(ov["enabled"]) and len(diners) > 0
                    spec = ov["spec"] or infer_meal_spec(mt, diners)
                    slots.append(
                        ResolvedMealSlot(
                            meal_date=d_str,
                            weekday_key=wk,
                            weekday_cn=WEEKDAY_CN[wk],
                            meal_type=mt,
                            meal_cn=MEAL_CN[mt],
                            enabled=enabled,
                            diners=diners,
                            spec=spec,
                            is_override=True,
                            override_note=ov["note"] or "",
                        )
                    )
                else:
                    base = (tpl.get(wk) or {}).get(mt) or {}
                    diner_ids = base.get("diners") or []
                    diners = [m_map[x] for x in diner_ids if x in m_map]
                    enabled = bool(base.get("enabled", True)) and len(diners) > 0
                    spec = base.get("spec") or infer_meal_spec(mt, diners)
                    slots.append(
                        ResolvedMealSlot(
                            meal_date=d_str,
                            weekday_key=wk,
                            weekday_cn=WEEKDAY_CN[wk],
                            meal_type=mt,
                            meal_cn=MEAL_CN[mt],
                            enabled=enabled,
                            diners=diners,
                            spec=spec,
                            is_override=False,
                        )
                    )
        return slots

    def format_members_summary(self) -> str:
        age_labels = {"adult": "🧑 成年人", "elder": "👵 老人", "child": "👶 儿童"}
        lines = [f"👨‍👩‍👧‍👦 【{self.household_name}】家庭固定成员配置："]
        for m in self.list_members():
            age_tag = age_labels.get(m.age_group, m.age_group)
            if m.age_group == "child" and m.child_age_years:
                age_tag += f"（{m.child_age_years}岁）"
            notes = m.dietary_notes or "无特殊忌口"
            alg_flag = f"｜⚠️过敏:{'、'.join(m.allergies)}" if m.allergies else ""
            push_flag = " · 已绑推送" if m.wxpusher_uid else ""
            lines.append(f"- {m.display_name}（ID: {m.id}）：{age_tag}｜{notes}{alg_flag}{push_flag}")
        lines.append("\n修改/新增示例：/成员 设置 kid 宝宝 儿童 3岁 免辣无刺 过敏:花生")
        return "\n".join(lines)

    def format_default_schedule(self) -> str:
        tpl = self.get_default_schedule()
        m_map = self.members_map()

        def _fmt_day(wk: str) -> str:
            parts = []
            for mt in MEAL_TYPES:
                slot = (tpl.get(wk) or {}).get(mt) or {}
                ids = [x for x in (slot.get("diners") or []) if x in m_map]
                if not slot.get("enabled", True) or not ids:
                    parts.append(f"  · {MEAL_CN[mt]}：不做/外出")
                else:
                    names = "、".join(m_map[x].display_name for x in ids)
                    parts.append(f"  · {MEAL_CN[mt]}：{names}（{len(ids)}人）｜{slot.get('spec', '')}")
            return "\n".join(parts)

        lines = [f"📅 【{self.household_name}】三餐出席长期默认模板："]
        wd_reprs = [_fmt_day(w) for w in WEEKDAYS[:5]]
        if len(set(wd_reprs)) == 1:
            lines.append("【周一至周五（工作日）】\n" + wd_reprs[0])
        else:
            for w, r in zip(WEEKDAYS[:5], wd_reprs):
                lines.append(f"【{WEEKDAY_CN[w]}】\n{r}")

        we_reprs = [_fmt_day(w) for w in WEEKDAYS[5:]]
        if len(set(we_reprs)) == 1:
            lines.append("【周六至周日（周末）】\n" + we_reprs[0])
        else:
            for w, r in zip(WEEKDAYS[5:], we_reprs):
                lines.append(f"【{WEEKDAY_CN[w]}】\n{r}")

        lines.append(
            "\n💡 调整默认模板指令：\n"
            "· /排班 工作日午餐 奶奶,宝宝 1荤1素\n"
            "· /排班 周五晚餐 全家 2荤1素1汤\n"
            "· /排班 周日晚餐 不做\n"
            "· /排班 重置（恢复初始模板）\n"
            "· 单次临时调整：/临时排班 周三晚餐 奶奶,宝宝"
        )
        return "\n".join(lines)
