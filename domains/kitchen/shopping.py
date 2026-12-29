"""厨房差额采购计算引擎：动态日期分批采购 + Tier1 绿叶菜独立保鲜进位。"""
from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from domains.identity import MEAL_CN, WEEKDAY_CN, WEEKDAYS
from knowledge.ingredients import (
    STAPLE_SEASONINGS,
    classify_ingredient,
    format_purchase_suggestion,
    normalize_ingredient_name,
)


def _current_today() -> date:
    import domains.kitchen as _kpkg
    return _kpkg.date.today()


def _format_dynamic_buy_day(today: date, first_date: date, *, is_midweek_restock: bool = False) -> str:
    """根据当前真实日期 today 与首缺口日期动态生成人类可读采购时机，杜绝过时的“周日买”文案。"""
    delta = (first_date - today).days
    if delta <= 0:
        return "今日买"
    if delta == 1:
        return "今日买" if not is_midweek_restock else "明日前补鲜"
    if is_midweek_restock:
        # 后半周补鲜窗口：优先放在周三（或首缺口前一日）
        restock_day = first_date - timedelta(days=1)
        if restock_day <= today:
            return "今日补鲜"
        return f"{WEEKDAY_CN[WEEKDAYS[restock_day.weekday()]]}补鲜"
    # 首批购买窗口：若首缺口在本周内且今天已进入该周，不再说“前一周日买”
    buy_day = first_date - timedelta(days=1)
    if buy_day <= today:
        return "今日买"
    return f"{WEEKDAY_CN[WEEKDAYS[buy_day.weekday()]]}买"


