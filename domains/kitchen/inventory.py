"""厨房冰箱库存管理、全量审计流水、自定义包装规格与未核销历史餐次预警。"""
from __future__ import annotations

import math
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ai_gateway.types import TaskProfile
from domains.identity import ResolvedMealSlot
from domains.kitchen.safety import INVENTORY_EXTRACT_SCHEMA
from knowledge.cn_parser import parse_inventory_items as try_fast_parse_inventory_text
from knowledge.ingredients import (
    STAPLE_SEASONINGS,
    classify_ingredient,
    normalize_ingredient_name,
    to_base_amount,
)


DEFAULT_MEAL_AUTO_DEDUCT_HOURS: Dict[str, int] = {
    "breakfast": 10,
    "lunch": 14,
    "dinner": 21,
}


def _current_today() -> date:
    import domains.kitchen as _kpkg
    return _kpkg.date.today()


class InventoryMixin:
    """厨房库存读写、核销与自定义规格能力（由 KitchenService 混入）。"""

    # ── 家庭自定义包装规格（household_unit_overrides）──

    def set_unit_override(self, std_name: str, unit: str, grams_per_unit: float, *, conn: Any = None) -> Dict[str, Any]:
        std = normalize_ingredient_name(std_name)
        u = str(unit or "").strip()
        g = float(grams_per_unit)
        if not std or not u or not math.isfinite(g) or g <= 0:
            raise ValueError("请提供有效的食材名、包装单位和大于 0 的克重。")
        now = self.db.now_iso()
        with (self.db.tx() if conn is None else nullcontext(conn)) as c:
            c.execute(
                """INSERT OR REPLACE INTO household_unit_overrides
                   (household_id, std_name, unit, grams_per_unit, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (self.hid, std, u, round(g, 2), now),
            )
            # 若库存中已有该未换算包装单位，自动迁移折算为标准克重并合并
            existing_un = c.execute(
                """SELECT id, raw_name, category, quantity, freshness_tier, storage_zone
                   FROM ingredients_inventory
                   WHERE household_id = ? AND std_name = ? AND unit = ? AND status = 'in_stock'""",
                (self.hid, std, u),
            ).fetchone()
            if existing_un and u != "克":
                add_g = round(float(existing_un["quantity"]) * g, 2)
                c.execute("DELETE FROM ingredients_inventory WHERE id = ?", (existing_un["id"],))
                existing_g = c.execute(
                    """SELECT id, quantity FROM ingredients_inventory
                       WHERE household_id = ? AND std_name = ? AND unit = '克' AND status = 'in_stock'""",
                    (self.hid, std),
                ).fetchone()
                if existing_g:
                    new_g = round(float(existing_g["quantity"]) + add_g, 2)
                    c.execute(
                        "UPDATE ingredients_inventory SET quantity = ?, updated_at = ? WHERE id = ?",
                        (new_g, now, existing_g["id"]),
                    )
                else:
                    c.execute(
                        """INSERT INTO ingredients_inventory(
                           household_id, std_name, raw_name, category, quantity, unit,
                           freshness_tier, storage_zone, status, updated_at)
                           VALUES (?, ?, ?, ?, ?, '克', ?, ?, 'in_stock', ?)""",
                        (
                            self.hid,
                            std,
                            existing_un["raw_name"],
                            existing_un["category"],
                            add_g,
                            existing_un["freshness_tier"],
                            existing_un["storage_zone"],
                            now,
                        ),
                    )
                    new_g = add_g
                c.execute(
                    """INSERT INTO kitchen_stock_events
                       (household_id, std_name, unit, action, quantity, balance, recorded_at)
                       VALUES (?, ?, '克', 'resolve_weight', ?, ?, ?)""",
                    (self.hid, std, add_g, new_g, now),
                )
            self._bump_inventory_and_refresh_drafts(c)
        return {"std_name": std, "unit": u, "grams_per_unit": round(g, 2)}

    def get_unit_overrides(self, conn: Any = None) -> Dict[Tuple[str, str], float]:
        with (self.db.read() if conn is None else nullcontext(conn)) as c:
            rows = c.execute(
                "SELECT std_name, unit, grams_per_unit FROM household_unit_overrides WHERE household_id = ?",
                (self.hid,),
            ).fetchall()
        return {(str(r["std_name"]), str(r["unit"])): float(r["grams_per_unit"]) for r in rows}

    def convert_amount(
        self,
        std_name: str,
        qty: float,
        unit: str,
        *,
        overrides: Optional[Dict[Tuple[str, str], float]] = None,
        conn: Any = None,
    ) -> Tuple[float, str]:
        std = normalize_ingredient_name(std_name)
        u = str(unit or "份").strip() or "份"
        ov = overrides if overrides is not None else self.get_unit_overrides(conn=conn)
        if (std, u) in ov:
            return round(float(qty) * ov[(std, u)], 2), "克"
        return to_base_amount(std, qty, u)

    # ── 入库、盘点与清空 ──

    def upsert_inventory_items(
        self,
        items: Sequence[Dict[str, Any]],
        replace_all: bool = False,
        *,
        conn: Any = None,
        snapshot: bool = False,
    ) -> List[Dict[str, Any]]:
        if snapshot and replace_all:
            raise ValueError("局部盘点不能同时整库重置")
        overrides = self.get_unit_overrides(conn=conn)
        aggregated: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for it in items:
            raw_name = str(it.get("name") or "").strip()
            if not raw_name or isinstance(it.get("quantity"), bool):
                continue
            qty_raw = float(it.get("quantity") or 0.0)
            if not math.isfinite(qty_raw) or qty_raw <= 0:
                continue
            std_name = normalize_ingredient_name(raw_name)
            if not std_name:
                continue
            cat, _, tier, def_zone, _ = classify_ingredient(std_name)
            unit_raw = str(it.get("unit") or "份").strip() or "份"
            base_val, base_unit = self.convert_amount(std_name, qty_raw, unit_raw, overrides=overrides)
            if not math.isfinite(base_val) or round(base_val, 2) <= 0:
                continue
            zone = str(it.get("storage_zone") or def_zone).strip() or def_zone

            agg_key = (std_name, base_unit)
            if agg_key in aggregated:
                if snapshot:
                    if aggregated[agg_key]["quantity"] != round(base_val, 2):
                        raise ValueError(f"{std_name} 有不同的盘点数量，请确认余额")
                    continue
                amount = aggregated[agg_key]["quantity"] + base_val
                if not math.isfinite(amount):
                    raise ValueError("食材总量超出范围")
                aggregated[agg_key]["quantity"] = round(amount, 2)
            else:
                aggregated[agg_key] = {
                    "std_name": std_name,
                    "raw_name": raw_name,
                    "category": cat,
                    "quantity": round(base_val, 2),
                    "unit": base_unit,
                    "tier": tier,
                    "zone": zone,
                }

        if not aggregated:
            return []

        now = self.db.now_iso()
        saved: List[Dict[str, Any]] = []
        with (self.db.tx() if conn is None else nullcontext(conn)) as c:
            if replace_all:
                c.execute(
                    "DELETE FROM ingredients_inventory WHERE household_id = ? AND status = 'in_stock'",
                    (self.hid,),
                )
            for (std_name, base_unit), entry in aggregated.items():
                existing = c.execute(
                    """SELECT id, quantity FROM ingredients_inventory
                       WHERE household_id = ? AND std_name = ? AND unit = ? AND status = 'in_stock'""",
                    (self.hid, std_name, base_unit),
                ).fetchone()
                if existing:
                    new_qty = entry["quantity"] if snapshot else round(float(existing["quantity"]) + entry["quantity"], 2)
                    if not math.isfinite(new_qty):
                        raise ValueError("食材总量超出范围")
                    c.execute(
                        """UPDATE ingredients_inventory
                           SET raw_name = ?, quantity = ?, category = ?, freshness_tier = ?,
                               storage_zone = ?, updated_at = ?
                           WHERE id = ?""",
                        (entry["raw_name"], new_qty, entry["category"], entry["tier"], entry["zone"], now, existing["id"]),
                    )
                    saved.append({"std_name": std_name, "quantity": new_qty, "unit": base_unit, "tier": entry["tier"]})
                else:
                    c.execute(
                        """INSERT INTO ingredients_inventory(
                           household_id, std_name, raw_name, category, quantity, unit,
                           freshness_tier, storage_zone, status, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'in_stock', ?)""",
                        (
                            self.hid,
                            std_name,
                            entry["raw_name"],
                            entry["category"],
                            entry["quantity"],
                            base_unit,
                            entry["tier"],
                            entry["zone"],
                            now,
                        ),
                    )
                    saved.append({"std_name": std_name, "quantity": entry["quantity"], "unit": base_unit, "tier": entry["tier"]})
                c.execute(
                    """INSERT INTO kitchen_stock_events
                       (household_id, std_name, unit, action, quantity, balance, recorded_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        self.hid,
                        std_name,
                        base_unit,
                        "snapshot" if snapshot else "reset" if replace_all else "add",
                        entry["quantity"],
                        saved[-1]["quantity"],
                        now,
                    ),
                )

            self._bump_inventory_and_refresh_drafts(c)
        return saved

    async def ingest_inventory(
        self,
        text: str = "",
        image_paths: Optional[List[Path]] = None,
        replace_all: bool = False,
    ) -> str:
        items: Optional[List[Dict[str, Any]]] = None
        used_provider = "fast_rule"

        if text and not image_paths:
            items = try_fast_parse_inventory_text(text)

        if items is None:
            is_vision = bool(image_paths)
            task = TaskProfile(
                task_name="inventory_extract",
                privacy="strict_local",
                modality="vision" if is_vision else "text",
                complexity="medium" if is_vision else "low",
                latency_sla="interactive",
                json_schema=INVENTORY_EXTRACT_SCHEMA,
            )
            sys_prompt = (
                "你是家庭厨房食材盘点助手。请从用户的语音转写文本、冰箱照片或买菜订单截图中提取所有食材，"
                "标准化名称（如西红柿、土豆、牛腩、菠菜、鸡蛋、牛奶），给出大于 0 的数量与常用单位（克、毫升、个、把、盒、条），"
                "判断存放位置（冷藏/冷冻/常温），并输出 0~1 的 confidence。"
            )
            u_prompt = text.strip() or "请识别图片中的所有食材及估算分量。"
            res = await self.ai.execute(task, sys_prompt, u_prompt, image_paths=image_paths)
            items = res.data.get("items") or []
            used_provider = res.provider_id

        snapshot = bool(image_paths)
        saved = self.upsert_inventory_items(items, replace_all=replace_all and not snapshot, snapshot=snapshot)
        if not saved:
            return "未识别到有效食材，请重试（例如：`食材：牛腩500克，西红柿4个，菠菜一把` 或拍冰箱照片）。"

        mode_str = "已局部盘点" if snapshot else "已重置并录入" if replace_all else "已补充入库"
        via = "" if used_provider == "fast_rule" else f"（由 {used_provider} 识别）"
        return f"✓ {mode_str} {len(saved)} 种标准食材{via}！\n\n" + self.format_inventory_summary()

    def clear_inventory(self, arg: str = "") -> str:
        """安全清空或移除单项库存，并完整记录 kitchen_stock_events 审计流水。"""
        s = (arg or "").strip()
        if not s:
            return "⚠️ 为防止误删全部库存：\n· 移除单个食材请发：`/清库存 菠菜`\n· 确认清空全部冰箱库存请发：`/清库存 确认`"
        now = self.db.now_iso()
        with self.db.tx() as conn:
            if s.lower() in ("确认", "全部", "confirm", "all"):
                existing = conn.execute(
                    "SELECT std_name, unit, quantity FROM ingredients_inventory WHERE household_id = ?",
                    (self.hid,),
                ).fetchall()
                conn.execute("DELETE FROM ingredients_inventory WHERE household_id = ?", (self.hid,))
                for r in existing:
                    conn.execute(
                        """INSERT INTO kitchen_stock_events
                           (household_id, std_name, unit, action, quantity, balance, recorded_at)
                           VALUES (?, ?, ?, 'clear_all', ?, 0.0, ?)""",
                        (self.hid, r["std_name"], r["unit"], -float(r["quantity"]), now),
                    )
                self._bump_inventory_and_refresh_drafts(conn)
                return "✓ 已清空当前冰箱全部食材库存（待定稿采购单已同步更新）。"

            std = normalize_ingredient_name(s)
            rows = conn.execute(
                "SELECT id, unit, quantity FROM ingredients_inventory WHERE household_id = ? AND std_name = ?",
                (self.hid, std),
            ).fetchall()
            if rows:
                conn.execute(
                    "DELETE FROM ingredients_inventory WHERE household_id = ? AND std_name = ?",
                    (self.hid, std),
                )
                for r in rows:
                    conn.execute(
                        """INSERT INTO kitchen_stock_events
                           (household_id, std_name, unit, action, quantity, balance, recorded_at)
                           VALUES (?, ?, ?, 'clear', ?, 0.0, ?)""",
                        (self.hid, std, r["unit"], -float(r["quantity"]), now),
                    )
                self._bump_inventory_and_refresh_drafts(conn)
                return f"✓ 已从库存移除：{std}（待定稿采购单已同步更新）"
            return f"库存中没有找到：{std}"

    def deduct_inventory(self, expr: str = "", ref_date: Optional[date] = None) -> str:
        """库存减量与按已发布餐次幂等核销，所有扣减均记录 kitchen_stock_events 审计流水。"""
        s = (expr or "").strip()
        if not s or s in ("今日", "今天", "today"):
            return self.deduct_published_meals_for_date(ref_date or _current_today())

        # 支持指定单餐核销：`/扣库存 今日早餐` / `/扣库存 午餐`
        meal_map = {"早餐": "breakfast", "早饭": "breakfast", "午餐": "lunch", "午饭": "lunch", "晚餐": "dinner", "晚饭": "dinner"}
        for cn, mt in meal_map.items():
            if s in (cn, "今日" + cn, "今天" + cn):
                return self.deduct_published_meals_for_date(ref_date or _current_today(), meal_types=[mt])

        parsed = try_fast_parse_inventory_text(s)
        if not parsed:
            return "用法：\n· `/扣库存 今日`（按今天已发布菜单自动核销配料，防重复扣减）\n· `/扣库存 牛腩250克，鸡蛋2个`（按指定用量扣减）"

        changes: List[str] = []
        now = self.db.now_iso()
        with self.db.tx() as conn:
            overrides = self.get_unit_overrides(conn=conn)
            for it in parsed:
                std = normalize_ingredient_name(it["name"])
                sub_val, sub_unit = self.convert_amount(std, float(it["quantity"]), str(it["unit"]), overrides=overrides)
                row = conn.execute(
                    """SELECT id, quantity FROM ingredients_inventory
                       WHERE household_id = ? AND std_name = ? AND unit = ? AND status = 'in_stock'""",
                    (self.hid, std, sub_unit),
                ).fetchone()
                if not row:
                    changes.append(f"{std}（不在库，跳过）")
                    continue
                rem = round(float(row["quantity"]) - sub_val, 2)
                if rem <= 1e-6:
                    conn.execute("DELETE FROM ingredients_inventory WHERE id = ?", (row["id"],))
                    actual_bal = 0.0
                    changes.append(f"{std}（已用完移除）")
                else:
                    conn.execute(
                        "UPDATE ingredients_inventory SET quantity = ?, updated_at = ? WHERE id = ?",
                        (rem, now, row["id"]),
                    )
                    actual_bal = rem
                    changes.append(f"{std}（剩余 {self._human_stock_str(std, rem, sub_unit)}）")
                conn.execute(
                    """INSERT INTO kitchen_stock_events
                       (household_id, std_name, unit, action, quantity, balance, recorded_at)
                       VALUES (?, ?, ?, 'deduct', ?, ?, ?)""",
                    (self.hid, std, sub_unit, -round(sub_val, 2), actual_bal, now),
                )
            self._bump_inventory_and_refresh_drafts(conn)
        return "✓ 已核销扣减库存：\n· " + "\n· ".join(changes)

    def deduct_published_meals_for_date(
        self,
        target_date: date,
        *,
        current_hour: Optional[int] = None,
        meal_types: Optional[Sequence[str]] = None,
    ) -> str:
        """
        按日期与餐次幂等核销库存：
        - 传入 current_hour 时，若 target_date 是当天则不提前核销尚未到点的未来餐次（如上午不核销晚饭）；
        - 传入 meal_types 时仅核销指定餐次；
        - 每次实物扣减同步写入 kitchen_stock_events 审计流水。
        """
        d_str = target_date.isoformat()
        bundle = self.get_published_bundle_for_date(target_date)
        if not bundle:
            return f"日期 {d_str} 没有已定稿发布的菜单，无法自动核销。"
        day_items = [it for it in bundle["items"] if it["meal_date"] == d_str]
        if not day_items:
            return f"日期 {d_str} 未安排在家用餐，无需核销库存。"

        allowed_types = set(meal_types) if meal_types else None
        if current_hour is not None and target_date == _current_today() and allowed_types is None:
            due_types = set()
            if current_hour >= 7:
                due_types.add("breakfast")
            if current_hour >= 11:
                due_types.add("lunch")
            if current_hour >= 17:
                due_types.add("dinner")
            allowed_types = due_types

        future_skipped: List[str] = []
        now_iso = self.db.now_iso()
        deducted_meals: List[str] = []
        skipped_meals: List[str] = []
        with self.db.tx() as conn:
            overrides = self.get_unit_overrides(conn=conn)
            for it in day_items:
                mt = it["meal_type"]
                if allowed_types is not None and mt not in allowed_types:
                    future_skipped.append(it["meal_cn"])
                    continue
                done = conn.execute(
                    """SELECT 1 FROM inventory_deductions
                       WHERE household_id = ? AND meal_date = ? AND meal_type = ?""",
                    (self.hid, d_str, mt),
                ).fetchone()
                if done:
                    skipped_meals.append(it["meal_cn"])
                    continue
                for d in it["dishes"]:
                    for ing in d.get("ingredients") or []:
                        std = normalize_ingredient_name(str(ing.get("name") or ""))
                        if not std:
                            continue
                        sub_val, sub_unit = self.convert_amount(
                            std, float(ing.get("quantity") or 0), str(ing.get("unit") or "克"), overrides=overrides
                        )
                        row = conn.execute(
                            """SELECT id, quantity FROM ingredients_inventory
                               WHERE household_id = ? AND std_name = ? AND unit = ? AND status = 'in_stock'""",
                            (self.hid, std, sub_unit),
                        ).fetchone()
                        if row:
                            rem = round(float(row["quantity"]) - sub_val, 2)
                            if rem <= 1e-6:
                                conn.execute("DELETE FROM ingredients_inventory WHERE id = ?", (row["id"],))
                                actual_bal = 0.0
                            else:
                                conn.execute(
                                    "UPDATE ingredients_inventory SET quantity = ?, updated_at = ? WHERE id = ?",
                                    (rem, now_iso, row["id"]),
                                )
                                actual_bal = rem
                            conn.execute(
                                """INSERT INTO kitchen_stock_events
                                   (household_id, std_name, unit, action, quantity, balance, recorded_at)
                                   VALUES (?, ?, ?, 'meal_deduct', ?, ?, ?)""",
                                (self.hid, std, sub_unit, -round(sub_val, 2), actual_bal, now_iso),
                            )
                conn.execute(
                    """INSERT INTO inventory_deductions(household_id, meal_date, meal_type, plan_id, deducted_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (self.hid, d_str, mt, bundle["id"], now_iso),
                )
                deducted_meals.append(it["meal_cn"])
            if deducted_meals:
                self._bump_inventory_and_refresh_drafts(conn)

        if not deducted_meals and skipped_meals:
            msg = f"ℹ️ {d_str} 的 {'、'.join(skipped_meals)} 此前已核销过，未重复扣减。"
        elif not deducted_meals and future_skipped:
            msg = f"ℹ️ {d_str} 的 {'、'.join(future_skipped)} 尚未到用餐时间，暂不提前核销。"
        else:
            msg = f"✓ 已按 {d_str} 定稿菜谱自动核销：{'、'.join(deducted_meals)}"
            if skipped_meals:
                msg += f"（已跳过重复核销：{'、'.join(skipped_meals)}）"
        if future_skipped and deducted_meals:
            msg += f"（未到点暂不核销：{'、'.join(future_skipped)}）"
        return msg

    def auto_deduct_past_meals(
        self,
        now: Optional[datetime] = None,
        *,
        lookback_days: int = 7,
        meal_cutoff_hours: Optional[Dict[str, int]] = None,
    ) -> Dict[str, Any]:
        """
        每餐时间过后自动按已定稿菜谱幂等消减冰箱库存（默认：早 10:00 / 午 14:00 / 晚 21:00）：
        - 扫描近 lookback_days 天（含今天）已定稿且尚未核销的餐次；
        - 历史日期直接消减，今天仅消减已过对应餐后时间点的餐次；
        - 只扣减冰箱内已有库存，最低归零不扣成负数，全量写入 kitchen_stock_events 与 inventory_deductions；
        - 后续买菜入库或盘点冰箱时自动校准回实际库存。
        """
        cur_dt = now or datetime.now()
        d_today = cur_dt.date()
        cutoffs = dict(DEFAULT_MEAL_AUTO_DEDUCT_HOURS)
        if meal_cutoff_hours:
            for k, v in meal_cutoff_hours.items():
                if k in cutoffs:
                    try:
                        cutoffs[k] = max(0, min(23, int(v)))
                    except (TypeError, ValueError):
                        pass

        start_str = (d_today - timedelta(days=max(0, int(lookback_days)))).isoformat()
        today_str = d_today.isoformat()
        now_iso = self.db.now_iso()
        deducted_meals: List[str] = []
        deducted_items: List[str] = []

        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """SELECT i.meal_date, i.meal_type, i.dishes_json, p.id AS plan_id, p.published_at
                   FROM meal_plan_items i
                   JOIN meal_plans p ON p.id = i.plan_id
                   WHERE p.household_id = ? AND p.status = 'published'
                     AND i.meal_date >= ? AND i.meal_date <= ?
                     AND NOT EXISTS (
                         SELECT 1 FROM inventory_deductions d
                         WHERE d.household_id = p.household_id
                           AND d.meal_date = i.meal_date
                           AND d.meal_type = i.meal_type
                     )
                   ORDER BY i.meal_date ASC, CASE i.meal_type
                       WHEN 'breakfast' THEN 1 WHEN 'lunch' THEN 2 ELSE 3 END ASC""",
                (self.hid, start_str, today_str),
            ).fetchall()
            if not rows:
                return {"deducted_count": 0, "meals": [], "deducted_items": []}

            # 读取最近一次全库重置与各食材最近一次盘点校准时间，绝不对盘点/重置之前的漏扣餐次倒扣当前真实库存
            last_global_reconcile: Optional[datetime] = None
            g_row = conn.execute(
                """SELECT MAX(recorded_at) AS ts FROM kitchen_stock_events
                   WHERE household_id = ? AND action IN ('reset', 'clear_all')""",
                (self.hid,),
            ).fetchone()
            if g_row and g_row["ts"]:
                try:
                    last_global_reconcile = datetime.fromisoformat(str(g_row["ts"]))
                except ValueError:
                    last_global_reconcile = None

            item_reconcile_map: Dict[Tuple[str, str], datetime] = {}
            for s_row in conn.execute(
                """SELECT std_name, unit, MAX(recorded_at) AS ts FROM kitchen_stock_events
                   WHERE household_id = ? AND action IN ('snapshot', 'reset', 'clear', 'clear_all')
                   GROUP BY std_name, unit""",
                (self.hid,),
            ).fetchall():
                if s_row["ts"]:
                    try:
                        item_reconcile_map[(str(s_row["std_name"]), str(s_row["unit"]))] = datetime.fromisoformat(str(s_row["ts"]))
                    except ValueError:
                        pass

            import json as _json
            overrides = self.get_unit_overrides(conn=conn)
            for r in rows:
                m_date = str(r["meal_date"])
                mt = str(r["meal_type"])
                cutoff_h = cutoffs.get(mt, 21)
                try:
                    m_day_obj = date.fromisoformat(m_date)
                except ValueError:
                    continue
                meal_cutoff_dt = datetime(m_day_obj.year, m_day_obj.month, m_day_obj.day, cutoff_h, 0, 0)

                # 1) 尚未到达本餐餐后消减时间点，暂不提前扣减
                if cur_dt < meal_cutoff_dt:
                    continue

                # 2) 周中发布本周菜单时，发布时间晚于该餐消减时间点的历史虚餐绝不可倒扣当前库存
                pub_raw = str(r["published_at"] or "").strip()
                if pub_raw:
                    try:
                        pub_dt = datetime.fromisoformat(pub_raw)
                        if pub_dt >= meal_cutoff_dt:
                            continue
                    except ValueError:
                        pass

                # 3) 若该餐次之后已经做过整库重置/清库，则仅标记已结算，不从新盘点库存里倒扣历史餐次
                reconciled_globally = bool(last_global_reconcile is not None and last_global_reconcile >= meal_cutoff_dt)
                try:
                    dishes = _json.loads(r["dishes_json"] or "[]")
                except Exception:
                    dishes = []
                if not reconciled_globally:
                    for d in dishes:
                        for ing in (d.get("ingredients") or []):
                            std = normalize_ingredient_name(str(ing.get("name") or ""))
                            if not std:
                                continue
                            sub_val, sub_unit = self.convert_amount(
                                std, float(ing.get("quantity") or 0), str(ing.get("unit") or "克"), overrides=overrides
                            )
                            if sub_val <= 0:
                                continue
                            # 若该食材在此餐次之后做过局部盘点快照，则以盘点余额为准，不再倒扣
                            item_rec_dt = item_reconcile_map.get((std, sub_unit))
                            if item_rec_dt is not None and item_rec_dt >= meal_cutoff_dt:
                                continue
                            inv_row = conn.execute(
                                """SELECT id, quantity FROM ingredients_inventory
                                   WHERE household_id = ? AND std_name = ? AND unit = ? AND status = 'in_stock'""",
                                (self.hid, std, sub_unit),
                            ).fetchone()
                            if inv_row:
                                prev_qty = float(inv_row["quantity"])
                                rem = round(prev_qty - sub_val, 2)
                                if rem <= 1e-6:
                                    conn.execute("DELETE FROM ingredients_inventory WHERE id = ?", (inv_row["id"],))
                                    actual_bal = 0.0
                                else:
                                    conn.execute(
                                        "UPDATE ingredients_inventory SET quantity = ?, updated_at = ? WHERE id = ?",
                                        (rem, now_iso, inv_row["id"]),
                                    )
                                    actual_bal = rem
                                # 按真实扣减差额记入审计流水，保证库存台账严格对平
                                actual_removed = round(prev_qty - actual_bal, 2)
                                if actual_removed > 0:
                                    conn.execute(
                                        """INSERT INTO kitchen_stock_events
                                           (household_id, std_name, unit, action, quantity, balance, recorded_at)
                                           VALUES (?, ?, ?, 'auto_meal_deduct', ?, ?, ?)""",
                                        (self.hid, std, sub_unit, -actual_removed, actual_bal, now_iso),
                                    )
                                    deducted_items.append(f"{std}-{round(actual_removed, 1):g}{sub_unit}")
                conn.execute(
                    """INSERT OR IGNORE INTO inventory_deductions(household_id, meal_date, meal_type, plan_id, deducted_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (self.hid, m_date, mt, str(r["plan_id"]), now_iso),
                )
                if not reconciled_globally:
                    deducted_meals.append(f"{m_date} {mt}")
            if deducted_meals:
                self._bump_inventory_and_refresh_drafts(conn)

        return {
            "deducted_count": len(deducted_meals),
            "meals": deducted_meals,
            "deducted_items": deducted_items,
        }

    def get_unrecorded_past_meals_warning(self, conn: Any = None, today: Optional[date] = None) -> str:
        """检查近 7 天内已过去但尚未核销库存的已发布餐次，防止长期不核销造成库存虚高。"""
        d_today = today or _current_today()
        start_str = (d_today - timedelta(days=7)).isoformat()
        end_str = d_today.isoformat()
        with (self.db.read() if conn is None else nullcontext(conn)) as c:
            rows = c.execute(
                """SELECT i.meal_date, i.meal_type
                   FROM meal_plan_items i
                   JOIN meal_plans p ON p.id = i.plan_id
                   WHERE p.household_id = ? AND p.status = 'published'
                     AND i.meal_date >= ? AND i.meal_date < ?
                     AND NOT EXISTS (
                         SELECT 1 FROM inventory_deductions d
                         WHERE d.household_id = p.household_id
                           AND d.meal_date = i.meal_date
                           AND d.meal_type = i.meal_type
                     )
                   ORDER BY i.meal_date DESC""",
                (self.hid, start_str, end_str),
            ).fetchall()
        if not rows:
            return ""
        dates = sorted({r["meal_date"] for r in rows})
        return (
            f"⚠️ 近期有 {len(rows)} 顿历史餐次（{dates[0]}~{dates[-1]}）尚未核销库存，"
            "账面库存可能偏高，建议发 `/扣库存 今日` 或盘点冰箱实物。"
        )

    def list_inventory(self, *, conn: Any = None) -> List[Dict[str, Any]]:
        with (self.db.read() if conn is None else nullcontext(conn)) as c:
            rows = c.execute(
                """SELECT * FROM ingredients_inventory
                   WHERE household_id = ? AND status = 'in_stock'
                   ORDER BY freshness_tier ASC, category ASC, std_name ASC""",
                (self.hid,),
            ).fetchall()
        return [dict(r) for r in rows]

    def evaluate_stock_sufficiency(
        self,
        inv: Sequence[Dict[str, Any]],
        upcoming_slots: Optional[Sequence[ResolvedMealSlot]] = None,
        *,
        plan_items: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Tuple[bool, str]:
        main_items = [x for x in inv if x["std_name"] not in STAPLE_SEASONINGS]
        if not main_items:
            return (True, "当前可用主食材为空，请对照备货清单核对冰箱后再采购。")

        if plan_items:
            meals = [(i["meal_date"], i["meal_type"], len(i["diners"])) for i in plan_items]
        else:
            meals = [(s.meal_date, s.meal_type, len(s.diners)) for s in upcoming_slots or () if s.enabled]
        first_3_dates = sorted({day for day, _, _ in meals})[:3]
        headcount_3d = (
            sum(n for day, kind, n in meals if day in first_3_dates and kind in ("lunch", "dinner"))
            if meals
            else 15
        )
        headcount_3d = max(6, headcount_3d)

        min_meat_egg_g = headcount_3d * 75.0
        min_veggie_g = headcount_3d * 110.0

        meat_egg_g = sum(
            float(x["quantity"]) for x in main_items
            if x["category"] in ("肉禽水产", "蛋奶豆制") and x["unit"] == "克"
        )
        veggie_g = sum(
            float(x["quantity"]) for x in main_items
            if x["category"] in ("绿叶蔬菜", "瓜茄菌菇", "根茎耐储") and x["unit"] == "克"
        )

        missing_parts: List[str] = []
        if meat_egg_g < min_meat_egg_g * 0.6:
            missing_parts.append(f"肉禽水产和蛋奶豆制品共约 {meat_egg_g:g} 克")
        if veggie_g < min_veggie_g * 0.6:
            missing_parts.append(f"蔬菜菌菇约 {veggie_g:g} 克")

        total_g = meat_egg_g + veggie_g
        min_total_g = min_meat_egg_g + min_veggie_g
        if total_g < min_total_g * 0.75 or missing_parts:
            reason = "按食材重量估算，前 3 天正餐备料可能不足。"
            if missing_parts:
                reason += "，".join(missing_parts) + "。"
            unknown = [f"{x['std_name']}{x['quantity']:g}{x['unit']}" for x in main_items if x["unit"] != "克"]
            if unknown:
                reason += "、".join(unknown) + "未计入重量。"
            return True, reason
        return False, ""
