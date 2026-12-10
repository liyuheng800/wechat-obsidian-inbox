from __future__ import annotations

import logging
import re
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ai_gateway.router import AdaptiveAIRouter
from domains.identity import CN_TO_WEEKDAY, MEAL_CN, WEEKDAY_CN, WEEKDAYS, IdentityService
from domains.kitchen import KitchenService
from domains.projector import VaultProjector
from elder_delivery.media_pipeline import ElderMediaPipeline
from elder_delivery.web_server import ElderMenuWebServer
from elder_delivery.wx_broadcaster import FamilyBroadcaster
from storage.db import Database

log = logging.getLogger("kb-bot")

PENDING_TTL = 10 * 60

KITCHEN_HELP = """🍲 家庭智能厨房与适老化有声菜单指南

【1. 家庭成员与三餐默认排班】
/成员　查看固定成员（成年人/老人/儿童及忌口）
/成员 设置 kid 宝宝 儿童 3岁 免辣无刺补钙
/排班　查看 7天×早中晚 长期默认排班模板
/排班 工作日午餐 奶奶,宝宝 1荤1素
/排班 周五晚餐 全家 2荤1素1汤
/排班 周日晚餐 不做　｜　/排班 重置
/临时排班 周三晚餐 奶奶,宝宝（仅当周单次生效）

【2. 冰箱现有食材盘点】
食材：牛腩500克，西红柿4个，菠菜1把，虾仁1盒
/录入食材　发送后直接说一段语音，或发冰箱/买菜小票照片
/库存　查看按保鲜期分级的库存与备货预警
/清库存 [食材名]　移除吃完的某项或清空全部库存

【3. 一周菜单、换菜、备货与老人有声推送】
/生成菜单 [特殊嘱咐]　生成整周三餐草案 + 差额采购单
/换菜 周三晚餐 换成清蒸鲈鱼和清炒菠菜
/采购单　查看按超市分区聚合的差额备货单
/定稿　正式发布：写入 Obsidian + 生成老人超大字语音轮播页与短视频 + 全家自动推送
/今日菜单（或 /吃什么）查看今日三餐与语音播报链接
/AI状态　查看自适应 AI 路由器各节点健康与成本保护状态"""


