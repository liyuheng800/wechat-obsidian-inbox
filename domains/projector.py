from __future__ import annotations

import hashlib
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from domains.identity import IdentityService
from domains.kitchen import KitchenService

AUTO_START_MARKER = "<!-- AUTO-GENERATED-MENU-START -->"
AUTO_END_MARKER = "<!-- AUTO-GENERATED-MENU-END -->"


def _atomic_write_markdown(target: Path, content: str) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


def _escape_md_cell(val: Any) -> str:
    return str(val or "").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _yaml_scalar(val: Any) -> str:
    s = str(val or "").replace("\r", " ").replace("\n", " ")
    if re.search(r"[:#\[\]{}&*!|>'\"%@`]", s) or s.strip() != s:
        escaped = s.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return s


def _sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


class VaultProjector:
    """
    SQLite 状态 → Obsidian Markdown 幂等投影器：
    - 多家庭隔离：非默认家庭自动写入独立子文件夹，绝不冲突；
    - 用户编辑保护：周菜单归档保留用户在托管区块之外手写的采购备注，若用户直接修改了托管正文则自动备份手改版本再更新。
    """

    def __init__(self, vault_root: Path, household_id: str = "home_default"):
        self.vault_root = Path(vault_root).expanduser()
        self.household_id = household_id
        if household_id and household_id != "home_default":
            self.kitchen_dir = self.vault_root / f"10-家庭共享-{household_id}" / "厨房与菜单"
        else:
            self.kitchen_dir = self.vault_root / "10-家庭共享/厨房与菜单"

    def ensure_favorite_recipes_seed(self) -> Path:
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
        target = self.kitchen_dir / "当前冰箱库存快照.md"
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        inv = kitchen.list_inventory()
        low_alert, reason = kitchen.evaluate_stock_sufficiency(inv)

        lines = [
            "---",
            f"updated: {now}",
            f"household_id: {self.household_id}",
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
                "| 食材名称 | 分类 | 当前存量 | 存放位置 | 保鲜优先级 | 更新时间 |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ])
            tier_badge = {1: "🔴 Tier1 (1-2天优先)", 2: "🟡 Tier2 (3-4天)", 3: "🟢 Tier3 (5-7天耐放)"}
            for r in inv:
                q_str = kitchen._human_stock_str(r["std_name"], float(r["quantity"]), r["unit"])
                lines.append(
                    f"| {_escape_md_cell(r['std_name'])} | {_escape_md_cell(r['category'])} | {_escape_md_cell(q_str)} | {_escape_md_cell(r['storage_zone'])} | "
                    f"{tier_badge.get(int(r['freshness_tier']), 'Tier2')} | {_escape_md_cell(r['updated_at'][:16])} |"
                )
        return _atomic_write_markdown(target, "\n".join(lines) + "\n")

    def project_schedule_snapshot(self, identity: IdentityService) -> Path:
        target = self.kitchen_dir / "三餐默认排班与成员档案.md"
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        lines = [
            "---",
            f"updated: {now}",
            f"household_id: {self.household_id}",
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
        video_url: str = "",
    ) -> Path:
        """
        将定稿的一周菜单投影至 Obsidian：
        - 保留用户在 `AUTO_END_MARKER` 之后手写的所有家庭手记与采购心得；
        - 若检测到用户直接修改了托管正文区块（与上次写入的 `auto_sha1` 不一致），自动将用户手改文件备份为带时间戳副本后再写入，绝不丢失用户编辑！
        """
        week_key = bundle.get("display_id") or bundle.get("week_key") or bundle["id"]
        target = self.kitchen_dir / "每周菜单" / f"{week_key} 一周菜单与备货清单.md"
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

        auto_lines = [
            f"# 🍲 {week_key} 一周家庭菜单与备货清单（第 {bundle.get('revision', 1)} 版）",
            "",
            "> 🤖 以下菜单与备货区由家庭管家定稿同步；您可在文末【家庭手记与备注】区自由记录心得，重新定稿时会自动保留。",
            "",
        ]
        if elder_url:
            auto_lines.append(f"- 🔊 **老人超大字有声轮播页**：[{elder_url}]({elder_url})")
        if video_url:
            auto_lines.append(f"- 🎬 **有声大字菜谱短视频**：[{video_url}]({video_url})")
        if elder_url or video_url:
            auto_lines.append("")

        if bundle.get("low_stock_alert") and bundle.get("low_stock_reason"):
            auto_lines.extend([f"> [!WARNING] 库存备货提示\n> {bundle['low_stock_reason']}", ""])

        auto_lines.extend(["## 🛒 一、差额备货采购清单（已扣除现有库存）", ""])
        shopping: Sequence[Dict[str, Any]] = bundle.get("shopping") or []
        checks = [s["stock_check"] for s in shopping if s.get("stock_check")]
        main_buys = [s for s in shopping if not s["is_staple_check"] and not s.get("stock_check")]
        staples = [s for s in shopping if s["is_staple_check"]]
        if checks:
            auto_lines.append("### 待核重，核对后再决定是否购买")
            auto_lines.extend(f"- {note}" for note in checks)
        if not main_buys and not checks:
            auto_lines.append("- [x] 当前冰箱主食材充足，无需额外采购！")
        if main_buys:
            cur_aisle = None
            for s in main_buys:
                if s["aisle_category"] != cur_aisle:
                    cur_aisle = s["aisle_category"]
                    auto_lines.append(f"\n### {cur_aisle}")
                disp_q = s.get("display_buy_qty") or s["to_buy_qty"]
                disp_u = s.get("display_unit") or s["unit"]
                q = int(disp_q) if float(disp_q).is_integer() else disp_q
                stock_txt = (
                    f"（净缺 {int(round(s['to_buy_qty']))}{s['unit']}，库存已抵 {int(round(s['in_stock_qty']))}{s['unit']}）"
                    if s["in_stock_qty"] > 0
                    else ""
                )
                auto_lines.append(f"- [ ] **{s['std_name']}**：建议买 `{q} {disp_u}` {stock_txt} —— *{s['buy_timing']}*")
        if staples:
            auto_lines.append("\n### 🧂 常备辅料开火前核对")
            auto_lines.append("- [ ] " + "、".join(s["std_name"] for s in staples))

        auto_lines.extend(["", "## 📅 二、每日三餐菜谱与老幼分餐指引", ""])
        by_day: Dict[str, list] = {}
        for it in bundle.get("items") or []:
            by_day.setdefault(f"{it['meal_date']}（{it['weekday_cn']}）", []).append(it)

        for day_title, meals in by_day.items():
            auto_lines.append(f"### {day_title}")
            for m in meals:
                who = "、".join(m["diners"])
                auto_lines.append(f"- **{m['meal_cn']}**（用餐：{who}｜标准：{m['spec']}）")
                for d in m["dishes"]:
                    ings = "、".join(
                        f"{i.get('name')}{int(i['quantity']) if float(i.get('quantity', 1)).is_integer() else i.get('quantity')}{i.get('unit', '')}"
                        for i in (d.get("ingredients") or [])
                    )
                    steps = " → ".join(d.get("steps") or [])
                    auto_lines.append(f"  - 🥘 **{d['name']}**（配料：{ings}）")
                    if steps:
                        auto_lines.append(f"    - 做法：{steps}")
                if m.get("elder_kid_tip"):
                    auto_lines.append(f"  - 👵👶 **老幼贴心提醒**：{m['elder_kid_tip']}")
            auto_lines.append("")

        auto_body = "\n".join(auto_lines).rstrip()
        new_sha = _sha1(auto_body)

        user_tail = "\n\n## 📝 三、家庭手记与采购备注\n\n（可在此自由记录本周口味反馈或采购备注，重新定稿时会自动保留）\n"

        if target.exists():
            old_raw = target.read_text("utf-8")
            m_sha = re.search(r"(?m)^auto_sha1:\s*([0-9a-fA-F]+)\s*$", old_raw)
            old_recorded_sha = m_sha.group(1) if m_sha else ""

            if AUTO_START_MARKER in old_raw and AUTO_END_MARKER in old_raw:
                s_idx = old_raw.index(AUTO_START_MARKER) + len(AUTO_START_MARKER)
                e_idx = old_raw.index(AUTO_END_MARKER)
                existing_auto = old_raw[s_idx:e_idx].strip()
                after_end = old_raw[e_idx + len(AUTO_END_MARKER):]
                if after_end.strip():
                    user_tail = "\n\n" + after_end.strip() + "\n"
                # 若用户在 Obsidian 中手工修改了自动生成区（如勾选了 checkbox 或改了做法），备份手改版防丢失
                if old_recorded_sha and _sha1(existing_auto) != old_recorded_sha and _sha1(existing_auto) != new_sha:
                    stamp = datetime.now().strftime("%m%d-%H%M%S")
                    bak = target.parent / f"{week_key} 一周菜单与备货清单 (手改备份-{stamp}).md"
                    _atomic_write_markdown(bak, old_raw)
            else:
                # 旧格式无标记文件若已被编辑，先安全备份
                stamp = datetime.now().strftime("%m%d-%H%M%S")
                bak = target.parent / f"{week_key} 一周菜单与备货清单 (旧版备份-{stamp}).md"
                _atomic_write_markdown(bak, old_raw)

        fm = "\n".join([
            "---",
            f"plan_id: {_yaml_scalar(week_key)}",
            f"household_id: {_yaml_scalar(self.household_id)}",
            f"week_start: {_yaml_scalar(bundle['week_start'])}",
            f"status: {_yaml_scalar(bundle['status'])}",
            f"revision: {bundle.get('revision', 1)}",
            f"auto_sha1: {new_sha}",
            f"updated: {now}",
            "type: weekly_meal_plan",
            "tags: [家庭厨房, 每周菜单]",
            "---",
        ])
        full_doc = f"{fm}\n\n{AUTO_START_MARKER}\n{auto_body}\n{AUTO_END_MARKER}{user_tail}"
        return _atomic_write_markdown(target, full_doc)
