"""智能厨房核心编排服务 KitchenService（组合库存、食安、束搜索排菜、动态采购与格式化）。"""
from __future__ import annotations

import json
import re
from contextlib import nullcontext
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ai_gateway.planning import MEAL_INGREDIENTS
from ai_gateway.router import AdaptiveAIRouter
from ai_gateway.types import AIResult, TaskProfile, validate_against_schema
from domains.identity import MEAL_CN, WEEKDAY_CN, IdentityService, ResolvedMealSlot
from domains.kitchen.formatter import FormatterMixin
from domains.kitchen.inventory import InventoryMixin
from domains.kitchen.planner import RecipeGap, build_template_menu
from domains.kitchen.safety import (
    MENU_PLAN_SCHEMA,
    SINGLE_MEAL_SWAP_SCHEMA,
    build_menu_domain_validator,
)
from domains.kitchen.shopping import ShoppingMixin
from knowledge.ingredients import classify_ingredient
from storage.db import Database


def _current_today() -> date:
    import domains.kitchen as _kpkg
    return _kpkg.date.today()


class KitchenService(InventoryMixin, ShoppingMixin, FormatterMixin):
    """智能厨房核心服务：食材库存管理、草稿/发布双版本隔离排菜、双级备货提醒、对话换菜与定稿编排。"""

    def __init__(
        self,
        db: Database,
        identity: IdentityService,
        ai_router: AdaptiveAIRouter,
        vault_root: Path,
    ):
        self.db = db
        self.identity = identity
        self.ai = ai_router
        self.vault_root = Path(vault_root).expanduser()
        with db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(shopping_list_items)")}
            if "first_shortage_date" not in cols:
                conn.execute("ALTER TABLE shopping_list_items ADD COLUMN first_shortage_date TEXT NOT NULL DEFAULT ''")
            conn.execute("""CREATE TABLE IF NOT EXISTS kitchen_stock_events (
                id INTEGER PRIMARY KEY, household_id TEXT NOT NULL,
                std_name TEXT NOT NULL, unit TEXT NOT NULL, action TEXT NOT NULL,
                quantity REAL NOT NULL, balance REAL NOT NULL, recorded_at TEXT NOT NULL
            )""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_stock_events_hid ON kitchen_stock_events(household_id, recorded_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_shopping_plan_id ON shopping_list_items(plan_id)")
            conn.execute("""CREATE TABLE IF NOT EXISTS kitchen_purchase_marks (
                household_id TEXT NOT NULL, week_key TEXT NOT NULL, std_name TEXT NOT NULL,
                unit TEXT NOT NULL, recorded_at TEXT NOT NULL,
                PRIMARY KEY (household_id, week_key, std_name, unit)
            )""")
            self._remember_purchases(conn)

    @property
    def hid(self) -> str:
        return self.identity.household_id

    @staticmethod
    def week_key_for_monday(monday: date) -> str:
        iso_year, iso_week, _ = monday.isocalendar()
        return f"{iso_year}-W{iso_week:02d}"

    def make_plan_uid(self, week_key: str, status: str) -> str:
        suffix = "pub" if status == "published" else "draft"
        return f"{self.hid}:{week_key}:{suffix}"

    @staticmethod
    def target_monday(ref_date: Optional[date] = None, week_hint: str = "") -> date:
        d = ref_date or _current_today()
        cur_mon = d - timedelta(days=d.weekday())
        hint = (week_hint or "").strip()
        if any(k in hint for k in ("本周", "这周")):
            return cur_mon
        if any(k in hint for k in ("下周", "次周")):
            return cur_mon + timedelta(days=7)
        if d.weekday() >= 4:
            return cur_mon + timedelta(days=7)
        return cur_mon

    def _read_favorite_recipes_hint(self) -> str:
        base_dir = (
            self.vault_root / "10-家庭共享" / "厨房与菜单"
            if self.hid == "home_default"
            else self.vault_root / f"10-家庭共享-{self.hid}" / "厨房与菜单"
        )
        fav_file = base_dir / "家常菜谱偏好库.md"
        if not fav_file.exists():
            return "家常中餐为主：番茄炖牛腩、清蒸鲈鱼、虾仁滑蛋、土豆烧排骨、蒜蓉西兰花、肉末蒸蛋、山药排骨汤等。"
        try:
            txt = fav_file.read_text("utf-8")
            txt = re.sub(r"^---\n.*?\n---\n", "", txt, flags=re.S).strip()
            return txt[:1200]
        except Exception:
            return ""

    @staticmethod
    def _build_menu_domain_validator(active_slots: Sequence[ResolvedMealSlot]):
        return build_menu_domain_validator(active_slots)

    def validate_bundle(self, bundle: Dict[str, Any]) -> Optional[str]:
        if bundle.get("household_id") != self.hid:
            return "菜单不属于当前家庭"
        slots = self.identity.resolve_week_schedule(date.fromisoformat(bundle["week_start"]))
        active = [s for s in slots if s.enabled]
        items = bundle.get("items") or []
        reason = self._build_menu_domain_validator(active)({"meals": items})
        if reason:
            return reason
        by_key = {(s.meal_date, s.meal_type): s for s in active}
        for item in items:
            slot = by_key[(item["meal_date"].strip(), item["meal_type"].strip())]
            if item["diners"] != slot.diner_names or item["spec"] != slot.spec:
                return f"{slot.weekday_cn}{slot.meal_cn} 用餐成员或规格已变化，请重新排菜"
        return None

    def _sync_plan_json(self, conn: Any, draft_uid: str) -> None:
        row = conn.execute(
            "SELECT plan_json FROM meal_plans WHERE id=? AND household_id=? AND status='draft'",
            (draft_uid, self.hid),
        ).fetchone()
        if not row:
            return
        plan = json.loads(row["plan_json"])
        plan["meals"] = [
            {
                "meal_date": r["meal_date"],
                "meal_type": r["meal_type"],
                "dishes": json.loads(r["dishes_json"]),
                "elder_kid_tip": r["elder_kid_tip"],
            }
            for r in conn.execute(
                """SELECT meal_date, meal_type, dishes_json, elder_kid_tip FROM meal_plan_items
                   WHERE plan_id = ? ORDER BY meal_date,
                   CASE meal_type WHEN 'breakfast' THEN 0 WHEN 'lunch' THEN 1 ELSE 2 END""",
                (draft_uid,),
            )
        ]
        conn.execute(
            "UPDATE meal_plans SET plan_json=? WHERE id=?",
            (json.dumps(plan, ensure_ascii=False), draft_uid),
        )

    async def generate_weekly_menu(
        self,
        extra_note: str = "",
        ref_monday: Optional[date] = None,
    ) -> str:
        monday = ref_monday or self.target_monday(week_hint=extra_note)
        monday = monday - timedelta(days=monday.weekday())
        sunday = monday + timedelta(days=6)
        week_key = self.week_key_for_monday(monday)
        draft_uid = self.make_plan_uid(week_key, "draft")
        pub_uid = self.make_plan_uid(week_key, "published")

        all_slots = self.identity.resolve_week_schedule(monday)
        active_slots = [s for s in all_slots if s.enabled]
        if not active_slots:
            return "当前一周排班中所有餐次均被设为“不做”，请先用 `/排班` 开启需要做饭的餐次。"

        inv = self.list_inventory()
        with self.db.read() as conn:
            stock = self._available_before_week(conn, monday.isoformat())
        inv = [
            dict(r, quantity=stock[(r["std_name"], r["unit"])])
            for r in inv
            if stock.get((r["std_name"], r["unit"]), 0.0) > 0
        ]
        low_alert, low_reason = self.evaluate_stock_sufficiency(inv, upcoming_slots=active_slots)
        fav_hint = self._read_favorite_recipes_hint()

        inv_lines = [
            f"- {r['std_name']} {self._human_stock_str(r['std_name'], float(r['quantity']), r['unit'])}（保鲜 Tier{r['freshness_tier']}，{r['storage_zone']}）"
            for r in inv
        ] or ["（当前无库存，请按均衡家常营养自由搭配全部餐次）"]

        slot_lines = []
        for s in active_slots:
            diet_tags = []
            for d in s.diners:
                tag = f"{d.display_name}({d.age_group}"
                if d.child_age_years:
                    tag += f",{d.child_age_years}岁"
                if d.dietary_notes:
                    tag += f",{d.dietary_notes}"
                if d.allergies:
                    tag += f",严禁过敏原:{'/'.join(d.allergies)}"
                tag += ")"
                diet_tags.append(tag)
            slot_lines.append(
                f"- {s.meal_date} ({s.weekday_cn}) [{s.meal_type}/{s.meal_cn}]｜用餐: {', '.join(diet_tags)}｜规格: {s.spec}"
            )

        sys_prompt = (
            "你是资深中国家庭营养师与适老化家常菜主厨。请严格按照给定的【三餐出席排班表】与【冰箱现有食材】生成一周菜单 JSON（附 0~1 的 confidence）。\n"
            "硬性规则：\n"
            "1. 必须覆盖排班表中列出的每一个 (meal_date, meal_type)，一顿都不能漏。\n"
            "2. 保鲜期优先：Tier1（绿叶菜/鲜鱼/豆腐）优先排在周一、周二；Tier2 排周三、周四；Tier3（冻品/根茎）排周五至周日。\n"
            "3. 老人掌勺减负：每道菜 steps 控制在 3 步极简大白话（每步不超过 18 字），不要复杂西餐烘焙。\n"
            "4. 过敏原与老幼同源分盛：严禁使用任何出席成员的过敏原食材！凡有儿童(child)出席的餐次，严禁无保护重辣或带细刺鱼类；"
            "若大人菜需微辣，必须在该菜 steps 及 elder_kid_tip 写明『先盛出宝宝和老人清淡软烂份，锅底再加辣给大人』。\n"
            "5. 每道菜的 ingredients 必须给出明确的中文标准食材名、大于 0 的数值 quantity 与常用单位（克/毫升/个）。\n"
            "6. 在满足禁用项和排班的前提下，同餐不同菜和主食尽量不重复主料，相邻餐次轮换主料。"
        )
        user_prompt = (
            f"【家庭拿手菜偏好参考】\n{fav_hint}\n\n"
            f"【冰箱现有库存（按保鲜紧急度排序）】\n" + "\n".join(inv_lines) + "\n\n"
            f"【本周需排菜餐次清单（共 {len(active_slots)} 顿）】\n" + "\n".join(slot_lines)
            + (f"\n\n【用户本周特别嘱咐】\n{extra_note}" if extra_note.strip() else "")
        )

        policy = getattr(self.ai, "policy", {}) or {}
        has_remote_fn = getattr(self.ai, "has_remote_provider", None)
        use_remote = bool(
            callable(has_remote_fn)
            and has_remote_fn("text")
            and policy.get("allow_remote_intent") is True
        )
        task = TaskProfile(
            task_name="weekly_menu_plan",
            privacy="standard" if use_remote else "strict_local",
            modality="text",
            complexity="high",
            latency_sla="tolerant",
            total_timeout_seconds=45.0,
            json_schema=MENU_PLAN_SCHEMA,
            domain_validator=self._build_menu_domain_validator(active_slots),
        )
        template_only = policy.get("template_weekly_menu") is True
        ai_res = None
        if not template_only:
            try:
                ai_res = await self.ai.execute(task, sys_prompt, user_prompt, allow_remote=use_remote)
            except RuntimeError:
                pass
        if ai_res is None:
            suggestions: Sequence[str] = ()
            grams = {name: qty for (name, unit), qty in stock.items() if unit == "克" and qty > 0}
            if not template_only and policy.get("meal_candidates") is True:
                names = sorted(set(grams).intersection(MEAL_INGREDIENTS))[:32]
                if names:
                    try:
                        proposal = await self.ai.plan_candidates(
                            kind="meals",
                            ingredients=names,
                            servings=max(len(s.diners) for s in active_slots),
                        )
                        suggestions = proposal.data["suggestions"]
                    except (RuntimeError, ValueError):
                        pass
            try:
                data = build_template_menu(active_slots, grams, suggestions=suggestions, note=extra_note)
            except RecipeGap as gap:
                return f"未生成菜单，原计划保留。{gap}。"
            ai_res = AIResult(data=data, provider_id="本地家常模板", latency_ms=0)
        reason = validate_against_schema(ai_res.data, MENU_PLAN_SCHEMA) or task.domain_validator(ai_res.data)
        if reason:
            return f"菜单校验未通过，原计划保留。{reason}"
        meals_by_key = {
            (str(m["meal_date"]).strip(), str(m["meal_type"]).strip()): m
            for m in (ai_res.data.get("meals") or [])
        }

        now_iso = self.db.now_iso()
        with self.db.tx() as conn:
            if all_slots != self.identity.resolve_week_schedule(monday):
                return "排菜期间家庭成员或排班发生变化，请按最新安排重新生成。"
            self._remember_purchases(conn)
            pub_row = conn.execute("SELECT revision FROM meal_plans WHERE id = ?", (pub_uid,)).fetchone()
            next_rev = (int(pub_row["revision"]) + 1) if pub_row else 1

            conn.execute(
                """INSERT OR REPLACE INTO meal_plans(
                   id, household_id, week_key, week_start, week_end, status, revision,
                   low_stock_alert, low_stock_reason, plan_json, obsidian_path, video_path, created_at, published_at)
                   VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, '', '', ?, '')""",
                (
                    draft_uid,
                    self.hid,
                    week_key,
                    monday.isoformat(),
                    sunday.isoformat(),
                    next_rev,
                    1 if low_alert else 0,
                    low_reason,
                    json.dumps(ai_res.data, ensure_ascii=False),
                    now_iso,
                ),
            )
            conn.execute("DELETE FROM meal_plan_items WHERE plan_id = ?", (draft_uid,))
            for s in active_slots:
                m_obj = meals_by_key[(s.meal_date, s.meal_type)]
                conn.execute(
                    """INSERT INTO meal_plan_items(
                       plan_id, meal_date, weekday_key, meal_type, diners_json, spec,
                       dishes_json, elder_kid_tip, audio_path, image_path)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '')""",
                    (
                        draft_uid,
                        s.meal_date,
                        s.weekday_key,
                        s.meal_type,
                        json.dumps(s.diner_names, ensure_ascii=False),
                        s.spec,
                        json.dumps(m_obj.get("dishes") or [], ensure_ascii=False),
                        str(m_obj.get("elder_kid_tip") or "").strip(),
                    ),
                )
            self._recompute_shopping_list(conn, draft_uid)

        return self.format_plan_overview(draft_uid, provider_note=ai_res.provider_id, preview=True)

    def _hydrate_bundle(self, conn: Any, p_row: Any) -> Dict[str, Any]:
        pid = p_row["id"]
        items = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM meal_plan_items WHERE plan_id = ? ORDER BY meal_date ASC, id ASC",
                (pid,),
            ).fetchall()
        ]
        for it in items:
            it["diners"] = json.loads(it["diners_json"] or "[]")
            it["dishes"] = json.loads(it["dishes_json"] or "[]")
            it["weekday_cn"] = WEEKDAY_CN.get(it["weekday_key"], it["weekday_key"])
            it["meal_cn"] = MEAL_CN.get(it["meal_type"], it["meal_type"])

        shopping = [
            dict(r)
            for r in conn.execute(
                """SELECT * FROM shopping_list_items
                   WHERE plan_id = ?
                   ORDER BY is_staple_check ASC, aisle_category ASC, std_name ASC""",
                (pid,),
            ).fetchall()
        ]
        plan_dict = dict(p_row)
        plan_dict["display_id"] = plan_dict.get("week_key") or (pid.split(":")[1] if ":" in pid else pid)
        plan_dict["items"] = items
        stock = self._available_before_week(conn, p_row["week_start"])
        plan_dict["shopping"] = self.classify_shopping(shopping, stock)
        if p_row["week_end"] >= _current_today().isoformat():
            inv = [
                dict(std_name=name, unit=u, quantity=q, category=classify_ingredient(name)[0])
                for (name, u), q in stock.items()
                if q > 0
            ]
            alert, reason = self.evaluate_stock_sufficiency(inv, plan_items=items)
            plan_dict.update(low_stock_alert=int(alert), low_stock_reason=reason)
        return plan_dict

    def get_plan_bundle(
        self,
        plan_uid: Optional[str] = None,
        week_hint: str = "",
        *,
        conn: Any = None,
    ) -> Optional[Dict[str, Any]]:
        """获取当前活跃菜单；传入 conn 时在同一事务连接内读取，避免自锁或读旧快照。"""
        with (self.db.read() if conn is None else nullcontext(conn)) as c:
            if plan_uid:
                p_row = c.execute(
                    "SELECT * FROM meal_plans WHERE id = ? AND household_id = ?",
                    (plan_uid, self.hid),
                ).fetchone()
                return self._hydrate_bundle(c, p_row) if p_row else None

            if any(k in week_hint for k in ("本周", "这周", "下周", "次周")):
                mon = self.target_monday(week_hint=week_hint)
                wk = self.week_key_for_monday(mon)
                p_row = c.execute(
                    """SELECT * FROM meal_plans
                       WHERE household_id = ? AND week_key = ?
                       ORDER BY CASE WHEN status = 'draft' THEN 0 ELSE 1 END LIMIT 1""",
                    (self.hid, wk),
                ).fetchone()
                return self._hydrate_bundle(c, p_row) if p_row else None

            p_row = c.execute(
                """SELECT * FROM meal_plans
                   WHERE household_id = ? AND status = 'draft'
                   ORDER BY created_at DESC LIMIT 1""",
                (self.hid,),
            ).fetchone()
            if p_row:
                return self._hydrate_bundle(c, p_row)

            # 同连接内回退查已发布版本
            d_str = _current_today().isoformat()
            p_cur = c.execute(
                """SELECT * FROM meal_plans
                   WHERE household_id = ? AND status = 'published'
                     AND week_start <= ? AND week_end >= ?
                   ORDER BY published_at DESC LIMIT 1""",
                (self.hid, d_str, d_str),
            ).fetchone()
            if p_cur:
                return self._hydrate_bundle(c, p_cur)
            p_lat = c.execute(
                """SELECT * FROM meal_plans
                   WHERE household_id = ? AND status = 'published'
                   ORDER BY week_start DESC, published_at DESC LIMIT 1""",
                (self.hid,),
            ).fetchone()
            return self._hydrate_bundle(c, p_lat) if p_lat else None

    def get_published_bundle_for_date(self, target_date: date, *, conn: Any = None) -> Optional[Dict[str, Any]]:
        d_str = target_date.isoformat()
        with (self.db.read() if conn is None else nullcontext(conn)) as c:
            p_row = c.execute(
                """SELECT * FROM meal_plans
                   WHERE household_id = ? AND status = 'published'
                     AND week_start <= ? AND week_end >= ?
                   ORDER BY published_at DESC LIMIT 1""",
                (self.hid, d_str, d_str),
            ).fetchone()
            return self._hydrate_bundle(c, p_row) if p_row else None

    def get_latest_published_bundle(self, *, conn: Any = None) -> Optional[Dict[str, Any]]:
        with (self.db.read() if conn is None else nullcontext(conn)) as c:
            p_row = c.execute(
                """SELECT * FROM meal_plans
                   WHERE household_id = ? AND status = 'published'
                   ORDER BY week_start DESC, published_at DESC LIMIT 1""",
                (self.hid,),
            ).fetchone()
            return self._hydrate_bundle(c, p_row) if p_row else None

    def get_elder_web_bundle(self, ref_date: Optional[date] = None) -> Optional[Dict[str, Any]]:
        d = ref_date or _current_today()
        cur_pub = self.get_published_bundle_for_date(d)
        if cur_pub:
            return cur_pub
        return self.get_latest_published_bundle()

    def _ensure_editable_draft_for_week(self, conn: Any, week_key: str) -> Optional[str]:
        draft_uid = self.make_plan_uid(week_key, "draft")
        d_row = conn.execute("SELECT id FROM meal_plans WHERE id = ?", (draft_uid,)).fetchone()
        if d_row:
            return draft_uid

        pub_uid = self.make_plan_uid(week_key, "published")
        p_row = conn.execute("SELECT * FROM meal_plans WHERE id = ?", (pub_uid,)).fetchone()
        if not p_row:
            return None

        now_iso = self.db.now_iso()
        conn.execute(
            """INSERT INTO meal_plans(
               id, household_id, week_key, week_start, week_end, status, revision,
               low_stock_alert, low_stock_reason, plan_json, obsidian_path, video_path, created_at, published_at)
               VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, '', '', ?, '')""",
            (
                draft_uid,
                self.hid,
                p_row["week_key"],
                p_row["week_start"],
                p_row["week_end"],
                int(p_row["revision"] or 1) + 1,
                p_row["low_stock_alert"],
                p_row["low_stock_reason"],
                p_row["plan_json"],
                now_iso,
            ),
        )
        items = conn.execute(
            "SELECT * FROM meal_plan_items WHERE plan_id = ? ORDER BY meal_date ASC, id ASC",
            (pub_uid,),
        ).fetchall()
        for it in items:
            conn.execute(
                """INSERT INTO meal_plan_items(
                   plan_id, meal_date, weekday_key, meal_type, diners_json, spec,
                   dishes_json, elder_kid_tip, audio_path, image_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '')""",
                (
                    draft_uid,
                    it["meal_date"],
                    it["weekday_key"],
                    it["meal_type"],
                    it["diners_json"],
                    it["spec"],
                    it["dishes_json"],
                    it["elder_kid_tip"],
                ),
            )
        self._recompute_shopping_list(conn, draft_uid)
        return draft_uid

    def sync_draft_with_latest_schedule(self, conn: Any, draft_uid: str) -> List[str]:
        p_row = conn.execute(
            "SELECT week_start FROM meal_plans WHERE id = ? AND household_id = ? AND status = 'draft'",
            (draft_uid, self.hid),
        ).fetchone()
        if not p_row:
            return ["未找到当前家庭的菜单草稿"]
        monday = date.fromisoformat(p_row["week_start"])
        slots = self.identity.resolve_week_schedule(monday)
        slot_map = {(s.meal_date, s.meal_type): s for s in slots}
        missing_enabled_slots: List[str] = []

        existing_rows = conn.execute(
            "SELECT id, meal_date, meal_type, diners_json, spec FROM meal_plan_items WHERE plan_id = ?",
            (draft_uid,),
        ).fetchall()
        existing_keys = set()
        for r in existing_rows:
            k = (r["meal_date"], r["meal_type"])
            existing_keys.add(k)
            s_obj = slot_map.get(k)
            if not s_obj or not s_obj.enabled:
                conn.execute("DELETE FROM meal_plan_items WHERE id = ?", (r["id"],))
            elif json.loads(r["diners_json"]) != s_obj.diner_names or r["spec"] != s_obj.spec:
                missing_enabled_slots.append(f"{s_obj.weekday_cn}{s_obj.meal_cn}（人数或菜式规格已变）")

        for s in slots:
            if s.enabled and (s.meal_date, s.meal_type) not in existing_keys:
                missing_enabled_slots.append(f"{s.weekday_cn}{s.meal_cn}")

        self._sync_plan_json(conn, draft_uid)
        self._recompute_shopping_list(conn, draft_uid)
        return missing_enabled_slots

    async def swap_single_meal(self, slot_selector: str, requirement: str) -> str:
        base_bundle = self.get_plan_bundle(week_hint=slot_selector)
        if not base_bundle:
            return "当前还没有对应周的菜单，请先发送 `/生成菜单`。"

        days, meals = self.identity.parse_slot_selector(slot_selector)
        if len(days) != 1 or len(meals) != 1:
            return "请指明要替换的具体某一餐，例如：`/换菜 周三晚餐 换成清蒸鳕鱼和清炒西兰花`"

        target_wk, target_mt = days[0], meals[0]
        monday = date.fromisoformat(base_bundle["week_start"])
        slots = self.identity.resolve_week_schedule(monday)
        slot_obj = next(s for s in slots if s.weekday_key == target_wk and s.meal_type == target_mt)

        if not slot_obj.enabled:
            with self.db.tx() as conn:
                d_uid = self._ensure_editable_draft_for_week(conn, base_bundle["week_key"])
                if d_uid:
                    self.sync_draft_with_latest_schedule(conn, d_uid)
            return f"排班中【{slot_obj.weekday_cn}{slot_obj.meal_cn}】当前已设为“不做/外出”，无需换菜（若需在家吃请先用 `/排班` 或 `/临时排班` 开启）。"

        def _single_validator(data: Dict[str, Any]) -> Optional[str]:
            wrapped = {
                "meals": [
                    {
                        "meal_date": slot_obj.meal_date,
                        "meal_type": slot_obj.meal_type,
                        "dishes": data.get("dishes") or [],
                        "elder_kid_tip": data.get("elder_kid_tip") or "",
                    }
                ]
            }
            return self._build_menu_domain_validator([slot_obj])(wrapped)

        prev_item = next(
            (it for it in base_bundle["items"] if it["weekday_key"] == target_wk and it["meal_type"] == target_mt),
            None,
        )
        old_dishes = " + ".join(d["name"] for d in prev_item["dishes"]) if prev_item else "（新增开启餐次）"

        diner_profiles_desc = []
        for d in slot_obj.diners:
            desc = f"{d.display_name}({d.age_group}"
            if d.child_age_years:
                desc += f",{d.child_age_years}岁"
            if d.dietary_notes:
                desc += f",{d.dietary_notes}"
            if d.allergies:
                desc += f",严禁过敏原:{'/'.join(d.allergies)}"
            desc += ")"
            diner_profiles_desc.append(desc)

        sys_prompt = (
            "你是家庭营养主厨。请按用户要求替换指定这一顿饭的菜谱（附 0~1 的 confidence），保持适合老人掌勺（每道菜最多3步极简做法），"
            "严禁包含任何出席成员的过敏原食材；若有儿童用餐必须遵守免辣无刺或同源先盛出规范，并输出标准化配料克数/个数。"
            "同餐的菜品与主食尽量避免重复主料。"
        )
        user_prompt = (
            f"餐次：{slot_obj.meal_date}（{slot_obj.weekday_cn}{slot_obj.meal_cn}）\n"
            f"用餐成员详情：{', '.join(diner_profiles_desc)}（规格：{slot_obj.spec}）\n"
            f"原定菜品：{old_dishes}\n"
            f"换菜要求：{requirement}"
        )
        policy = getattr(self.ai, "policy", {}) or {}
        has_remote_fn = getattr(self.ai, "has_remote_provider", None)
        use_remote = bool(
            callable(has_remote_fn)
            and has_remote_fn("text")
            and policy.get("allow_remote_intent") is True
        )
        task = TaskProfile(
            task_name="swap_single_meal",
            privacy="standard" if use_remote else "strict_local",
            modality="text",
            complexity="medium",
            latency_sla="interactive",
            total_timeout_seconds=30.0,
            json_schema=SINGLE_MEAL_SWAP_SCHEMA,
            domain_validator=_single_validator,
        )
        try:
            res = await self.ai.execute(task, sys_prompt, user_prompt, allow_remote=use_remote)
        except RuntimeError:
            with self.db.read() as conn:
                stock = self._available_before_week(conn, monday.isoformat())
            try:
                fallback = build_template_menu(
                    [slot_obj],
                    {name: qty for (name, unit), qty in stock.items() if unit == "克"},
                    swap=requirement or "换",
                    previous=[d["name"] for d in prev_item["dishes"]] if prev_item else [],
                )
            except RecipeGap as gap:
                return f"没有换菜，原菜单保留。{gap}。"
            res = AIResult(data=dict(fallback["meals"][0], confidence=1.0), provider_id="本地家常模板", latency_ms=0)
        reason = validate_against_schema(res.data, SINGLE_MEAL_SWAP_SCHEMA) or _single_validator(res.data)
        if reason:
            return f"没有换菜，原菜单保留。{reason}"
        new_dishes = res.data.get("dishes") or []
        new_tip = str(res.data.get("elder_kid_tip") or "").strip()

        cloned_from_pub = base_bundle["status"] == "published"
        with self.db.tx() as conn:
            if slots != self.identity.resolve_week_schedule(monday):
                return "换菜期间家庭成员或排班发生变化，请按最新安排重试。"
            draft_uid = self._ensure_editable_draft_for_week(conn, base_bundle["week_key"])
            assert draft_uid is not None
            self.sync_draft_with_latest_schedule(conn, draft_uid)
            row = conn.execute(
                "SELECT id FROM meal_plan_items WHERE plan_id = ? AND meal_date = ? AND meal_type = ?",
                (draft_uid, slot_obj.meal_date, slot_obj.meal_type),
            ).fetchone()
            if row:
                conn.execute(
                    """UPDATE meal_plan_items
                       SET diners_json = ?, spec = ?, dishes_json = ?, elder_kid_tip = ?, audio_path = '', image_path = ''
                       WHERE id = ?""",
                    (
                        json.dumps(slot_obj.diner_names, ensure_ascii=False),
                        slot_obj.spec,
                        json.dumps(new_dishes, ensure_ascii=False),
                        new_tip,
                        row["id"],
                    ),
                )
            else:
                conn.execute(
                    """INSERT INTO meal_plan_items(
                       plan_id, meal_date, weekday_key, meal_type, diners_json, spec,
                       dishes_json, elder_kid_tip, audio_path, image_path)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '')""",
                    (
                        draft_uid,
                        slot_obj.meal_date,
                        slot_obj.weekday_key,
                        slot_obj.meal_type,
                        json.dumps(slot_obj.diner_names, ensure_ascii=False),
                        slot_obj.spec,
                        json.dumps(new_dishes, ensure_ascii=False),
                        new_tip,
                    ),
                )
            self._sync_plan_json(conn, draft_uid)
            self._recompute_shopping_list(conn, draft_uid)

        new_names = " + ".join(d["name"] for d in new_dishes)
        draft_tip = "（已从已发布菜单派生新草稿，原老人网页不受影响；确认后请发 `/定稿` 更新语音与视频）" if cloned_from_pub else ""
        return (
            f"✓ 已在草稿中替换【{slot_obj.weekday_cn}{slot_obj.meal_cn}】{draft_tip}：\n"
            f"· 原菜品：{old_dishes}\n"
            f"· 新菜品：{new_names}\n"
            + (f"· 👵👶 贴心提示：{new_tip}\n" if new_tip else "")
            + "\n🛒 差额备货清单已自动同步更新（发 `/采购单` 查看，满意请发 `/定稿` 正式发布）。"
        )
