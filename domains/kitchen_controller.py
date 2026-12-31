from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from ai_gateway.router import AdaptiveAIRouter
from ai_gateway.usage import current_request
from core.identity import SessionManager
from core.jobs import JobRunner
from core.observability import emit_obs_event, init_obs_logger
from domains.identity import WEEKDAYS, IdentityService
from domains.kitchen import KitchenService
from domains.ledger import LedgerService
from domains.projector import VaultProjector
from domains.recipe_visuals import RecipeVisualLibrary
from domains.shopping import ShoppingService
from domains.study_tasks import StudyTasksService
from elder_delivery.delivery import MenuDelivery
from elder_delivery.media_pipeline import ElderMediaPipeline
from elder_delivery.wx_broadcaster import FamilyBroadcaster
from storage.db import Database
from web.server import FamilyPWAServer

log = logging.getLogger("kb-bot")

PENDING_TTL = 10 * 60

# 单一权威厨房命令注册表（供 bot.py 与控制器共用，杜绝双重维护分叉）
KITCHEN_COMMANDS: Set[str] = {
    "厨房", "厨房帮助", "菜单帮助", "kitchen",
    "成员", "members",
    "排班", "默认排班", "schedule",
    "临时排班", "请假",
    "库存", "冰箱", "inventory",
    "录入食材", "盘点食材",
    "重置库存", "清库存", "扣库存", "核销库存", "核销今日",
    "生成菜单", "排菜单", "排菜",
    "菜单", "本周菜单", "周菜单",
    "今日菜单", "吃什么", "今天吃什么",
    "采购单", "备货", "备货单", "买菜", "待买", "已购",
    "换菜", "替换菜",
    "定稿", "确认菜单", "发布菜单", "推送状态", "补发菜单",
    "ai状态", "路由状态", "ai", "ai重置", "路由重置",
    "打开app", "pwa", "家庭app",
}

KITCHEN_HELP = """🍲 家庭智能厨房与适老化有声菜单指南

【1. 家庭成员与三餐默认排班（管理员）】
/成员　查看固定成员（成年人/老人/儿童及过敏原忌口）
/成员 设置 kid 宝宝 儿童 3岁 免辣无刺 过敏:花生
/排班　查看 7天×早中晚 长期默认排班模板
/排班 工作日午餐 奶奶,宝宝 1荤1素
/排班 周五晚餐 全家 2荤1素1汤
/排班 周日晚餐 不做　｜　/排班 重置
/临时排班 周三晚餐 奶奶,宝宝（仅当周单次生效）

【2. 冰箱现有食材盘点与核销】
食材：牛腩500克，西红柿4个，菠菜一把，虾仁1盒
/录入食材　发送后直接说一段语音，或发冰箱/买菜小票照片
/库存　查看按保鲜期分级的库存与备货预警
/扣库存 今日　按今日已定稿菜单幂等核销已用食材（或 `/扣库存 鸡蛋2个`）
/清库存 菠菜　移除单项（清空全库需发 `/清库存 确认`）

【3. 一周菜单、换菜、备货与老人有声推送】
/生成菜单 [本周/下周 特殊嘱咐]　生成草稿 + 精确差额采购单
/换菜 周三晚餐 换成清蒸鲈鱼和清炒菠菜
/菜单 [本周/下周]　查看整周菜单
/采购单 [本周/下周] [页码]　按超市分区查看差额备货单
/待买 [本周/下周]　查看已定稿菜单还有哪些缺口
/已购 鸡蛋两个，土豆500克　按实际到货数量入库并重算缺口
/定稿 [本周/下周]　发布并归档菜单，媒体生成和通知取决于家庭设置
/推送状态 [下周]　查看逐个订阅的通道受理状态
/补发菜单 [下周]　只补发该版本中明确失败的订阅
/今日菜单（或 /吃什么）查看今日实际三餐与语音播报链接
/AI状态　查看自适应 AI 路由器各节点健康与成本保护状态"""


