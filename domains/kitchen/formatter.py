"""厨房文本格式化输出：库存摘要、菜单总览、今日三餐与分页差额采购单。"""
from __future__ import annotations

import math
from datetime import date
from typing import Any, Dict, List, Optional, Sequence

from domains.identity import WEEKDAY_CN, WEEKDAYS


def _current_today() -> date:
    import domains.kitchen as _kpkg
    return _kpkg.date.today()


class FormatterMixin:
    """厨房消息与摘要格式化（由 KitchenService 混入）。"""

    @staticmethod
    def _human_stock_str(std_name: str, qty: float, unit: str) -> str:
        if std_name == "鸡蛋" and unit == "克":
            approx_n = round(qty / 55.0, 1)
            n_str = int(approx_n) if float(approx_n).is_integer() else approx_n
            return f"{n_str}个({int(round(qty))}克)"
        q = int(qty) if float(qty).is_integer() else round(qty, 1)
        return f"{q}{unit}"

    def format_inventory_summary(self) -> str:
        inv = self.list_inventory()
        if not inv:
            return "🧊 已确认库存为空。"
        tier_labels = {
            1: "🔴 优先吃",
            2: "🟡 随后吃",
            3: "🟢 耐放或冷冻",
        }
        grouped: Dict[int, List[str]] = {1: [], 2: [], 3: []}
        for r in inv:
            q_str = self._human_stock_str(r["std_name"], float(r["quantity"]), r["unit"])
            grouped.setdefault(int(r["freshness_tier"]), []).append(f"{r['std_name']} {q_str}({r['storage_zone']})")
        lines = [f"🧊 已确认库存（共 {len(inv)} 项）"]
        for t in (1, 2, 3):
            if grouped.get(t):
                lines.append(f"{tier_labels[t]}  " + "、".join(grouped[t]))
        low_alert, reason = self.evaluate_stock_sufficiency(inv)
        if low_alert:
            lines.append(f"\n⚠️ 备货提示：{reason}")
        unrecorded_warn = self.get_unrecorded_past_meals_warning()
        if unrecorded_warn:
            lines.append(f"\n{unrecorded_warn}")
        return "\n".join(lines)

    def _week_label(self, week_start: str) -> str:
        for hint in ("本周", "下周"):
            if week_start == self.target_monday(week_hint=hint).isoformat():
                return hint
        return ""

    def format_shopping_list(
        self,
        shopping: Sequence[Dict[str, Any]],
        page: int = 1,
        page_limit_chars: int = 500,
        *,
        week_start: str = "",
    ) -> str:
        week = self._week_label(week_start)
        head = f"🛒 {week or week_start}备货清单"
        if not shopping:
            return head + "\n剩余餐次暂无采购缺口。"

        if any("stock_check" not in row for row in shopping):
            with self.db.read() as conn:
                stock = self._available_before_week(conn, week_start or _current_today().isoformat())
            shopping = self.classify_shopping(shopping, stock)

        checks = [row["stock_check"] for row in shopping if row["stock_check"]]
        by_aisle: Dict[str, List[str]] = {}
        if checks:
            by_aisle["⚖️ 待核重，核对后再决定是否购买"] = checks
        for row in shopping:
            if row["stock_check"]:
                continue
            name, unit = row["std_name"], row["unit"]
            if row["is_staple_check"]:
                by_aisle.setdefault("🧂 核对常备辅料", []).append(name)
                continue
            qty = row.get("display_buy_qty") or row["to_buy_qty"]
            display_unit = row.get("display_unit") or unit
            line = f"{name} {qty:g}{display_unit} · {row['buy_timing']}"
            if row["in_stock_qty"] > 0:
                credit = self._human_stock_str(name, row["in_stock_qty"], unit)
                line += f"\n  已抵{credit}，净缺{row['to_buy_qty']:g}{unit}"
            if row.get("is_bought"):
                line += "\n  曾标记已购，仍有缺口，请核对实物"
            by_aisle.setdefault(row["aisle_category"], []).append(line)

        entries = [(aisle, line) for aisle, lines in by_aisle.items() for line in lines]
        pages: List[str] = []
        start = 0
        while start < len(entries):
            left = len(entries) - start
            n_pages = math.ceil(left / 12)
            target = start + math.ceil(left / n_pages)
            end = target
            if n_pages > 1:
                for cut in (target, target - 1, target + 1):
                    if (
                        cut - start <= 12
                        and len(entries) - cut <= 12 * (n_pages - 1)
                        and entries[cut - 1][0] != entries[cut][0]
                    ):
                        end = cut
                        break
            current = ""
            for idx in range(start, end):
                aisle, entry = entries[idx]
                header = aisle + "\n" if not current or aisle != entries[idx - 1][0] else ""
                block = header + "· " + entry
                if current and len(current) + len(block) + 1 > page_limit_chars:
                    break
                current += ("\n" if current else "") + block
                start = idx + 1
            pages.append(current)

        number = max(1, min(page, len(pages)))
        if len(pages) > 1:
            head += f" · 第 {number}/{len(pages)} 页"
        out = head + "\n" + pages[number - 1]
        if number == 1:
            unrecorded_warn = self.get_unrecorded_past_meals_warning()
            if unrecorded_warn:
                out += "\n" + unrecorded_warn
        if number < len(pages):
            command = " ".join(filter(None, ("/采购单", week, str(number + 1))))
            out += f"\n下一页发 {command}"
        return out

    def format_plan_overview(
        self,
        plan_uid: Optional[str] = None,
        provider_note: str = "",
        week_hint: str = "",
        *,
        preview: bool = False,
    ) -> str:
        bundle = self.get_plan_bundle(plan_uid, week_hint=week_hint)
        if not bundle:
            return "还没有这周的菜单。可以发 /生成菜单 下周。"

        draft = bundle["status"] == "draft"
        week = self._week_label(bundle["week_start"])
        status = "📝 待确认草稿" if draft else "✅ 已定稿发布"
        lines = [
            f"🍲 {week}家庭菜单 {bundle['week_start']} 至 {bundle['week_end'][5:]}",
            f"{status} · 共 {len(bundle['items'])} 餐" + (f" · {provider_note}" if provider_note else ""),
        ]
        if provider_note == "本地家常模板":
            lines.append("份量为估算值，请核对配料、禁用项和人数。")
        if preview and bundle["low_stock_alert"] and bundle["low_stock_reason"]:
            lines.append(f"⚠️ {bundle['low_stock_reason']}")

        by_day: Dict[str, List[Dict[str, Any]]] = {}
        for it in bundle["items"]:
            by_day.setdefault(f"{it['weekday_cn']} {it['meal_date'][5:]}", []).append(it)
        for day_header, meals in by_day.items():
            lines.append(f"\n{'首日预览 · ' if preview else ''}{day_header}")
            for meal in meals:
                dishes = " + ".join(d["name"] for d in meal["dishes"])
                lines.append(f"{meal['meal_cn']}（{len(meal['diners'])}人）{dishes}")
            if preview:
                break

        count = sum(1 for s in bundle["shopping"] if not s["is_staple_check"] and not s["stock_check"])
        checks = sum(1 for s in bundle["shopping"] if s["stock_check"])
        summary = f"待买 {count} 项" + (f"，另有 {checks} 项待核重" if checks else "")
        suffix = " " + week if week else ""
        lines.append("")
        if preview:
            lines.append(f"查看整周发 /菜单{suffix}")
        lines.append(f"{summary}，查看明细发 /采购单{suffix}")
        if not preview:
            lines.append(f"换菜示例 /换菜 {week}星期三晚餐 换成清蒸鲈鱼")
            if draft:
                lines.append(f"核对后发布请发 /定稿{suffix}，通知按家庭设置执行。")
        return "\n".join(lines)

    def format_today_menu(self, target_date: Optional[date] = None, elder_url: str = "") -> str:
        t_date = target_date or _current_today()
        d_str = t_date.isoformat()
        wk_cn = WEEKDAY_CN[WEEKDAYS[t_date.weekday()]]

        bundle = self.get_published_bundle_for_date(t_date)
        if not bundle:
            draft = self.get_plan_bundle()
            if draft and draft["status"] == "draft" and draft["week_start"] <= d_str <= draft["week_end"]:
                return f"📝 今日（{d_str} {wk_cn}）所属的周菜单尚处于【待确认草稿】状态，请先检查 `/菜单` 并发送 `/定稿` 发布。"
            return f"📭 今日（{d_str} {wk_cn}）暂无已定稿发布的家庭菜单（可发送 `/生成菜单 本周` 并 `/定稿`）。"

        todays = [it for it in bundle["items"] if it["meal_date"] == d_str]
        if not todays:
            return f"🍽 今日（{d_str} {wk_cn}）排班设为不在家做饭，无排菜安排。"

        lines = [f"🍲 【今日 {d_str}（{wk_cn}）三餐安排】"]
        for m in todays:
            who = "、".join(m["diners"])
            d_names = " + ".join(x["name"] for x in m["dishes"])
            lines.append(f"\n🍽 {m['meal_cn']}（{who}）：{d_names}")
            for x in m["dishes"]:
                steps_txt = " → ".join(x.get("steps") or [])
                if steps_txt:
                    lines.append(f"  做法：{steps_txt}")
            if m.get("elder_kid_tip"):
                lines.append(f"  👵👶 提醒：{m['elder_kid_tip']}")
        if elder_url:
            lines.append(f"\n🔊 老人大字语音播报页：{elder_url}")
        return "\n".join(lines)