class KitchenHubController:
    """将数据库、三层排班、智能厨房、自适应 AI 网关、Obsidian 投影与适老化交付无缝衔接的门面控制器。"""

    def __init__(
        self,
        data_dir: Path,
        vault_root: Path,
        household_cfg: Dict[str, Any],
        members_cfg: List[Dict[str, Any]],
        ai_cfg: Dict[str, Any],
        menu_push_cfg: Dict[str, Any],
        ssl_ctx: Any = None,
        use_proxy: bool = False,
        alert_callback: Optional[Callable[[str, str], None]] = None,
    ):
        self.db = Database(data_dir)
        self.identity = IdentityService(self.db, household_cfg, members_cfg)
        self.ai = AdaptiveAIRouter(
            self.db,
            ai_cfg=ai_cfg,
            ssl_ctx=ssl_ctx,
            use_proxy=use_proxy,
            alert_callback=alert_callback,
        )
        self.kitchen = KitchenService(self.db, self.identity, self.ai, vault_root)
        self.projector = VaultProjector(vault_root)
        self.media = ElderMediaPipeline(self.db.media_cache_dir, cfg=menu_push_cfg)
        self.broadcaster = FamilyBroadcaster(menu_push_cfg, ssl_ctx=ssl_ctx, use_proxy=use_proxy)

        self.menu_push_cfg = menu_push_cfg or {}
        web_host = str(self.menu_push_cfg.get("web_host", "127.0.0.1")).strip() or "127.0.0.1"
        web_port = int(self.menu_push_cfg.get("web_port", 8765))
        pub_url = str(self.menu_push_cfg.get("public_base_url", "")).strip()
        if "填" in pub_url or "你的macmini" in pub_url:
            pub_url = ""
        self.web_enabled = bool(self.menu_push_cfg.get("web_enabled", False))
        self.web_server = ElderMenuWebServer(
            host=web_host,
            port=web_port,
            media_cache_root=self.db.media_cache_dir,
            token_getter=self.identity.get_share_token,
            bundle_getter=lambda: self.kitchen.get_plan_bundle(prefer_published=True) or self.kitchen.get_plan_bundle(),
            household_name_getter=lambda: self.identity.household_name,
            public_base_url=pub_url,
        )
        # 用户级等待态：user_id -> {"mode": "ingest_inv", "replace": bool, "ts": float}
        self._pending: Dict[str, Dict[str, Any]] = {}

    def start_background_services(self) -> None:
        if self.web_enabled:
            try:
                self.web_server.start()
            except Exception as e:
                log.warning("适老化菜单 Web 服务启动失败（端口可能被占用）：%s", e)

    def stop_background_services(self) -> None:
        self.web_server.stop()

    def elder_url(self) -> str:
        return self.web_server.elder_menu_url()

    def has_pending(self, userid: str) -> bool:
        st = self._pending.get(userid)
        if not st:
            return False
        if time.time() - st["ts"] > PENDING_TTL:
            self._pending.pop(userid, None)
            return False
        return True

    async def handle_pending_or_media(
        self,
        userid: str,
        text: str = "",
        image_paths: Optional[List[Path]] = None,
    ) -> Optional[str]:
        """处理处于 /录入食材 等待态下的语音/图片消息，或显式带 '食材'/'#食材' 说明的图文消息。"""
        t_clean = (text or "").strip()
        if t_clean.replace("／", "/") in ("/取消", "/cancel"):
            if userid in self._pending:
                self._pending.pop(userid, None)
                return "已取消食材录入。"
            return None

        pending = self._pending.get(userid) if self.has_pending(userid) else None
        explicit_img_inv = bool(
            image_paths and re.match(r"^(#|＃)?(食材|库存|买菜|冰箱)\b", t_clean)
        )
        if not pending and not explicit_img_inv:
            return None

        replace_flag = bool(pending and pending.get("replace"))
        self._pending.pop(userid, None)
        reply = await self.kitchen.ingest_inventory(text=t_clean, image_paths=image_paths, replace_all=replace_flag)
        self.projector.project_inventory_snapshot(self.kitchen)
        return reply

    async def handle_text_command(self, userid: str, text: str, voice: bool = False) -> Optional[str]:
        """
        尝试匹配并处理厨房与自适应 AI 路由指令。
        若不属于厨房指令，返回 None，100% 交还给原有知识库收件箱归档逻辑。
        """
        raw = (text or "").strip()
        if not raw:
            return None

        # 1. 如果处于 /录入食材 等待态，支持语音或文字直接作为食材清单
        if self.has_pending(userid) and not raw.replace("／", "/").startswith("/"):
            return await self.handle_pending_or_media(userid, text=raw)

        # 2. 自然语言快捷前缀（免斜杠，与原有的 工作：/ 踩坑： 体验保持一致）
        m_inv = re.match(r"^(食材|库存|加菜)[：:]\s*(.+)$", raw, flags=re.S)
        if m_inv:
            reply = await self.kitchen.ingest_inventory(text=m_inv.group(2).strip(), replace_all=False)
            self.projector.project_inventory_snapshot(self.kitchen)
            return reply

        if voice:
            return None

        t = raw.replace("／", "/").strip()
        if not t.startswith("/"):
            return None

        cmdline = t[1:].strip()
        parts = cmdline.split(None, 1)
        cmd = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("厨房", "厨房帮助", "菜单帮助", "kitchen"):
            return KITCHEN_HELP

        # ── 家庭固定成员管理 ──
        if cmd in ("成员", "members"):
            if not rest:
                return self.identity.format_members_summary()
            sub_parts = rest.split()
            action = sub_parts[0]
            if action in ("设置", "添加", "修改", "set", "add") and len(sub_parts) >= 4:
                mid, mname, mage = sub_parts[1], sub_parts[2], sub_parts[3]
                child_age: Optional[int] = None
                notes_tokens: List[str] = []
                for tok in sub_parts[4:]:
                    am = re.fullmatch(r"(\d+)\s*岁?", tok)
                    if am and child_age is None:
                        child_age = int(am.group(1))
                    else:
                        notes_tokens.append(tok)
                prof = self.identity.upsert_member(
                    member_id=mid,
                    display_name=mname,
                    age_group=mage,
                    dietary_notes=" ".join(notes_tokens),
                    child_age_years=child_age,
                )
                self.projector.project_schedule_snapshot(self.identity)
                return f"✓ 已保存家庭成员：{prof.display_name}（{prof.id}，{prof.age_group}）\n\n" + self.identity.format_members_summary()
            if action in ("移除", "删除", "rm", "del") and len(sub_parts) >= 2:
                ok, msg = self.identity.remove_member(sub_parts[1])
                if ok:
                    self.projector.project_schedule_snapshot(self.identity)
                return msg
            return "用法示例：\n· `/成员` 查看列表\n· `/成员 设置 kid 宝宝 儿童 3岁 免辣无刺补钙`\n· `/成员 设置 grandma 奶奶 老人 少油软烂`"

        # ── 三层可调三餐出席默认模板 ──
        if cmd in ("排班", "默认排班", "schedule"):
            if not rest:
                return self.identity.format_default_schedule()
            if rest in ("重置", "恢复默认", "reset"):
                msg = self.identity.reset_default_schedule()
                self.projector.project_schedule_snapshot(self.identity)
                return msg
            sp = rest.split(None, 2)
            if len(sp) < 2:
                return (
                    "用法：`/排班 <餐位> <成员列表|全家|不做> [菜式规格]`\n"
                    "示例：\n"
                    "· `/排班 工作日午餐 奶奶,宝宝 1荤1素`\n"
                    "· `/排班 工作日午餐 奶奶`\n"
                    "· `/排班 周五晚餐 全家 2荤1素1汤`\n"
                    "· `/排班 周日晚餐 不做`"
                )
            selector, diners_expr = sp[0], sp[1]
            spec = sp[2] if len(sp) > 2 else ""
            ok, msg = self.identity.update_default_schedule(selector, diners_expr, spec)
            if ok:
                self.projector.project_schedule_snapshot(self.identity)
            return msg

        if cmd in ("临时排班", "请假"):
            sp = rest.split(None, 2)
            if len(sp) < 2:
                return "用法：`/临时排班 <星期+餐次 或 YYYY-MM-DD餐次> <成员列表|不做>`\n例：`/临时排班 周三晚餐 老婆,奶奶,宝宝`"
            sel, diners_expr = sp[0], sp[1]
            spec = sp[2] if len(sp) > 2 else ""
            target_d, mt = self._resolve_override_date_and_meal(sel)
            if not target_d or not mt:
                return "未能识别日期与餐次，示例：`/临时排班 周三晚餐 奶奶,宝宝` 或 `/临时排班 2026-12-16晚餐 不做`"
            ok, msg = self.identity.set_date_override(target_d, mt, diners_expr, spec)
            return msg

        # ── 食材库存管理 ──
        if cmd in ("库存", "冰箱", "inventory"):
            if not rest:
                return self.kitchen.format_inventory_summary()
            reply = await self.kitchen.ingest_inventory(text=rest, replace_all=False)
            self.projector.project_inventory_snapshot(self.kitchen)
            return reply

        if cmd in ("录入食材", "盘点食材"):
            replace_flag = rest in ("重置", "覆盖", "replace")
            self._pending[userid] = {"mode": "ingest_inv", "replace": replace_flag, "ts": time.time()}
            tip = "（本次将覆盖旧库存）" if replace_flag else "（将在现有库存上累加）"
            return f"🎙 请直接发送一段**语音**、**文字**或**冰箱/买菜订单照片**{tip}。\n发 `/取消` 可放弃。"

        if cmd in ("重置库存",):
            if not rest:
                return "用法：`/重置库存 牛腩500克，西红柿4个，鸡蛋8个`"
            reply = await self.kitchen.ingest_inventory(text=rest, replace_all=True)
            self.projector.project_inventory_snapshot(self.kitchen)
            return reply

        if cmd in ("清库存", "扣库存"):
            msg = self.kitchen.clear_inventory(rest)
            self.projector.project_inventory_snapshot(self.kitchen)
            return msg

        # ── 一周菜单生成、换菜、采购单与定稿推送 ──
        if cmd in ("生成菜单", "排菜单", "排菜"):
            self.projector.ensure_favorite_recipes_seed()
            return await self.kitchen.generate_weekly_menu(extra_note=rest)

        if cmd in ("菜单", "本周菜单", "周菜单"):
            if rest.startswith("生成"):
                note = rest[2:].strip()
                self.projector.ensure_favorite_recipes_seed()
                return await self.kitchen.generate_weekly_menu(extra_note=note)
            return self.kitchen.format_plan_overview()

        if cmd in ("今日菜单", "吃什么", "今天吃什么"):
            return self.kitchen.format_today_menu(elder_url=self.elder_url() if self.web_enabled else "")

        if cmd in ("采购单", "备货", "备货单", "买菜"):
            bundle = self.kitchen.get_plan_bundle()
            if not bundle:
                return "还没有菜单草案，请先发 `/生成菜单`。"
            return self.kitchen.format_shopping_list(bundle["shopping"])

        if cmd in ("换菜", "替换菜"):
            sp = rest.split(None, 1)
            if len(sp) < 2:
                return "用法：`/换菜 <星期+餐次> <新菜要求>`\n例：`/换菜 周三晚餐 换成清蒸鲈鱼和清炒菠菜`"
            return await self.kitchen.swap_single_meal(sp[0], sp[1])

        if cmd in ("定稿", "确认菜单", "发布菜单"):
            return await self.publish_and_deliver_latest_plan()

        # ── 自适应 AI 路由器状态与熔断复位 ──
        if cmd in ("ai状态", "路由状态", "ai"):
            return self.ai.format_status_report()

        if cmd in ("ai重置", "路由重置"):
            self.ai.reset_provider_health(rest or None)
            return "✓ 已重置 AI 路由节点熔断计数。\n\n" + self.ai.format_status_report()

        return None

    def _resolve_override_date_and_meal(self, expr: str):
        s = expr.strip()
        dm = re.match(r"^(\d{4}-\d{2}-\d{2})\s*(.+)$", s)
        if dm:
            try:
                d = date.fromisoformat(dm.group(1))
            except ValueError:
                return None, None
            _, meals = self.identity.parse_slot_selector("周一" + dm.group(2))
            return (d, meals[0]) if len(meals) == 1 else (None, None)

        monday = self.kitchen.target_monday()
        if "今天" in s:
            _, meals = self.identity.parse_slot_selector("周一" + s.replace("今天", ""))
            return (date.today(), meals[0]) if len(meals) == 1 else (None, None)
        if "明天" in s:
            _, meals = self.identity.parse_slot_selector("周一" + s.replace("明天", ""))
            return (date.today() + timedelta(days=1), meals[0]) if len(meals) == 1 else (None, None)

        days, meals = self.identity.parse_slot_selector(s)
        if len(days) == 1 and len(meals) == 1:
            offset = WEEKDAYS.index(days[0])
            return monday + timedelta(days=offset), meals[0]
        return None, None

    async def publish_and_deliver_latest_plan(self) -> str:
        """
        定稿全闭环动作：
        1. 状态置为 published；
        2. 合成每餐 1080×1920 超大字海报 PNG + 适老化慢速语音 MP3 + FFmpeg 竖屏有声轮播 MP4 视频；
        3. 归档投影至 Obsidian `每周菜单/YYYY-Www 一周菜单与备货清单.md`；
        4. 通过 WxPusher Topic / PushPlus 全自动向奶奶及全家人微信广播大字有声菜单卡片！
        """
        bundle = self.kitchen.get_plan_bundle()
        if not bundle:
            return "当前没有待定稿的菜单，请先发 `/生成菜单`。"

        plan_id = bundle["id"]
        now_iso = self.db.now_iso()

        # 1. 合成适老化图片、语音与短视频（位于 Vault 外的 media_cache，不污染 LiveSync）
        assets = await self.media.build_plan_media_assets(bundle)
        with self.db.tx() as conn:
            for item_id, (rel_img, rel_mp3) in assets["item_assets"].items():
                conn.execute(
                    "UPDATE meal_plan_items SET image_path = ?, audio_path = ? WHERE id = ?",
                    (rel_img, rel_mp3, item_id),
                )
            conn.execute(
                """UPDATE meal_plans
                   SET status = 'published', video_path = ?, published_at = ?
                   WHERE id = ?""",
                (assets["video_rel"], now_iso, plan_id),
            )

        # 重新读取包含音视频路径的最新 bundle
        pub_bundle = self.kitchen.get_plan_bundle(plan_id) or bundle
        url = self.elder_url()
        md_path = self.projector.project_weekly_menu(pub_bundle, elder_url=url)
        self.projector.project_inventory_snapshot(self.kitchen)
        self.projector.project_schedule_snapshot(self.identity)

        with self.db.tx() as conn:
            conn.execute(
                "UPDATE meal_plans SET obsidian_path = ? WHERE id = ?",
                (str(md_path.relative_to(self.projector.vault_root)), plan_id),
            )

        # 2. 向 WxPusher Topic 及绑定了 UID 的老人/家人全自动广播微信卡片
        summary_lines = [f"📅 {plan_id} 本周家庭菜单已定稿！"]
        for it in pub_bundle["items"][:6]:
            d_str = " + ".join(d["name"] for d in it["dishes"])
            summary_lines.append(f"{it['weekday_cn']}{it['meal_cn']}：{d_str}")
        member_uids = [m.wxpusher_uid for m in self.identity.list_members() if m.wxpusher_uid]
        push_res = self.broadcaster.broadcast_menu_card(
            title=f"🍲 {self.identity.household_name} {plan_id} 一周菜单（点此听语音看大图）",
            summary_lines=summary_lines,
            elder_url=url,
            member_wxpusher_uids=member_uids,
        )

        rel_md = md_path.relative_to(self.projector.vault_root).as_posix()
        lines = [
            f"🎉 【{plan_id} 一周菜单已定稿发布】",
            f"📒 已归档至 Obsidian：`{rel_md}`",
            f"🔊 老人超大字有声轮播页：\n{url}",
        ]
        if assets.get("video_abs"):
            vid_mb = Path(assets["video_abs"]).stat().st_size / 1048576.0
            lines.append(f"🎬 已合成有声大字菜单短视频（{vid_mb:.1f} MB，已在上方网页内嵌，也可按需转发家庭群）：\n`{assets['video_abs']}`")
        if push_res.get("sent"):
            lines.append("📲 已通过微信推送通道全自动广播至家人手机！")
        else:
            lines.append("💡 提示：在 `config.toml` 配置 `[menu_push] wxpusher_app_token` 与 `wxpusher_topic_ids` 后，即可向奶奶与家人微信全自动定时弹窗。")
        return "\n".join(lines)

    def push_daily_meal_card(self, target_date: Optional[date] = None) -> bool:
        """供 monitor.py 每天早上定时调用：主动向老人与全家人微信推送今日三餐有声大字卡片。"""
        bundle = self.kitchen.get_plan_bundle(prefer_published=True)
        if not bundle:
            return False
        d_str = (target_date or date.today()).isoformat()
        todays = [it for it in bundle["items"] if it["meal_date"] == d_str]
        if not todays:
            return False

        wk_cn = todays[0]["weekday_cn"]
        summary_lines = [f"☀️ 今天是 {d_str}（{wk_cn}），今日三餐安排："]
        for m in todays:
            who = "、".join(m["diners"])
            d_names = " + ".join(d["name"] for d in m["dishes"])
            summary_lines.append(f"【{m['meal_cn']} · {who}】{d_names}")
            if m.get("elder_kid_tip"):
                summary_lines.append(f"  ↳ 提醒：{m['elder_kid_tip']}")

        member_uids = [m.wxpusher_uid for m in self.identity.list_members() if m.wxpusher_uid]
        res = self.broadcaster.broadcast_menu_card(
            title=f"🍲 今日菜单（{wk_cn}）：点开直接听语音播报",
            summary_lines=summary_lines,
            elder_url=self.elder_url(),
            member_wxpusher_uids=member_uids,
        )
        return bool(res.get("sent"))