class KitchenHubController:
    """将数据库、三层排班、角色鉴权、智能厨房、自适应 AI 网关、Obsidian 投影与适老化交付无缝衔接的门面控制器。"""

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
        alert_callback: Optional[Callable[[str, str], Any]] = None,
        owner_member_id: str = "me",
        status_file: Optional[Path] = None,
    ):
        self.vault_root = Path(vault_root).expanduser()
        self.db = Database(data_dir, vault_dir=self.vault_root)
        self.obs_logger = init_obs_logger(self.db.data_dir / "logs")
        self.identity = IdentityService(self.db, household_cfg, members_cfg)
        self.ai = AdaptiveAIRouter(
            self.db,
            ai_cfg=ai_cfg,
            ssl_ctx=ssl_ctx,
            use_proxy=use_proxy,
            alert_callback=alert_callback,
        )
        self.kitchen = KitchenService(self.db, self.identity, self.ai, self.vault_root)
        self.projector = VaultProjector(self.vault_root, household_id=self.identity.household_id)
        self.broadcaster = FamilyBroadcaster(menu_push_cfg, ssl_ctx=ssl_ctx, use_proxy=use_proxy)

        self.deliveries = MenuDelivery(self.kitchen, self.broadcaster)
        self.media = ElderMediaPipeline(self.db.media_cache_dir, cfg=menu_push_cfg,
                                        audit_tts=self.deliveries.audit_tts)
        self.menu_push_cfg = menu_push_cfg or {}
        self.owner_member_id = owner_member_id
        self.async_publish = bool(self.menu_push_cfg.get("async_publish", False))
        self.auto_deduct_inventory = bool(self.menu_push_cfg.get("auto_deduct_inventory", True))
        self.auto_deduct_hours = self.menu_push_cfg.get("auto_deduct_hours") if isinstance(self.menu_push_cfg.get("auto_deduct_hours"), dict) else None
        self._auto_deduct_stop = threading.Event()
        self._auto_deduct_thread: Optional[threading.Thread] = None
        self.shopping = ShoppingService(self.kitchen, self.deliveries, self.menu_push_cfg)
        self.recipe_visuals = RecipeVisualLibrary(self.db, ai_router=self.ai)
        self.sessions = SessionManager(self.db, household_id=self.identity.household_id)
        self.ledger = LedgerService(self.db, self.identity.household_id)
        self.study = StudyTasksService(self.db, self.identity.household_id)
        self.jobs = JobRunner(self.db)
        self._register_background_job_handlers()
        web_host = str(self.menu_push_cfg.get("web_host", "127.0.0.1")).strip() or "127.0.0.1"
        web_port = int(self.menu_push_cfg.get("web_port", 8765))
        pub_url = str(self.menu_push_cfg.get("public_base_url", "")).strip()
        if "填" in pub_url or "你的macmini" in pub_url:
            pub_url = ""
        self.web_enabled = bool(self.menu_push_cfg.get("web_enabled", False))
        self.status_file = Path(status_file).expanduser() if status_file else (self.db.data_dir / "status.json")
        self.web_server = FamilyPWAServer(
            host=web_host,
            port=web_port,
            media_cache_root=self.db.media_cache_dir,
            token_getter=self.identity.get_share_token,
            bundle_getter=lambda: self.kitchen.get_elder_web_bundle(),
            household_name_getter=lambda: self.identity.household_name,
            allowed_media_getter=self.get_allowed_published_media,
            public_base_url=pub_url,
            delivery_getter=self.deliveries.resolve_link,
            db=self.db,
            status_file=self.status_file,
            sessions=self.sessions,
            controller=self,
            ledger=self.ledger,
            study=self.study,
        )
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._bound_loop: Optional[asyncio.AbstractEventLoop] = None
        self._write_lock: Optional[asyncio.Lock] = None

    @staticmethod
    def is_kitchen_command(cmd_word: str) -> bool:
        return (cmd_word or "").strip().lower() in KITCHEN_COMMANDS

    def _get_write_lock(self) -> asyncio.Lock:
        """兼容 Python 3.9：在运行中的事件循环内惰性绑定家庭级互斥写锁，防止并发换菜与定稿交错覆盖。"""
        loop = asyncio.get_running_loop()
        if self._write_lock is None or self._bound_loop is not loop:
            self._bound_loop = loop
            self._write_lock = asyncio.Lock()
        return self._write_lock

    def get_allowed_published_media(self) -> Set[str]:
        """仅暴露本家庭当前已定稿发布（published）菜单登记在案的媒体相对路径白名单。"""
        allowed: Set[str] = set()
        with self.db.read() as conn:
            p_rows = conn.execute(
                "SELECT id, video_path FROM meal_plans WHERE household_id = ? AND status = 'published'",
                (self.identity.household_id,),
            ).fetchall()
            for pr in p_rows:
                if pr["video_path"]:
                    allowed.add(str(pr["video_path"]))
                i_rows = conn.execute(
                    "SELECT image_path, audio_path FROM meal_plan_items WHERE plan_id = ?",
                    (pr["id"],),
                ).fetchall()
                for ir in i_rows:
                    if ir["image_path"]:
                        allowed.add(str(ir["image_path"]))
                    if ir["audio_path"]:
                        allowed.add(str(ir["audio_path"]))
        return allowed

    def _register_background_job_handlers(self) -> None:
        """注册全部持久化后台任务处理器，确保重 IO 彻底解耦且进程重启可续跑。"""
        def _handle_kitchen_project(payload: Dict[str, Any]) -> None:
            pid = str(payload.get("plan_id") or "")
            if pid:
                bundle = self.kitchen.get_plan_bundle(pid)
                if bundle and bundle["status"] == "published":
                    self._project_published(bundle)
                    return
            self.projector.project_inventory_snapshot(self.kitchen)

        async def _handle_menu_media(payload: Dict[str, Any]) -> None:
            pid = str(payload.get("plan_id") or "")
            rev = int(payload.get("revision") or 1)
            bundle = self.kitchen.get_plan_bundle(pid)
            if not bundle or bundle["status"] != "published" or int(bundle.get("revision") or 1) != rev:
                return
            assets = await self.media.build_plan_media_assets(bundle, household_id=self.identity.household_id)
            with self.db.tx() as conn:
                conn.execute(
                    """UPDATE meal_plans SET video_path = ?
                       WHERE id = ? AND household_id = ? AND revision = ? AND status = 'published'""",
                    (assets.get("video_rel") or "", pid, self.identity.household_id, rev),
                )
                for it in bundle["items"]:
                    rel_img, rel_aud = assets.get("item_assets", {}).get(int(it["id"]), ("", ""))
                    if rel_img or rel_aud:
                        conn.execute(
                            """UPDATE meal_plan_items SET image_path = ?, audio_path = ?
                               WHERE id = ? AND plan_id = ?""",
                            (rel_img, rel_aud, int(it["id"]), pid),
                        )

        def _handle_menu_push(payload: Dict[str, Any]) -> None:
            day_str = str(payload.get("day") or "").strip()
            if day_str:
                self.push_daily_meal_card(date.fromisoformat(day_str))
                return
            pid = str(payload.get("plan_id") or "")
            rev = int(payload.get("revision") or 1)
            bundle = self.kitchen.get_plan_bundle(pid)
            if not bundle or bundle["status"] != "published" or int(bundle.get("revision") or 1) != rev:
                return
            self.deliveries.dispatch(bundle, None, self.mobile_reachable_elder_url())

        def _handle_shopping_remind(payload: Dict[str, Any]) -> None:
            pid = str(payload.get("plan_id") or "")
            bundle = self.kitchen.get_plan_bundle(pid) if pid else None
            if self.shopping.buyers:
                self.shopping.remind(date.today(), bundle)

        async def _handle_recipe_step_image(payload: Dict[str, Any]) -> None:
            await self.recipe_visuals.generate_step_image_with_ai(
                dish_name=str(payload.get("dish_name") or ""),
                step_index=int(payload.get("step_index") or 1),
                step_title=str(payload.get("step_title") or ""),
                ingredients=payload.get("ingredients") or [],
                total_steps=int(payload.get("total_steps") or 3),
                raise_on_ai_error=True,
            )

        def _handle_ledger_project(payload: Dict[str, Any]) -> None:
            member_id = str(payload.get("member_id") or self.owner_member_id)
            v_root = Path(payload.get("vault_root") or str(self.vault_root))
            self.ledger.project_pending(member_id, v_root, owner_id=self.owner_member_id, raise_on_error=True)

        self.jobs.register("kitchen_project", _handle_kitchen_project)
        self.jobs.register("menu_media", _handle_menu_media)
        self.jobs.register("menu_push", _handle_menu_push)
        self.jobs.register("shopping_remind", _handle_shopping_remind)
        self.jobs.register("recipe_step_image", _handle_recipe_step_image)
        self.jobs.register("ledger_project", _handle_ledger_project)

    def run_auto_deduct_once(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """执行一次餐后自动消减库存，并在发生实际消减时同步刷新 Obsidian 库存快照。"""
        res = self.kitchen.auto_deduct_past_meals(now=now, meal_cutoff_hours=self.auto_deduct_hours)
        if res.get("deducted_count", 0) > 0:
            try:
                self.projector.project_inventory_snapshot(self.kitchen)
            except Exception as exc:
                log.debug("餐后自动扣库存后刷新 Obsidian 跳过：%s", type(exc).__name__)
            emit_obs_event(
                "kitchen.auto_deduct",
                deducted_count=res["deducted_count"],
                meals=",".join(res.get("meals", []))[:200],
            )
        return res

    def _auto_deduct_loop(self) -> None:
        # 稍微让出启动主路径，避免短生命周期测试刚起就退出时争抢锁
        if self._auto_deduct_stop.wait(2.0):
            return
        while not self._auto_deduct_stop.is_set():
            try:
                self.run_auto_deduct_once()
            except Exception as exc:
                log.debug("餐后自动扣库存周期巡检异常：%s", type(exc).__name__)
            if self._auto_deduct_stop.wait(600.0):
                break

    def start_background_services(self) -> None:
        # 只要开启 Web(PWA定稿强制异步)或 async_publish，即启动后台任务消费循环并恢复意外中断任务
        if self.async_publish or self.web_enabled:
            self.jobs.recover_stale_running()
            self.jobs.start()
        if self.web_enabled:
            try:
                self.web_server.start()
            except Exception as e:
                log.warning("适老化菜单 Web 服务启动失败（端口可能被占用）：%s", e)
                emit_obs_event("web.start_failed", level="ERROR", error=type(e).__name__)
        if self.auto_deduct_inventory and (self._auto_deduct_thread is None or not self._auto_deduct_thread.is_alive()):
            self._auto_deduct_stop.clear()
            self._auto_deduct_thread = threading.Thread(
                target=self._auto_deduct_loop,
                name="kitchen-auto-deduct",
                daemon=True,
            )
            self._auto_deduct_thread.start()
        emit_obs_event(
            "hub.started",
            web_enabled=self.web_enabled,
            async_publish=self.async_publish,
            auto_deduct_inventory=self.auto_deduct_inventory,
            household=self.identity.household_id,
        )

    def stop_background_services(self) -> None:
        self._auto_deduct_stop.set()
        if self._auto_deduct_thread and self._auto_deduct_thread.is_alive():
            self._auto_deduct_thread.join(timeout=1.0)
        self._auto_deduct_thread = None
        self.jobs.stop()
        self.web_server.stop()
        emit_obs_event("hub.stopped", household=self.identity.household_id)

    def elder_url(self) -> str:
        return self.web_server.elder_menu_url()

    def mobile_reachable_elder_url(self) -> str:
        """仅在服务已启用且配置了外部可达公网/Tailscale URL 时返回非空地址，防止向家人推送 127.0.0.1 死链。"""
        if not self.web_enabled:
            return ""
        return self.web_server.public_elder_menu_url()

    def has_pending(self, userid: str) -> bool:
        st = self._pending.get(userid)
        if not st:
            return False
        if time.time() - st["ts"] > PENDING_TTL:
            self._pending.pop(userid, None)
            return False
        return True

    def claim_pending(self, userid: str) -> Optional[Dict[str, Any]]:
        """在收到图片开始异步下载前原子认领并消费当前用户的食材录入等待态，杜绝后续并发文字消息抢占覆盖状态。"""
        if not self.has_pending(userid):
            return None
        return self._pending.pop(userid, None)

    def restore_pending(self, userid: str, state: Optional[Dict[str, Any]]) -> None:
        if state and userid not in self._pending:
            self._pending[userid] = state

    def _require_role(self, userid: str, bot_owner_uid: str, min_role: str, *, verified_role: str = "") -> Optional[str]:
        role = verified_role or self.identity.resolve_actor_role(userid, bot_owner_uid=bot_owner_uid)
        if min_role == "admin" and role != "admin":
            return "⛔ 权限不足：该操作仅限家庭管理员执行。"
        if min_role == "co_admin" and role not in ("admin", "co_admin"):
            return "⛔ 权限不足：该操作仅限家庭管理员或共同管理员执行。"
        if min_role == "member" and role not in ("admin", "co_admin", "member"):
            return "⛔ 权限不足：您尚未绑定为本家庭成员，无法访问或修改厨房数据。"
        return None

    def issue_magic_ticket_link(self, actor_member: str, actor_role: str, target_hint: str = "") -> str:
        """
        签发 60 秒一次性 PWA Magic Ticket 链接：
        - 成人私密角色（admin / co_admin）仅能为自己签发，严禁通过委托票据冒充其他成人的私密账号；
        - 管理员可委托签发任意非私密角色（elder 老人 / helper 帮手）的一次性入口。
        """
        members_list = self.identity.list_members()
        members_by_id = {m.id: m for m in members_list}
        target_member = actor_member
        target_role = actor_role if actor_role in ("admin", "co_admin", "member") else "elder"
        hint = (target_hint or "").strip()
        if actor_role == "admin" and hint:
            # 优先精确匹配家庭成员表中的真实成员（按 id 或显示名）
            matched = next(
                (m for m in members_list if m.id == hint or m.display_name == hint or (len(hint) >= 2 and hint in m.display_name)),
                None,
            )
            if matched:
                if matched.role in ("admin", "co_admin") and matched.id != actor_member:
                    raise PermissionError("安全策略限制：不可代签其他成人的私密账号入口，请让对方使用本人微信发送 /打开app 获取专属入口。")
                if matched.role == "helper":
                    target_member, target_role = matched.id, "helper"
                elif matched.role == "elder" or matched.age_group == "elder":
                    target_member, target_role = matched.id, "elder"
                else:
                    target_member, target_role = matched.id, "helper"
            elif any(k in hint for k in ("奶奶", "爷爷", "老人", "elder")):
                elder_m = next((m for m in members_list if m.role == "elder" or m.age_group == "elder"), None)
                target_member, target_role = (elder_m.id if elder_m else "grandma"), "elder"
            elif any(k in hint for k in ("帮手", "保姆", "阿姨", "helper")):
                helper_m = next((m for m in members_list if m.role == "helper"), None)
                target_member, target_role = (helper_m.id if helper_m else "helper"), "helper"
            elif any(k in hint for k in ("老婆", "妻子", "wife")):
                raise PermissionError("安全策略限制：不可代签其他成人的私密账号入口，请让对方使用本人微信发送 /打开app 获取专属入口。")
        disp = members_by_id[target_member].display_name if target_member in members_by_id else target_member
        info = self.sessions.issue_magic_ticket(
            target_member, target_role, device_label=disp, ticket_ttl_seconds=60
        )
        return self.web_server.build_ticket_url(info["ticket"])

    async def handle_pending_or_media(
        self,
        userid: str,
        text: str = "",
        image_paths: Optional[List[Path]] = None,
        claimed_pending: Optional[Dict[str, Any]] = None,
        bot_owner_uid: str = "",
    ) -> Optional[str]:
        t_clean = (text or "").strip()
        norm_slash = t_clean.replace("／", "/")
        if norm_slash in ("/取消", "/cancel"):
            if claimed_pending is not None or userid in self._pending:
                self._pending.pop(userid, None)
                return "✓ 已取消食材录入。"
            return None

        # 等待态下如果用户发送了其他明确的斜杠指令（如 /帮助、/今天），自动退出等待态并交还原指令处理
        if not image_paths and norm_slash.startswith("/"):
            self._pending.pop(userid, None)
            return None

        pending = claimed_pending if claimed_pending is not None else (
            self._pending.pop(userid, None) if self.has_pending(userid) else None
        )
        explicit_img_inv = bool(
            image_paths and re.match(r"^(#|＃)?(食材|库存|买菜|冰箱)\b", t_clean)
        )
        if not pending and not explicit_img_inv:
            return None

        deny = self._require_role(userid, bot_owner_uid, min_role="member")
        if deny:
            return deny

        replace_flag = bool(pending and pending.get("replace"))
        async with self._get_write_lock():
            reply = await self.kitchen.ingest_inventory(text=t_clean, image_paths=image_paths, replace_all=replace_flag)
            self.projector.project_inventory_snapshot(self.kitchen)
        return reply

    async def handle_text_command(
        self,
        userid: str,
        text: str,
        voice: bool = False,
        bot_owner_uid: str = "",
        *,
        verified_member_id: str = "",
        verified_role: str = "",
    ) -> Optional[str]:
        def _req_role(min_role: str) -> Optional[str]:
            return self._require_role(userid, bot_owner_uid, min_role=min_role, verified_role=verified_role)
        raw = (text or "").strip()
        if not raw:
            return None

        norm_slash = raw.replace("／", "/").strip()
        if self.has_pending(userid):
            if norm_slash in ("/取消", "/cancel"):
                self._pending.pop(userid, None)
                return "✓ 已取消食材录入。"
            if not norm_slash.startswith("/"):
                return await self.handle_pending_or_media(userid, text=raw, bot_owner_uid=bot_owner_uid)
            # 发送了其他斜杠指令：清除过期的录入等待态，继续向下走正常指令解析
            self._pending.pop(userid, None)

        m_inv = re.match(r"^(食材|库存|加菜)[：:]\s*(.+)$", raw, flags=re.S)
        if m_inv:
            deny = _req_role("member")
            if deny:
                return deny
            async with self._get_write_lock():
                reply = await self.kitchen.ingest_inventory(text=m_inv.group(2).strip(), replace_all=False)
                self.projector.project_inventory_snapshot(self.kitchen)
            return reply

        if voice or not norm_slash.startswith("/"):
            return None

        cmdline = norm_slash[1:].strip()
        if not cmdline:
            return None
        parts = cmdline.split(None, 1)
        if not parts:
            return None
        cmd = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if not self.is_kitchen_command(cmd):
            return None

        if cmd in ("厨房", "厨房帮助", "菜单帮助", "kitchen"):
            return KITCHEN_HELP

        # ── 家庭固定成员管理（查看：家庭成员可读；增删改：仅限 admin） ──
        if cmd in ("成员", "members"):
            if not rest:
                deny = _req_role("member")
                if deny:
                    return deny
                return self.identity.format_members_summary()
            deny = _req_role("admin")
            if deny:
                return deny
            sub_parts = rest.split()
            action = sub_parts[0].lower()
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
                async with self._get_write_lock():
                    try:
                        prof = self.identity.upsert_member(
                            member_id=mid,
                            display_name=mname,
                            age_group=mage,
                            dietary_notes=" ".join(notes_tokens),
                            child_age_years=child_age,
                        )
                    except ValueError as exc:
                        return f"⛔ {exc}"
                    self.projector.project_schedule_snapshot(self.identity)
                return f"✓ 已保存家庭成员：{prof.display_name}（{prof.id}，{prof.age_group}）\n\n" + self.identity.format_members_summary()
            if action in ("移除", "删除", "rm", "del") and len(sub_parts) >= 2:
                async with self._get_write_lock():
                    ok, msg = self.identity.remove_member(sub_parts[1])
                    if ok:
                        self.projector.project_schedule_snapshot(self.identity)
                return msg
            return "用法示例：\n· `/成员` 查看列表\n· `/成员 设置 kid 宝宝 儿童 3岁 免辣无刺 过敏:花生`\n· `/成员 设置 grandma 奶奶 老人 少油软烂`"

        # ── 三层可调三餐出席长期默认模板（查看：家庭成员可读；修改/重置：仅限 admin） ──
        if cmd in ("排班", "默认排班", "schedule"):
            if not rest:
                deny = _req_role("member")
                if deny:
                    return deny
                return self.identity.format_default_schedule()
            deny = _req_role("admin")
            if deny:
                return deny
            if rest in ("重置", "恢复默认", "reset"):
                async with self._get_write_lock():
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
            async with self._get_write_lock():
                ok, msg = self.identity.update_default_schedule(selector, diners_expr, spec)
                if ok:
                    self.projector.project_schedule_snapshot(self.identity)
            return msg

        if cmd in ("临时排班", "请假"):
            deny = _req_role("member")
            if deny:
                return deny
            sel, diners_expr, spec = self._split_override_args(rest)
            if not sel or not diners_expr:
                return "用法：`/临时排班 <[本周|下周]星期+餐次 或 YYYY-MM-DD餐次> <成员列表|不做>`\n例：`/临时排班 周三晚餐 老婆,奶奶,宝宝`"
            target_d, mt = self._resolve_override_date_and_meal(sel)
            if not target_d or not mt:
                return "未能识别日期与餐次，示例：`/临时排班 周三晚餐 奶奶,宝宝` 或 `/临时排班 2026-12-16 晚餐 不做`"
            async with self._get_write_lock():
                ok, msg = self.identity.set_date_override(target_d, mt, diners_expr, spec)
            return msg

        # ── 食材库存管理 ──
        if cmd in ("库存", "冰箱", "inventory"):
            deny = _req_role("member")
            if deny:
                return deny
            if not rest:
                return self.kitchen.format_inventory_summary()
            # 支持 `/库存 录入 牛腩500克`、`/库存 录入牛腩500克` 及 `/库存 牛腩500克`
            cleaned_rest = re.sub(r"^(录入|添加|新增|补充)[：:\s]*", "", rest).strip()
            if not cleaned_rest:
                return "用法：`/库存 录入 牛腩500克，西红柿4个，菠菜一把`"
            async with self._get_write_lock():
                reply = await self.kitchen.ingest_inventory(text=cleaned_rest, replace_all=False)
                self.projector.project_inventory_snapshot(self.kitchen)
            return reply

        if cmd in ("录入食材", "盘点食材"):
            deny = _req_role("member")
            if deny:
                return deny
            replace_flag = rest in ("重置", "覆盖", "replace")
            if replace_flag:
                deny_admin = _req_role("admin")
                if deny_admin:
                    return deny_admin
            self._pending[userid] = {"mode": "ingest_inv", "replace": replace_flag, "ts": time.time()}
            mode = "重置全部库存" if replace_flag else "补货累加"
            return f"🎙 文字或语音按{mode}处理。冰箱照片只校准识别到的食材，未拍到的不会清空。\n发 `/取消` 可放弃。"

        if cmd in ("重置库存",):
            deny = _req_role("admin")
            if deny:
                return deny
            if not rest:
                return "用法：`/重置库存 牛腩500克，西红柿4个，鸡蛋8个`"
            async with self._get_write_lock():
                reply = await self.kitchen.ingest_inventory(text=rest, replace_all=True)
                self.projector.project_inventory_snapshot(self.kitchen)
            return reply

        if cmd in ("扣库存", "核销库存", "核销今日"):
            deny = _req_role("member")
            if deny:
                return deny
            arg = "今日" if cmd == "核销今日" and not rest else rest
            async with self._get_write_lock():
                msg = self.kitchen.deduct_inventory(arg)
                self.projector.project_inventory_snapshot(self.kitchen)
            return msg

        if cmd in ("清库存",):
            if rest.strip().lower() in ("确认", "全部", "confirm", "all"):
                deny = _req_role("admin")
            else:
                deny = _req_role("member")
            if deny:
                return deny
            async with self._get_write_lock():
                msg = self.kitchen.clear_inventory(rest)
                self.projector.project_inventory_snapshot(self.kitchen)
            return msg

        # ── 一周菜单生成、换菜、采购单与定稿推送 ──
        if cmd in ("生成菜单", "排菜单", "排菜"):
            deny = _req_role("member")
            if deny:
                return deny
            async with self._get_write_lock():
                self.projector.ensure_favorite_recipes_seed()
                return await self.kitchen.generate_weekly_menu(extra_note=rest)

        if cmd in ("菜单", "本周菜单", "周菜单"):
            deny = _req_role("member")
            if deny:
                return deny
            if rest.startswith("生成"):
                note = rest[2:].strip()
                async with self._get_write_lock():
                    self.projector.ensure_favorite_recipes_seed()
                    return await self.kitchen.generate_weekly_menu(extra_note=note)
            return self.kitchen.format_plan_overview(week_hint=rest)

        if cmd in ("今日菜单", "吃什么", "今天吃什么"):
            deny = _req_role("member")
            if deny:
                return deny
            return self.kitchen.format_today_menu(elder_url=self.elder_url() if self.web_enabled else "")

        if cmd in ("待买", "已购"):
            deny = _req_role("member")
            if deny:
                return deny
            if cmd == "待买":
                if rest not in ("", "本周", "这周", "下周"):
                    return "用法：/待买 [本周/下周]"
                return self.shopping.waiting(date.today(), rest)
            if verified_member_id:
                member = verified_member_id
            elif userid == bot_owner_uid:
                member = self.owner_member_id
            else:
                matched = [m.id for m in self.identity.list_members() if m.weixin_uid == userid]
                member = matched[0] if len(matched) == 1 else ""
            async with self._get_write_lock():
                try:
                    answer = self.shopping.purchase(member, rest, current_request())
                except (PermissionError, ValueError) as exc:
                    return str(exc)
                try:
                    self.projector.project_inventory_snapshot(self.kitchen)
                except Exception:
                    answer += " 库存已更新，Obsidian 投影需稍后核对。"
                return answer

        if cmd in ("采购单", "备货", "备货单", "买菜"):
            deny = _req_role("member")
            if deny:
                return deny
            page_num = 1
            week_hint = ""
            if rest:
                for tok in rest.split():
                    if tok.isdigit():
                        page_num = max(1, int(tok))
                    else:
                        week_hint = tok
            bundle = self.kitchen.get_plan_bundle(week_hint=week_hint)
            if not bundle:
                return "还没有菜单草稿，请先发 `/生成菜单`。"
            return self.kitchen.format_shopping_list(bundle["shopping"], page=page_num,
                                                     week_start=bundle["week_start"])

        if cmd in ("换菜", "替换菜"):
            deny = _req_role("member")
            if deny:
                return deny
            slot_sel, req_expr = self._split_swap_args(rest)
            if not slot_sel or not req_expr:
                return "用法：`/换菜 <[本周|下周]星期+餐次> <新菜要求>`\n例：`/换菜 周三晚餐 换成清蒸鲈鱼和清炒菠菜`"
            async with self._get_write_lock():
                return await self.kitchen.swap_single_meal(slot_sel, req_expr)

        if cmd in ("推送状态", "补发菜单"):
            deny = _req_role("admin")
            if deny:
                return deny
            if rest not in ("", "本周", "今天", "下周"):
                return f"用法：/{cmd} [本周/下周]"
            day = self.kitchen.target_monday(week_hint="下周") if rest == "下周" else date.today()
            handler = self.delivery_report if cmd == "推送状态" else self.retry_failed_deliveries
            return await asyncio.to_thread(handler, day)

        if cmd in ("定稿", "确认菜单", "发布菜单"):
            deny = _req_role("admin")
            if deny:
                return deny
            async with self._get_write_lock():
                return await self._publish_and_deliver_locked(week_hint=rest)

        # ── 自适应 AI 路由器状态与熔断复位 ──
        if cmd in ("ai状态", "路由状态", "ai"):
            deny = _req_role("member")
            if deny:
                return deny
            return self.ai.format_status_report()

        if cmd in ("ai重置", "路由重置"):
            deny = _req_role("admin")
            if deny:
                return deny
            self.ai.reset_provider_health(rest or None)
            return "✓ 已重置 AI 路由节点熔断计数。\n\n" + self.ai.format_status_report()

        if cmd in ("打开app", "pwa", "家庭app"):
            deny = _req_role("member")
            if deny:
                return deny
            role = verified_role or self.identity.resolve_actor_role(userid, bot_owner_uid=bot_owner_uid)
            actor_member = verified_member_id or (self.owner_member_id if userid == bot_owner_uid else "")
            if not actor_member:
                matched = [m.id for m in self.identity.list_members() if m.weixin_uid == userid]
                actor_member = matched[0] if len(matched) == 1 else "member"
            try:
                url = self.issue_magic_ticket_link(actor_member, role, target_hint=rest)
            except PermissionError as exc:
                return f"⛔ {exc}"
            target_desc = "elder" if any(k in rest for k in ("奶奶", "爷爷", "老人", "elder")) else (
                "helper" if any(k in rest for k in ("帮手", "保姆", "阿姨", "helper")) else role
            )
            return (
                f"🔐 已签发一次性 PWA 入口（角色：{target_desc}，60 秒内有效、使用后自动失效并转为加密设备会话）：\n"
                f"{url}\n"
                "提示：打开后可添加到手机主屏幕，随时可在管理员端一键吊销。"
            )

        return None

    @staticmethod
    def _split_swap_args(rest: str):
        """兼容周前缀与餐位之间存在空格：如 `下周 周三晚餐 换成清蒸鲈鱼` 或 `周三 晚餐 换成清蒸鲈鱼`。"""
        tokens = (rest or "").strip().split()
        if len(tokens) < 2:
            return "", ""
        idx = 0
        sel_parts: List[str] = []
        if tokens[idx] in ("本周", "这周", "下周", "次周"):
            sel_parts.append(tokens[idx])
            idx += 1
        if idx < len(tokens):
            sel_parts.append(tokens[idx])
            idx += 1
            # 若前一个词只有星期没有餐次，且下一个词是纯餐次（早/午/晚/早餐/午餐/晚餐）则合并
            if (
                idx < len(tokens)
                and not re.search(r"早|午|中|晚", sel_parts[-1])
                and re.fullmatch(r"(?:早餐|早饭|早|午餐|午饭|中餐|中饭|午|晚餐|晚饭|晚)", tokens[idx])
            ):
                sel_parts.append(tokens[idx])
                idx += 1
        if idx >= len(tokens):
            return "", ""
        return "".join(sel_parts), " ".join(tokens[idx:]).strip()

    @staticmethod
    def _split_override_args(rest: str):
        """兼容 `/临时排班 2026-12-16 晚餐 不做`、`/临时排班 下周 周三晚餐 奶奶,宝宝 1荤1素` 等带空格格式。"""
        tokens = (rest or "").strip().split()
        if len(tokens) < 2:
            return "", "", ""
        idx = 0
        sel_parts: List[str] = []
        if tokens[idx] in ("本周", "这周", "下周", "次周"):
            sel_parts.append(tokens[idx])
            idx += 1
        if idx < len(tokens):
            sel_parts.append(tokens[idx])
            idx += 1
            if (
                idx < len(tokens)
                and (
                    re.fullmatch(r"\d{4}-\d{2}-\d{2}", sel_parts[-1])
                    or sel_parts[-1] in ("今天", "明天")
                    or not re.search(r"早|午|中|晚", sel_parts[-1])
                )
                and re.fullmatch(r"(?:早餐|早饭|早|午餐|午饭|中餐|中饭|午|晚餐|晚饭|晚)", tokens[idx])
            ):
                sel_parts.append(tokens[idx])
                idx += 1
        if idx >= len(tokens):
            return "", "", ""
        diners_expr = tokens[idx]
        spec = " ".join(tokens[idx + 1 :]).strip() if idx + 1 < len(tokens) else ""
        return "".join(sel_parts), diners_expr, spec

    def _resolve_override_date_and_meal(self, expr: str):
        """解析临时排班的目标日期：优先对齐当前正在编辑的活跃草稿周（若有），支持显式 '本周'/'下周' 或具体日期。"""
        s = expr.strip()
        dm = re.match(r"^(\d{4}-\d{2}-\d{2})\s*(.+)$", s)
        if dm:
            try:
                d = date.fromisoformat(dm.group(1))
            except ValueError:
                return None, None
            _, meals = self.identity.parse_slot_selector("周一" + dm.group(2))
            return (d, meals[0]) if len(meals) == 1 else (None, None)

        if "今天" in s:
            _, meals = self.identity.parse_slot_selector("周一" + s.replace("今天", ""))
            return (date.today(), meals[0]) if len(meals) == 1 else (None, None)
        if "明天" in s:
            _, meals = self.identity.parse_slot_selector("周一" + s.replace("明天", ""))
            return (date.today() + timedelta(days=1), meals[0]) if len(meals) == 1 else (None, None)

        if any(k in s for k in ("本周", "这周", "下周", "次周")):
            monday = self.kitchen.target_monday(week_hint=s)
        else:
            active_bundle = self.kitchen.get_plan_bundle()
            if active_bundle and active_bundle["status"] == "draft":
                monday = date.fromisoformat(active_bundle["week_start"])
            else:
                monday = self.kitchen.target_monday()

        days, meals = self.identity.parse_slot_selector(s)
        if len(days) == 1 and len(meals) == 1:
            offset = WEEKDAYS.index(days[0])
            return monday + timedelta(days=offset), meals[0]
        return None, None

    async def publish_and_deliver_latest_plan(self, week_hint: str = "", *, async_mode: Optional[bool] = None) -> str:
        async with self._get_write_lock():
            return await self._publish_and_deliver_locked(week_hint=week_hint, async_mode=async_mode)

    async def _publish_and_deliver_locked(self, week_hint: str = "", *, async_mode: Optional[bool] = None) -> str:
        """
        在家庭写锁保护下执行定稿闭环：
        - 异步模式（`async_mode=True` 或配置 `async_publish=True`）：
          1) 校验最新排班、食安门禁与库存差额；
          2) 在单个 SQLite 事务内原子将草稿升级为 `:pub`，并将 `kitchen_project`/`menu_media`/`menu_push`/`recipe_step_image`/`shopping_remind`
             持久化入队 `background_jobs` 后立即秒回（<200ms）；
        - 兼容同步模式（未启用 `async_publish` 且未显式指定 `async_mode=True`）：
          保留原有同步渲染与推送返回格式，并在完成后写入 `background_jobs` 审计完成记录。
        """
        use_async = self.async_publish if async_mode is None else bool(async_mode)
        bundle = self.kitchen.get_plan_bundle(week_hint=week_hint)
        if not bundle:
            return "当前没有待定稿的菜单，请先发 `/生成菜单`。"

        week_key = bundle["week_key"]
        source_uid = bundle["id"]
        if bundle["status"] == "published":
            if any(status == "pending" for _, status, _ in self.deliveries.results(bundle, None)):
                await asyncio.to_thread(self.deliveries.dispatch, bundle, None, self.mobile_reachable_elder_url())
            note = "该版本已定稿发布。"
            if not bundle["obsidian_path"]:
                note += self._project_published(bundle)
            return note + "\n" + self.deliveries.report(bundle, None)

        if bundle["status"] == "draft":
            with self.db.tx() as conn:
                missing_slots = self.kitchen.sync_draft_with_latest_schedule(conn, source_uid)
                if missing_slots:
                    return (
                        f"⚠️ 排班变更检测：以下新开启的餐次在当前草稿中尚未排菜：{'、'.join(missing_slots)}。\n"
                        "请先用 `/换菜 <餐次> <菜名>` 补齐或重新执行 `/生成菜单` 后再定稿。"
                    )
            bundle = self.kitchen.get_plan_bundle(source_uid) or bundle

        if not bundle["items"]:
            return "当前菜单没有任何有效餐次，请检查排班后重新 `/生成菜单`。"

        problem = self.kitchen.validate_bundle(bundle)
        if problem:
            return f"无法定稿，{problem}。请核对并重新排菜。"
        if bundle["week_end"] < date.today().isoformat():
            return "该周已结束，请重新生成本周或下周菜单。"

        pub_uid = self.kitchen.make_plan_uid(week_key, "published")
        rev = int(bundle.get("revision") or 1)
        now_iso = self.db.now_iso()

        if use_async:
            with self.db.tx() as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = self.kitchen.get_plan_bundle(source_uid, conn=conn)
                if not current or current["status"] != "draft" or current["items"] != bundle["items"] or (
                    current["revision"] != bundle["revision"] or current["week_end"] < date.today().isoformat()
                ):
                    return "草稿已变化或过期，未发布。请核对最新版。"
                problem = self.kitchen.validate_bundle(current)
                if problem:
                    return f"无法定稿，{problem}。请核对并重新排菜。"
                conn.execute(
                    """INSERT OR REPLACE INTO meal_plans(
                       id, household_id, week_key, week_start, week_end, status, revision,
                       low_stock_alert, low_stock_reason, plan_json, obsidian_path, video_path, created_at, published_at)
                       VALUES (?, ?, ?, ?, ?, 'published', ?, ?, ?, ?, '', '', ?, ?)""",
                    (
                        pub_uid,
                        self.identity.household_id,
                        week_key,
                        bundle["week_start"],
                        bundle["week_end"],
                        rev,
                        bundle["low_stock_alert"],
                        bundle["low_stock_reason"],
                        bundle["plan_json"],
                        bundle["created_at"],
                        now_iso,
                    ),
                )
                conn.execute("DELETE FROM meal_plan_items WHERE plan_id = ?", (pub_uid,))
                for it in bundle["items"]:
                    conn.execute(
                        """INSERT INTO meal_plan_items(
                           plan_id, meal_date, weekday_key, meal_type, diners_json, spec,
                           dishes_json, elder_kid_tip, audio_path, image_path)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '')""",
                        (
                            pub_uid,
                            it["meal_date"],
                            it["weekday_key"],
                            it["meal_type"],
                            it["diners_json"],
                            it["spec"],
                            it["dishes_json"],
                            it["elder_kid_tip"],
                        ),
                    )
                self.kitchen._recompute_shopping_list(conn, pub_uid)
                if source_uid != pub_uid:
                    conn.execute("DELETE FROM meal_plans WHERE id = ?", (source_uid,))

                # 同一事务内幂等入队全部重耗时后置任务（确保崩溃重启零丢失）
                self.jobs.enqueue(
                    "kitchen_project",
                    f"kitchen_proj:{pub_uid}:r{rev}",
                    {"plan_id": pub_uid, "revision": rev},
                    conn=conn,
                )
                self.jobs.enqueue(
                    "menu_media",
                    f"menu_media:{pub_uid}:r{rev}",
                    {"plan_id": pub_uid, "revision": rev},
                    conn=conn,
                )
                self.jobs.enqueue(
                    "menu_push",
                    f"menu_push:{pub_uid}:r{rev}",
                    {"plan_id": pub_uid, "revision": rev},
                    conn=conn,
                )
                if self.shopping.buyers:
                    self.jobs.enqueue(
                        "shopping_remind",
                        f"shop_remind:{pub_uid}:r{rev}",
                        {"plan_id": pub_uid, "revision": rev},
                        conn=conn,
                    )
                step_jobs = self.recipe_visuals.enqueue_missing_steps_for_bundle(self.jobs, bundle, conn=conn)

            mobile_url = self.mobile_reachable_elder_url()
            lines = [
                f"🎉 【{week_key} 一周菜单已定稿发布（第 {rev} 版）】",
                f"⚡ 已秒级生效，后台队列正在异步完成：Obsidian 归档、语音视频合成、WxPusher 推送及 {step_jobs} 张菜谱步骤图缓存。",
            ]
            if mobile_url:
                lines.append(f"🔊 老人大字步骤图轮播页：{mobile_url}")
            return "\n".join(lines)

        try:
            assets = await self.media.build_plan_media_assets(
                bundle,
                household_id=self.identity.household_id,
            )
        except Exception as exc:
            log.warning("菜单媒体生成异常，保留文字版 (%s)", type(exc).__name__)
            assets = {"item_assets": {}, "video_rel": "", "video_failed": True,
                      "tts_degraded_count": len(bundle["items"])}

        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self.kitchen.get_plan_bundle(source_uid, conn=conn)
            if not current or current["status"] != "draft" or current["items"] != bundle["items"] or (
                current["revision"] != bundle["revision"] or current["week_end"] < date.today().isoformat()
            ):
                return "草稿已变化或过期，未发布。请核对最新版。"
            problem = self.kitchen.validate_bundle(current)
            if problem:
                return f"无法定稿，{problem}。请核对并重新排菜。"
            conn.execute(
                """INSERT OR REPLACE INTO meal_plans(
                   id, household_id, week_key, week_start, week_end, status, revision,
                   low_stock_alert, low_stock_reason, plan_json, obsidian_path, video_path, created_at, published_at)
                   VALUES (?, ?, ?, ?, ?, 'published', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    pub_uid,
                    self.identity.household_id,
                    week_key,
                    bundle["week_start"],
                    bundle["week_end"],
                    rev,
                    bundle["low_stock_alert"],
                    bundle["low_stock_reason"],
                    bundle["plan_json"],
                    "",
                    assets["video_rel"],
                    bundle["created_at"],
                    now_iso,
                ),
            )
            conn.execute("DELETE FROM meal_plan_items WHERE plan_id = ?", (pub_uid,))
            for it in bundle["items"]:
                rel_img, rel_aud = assets["item_assets"].get(int(it["id"]), ("", ""))
                conn.execute(
                    """INSERT INTO meal_plan_items(
                       plan_id, meal_date, weekday_key, meal_type, diners_json, spec,
                       dishes_json, elder_kid_tip, audio_path, image_path)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        pub_uid,
                        it["meal_date"],
                        it["weekday_key"],
                        it["meal_type"],
                        it["diners_json"],
                        it["spec"],
                        it["dishes_json"],
                        it["elder_kid_tip"],
                        rel_aud,
                        rel_img,
                    ),
                )
            self.kitchen._recompute_shopping_list(conn, pub_uid)
            if source_uid != pub_uid:
                conn.execute("DELETE FROM meal_plans WHERE id = ?", (source_uid,))

        pub_bundle = self.kitchen.get_plan_bundle(pub_uid)
        if not pub_bundle or pub_bundle["revision"] != bundle["revision"]:
            return "已出现更新的定稿版本，当前版本停止推送。"
        mobile_url = self.mobile_reachable_elder_url()
        display_url = mobile_url or (self.web_server.local_elder_menu_url() if self.web_enabled else "")
        video_http_url = (
            self.web_server.public_or_local_video_url(assets["video_rel"])
            if (self.web_enabled and assets.get("video_rel"))
            else ""
        )
        mobile_video_url = video_http_url if mobile_url else ""

        projection = self._project_published(pub_bundle)
        await asyncio.to_thread(self.deliveries.dispatch, pub_bundle, None, mobile_url)
        if self.shopping.buyers:
            await asyncio.to_thread(self.shopping.remind, date.today(), pub_bundle)
        self.jobs.mark_done_record("menu_publish", f"menu_pub:{pub_uid}:r{rev}", {"plan_id": pub_uid, "revision": rev})

        lines = [
            f"🎉 【{week_key} 一周菜单已定稿发布（第 {pub_bundle.get('revision', 1)} 版）】",
            projection,
        ]
        if mobile_url:
            lines.append(f"🔊 老人超大字有声轮播页（手机可直接打开）：\n{mobile_url}")
        elif display_url:
            lines.append(
                f"🔊 本机预览地址：{display_url}\n"
                "💡 提示：配置 `tailscale funnel --bg --https=8443 8765` 并将 `https://<设备名>.<tailnet>.ts.net:8443` 填入 `public_base_url`，老人手机即可在外网直接点开。"
            )

        if assets.get("tts_degraded_count", 0) > 0:
            lines.append(
                f"ℹ️ 语音提示：{assets['tts_degraded_count']} 顿餐次未生成音频，手机若有本地中文语音可直接朗读，否则显示文字。"
            )

        if assets.get("video_rel") and assets.get("video_abs"):
            vid_mb = Path(assets["video_abs"]).stat().st_size / 1048576.0
            if mobile_video_url:
                lines.append(f"🎬 有声大字菜单短视频（{vid_mb:.1f} MB，点开可保存转发家庭微信群）：\n{mobile_video_url}")
            else:
                lines.append(f"🎬 已在本机合成有声大字菜单短视频（{vid_mb:.1f} MB，已在网页内嵌提供保存按钮）：`{assets['video_abs']}`")
        elif assets.get("video_failed"):
            lines.append("⚠️ 短视频合成未完成（请检查 FFmpeg 或语音环境），大字轮播网页与文字卡片不受影响。")

        lines.append(self.deliveries.report(pub_bundle, None))
        lines.append("通道受理不代表已阅读或收听。明确失败可用 /补发菜单，状态未知请先核实。")
        return "\n".join(lines)

    def _project_published(self, bundle: dict) -> str:
        try:
            md_path = self.projector.project_weekly_menu(
                bundle,
                elder_url=self.elder_url() if self.web_enabled else "",
                video_url=self.web_server.public_or_local_video_url(bundle["video_path"]) if self.web_enabled else "",
            )
            self.projector.project_inventory_snapshot(self.kitchen)
            self.projector.project_schedule_snapshot(self.identity)
            rel = md_path.relative_to(self.projector.vault_root).as_posix()
            with self.db.tx() as conn:
                conn.execute("""UPDATE meal_plans SET obsidian_path=?
                    WHERE id=? AND household_id=? AND revision=? AND status='published'""",
                             (rel, bundle["id"], self.identity.household_id, bundle["revision"]))
            return f"📒 已归档至 Obsidian：`{rel}`"
        except Exception as exc:
            log.warning("菜单投影未完成 (%s)", type(exc).__name__)
            return "菜单已保存在本机，Obsidian 同步未完成。可对该周再次执行 /定稿 修复。"

    def push_daily_meal_card(self, target_date: Optional[date] = None) -> bool:
        """The scheduler supplies its current local day for lookup, content and deduplication."""
        day = target_date or date.today()
        bundle = self.kitchen.get_published_bundle_for_date(day)
        if not bundle:
            return False
        self.deliveries.dispatch(bundle, day, self.mobile_reachable_elder_url())
        rows = self.deliveries.results(bundle, day)
        return bool(rows) and all(status == "accepted" for _, status, _ in rows)

    def push_shopping_reminder(self, target_date: Optional[date] = None) -> bool:
        return self.shopping.remind(target_date or date.today())

    def delivery_report(self, target_date: Optional[date] = None) -> str:
        day = target_date or date.today()
        bundle = self.kitchen.get_published_bundle_for_date(day)
        if not bundle:
            return f"{day} 暂无已定稿菜单。"
        audio = sum(bool(m.get("audio_path")) for m in bundle["items"])
        reports = [self.deliveries.report(bundle, None)]
        if day <= date.today():
            reports.append(self.deliveries.report(bundle, day))
        reports.append(f"全周已生成音频 {audio}/{len(bundle['items'])} 餐。通道受理不代表已阅读或收听。")
        reports.append("状态未知不会自动补发。主题仅有整体结果。")
        return "\n".join(reports)

    def retry_failed_deliveries(self, target_date: Optional[date] = None) -> str:
        day = target_date or date.today()
        bundle = self.kitchen.get_published_bundle_for_date(day)
        if not bundle or day < date.today():
            return "没有可补发的有效菜单。"
        problem = self.kitchen.validate_bundle(bundle)
        if problem:
            return f"暂缓补发，{problem}。请先核对菜单。"
        url = self.mobile_reachable_elder_url()
        attempts = self.deliveries.dispatch(bundle, None, url, retry_only=True)
        if day == date.today():
            attempts += self.deliveries.dispatch(bundle, day, url, retry_only=True)
        return f"本次补发 {attempts} 条。\n" + self.delivery_report(day)
