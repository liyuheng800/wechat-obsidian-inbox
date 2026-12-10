from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Sequence

from domains.identity import IdentityService
from domains.kitchen import KitchenService


def _atomic_write_markdown(target: Path, content: str) -> Path:
    """使用隐藏临时文件 + os.replace 原子落盘，避免 Obsidian LiveSync 读到半截文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.tmp"
    tmp.write_text(content, "utf-8")
    tmp.replace(target)
    return target


class VaultProjector:
    """SQLite 状态 → Obsidian Markdown 幂等只读快照投影器（严格遵守防冲突架构铁律）。"""

    def __init__(self, vault_root: Path):
        self.vault_root = Path(vault_root).expanduser()
        self.kitchen_dir = self.vault_root / "10-家庭共享/厨房与菜单"

    def ensure_favorite_recipes_seed(self) -> Path:
        """首次初始化《家常菜谱偏好库.md》（此文件归用户所有，机器人只创建一次绝不覆盖用户手改内容！）。"""
        fav = self.kitchen_dir / "家常菜谱偏好库.md"
        if fav.exists():
            return fav
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        content = (
            f"---\ncreated: {now}\ntype: recipe_preferences\nvisibility: family\n---\n\n"
            "# 家常菜谱偏好库\n\n"
            "> 💡 您可以在 Obsidian 中随时自由编辑这篇笔记，维护家里老人拿手、孩子和大人爱吃的家常菜。AI 每周生成菜单时会优先参考这里的内容，机器人绝不会覆盖您的修改。\n\n"
            "## 👶 宝宝与老人皆宜的拿手菜\n"
            "- 番茄土豆炖牛腩（牛肉高压锅压软烂，老幼最爱）\n"
            "- 虾仁滑嫩豆腐 / 虾仁水蒸蛋（高蛋白无刺）\n"
            "- 清蒸鲈鱼 / 葱油鳕鱼（刺少肉嫩）\n"
            "- 山药胡萝卜排骨汤\n"
            "- 蒜蓉西兰花 / 清炒菠菜\n\n"
            "## 🧑 大人下饭菜（可先盛出宝宝清淡份再加辣）\n"
            "- 土豆烧排骨（后放小米辣收汁）\n"
            "- 青椒肉丝（先盛出儿童清炒肉丝份，再下青椒大火快炒）\n"
        )
        return _atomic_write_markdown(fav, content)

    def project_inventory_snapshot(self, kitchen: KitchenService) -> Path:
        """原子刷新《当前冰箱库存快照.md》。"""
        target = self.kitchen_dir / "当前冰箱库存快照.md"
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        inv = kitchen.list_inventory()
        low_alert, reason = kitchen.evaluate_stock_sufficiency(inv)

        lines = [
            "---",
            f"updated: {now}",
            "type: kitchen_inventory_snapshot",
            "managed_by: family_hub_bot",
            "---",
            "",
            "> 🤖 本文件由家庭管家根据冰箱库存自动同步生成；更新库存请在微信发送 `食材：...` 或拍照。",
            "",
            "# 🧊 当前冰箱食材库存快照",
            "",
        ]
        if low_alert:
            lines.extend([f"> [!WARNING] 备货预警\n> {reason}", ""])

        if not inv:
            lines.append("当前暂无在库食材记录。")
        else:
            lines.extend([
                "| 食材名称 | 分类 | 数量 | 存放位置 | 保鲜优先级 | 更新时间 |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ])
            tier_badge = {1: "🔴 Tier1 (1-2天优先)", 2: "🟡 Tier2 (3-4天)", 3: "🟢 Tier3 (5-7天耐放)"}
            for r in inv:
                q = int(r["quantity"]) if float(r["quantity"]).is_integer() else r["quantity"]
                lines.append(
                    f"| {r['std_name']} | {r['category']} | {q} {r['unit']} | {r['storage_zone']} | "
                    f"{tier_badge.get(int(r['freshness_tier']), 'Tier2')} | {r['updated_at'][:16]} |"
                )
        return _atomic_write_markdown(target, "\n".join(lines) + "\n")

    def project_schedule_snapshot(self, identity: IdentityService) -> Path:
        """原子刷新《三餐默认排班与成员档案.md》。"""
        target = self.kitchen_dir / "三餐默认排班与成员档案.md"
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        lines = [
            "---",
            f"updated: {now}",
            "type: meal_schedule_template",
            "managed_by: family_hub_bot",
            "---",
            "",
            "> 🤖 本文件由家庭管家自动同步；在微信使用 `/排班` 或 `/成员` 修改后此处会自动更新。",
            "",
            "# 👨‍👩‍👧‍👦 家庭成员档案与三餐出席默认模板",
            "",
            "## 一、家庭固定成员配置",
            "",
            identity.format_members_summary(),
            "",
            "## 二、三餐出席长期默认排班模板",
            "",
            identity.format_default_schedule(),
        ]
        return _atomic_write_markdown(target, "\n".join(lines) + "\n")

    def project_weekly_menu(
        self,
        bundle: Dict[str, Any],
        elder_url: str = "",
    ) -> Path:
        """将定稿的一周菜单与分区差额采购清单投影至 Obsidian `每周菜单/YYYY-Www 一周菜单与备货清单.md`。"""
        plan_id = bundle["id"]
        target = self.kitchen_dir / "每周菜单" / f"{plan_id} 一周菜单与备货清单.md"
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

        lines = [
            "---",
            f"plan_id: {plan_id}",
            f"week_start: {bundle['week_start']}",
            f"status: {bundle['status']}",
            f"updated: {now}",
            "type: weekly_meal_plan",
            "tags: [家庭厨房, 每周菜单]",
            "---",
            "",
            f"# 🍲 {plan_id} 一周家庭菜单与备货清单",
            "",
            "> 🤖 本菜单已定稿归档。如需换菜可在微信发送 `/换菜 星期餐次 新菜名` 后再次 `/定稿`。",
            "",
        ]
        if elder_url:
            lines.extend([f"- 🔊 **老人超大字有声轮播页**：[{elder_url}]({elder_url})", ""])
        if bundle.get("low_stock_alert") and bundle.get("low_stock_reason"):
            lines.extend([f"> [!WARNING] 库存备货提示\n> {bundle['low_stock_reason']}", ""])

        # 一、差额备货勾选清单
        lines.extend(["## 🛒 一、差额备货采购清单（已扣除现有库存）", ""])
        shopping: Sequence[Dict[str, Any]] = bundle.get("shopping") or []
        main_buys = [s for s in shopping if not s["is_staple_check"]]
        staples = [s for s in shopping if s["is_staple_check"]]
        if not main_buys:
            lines.append("- [x] 当前冰箱主食材充足，无需额外采购！")
        else:
            cur_aisle = None
            for s in main_buys:
                if s["aisle_category"] != cur_aisle:
                    cur_aisle = s["aisle_category"]
                    lines.append(f"\n### {cur_aisle}")
                q = int(s["to_buy_qty"]) if float(s["to_buy_qty"]).is_integer() else s["to_buy_qty"]
                stock_txt = f"（库存已有 {int(s['in_stock_qty'])}{s['unit']}）" if s["in_stock_qty"] > 0 else ""
                lines.append(f"- [ ] **{s['std_name']}**：需买 `{q} {s['unit']}` {stock_txt} —— *{s['buy_timing']}*")
        if staples:
            lines.append("\n### 🧂 常备辅料开火前核对")
            lines.append("- [ ] " + "、".join(s["std_name"] for s in staples))

        # 二、每日三餐详细安排
        lines.extend(["", "## 📅 二、每日三餐菜谱与老幼分餐指引", ""])
        by_day: Dict[str, list] = {}
        for it in bundle.get("items") or []:
            by_day.setdefault(f"{it['meal_date']}（{it['weekday_cn']}）", []).append(it)

        for day_title, meals in by_day.items():
            lines.append(f"### {day_title}")
            for m in meals:
                who = "、".join(m["diners"])
                lines.append(f"- **{m['meal_cn']}**（用餐：{who}｜标准：{m['spec']}）")
                for d in m["dishes"]:
                    ings = "、".join(
                        f"{i.get('name')}{int(i['quantity']) if float(i.get('quantity', 1)).is_integer() else i.get('quantity')}{i.get('unit', '')}"
                        for i in (d.get("ingredients") or [])
                    )
                    steps = " → ".join(d.get("steps") or [])
                    lines.append(f"  - 🥘 **{d['name']}**（配料：{ings}）")
                    if steps:
                        lines.append(f"    - 做法：{steps}")
                if m.get("elder_kid_tip"):
                    lines.append(f"  - 👵👶 **老幼贴心提醒**：{m['elder_kid_tip']}")
            lines.append("")

        return _atomic_write_markdown(target, "\n".join(lines).rstrip() + "\n")