class ShoppingMixin:
    """厨房差额备货清单计算（由 KitchenService 混入）。"""

    def _bump_inventory_and_refresh_drafts(self, conn: Any, *, today: Optional[date] = None) -> None:
        conn.execute(
            "UPDATE households SET inventory_ver = inventory_ver + 1, updated_at = ? WHERE id = ?",
            (self.db.now_iso(), self.hid),
        )
        self.refresh_shopping_lists(conn, today=today)

    def refresh_shopping_lists(self, conn: Any, after: str = "", *, today: Optional[date] = None) -> None:
        d_today = today or _current_today()
        plans = conn.execute(
            """SELECT id FROM meal_plans WHERE household_id = ? AND status IN ('draft','published')
               AND week_end >= ? AND week_start > ? ORDER BY week_start""",
            (self.hid, d_today.isoformat(), after),
        ).fetchall()
        for plan in plans:
            self._recompute_shopping_list(conn, plan["id"], refresh_later=False, today=d_today)

    def _remember_purchases(self, conn: Any) -> None:
        conn.execute(
            """INSERT OR IGNORE INTO kitchen_purchase_marks
               (household_id, week_key, std_name, unit, recorded_at)
               SELECT p.household_id, p.week_key, s.std_name, s.unit, ?
               FROM shopping_list_items s JOIN meal_plans p ON s.plan_id = p.id
               WHERE p.household_id = ? AND s.is_bought = 1""",
            (self.db.now_iso(), self.hid),
        )

    def _available_before_week(
        self,
        conn: Any,
        week_start: str,
        *,
        today: Optional[date] = None,
    ) -> Dict[Tuple[str, str], float]:
        d_today = today or _current_today()
        inv = conn.execute(
            """SELECT std_name, quantity, unit FROM ingredients_inventory
               WHERE household_id = ? AND status = 'in_stock'""",
            (self.hid,),
        ).fetchall()
        remaining = {(r["std_name"], r["unit"]): float(r["quantity"]) for r in inv}
        overrides = self.get_unit_overrides(conn=conn)
        earlier = conn.execute(
            """SELECT i.dishes_json FROM meal_plan_items i JOIN meal_plans p ON p.id = i.plan_id
               WHERE p.household_id = ? AND p.status = 'published'
               AND i.meal_date >= ? AND i.meal_date < ?
               AND NOT EXISTS (SELECT 1 FROM inventory_deductions d
                   WHERE d.household_id = p.household_id AND d.meal_date = i.meal_date
                   AND d.meal_type = i.meal_type)""",
            (self.hid, d_today.isoformat(), week_start),
        )
        for row in earlier:
            for dish in json.loads(row["dishes_json"]):
                for ing in dish["ingredients"]:
                    std = normalize_ingredient_name(ing["name"])
                    amount, unit = self.convert_amount(std, ing["quantity"], ing["unit"], overrides=overrides)
                    key = (std, unit)
                    remaining[key] = max(0.0, remaining.get(key, 0.0) - amount)
        return remaining

    @staticmethod
    def classify_shopping(rows, stock):
        available = sorted(stock.items())
        result = []
        for row in rows:
            item = dict(row, stock_check="", unresolved_units=[])
            name, unit = item["std_name"], item["unit"]
            other_pairs = [(u, qty) for (n, u), qty in available if n == name and u != unit and qty > 0]
            other = [f"{qty:g}{u}" for u, qty in other_pairs]
            if other and not item.get("is_staple_check") and item["to_buy_qty"] > 0:
                note = f"{name} 需{item['needed_qty']:g}{unit}"
                if item["in_stock_qty"]:
                    note += f"，已抵{item['in_stock_qty']:g}{unit}"
                note += "，库存" + "、".join(other) + "未换算"
                item.update(
                    stock_check=note,
                    unresolved_units=[{"unit": u, "qty": qty} for u, qty in other_pairs],
                    to_buy_qty=0,
                    display_buy_qty=0,
                    buy_timing="",
                )
            result.append(item)
        return result

    def _recompute_shopping_list(
        self,
        conn: Any,
        plan_uid: str,
        *,
        refresh_later: bool = True,
        today: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        """
        确定性差额备货清单计算：
        - 全链路显式透传 `today: date`；
        - 按用餐日期顺序抵扣现有库存，计算精准净缺口；
        - Tier 1 易腐绿叶菜/鲜鱼在周初(周一~周三)与周后半段(周四~周日)的缺口按独立保鲜期分别向上取整，
          绝不把周一绿叶菜余量强行留到周四，且采购日按 `today` 动态计算（绝不在周三说“周日买”）。
        """
        d_today = today or _current_today()
        plan = conn.execute(
            "SELECT week_key, week_start, status FROM meal_plans WHERE household_id = ? AND id = ?",
            (self.hid, plan_uid),
        ).fetchone()
        if not plan:
            raise ValueError("当前家庭未找到该菜单")
        self._remember_purchases(conn)
        bought = {
            (r["std_name"], r["unit"])
            for r in conn.execute(
                "SELECT std_name, unit FROM kitchen_purchase_marks WHERE household_id = ? AND week_key = ?",
                (self.hid, plan["week_key"]),
            )
        }
        item_rows = conn.execute(
            """SELECT i.meal_date, i.weekday_key, i.meal_type, i.dishes_json FROM meal_plan_items i
               WHERE i.plan_id = ? AND i.meal_date >= ?
               AND NOT EXISTS (SELECT 1 FROM inventory_deductions d
                   WHERE d.household_id = ? AND d.meal_date = i.meal_date AND d.meal_type = i.meal_type)
               ORDER BY i.meal_date, CASE i.meal_type WHEN 'breakfast' THEN 0 WHEN 'lunch' THEN 1 ELSE 2 END""",
            (plan_uid, d_today.isoformat(), self.hid),
        ).fetchall()

        overrides = self.get_unit_overrides(conn=conn)
        total_initial_stock = self._available_before_week(conn, plan["week_start"], today=d_today)
        remaining_stock = total_initial_stock.copy()

        agg_needed: Dict[Tuple[str, str], float] = {}
        first_shortage_wk: Dict[Tuple[str, str], int] = {}
        first_shortage_slot: Dict[Tuple[str, str], str] = {}
        first_shortage_date: Dict[Tuple[str, str], str] = {}
        late_first_date: Dict[Tuple[str, str], str] = {}
        early_shortage: Dict[Tuple[str, str], float] = {}
        late_shortage: Dict[Tuple[str, str], float] = {}

        for r in item_rows:
            wk_idx = WEEKDAYS.index(r["weekday_key"]) if r["weekday_key"] in WEEKDAYS else 0
            dishes = json.loads(r["dishes_json"] or "[]")
            for d in dishes:
                for ing in d.get("ingredients") or []:
                    std = normalize_ingredient_name(str(ing.get("name") or ""))
                    if not std:
                        continue
                    qty = float(ing.get("quantity") or 1.0)
                    unit = str(ing.get("unit") or "份")
                    val, bu = self.convert_amount(std, qty, unit, overrides=overrides)
                    k = (std, bu)
                    agg_needed[k] = agg_needed.get(k, 0.0) + val

                    avail = remaining_stock.get(k, 0.0)
                    if avail >= val:
                        remaining_stock[k] = avail - val
                    else:
                        deficit = val - avail
                        remaining_stock[k] = 0.0
                        if k not in first_shortage_wk:
                            first_shortage_wk[k] = wk_idx
                            first_shortage_slot[k] = WEEKDAY_CN[r["weekday_key"]] + MEAL_CN[r["meal_type"]]
                            first_shortage_date[k] = r["meal_date"]
                        if wk_idx <= 2:
                            early_shortage[k] = early_shortage.get(k, 0.0) + deficit
                        else:
                            late_shortage[k] = late_shortage.get(k, 0.0) + deficit
                            if k not in late_first_date:
                                late_first_date[k] = r["meal_date"]

        conn.execute("DELETE FROM shopping_list_items WHERE plan_id = ?", (plan_uid,))
        shopping_rows: List[Dict[str, Any]] = []

        for (std, base_u), need_val in sorted(agg_needed.items()):
            is_staple = 1 if std in STAPLE_SEASONINGS else 0
            _, aisle, tier, _, _ = classify_ingredient(std)
            init_stock = total_initial_stock.get((std, base_u), 0.0)
            exact_diff = max(0.0, round(need_val - init_stock, 2))

            if not is_staple and exact_diff <= 1e-6:
                continue
            if is_staple and init_stock > 0:
                continue

            disp_buy, disp_unit = format_purchase_suggestion(std, exact_diff if exact_diff > 0 else need_val, base_u)
            shortage_wk = first_shortage_wk.get((std, base_u), 0)
            e_short = early_shortage.get((std, base_u), 0.0)
            l_short = late_shortage.get((std, base_u), 0.0)
            first_d_str = first_shortage_date.get((std, base_u), "")
            first_slot = first_shortage_slot.get((std, base_u), "")

            if is_staple:
                timing = "🧂 开火前核对常备调料"
            elif tier == 1 and e_short > 1e-6 and l_short > 1e-6:
                # V3.1 独立保鲜进位：周初与后半周易腐绿叶菜分别按保鲜窗口独立向上取整，绝不强迫周一绿叶菜留到周四
                early_qty, disp_unit = format_purchase_suggestion(std, e_short, base_u)
                late_qty, _ = format_purchase_suggestion(std, l_short, base_u)
                disp_buy = round(early_qty + late_qty, 2)
                first_buy_lbl = _format_dynamic_buy_day(d_today, date.fromisoformat(first_d_str), is_midweek_restock=False)
                late_d_str = late_first_date.get((std, base_u), first_d_str)
                second_buy_lbl = _format_dynamic_buy_day(d_today, date.fromisoformat(late_d_str), is_midweek_restock=True)
                timing = (
                    f"分两批保鲜（{first_slot}前需用）：{first_buy_lbl}{early_qty:g}{disp_unit} + "
                    f"{second_buy_lbl}{late_qty:g}{disp_unit}"
                )
            elif tier == 1 and shortage_wk >= 3:
                restock_lbl = _format_dynamic_buy_day(d_today, date.fromisoformat(first_d_str), is_midweek_restock=True)
                timing = f"{first_slot}前备齐，{restock_lbl}"
            else:
                buy_lbl = _format_dynamic_buy_day(d_today, date.fromisoformat(first_d_str), is_midweek_restock=False)
                timing = f"{first_slot}前备齐（{buy_lbl}）"

            entry = {
                "std_name": std,
                "aisle_category": aisle,
                "needed_qty": round(need_val, 2),
                "in_stock_qty": round(min(init_stock, need_val), 2),
                "to_buy_qty": 0.0 if is_staple else exact_diff,
                "display_buy_qty": 0.0 if is_staple else disp_buy,
                "unit": base_u,
                "display_unit": disp_unit,
                "buy_timing": timing,
                "is_staple_check": is_staple,
                "is_bought": int((std, base_u) in bought),
                "first_shortage_date": "" if is_staple else first_d_str,
            }
            conn.execute(
                """INSERT INTO shopping_list_items(
                   plan_id, std_name, aisle_category, needed_qty, in_stock_qty,
                   to_buy_qty, display_buy_qty, unit, display_unit, buy_timing, is_staple_check, is_bought, first_shortage_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    plan_uid,
                    entry["std_name"],
                    entry["aisle_category"],
                    entry["needed_qty"],
                    entry["in_stock_qty"],
                    entry["to_buy_qty"],
                    entry["display_buy_qty"],
                    entry["unit"],
                    entry["display_unit"],
                    entry["buy_timing"],
                    entry["is_staple_check"],
                    entry["is_bought"],
                    entry["first_shortage_date"],
                ),
            )
            shopping_rows.append(entry)

        if refresh_later and plan["status"] == "published":
            self.refresh_shopping_lists(conn, after=plan["week_start"], today=d_today)
        return self.classify_shopping(shopping_rows, total_initial_stock)
