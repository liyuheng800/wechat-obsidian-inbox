"""
V3.1 家庭消息入口与通用草稿状态机：
- Layer 0 零歧义快路径（/指令、#标签、纯确认/取消、#私密 零外发硬防线）
- Layer 1 在线主力 Parallel Tool Calling（含草稿态 patch_draft / cancel_draft）
- 通用原子草稿修订引擎（彻底删除“鸡蛋/单送人”特例硬编码，支持任意食材剔除/改量/改金额/不改金额纯剔除）
- 本地确定性裁决闸门（uncertain 与问句强制不提交）+ 僵尸单自动作废
- 多成人共入口（admin 我 + co_admin 妻子共享家庭协作，个人私账与个人 Obsidian 严格隔离）
"""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ai_gateway import AdaptiveAIRouter, request_scope
from domains.family_identity import Actor, FamilyIdentity, digest
from domains.family_intent import FamilyIntent, is_strict_private_note
from domains.family_store import FamilyStore
from domains.identity import IdentityService
from domains.ledger import LEDGER_KINDS, MONEY_TYPES, LedgerService
from domains.ledger_parse import transaction_summary
from domains.study_tasks import StudyTasksService
from knowledge.cn_parser import parse_inventory_items, parse_money_cents
from knowledge.ingredients import default_storage_zone, is_known_food, normalize_ingredient_name
from storage import Database

_DENIED = "这个账号没有相应的家庭权限。"
_APPROVE = {"确定", "确认", "是", "好", "好的", "是的", "对", "都确认", "都对", "可以", "照办", "全部确认"}
_CANCEL = {"算了", "取消", "取消确认", "都不要", "别记了", "不要了", "不对"}
_PART = {"只记账", "只入库", "只记流水", "只记学习", "只记第一笔", "只存日记", "只留日记"}
_FAMILY_COMMAND = re.compile(r"^/(?:学习|作业|记账|查账|流水|家庭账|记事|日记|改账|撤账|退款|共享账|取消共享)(?:\s|$)")
_MONITOR = re.compile(r"^/?(使用统计|AI用量|运行告警|外发记录|AI状态)(?:\s*(?:最近)?(\d{1,3})天?)?$", re.I)
_MENU = {
    "今天吃什么": "/今日菜单", "今天吃啥": "/今日菜单", "今天的菜单": "/今日菜单",
    "家里还缺什么": "/采购单", "需要买什么": "/采购单", "还要买什么": "/采购单",
    "还有什么没买": "/待买", "待买清单": "/待买", "菜单推送状态": "/推送状态",
    "家里还有什么菜": "/库存", "冰箱还有什么": "/库存", "冰箱里有什么": "/库存",
    "冰箱有什么": "/库存", "冰箱里还有什么": "/库存", "看看库存": "/库存",
    "库存": "/库存", "看库存": "/库存", "查库存": "/库存", "查看库存": "/库存",
    "库存还有什么": "/库存", "这周吃什么": "/菜单 本周",
}
_WEEK_VIEW = re.compile(r"(?:查一下|查看|看一下|看看)?(?:(下周|本周|这周)的?)?(菜单|采购单|备货单)(?:第?([1-9]\d?|[一二三四五六七八九])页)?")
# 通用修订触发特征（彻底删除“鸡蛋/单送人”硬编码，匹配任意食材的送人/不入库/去掉/改价/照办）
_FOLLOWUP_CUE = re.compile(
    r"其[他它余]照办|照办|不入库|送人了?|不要入库|去掉|删掉|改成|改为|实际是|应该是|"
    r"^(?:改|刚才是|[零一二三四五六七八九十百两\d]+(?:\.\d+)?(?:[块元毛角]|$))"
)
_NEG_OR_QUOTE = re.compile(r"不是|别改|不要改|不改|他说|她说|据说|听说|别入库")


@dataclass
class Incoming:
    text: str = ""
    origin: str = ""
    files: list[Path] = field(default_factory=list)
    ocr: str = ""
    frames: list[Path] = field(default_factory=list)
    media: bool = False
    legacy: bool = False
    uncertain: bool = False
    pending_intent: str = ""


class FamilyAssistant:
    def __init__(self, cfg, hub=None):
        self.hub, self.cfg = hub, cfg
        self.db = hub.db if hub else Database(cfg.data_dir, vault_dir=cfg.vault)
        profiles = hub.identity if hub else IdentityService(self.db, cfg.household, cfg.members)
        self.profiles = profiles
        hid = profiles.household_id
        self.ai = hub.ai if hub else AdaptiveAIRouter(self.db, cfg.ai)
        self.identity = FamilyIdentity(self.db, hid, cfg.channel, cfg.family_assistant)
        if self.hub:
            self.hub.owner_member_id = self.identity.owner_id
        self.store = FamilyStore(self.db, self.identity)
        self.ledger = LedgerService(self.db, hid)
        self.study = StudyTasksService(self.db, hid)
        self.intent = FamilyIntent(hub, self.ai, self.ledger, self.study, cfg.family_assistant)
        if self.hub and hasattr(self.hub, "web_server"):
            self.hub.web_server.family_store = self.store
            self.hub.web_server.ledger = self.ledger
            self.hub.web_server.study = self.study
            self.hub.web_server.draft_executor = self._execute_pwa_draft
        self._locks: Dict[str, asyncio.Lock] = {}
        self._listed: Dict[str, tuple] = {}

    def _execute_pwa_draft(self, draft: dict, approver_member_id: str) -> str:
        """PWA 首页点击“确认写入”时，复用与微信端同一套原子提交逻辑。"""
        actions = json.loads(draft.get("actions") or "[]")
        if not actions:
            raise ValueError("草稿动作列表为空")
        member_id = str(draft.get("member") or approver_member_id)
        approver_role = "admin" if approver_member_id == self.identity.owner_id else "co_admin"
        # 单独路由 publish_menu 草稿：仅 admin 可确认发布，并执行版本校验后的发布流
        if len(actions) == 1 and actions[0].get("kind") == "publish_menu":
            if approver_role != "admin":
                raise PermissionError("仅家庭管理员可确认定稿并发布菜单。")
            if not self.hub:
                raise ValueError("厨房模块未启用")
            act = actions[0]
            bundle = self.hub.kitchen.get_plan_bundle(week_hint=str(act.get("week") or ""))
            if not bundle or bundle["status"] != "draft" or self._menu_version(bundle) != act.get("version"):
                raise ValueError("菜单草稿或家庭排班已变化，请刷新确认最新版后再定稿。")
            actor = Actor(
                household=self.identity.hid,
                member=member_id,
                channel=self.identity.channel,
                account=str(draft.get("account") or member_id),
                owner=(member_id == self.identity.owner_id),
                role="admin",
            )
            now = datetime.now()
            pwa_source = f"pwa_pub:{draft['source']}:{int(now.timestamp())}"
            self.store.receive(actor, pwa_source, "pwa", now)
            with self.store.write(actor) as conn:
                self.store.consume(conn, actor, draft, now)
                self.store.status(conn, pwa_source, "followup", trace=draft["request_id"])
                self.store.status(conn, draft["source"], "legacy_done")
            return asyncio.run(self.hub.publish_and_deliver_latest_plan(week_hint=str(act.get("week") or ""), async_mode=True))

        actor = Actor(
            household=self.identity.hid,
            member=member_id,
            channel=self.identity.channel,
            account=str(draft.get("account") or member_id),
            owner=(member_id == self.identity.owner_id),
            role="admin" if member_id == self.identity.owner_id else "co_admin",
        )
        now = datetime.now()
        pwa_source = f"pwa_approve:{draft['source']}:{int(now.timestamp())}"
        self.store.receive(actor, pwa_source, "pwa", now)
        return self._commit(actor, pwa_source, actions, now, draft=draft)

    async def dispatch(self, uid, owner, instance, mid, modality, now, load, legacy, reply, *, bound_member_id: str = ""):
        actor = self.identity.resolve(uid, owner, instance, bound_member_id=bound_member_id)
        if not actor or not mid:
            self.store.audit("unbound" if not actor else "missing_id")
            if actor:
                await reply("缺少消息编号，未执行，请重新发送。")
            return
        async with self._locks.setdefault(actor.account, asyncio.Lock()):
            source = actor.message_id(str(mid))
            row = self.store.receive(actor, source, modality, now)
            if row["status"] != "received":
                return
            received = datetime.fromisoformat(row["received"])
            with request_scope(row["request_id"]), tempfile.TemporaryDirectory(dir=self.db.data_dir) as tmp:
                try:
                    msg = await load(Path(tmp))
                    if msg.origin:
                        self.store.update_voice(source, msg.origin)
                    result = await self._route(
                        actor, source, row["request_id"], received, now, msg, legacy, progress_reply=reply
                    )
                except PermissionError:
                    self.store.audit("denied", row["request_id"])
                    with self.db.tx() as conn:
                        conn.execute("UPDATE family_receipts SET status='denied' WHERE source=? AND status='received'", (source,))
                    result = _DENIED
                except Exception as exc:
                    self.store.audit("processing_" + type(exc).__name__, row["request_id"])
                    with self.db.tx() as conn:
                        conn.execute("UPDATE family_receipts SET status='failed' WHERE source=? AND status='received'", (source,))
                    result = "处理没有正常结束，请先核对记录再重发。"
            if result:
                try:
                    ok = await reply(result)
                except Exception:
                    ok = False
                self.store.delivery(source, "unknown" if ok is False else "submitted")

    def _retain(self, source: str, files: List[Path]):
        folder = self.db.data_dir / "unprocessed"
        if folder.is_symlink():
            raise ValueError("无效暂存路径")
        folder.mkdir(mode=0o700, exist_ok=True)
        for idx, path in enumerate(files):
            if path.is_file():
                dest = folder / f"{source}-{idx}{path.suffix}"
                path.chmod(0o600)
                path.replace(dest)

    async def _route(
        self,
        actor: Actor,
        source: str,
        trace: str,
        received: datetime,
        now: datetime,
        msg: Incoming,
        legacy,
        *,
        progress_reply=None,
    ):
        text = msg.text.strip().replace("／", "/")
        simple = text.rstrip("。！？!? ").strip()

        def finish(answer, state="read"):
            self.store.mark(actor, source, state)
            return answer

        async def original(command=None):
            first = (command or text).lstrip("/").split(maxsplit=1)
            kitchen = bool(
                self.hub and ((first and self.hub.is_kitchen_command(first[0].lower()))
                              or re.match(r"^(?:食材|库存|加菜)[：:]", text))
            )
            # 家庭厨房协作命令向 admin + co_admin 开放；个人 Obsidian 笔记严格仅限 admin(owner)
            if kitchen:
                if not actor.can_collaborate_family:
                    self.store.audit("legacy_denied", trace)
                    return finish(_DENIED, "denied")
            elif not actor.owner:
                self.store.audit("legacy_denied", trace)
                return finish(_DENIED, "denied")

            self.store.features(source, ["厨房" if kitchen else "知识库"])
            self.store.mark(actor, source, "legacy_started")
            # 厨房命令直接透传经 family_assistant.bindings 验权后的 actor，避免再查 members.weixin_uid 失配
            if kitchen and self.hub:
                effective_cmd = command or text
                cmd_word = first[0].lower() if first else ""
                # 生成菜单/换菜如走 AI（非秒出模板）先秒回进度提示，消除干等无反馈
                template_only = bool((getattr(self.ai, "policy", {}) or {}).get("template_weekly_menu") is True)
                if progress_reply and cmd_word in ("生成菜单", "排菜单", "排菜", "换菜", "替换菜") and not template_only:
                    try:
                        await progress_reply("⏳ 正在结合冰箱库存和排班生成菜单，请稍候…")
                    except Exception:
                        pass
                result = await self.hub.handle_text_command(
                    actor.account,
                    effective_cmd,
                    voice=bool(msg.origin) and not effective_cmd.lstrip().startswith("/"),
                    bot_owner_uid=actor.account if actor.owner else "",
                    verified_member_id=actor.member,
                    verified_role=actor.role,
                )
            else:
                result = await legacy(msg, command)
            with self.store.write(actor) as conn:
                self.store.status(conn, source, "legacy_done")

            query_stock = len(first) == 1 and first[0] in {"库存", "冰箱", "inventory"}
            if isinstance(result, str) and first and (query_stock or first[0] in {
                    "生成菜单", "菜单", "采购单", "备货单", "备货", "买菜", "待买"}):
                drafts = [json.loads(row["actions"]) for row in self.store.pending(actor, now)]
                changes = [a for actions in drafts for a in actions if a["kind"] in ("inventory", "shopping")]
                if changes and query_stock:
                    details = []
                    for change in changes:
                        mode = "盘点" if change.get("snapshot") else "新增"
                        items = "、".join(f"{i['name']}{i['quantity']:g}{i['unit']}" for i in change["items"])
                        details.append(f"{mode} {items}")
                    single = len(drafts) == 1 and len(drafts[0]) == 1
                    hint = "核对后说“确认”或“取消”。" if single else "请说“查看待确认”核对完整内容。"
                    result += "\n库存变更未确认\n" + "\n".join(details) + "\n" + hint
                elif changes:
                    result = "还有库存变更未确认，本次只使用已确认的库存。可说“查看待确认”。\n" + result
            return result

        # ── Layer 0 隐私硬防线（#私密 / 身份证 / 银行卡 / 明文密码 -> 0 字节外发，直存本地 Obsidian）──
        if not msg.media and is_strict_private_note(text):
            self.store.audit("privacy_local_only", trace)
            if actor.owner:
                return await original()
            return finish("🔒 检测到私密信息，已拦截外发且未写入共享库。")

        if msg.media and msg.legacy and msg.text and actor.owner and any(
                tag and tag.lower() in text.lower() for r in self.cfg.routes for tag in r["tags"]):
            return await original()

        if msg.origin == "failed":
            self._retain(source, msg.files)
            status = "原音已暂存本机。" if msg.files else "未取得原音。"
            return finish(status + "没能听清，请再说一次。", "failed")

        if not msg.media:
            # Layer 0：打开 PWA 专属入口（支持 `/打开app` 及管理员委托 `/打开app 奶奶|帮手`）
            m_open_app = re.match(r"^(?:/打开app|打开app|/pwa|/app)(?:\s+(.*))?$", simple, re.I)
            if m_open_app:
                if self.hub and hasattr(self.hub, "issue_magic_ticket_link"):
                    try:
                        link = self.hub.issue_magic_ticket_link(actor.member, actor.role, target_hint=(m_open_app.group(1) or "").strip())
                    except PermissionError as exc:
                        return finish(f"⛔ {exc}", "denied")
                    return finish(f"🔐 您的家庭助手 PWA 专属入口（一次性 60 秒有效）：\n{link}")
                return finish("家庭助手 Web 服务未启用。")

            if msg.uncertain and (simple in _APPROVE | _CANCEL | _PART or re.search("定稿|确认|取消|照办", simple)):
                return finish("这段语音未听清，请再确认一次。", "clarify")

            if answer := await self._followup(
                actor, source, simple, now,
                voice=bool(msg.origin),
                question=text.endswith(("?", "？")) or simple.endswith("吗"),
                uncertain=bool(msg.uncertain),
            ):
                return answer

            stats_phrase = {
                "最近七天我用了几次": "使用统计7天", "我今天用了几次": "使用统计",
                "今天用了多少token": "AI用量", "最近七天用了多少token": "AI用量7天",
                "模型调用情况": "AI用量", "今天有异常吗": "运行告警",
                "今天有哪些外部调用": "外发记录",
            }.get(simple.lower().replace(" ", ""), simple)
            if match := _MONITOR.fullmatch(stats_phrase):
                cmd = match[1].lower()
                days = max(1, min(int(match[2] or 1), 366))
                if cmd == "使用统计":
                    result = self.store.report(actor, now, days)
                elif not actor.owner:
                    return finish(_DENIED, "denied")
                elif cmd == "ai用量":
                    result = self.ai.format_usage_report(days)
                elif cmd == "外发记录":
                    result = self.store.external_report(actor, now, days)
                elif cmd == "运行告警":
                    result = "\n".join(self.ai.get_abnormal_alerts_for_report()) or "暂无模型告警。"
                    result += "\n" + self.store.report(actor, now, days)
                else:
                    result = self.ai.format_status_report()
                return finish(result, "stats")

            if text.startswith("/") and _FAMILY_COMMAND.match(text):
                msg.legacy = False
            if msg.legacy or (text.startswith("/") and not _FAMILY_COMMAND.match(text)):
                return await original()
            if not text:
                return finish("未收到有效内容。")

            cmd = _MENU.get(simple)
            if view := _WEEK_VIEW.fullmatch(simple):
                page = view[3]
                if page and not page.isdigit():
                    page = str("一二三四五六七八九".index(page) + 1)
                cmd = " ".join(t for t in ("/" + view[2], view[1], page) if t)
            if plan := re.fullmatch(
                r"(?:请|帮我|麻烦|给我|请帮我)?(?:安排|生成|排|做|规划|制定)(?:一份|个|一下)?(下周|这周|本周|一周|下星期)?(?:的)?(?:菜单|食谱|三餐)",
                simple,
            ):
                cmd = "/生成菜单 " + ("下周" if (plan[1] or "").startswith("下") else "本周")
            if self.hub and re.fullmatch(
                r"(?:(?:确认|发布|定稿)(?:本周|这周|下周)?(?:的)?菜单|(?:本周|这周|下周)?(?:的)?菜单定稿|定稿)",
                simple,
            ):
                if actor.role != "admin":
                    self.store.audit("publish_denied", trace)
                    return finish("⛔ 权限不足：定稿发布菜单仅限家庭管理员执行。", "denied")
                week = "下周" if "下周" in simple else "本周" if "周" in simple else ""
                bundle = self.hub.kitchen.get_plan_bundle(week_hint=week)
                if not bundle or bundle["status"] != "draft":
                    return finish("请先生成要定稿的菜单草稿。")
                action = dict(
                    kind="publish_menu",
                    week=week,
                    version=self._menu_version(bundle),
                    summary=f"定稿 {bundle['week_start']} 至 {bundle['week_end']} 的菜单，共 {len(bundle['items'])} 餐，按配置通知家人和采购人。",
                )
                self.store.features(source, ["厨房"])
                self.store.draft(actor, source, [action], now)
                return self._summary(trace, [action])
            if cmd:
                if not self.hub:
                    return finish("厨房模块未启用。")
                return await original(cmd)
            if simple in ("家庭今天", "今天家里还有什么事", "今天家里有什么事") and actor.can_collaborate_family:
                self.store.features(source, ["学习", "厨房"] if self.hub else ["学习"])
                return finish(self._today(actor, now))

        # ── Layer 1 / Layer 2 意图解析 ──
        actions = await self.intent.parse(
            actor, text, received,
            media=msg.media, ocr=msg.ocr, frames=msg.frames,
            uncertain=bool(msg.uncertain),
            pending_intent=msg.pending_intent,
        )
        if actions:
            self.store.features(
                source,
                {
                    "流水" if a["kind"] in LEDGER_KINDS else
                    "学习" if a["kind"].startswith("study_") else
                    "知识库" if a["kind"] == "attachment_note" else "厨房"
                    for a in actions
                },
            )
        questions = [a["summary"] for a in actions if a["kind"].endswith("_clarify")]
        if questions:
            if msg.media:
                self._retain(source, msg.files)
            return finish("暂未写入。" + " ".join(questions), "clarify")
        if len(actions) == 1 and actions[0]["kind"] == "attachment_note" and actor.owner:
            return await original()
        if not actions:
            if msg.media:
                self._retain(source, msg.files)
                return finish("材料已暂存本机，未能安全识别。请用语音补充要记录的内容。", "clarify")
            return await original()

        if len(actions) > 1 or any(a.get("needs_confirmation") for a in actions) or msg.uncertain:
            for action in actions:
                action["needs_confirmation"] = True
            self.store.draft(actor, source, actions, now)
            return self._summary(trace, actions)
        return self._commit(actor, source, actions, now)

    def _today(self, actor: Actor, now: datetime) -> str:
        lines = ["今天家里"]
        if self.hub:
            kitchen = self.hub.kitchen
            lines.append(kitchen.format_today_menu(now.date()))
            bundle = kitchen.get_published_bundle_for_date(now.date())
            if bundle and bundle.get("shopping"):
                lines.append(kitchen.format_shopping_list(bundle["shopping"], week_start=bundle["week_start"]))
        lines.append(self.study.format_day_list(now.date().isoformat()))
        return "\n".join(lines)

    @staticmethod
    def _summary(trace: str, actions: List[Dict[str, Any]]) -> str:
        if any(a["kind"].endswith("_clarify") for a in actions):
            return "待补充 " + trace[:6] + " " + actions[0]["summary"]
        if actions and actions[0]["kind"] == "publish_menu":
            return f"待确认 {trace[:6]}（15 分钟内有效）\n" + actions[0]["summary"] + "请说“确认定稿”或“取消”。"
        hint = "可直接说“确认”或“取消”。"
        if any(a["kind"] in MONEY_TYPES and a["kind"] != "ledger_refund" for a in actions):
            hint = "可直接说“确认”“取消”或更正金额。"
        return (
            "待确认 " + trace[:6] + "（15 分钟内有效）\n"
            + "\n".join(f"{n}. {a['summary']}" for n, a in enumerate(actions, 1))
            + "\n" + hint
        )

    def _menu_version(self, bundle: dict) -> str:
        return digest(
            json.dumps(bundle, ensure_ascii=False, sort_keys=True),
            str(self.profiles.get_schedule_version()),
        )

    async def _publish(self, actor: Actor, source: str, draft: dict, action: dict, now: datetime) -> str:
        if actor.role != "admin" or not self.hub:
            raise PermissionError("定稿发布仅限家庭管理员执行。")
        async with self.hub._get_write_lock():
            bundle = self.hub.kitchen.get_plan_bundle(week_hint=action["week"])
            valid = bundle and bundle["status"] == "draft" and self._menu_version(bundle) == action["version"]
            with self.store.write(actor) as conn:
                self.store.require_received(conn, actor, source)
                self.store.consume(conn, actor, draft, now)
                self.store.status(conn, source, "followup", trace=draft["request_id"])
                self.store.status(conn, draft["source"], "legacy_started" if valid else "expired")
            if not valid:
                return "草稿或家庭排班已变，请查看最新菜单再定稿。"
            result = await self.hub._publish_and_deliver_locked(week_hint=action["week"])
            with self.store.write(actor) as conn:
                self.store.status(conn, draft["source"], "legacy_done")
            return result

    # ───────────────────────── 通用原子草稿修订引擎（零特例硬编码） ─────────────────────────

    def apply_draft_patch_ops(
        self,
        actions: List[Dict[str, Any]],
        ops: List[Dict[str, Any]],
    ) -> Tuple[Optional[List[Dict[str, Any]]], List[str]]:
        """
        对草稿动作列表应用封闭原子操作集：
        - set_amount: 修改唯一消费金额（整数分）
        - remove_inventory_item: 按名称移除任意食材（支持多食材仅剔除目标项；该动作下食材全被剔除时移除整个入库动作）
        - set_inventory_item: 修改任意食材数量和单位
        - drop_action: 按类型移除动作（如 inventory / study_add / attendance）
        返回 (修订后 actions 或 None 表示失败, 被移除食材名列表)。
        """
        revised = [json.loads(json.dumps(a, ensure_ascii=False)) for a in actions]
        omitted_names: List[str] = []

        for op_obj in ops:
            op = str(op_obj.get("op") or "")
            if op == "set_amount":
                raw_amt = op_obj.get("amount")
                if raw_amt is None or isinstance(raw_amt, bool):
                    return None, []
                try:
                    cents = parse_money_cents(str(raw_amt))
                except ValueError:
                    return None, []
                money_idxs = [i for i, a in enumerate(revised) if a["kind"] in MONEY_TYPES and a["kind"] != "ledger_refund"]
                if len(money_idxs) != 1:
                    return None, []
                target = revised[money_idxs[0]]
                target["amount_cents"] = cents
                target["needs_confirmation"] = True
                target["summary"] = transaction_summary(target)

            elif op == "remove_inventory_item":
                target_raw = str(op_obj.get("item_name") or "").strip()
                inv_actions = [a for a in revised if a["kind"] == "inventory" and not a.get("snapshot")]
                if not inv_actions:
                    return None, []
                if not target_raw:
                    # 仅当待入库食材全局唯一时才允许省略名称（如“不入库”）
                    all_items = [it for a in inv_actions for it in a.get("items", [])]
                    if len(all_items) != 1:
                        return None, []
                    target_std = normalize_ingredient_name(all_items[0]["name"])
                else:
                    target_std = normalize_ingredient_name(target_raw)

                matched_any = False
                new_revised = []
                for a in revised:
                    if a["kind"] != "inventory" or a.get("snapshot"):
                        new_revised.append(a)
                        continue
                    kept = []
                    for it in a.get("items", []):
                        it_std = normalize_ingredient_name(it["name"])
                        if it_std == target_std or (target_raw and target_raw in it["name"]):
                            matched_any = True
                            omitted_names.append(it["name"])
                        else:
                            kept.append(it)
                    if kept:
                        a["items"] = kept
                        a["summary"] = self.intent.inventory(kept, False)["summary"]
                        new_revised.append(a)
                if not matched_any:
                    return None, []
                revised = new_revised

            elif op == "set_inventory_item":
                item_name = normalize_ingredient_name(str(op_obj.get("item_name") or ""))
                qv = op_obj.get("quantity")
                unit = str(op_obj.get("unit") or "").strip()
                if not item_name or not unit or not isinstance(qv, (int, float)) or qv <= 0:
                    return None, []
                updated_one = False
                for a in revised:
                    if a["kind"] != "inventory":
                        continue
                    for it in a.get("items", []):
                        if normalize_ingredient_name(it["name"]) == item_name:
                            it["quantity"] = float(qv)
                            it["unit"] = unit
                            updated_one = True
                    if updated_one:
                        a["summary"] = self.intent.inventory(a["items"], bool(a.get("snapshot")))["summary"]
                        break
                if not updated_one:
                    return None, []

            elif op == "drop_action":
                ak = str(op_obj.get("action_kind") or "")
                before = len(revised)
                revised = [a for a in revised if a["kind"] != ak]
                if len(revised) == before:
                    return None, []
            else:
                return None, []

        if not revised:
            return None, []
        return revised, omitted_names

    def _parse_local_patch_ops(self, text: str, actions: List[Dict[str, Any]]) -> Tuple[Optional[List[Dict[str, Any]]], bool]:
        """
        离线/本地通用草稿修订解析（彻底无“鸡蛋/单送人”硬编码！）：
        动态匹配当前草稿中的任意食材名，支持：
        - 纯改金额：“18.5”、“18块5”、“改成18.5”
        - 纯剔除任意食材（不改金额）：“黄瓜送人了”、“黄瓜送人了，其他照办”、“豆腐不入库”、“不入库”
        - 组合修订：“18块5，黄瓜送人了，其他照办”、“18.5，豆腐不入库”
        - 修改任意食材数量：“西红柿改成两个半”、“鸡蛋改成6个”
        """
        compact = re.sub(r"\s+", "", text)
        if _NEG_OR_QUOTE.search(compact):
            return None, False

        commit = bool(re.search(r"其[他它余]照办|照办$", compact))
        body = re.sub(r"[，,。；;、]?(?:其[他它余]照办|照办)$", "", compact).strip("，,。；;、")
        if not body:
            return None, False

        ops: List[Dict[str, Any]] = []
        # 收集当前草稿内所有待入库食材（按长度降序匹配，支持全名与别名）
        inv_items = [
            it for a in actions if a["kind"] == "inventory" for it in a.get("items", [])
        ]
        inv_names = sorted(
            {it["name"] for it in inv_items} | {normalize_ingredient_name(it["name"]) for it in inv_items},
            key=len,
            reverse=True,
        )

        # 拆分修订片段（按逗号/分号/顿号，也支持“18块5黄瓜送人了”无标点连写）
        segments = [s.strip() for s in re.split(r"[，,。；;、]+", body) if s.strip()]
        expanded_segs: List[str] = []
        for seg in segments:
            # 若片段本身直接以草稿中某个食材名开头（如 “五花肉送人了” / “三文鱼不入库”），严禁把食材首字误切为金额！
            if any(seg.startswith(nm) for nm in inv_names):
                expanded_segs.append(seg)
                continue
            # 检测“金额 + 任意食材送人/不入库”无标点连写（如 “18块5黄瓜送人了” / “18.5豆腐不入库”）
            m_combo = re.match(
                r"^((?:改成|改为|改|实际是|应该是|刚才是)?(?:[零一二两三四五六七八九十百千万\d]+(?:[.点][零一二三四五六七八九\d]{1,2})?[元块圆][零一二三四五六七八九\d]?(?:[毛角]?[零一二三四五六七八九\d]?分?)?|\d+(?:\.\d{1,2})?))(.+?(?:送人了?|不入库|不要了?|去掉|删掉))$",
                seg,
            )
            if m_combo and m_combo.group(1) and m_combo.group(2):
                expanded_segs.extend([m_combo.group(1), m_combo.group(2)])
            else:
                expanded_segs.append(seg)

        for seg in expanded_segs:
            # A. 修改食材数量：“西红柿改成两个半” / “鲜虾改为10只”
            m_qty = re.fullmatch(r"(.{1,10}?)(?:改成|改为|实际是|应该是)(.+)", seg)
            if m_qty and inv_items:
                cand_food = normalize_ingredient_name(m_qty.group(1))
                if any(normalize_ingredient_name(it["name"]) == cand_food for it in inv_items):
                    parsed_it = parse_inventory_items(m_qty.group(1) + m_qty.group(2))
                    if parsed_it and len(parsed_it) == 1 and normalize_ingredient_name(parsed_it[0]["name"]) == cand_food:
                        ops.append({
                            "op": "set_inventory_item",
                            "item_name": cand_food,
                            "quantity": parsed_it[0]["quantity"],
                            "unit": parsed_it[0]["unit"],
                        })
                        continue
                    return None, False

            # B. 移除食材：“黄瓜送人了” / “豆腐不入库” / “不入库” / “去掉排骨”
            m_rm = re.fullmatch(r"(.*?)(?:送人了?|不入库|不要入库|不用入库)", seg)
            if m_rm:
                target = m_rm.group(1).strip()
                if not target:
                    ops.append({"op": "remove_inventory_item", "item_name": ""})
                    continue
                # 优先精确匹配当前草稿里的食材名（支持任意食材如黄瓜/豆腐/五花肉/小葱/鸡蛋）
                matched_food = next(
                    (nm for nm in inv_names if nm == target or normalize_ingredient_name(target) == normalize_ingredient_name(nm) or (len(target) >= 1 and target in nm)),
                    None,
                )
                if matched_food:
                    ops.append({"op": "remove_inventory_item", "item_name": matched_food})
                    continue
                return None, False

            m_rm2 = re.fullmatch(r"(?:去掉|删掉|删除|不要)(.+)", seg)
            if m_rm2:
                target = m_rm2.group(1).strip()
                matched_food = next(
                    (nm for nm in inv_names if nm == target or normalize_ingredient_name(target) == normalize_ingredient_name(nm)),
                    None,
                )
                if matched_food:
                    ops.append({"op": "remove_inventory_item", "item_name": matched_food})
                    continue
                return None, False

            # C. 修改金额：“18.5” / “18块5” / “改成20元” / “买菜改成18.5”
            m_amt = re.fullmatch(r"(?:(?:买菜|打车|外食|购物|交通|教育|医疗|居家|娱乐|金额)?(?:改成|改为|改|实际是|应该是|刚才是|是))?(.+)", seg)
            if m_amt:
                try:
                    cents = parse_money_cents(m_amt.group(1))
                    ops.append({"op": "set_amount", "amount": cents / 100.0})
                    continue
                except ValueError:
                    return None, False
            return None, False

        return (ops if ops else None), commit

    async def _followup(
        self,
        actor: Actor,
        source: str,
        text: str,
        now: datetime,
        *,
        voice: bool = False,
        question: bool = False,
        uncertain: bool = False,
    ) -> Optional[str]:
        code = re.fullmatch(r"(.+?)\s*#?([0-9a-fA-F]{6})", text)
        cmd = (code[1] if code else text).lstrip("/").strip()
        ordinal = re.fullmatch(r"(确认定稿|确认|取消|只记账|只入库)第([一二三四五1-5])(?:个|项|条|张|份)", cmd)
        if ordinal:
            cmd = ordinal[1]
        compact = re.sub(r"\s+", "", cmd)
        rows = self.store.pending(actor, now)

        # 判断是否属于待确认后续操作
        is_known_cmd = cmd in _APPROVE | _CANCEL | _PART | {"待确认", "查看待确认", "确认定稿"} or bool(ordinal)
        is_edit_like = bool(_FOLLOWUP_CUE.search(compact))
        if not is_known_cmd and not (rows and is_edit_like):
            # 若开启了远程工具且当前有唯一草稿，允许走 Layer 1 让模型判断是否在修订草稿
            if rows and len(rows) == 1 and self.intent._remote_enabled() and not is_strict_private_note(text):
                if re.search(r"送人|不入库|改|错|少|多|照办|去掉|删", compact):
                    is_edit_like = True
            if not is_edit_like:
                return None

        if not rows and cmd not in _APPROVE | _PART | {"待确认", "查看待确认", "确认定稿"} and not ordinal and not re.search(r"其[他它余]照办", compact):
            return None

        order = tuple(r["source"] for r in rows[:5])
        if ordinal and self._listed.get(actor.account) != order:
            self.store.mark(actor, source, "followup")
            return "列表已变化或尚未查看，请先说“查看待确认”，再按顺序确认。"
        if ordinal:
            pos = "一二三四五".find(ordinal[2]) if not ordinal[2].isdigit() else int(ordinal[2]) - 1
            rows = rows[pos:pos + 1]
        if code:
            rows = [r for r in rows if r["request_id"].startswith(code[2].lower())]

        if len(rows) != 1 or "待确认" in cmd:
            self.store.mark(actor, source, "followup")
            if not rows:
                return "没有符合的待确认事项，可能已处理或过期。"
            self._listed[actor.account] = order
            return "按最新在前，可说“确认第一条”或“取消第二条”，也可以回复编号。\n" + "\n".join(
                f"第{i}条 " + self._summary(r["request_id"], json.loads(r["actions"]))
                for i, r in enumerate(rows[:5], 1)
            )

        draft = rows[0]
        actions = json.loads(draft["actions"])

        # 防误触硬闸门：uncertain 或问句强制保留原单不提交
        if uncertain:
            self.store.mark(actor, source, "clarify")
            return "这段语音未听清，原确认单已保留，尚未执行。\n" + self._summary(draft["request_id"], actions)
        if question:
            self.store.mark(actor, source, "followup")
            return "原确认单已保留，尚未执行。\n" + self._summary(draft["request_id"], actions)

        if cmd in _CANCEL:
            return self._commit(actor, source, [], now, draft)
        if actions and actions[0]["kind"] == "publish_menu":
            if cmd == "确认定稿":
                return await self._publish(actor, source, draft, actions[0], now)
            self.store.mark(actor, source, "followup")
            return self._summary(draft["request_id"], actions)
        if cmd == "确认定稿":
            self.store.mark(actor, source, "followup")
            return "没有对应的菜单确认单，请先核对菜单。"

        if cmd in _PART:
            chosen = [
                a for a in actions
                if (cmd == "只入库" and a["kind"] in ("inventory", "shopping"))
                or (cmd == "只记学习" and a["kind"].startswith("study_"))
                or (cmd == "只记流水" and a["kind"] in LEDGER_KINDS)
                or (cmd in ("只存日记", "只留日记") and a["kind"] == "event")
                or (cmd in ("只记账", "只记第一笔") and a["kind"] in MONEY_TYPES)
            ]
            if cmd == "只记第一笔":
                chosen = chosen[:1]
            if not chosen:
                self.store.mark(actor, source, "followup")
                return "没有对应的候选，原确认单已保留。"
            return self._commit(actor, source, chosen, now, draft)

        if cmd in _APPROVE:
            return self._commit(actor, source, actions, now, draft)

        # ── 通用修订流：优先本地通用原子解析，未命中且开启远程时由 Layer 1 patch_draft 处理 ──
        ops, should_commit = self._parse_local_patch_ops(cmd, actions)
        if ops is None and self.intent._remote_enabled():
            tool_out = await self.intent.parse_with_tools(
                actor, cmd, now, active_draft=draft, uncertain=uncertain
            )
            if tool_out is not None:
                tkind, tpayload = tool_out
                if tkind == "draft_cancel":
                    return self._commit(actor, source, [], now, draft)
                if tkind == "draft_patch":
                    ops = tpayload.get("ops") or []
                    should_commit = bool(tpayload.get("commit", False))

        if not ops:
            self.store.mark(actor, source, "followup")
            return "没能确定要修改的金额或食材，原确认单已保留。可说“查看待确认”，或取消后分开录入。"

        revised, omitted_list = self.apply_draft_patch_ops(actions, ops)
        if not revised:
            self.store.mark(actor, source, "followup")
            return "修订内容与当前确认单不匹配，原确认单已保留。可说“查看待确认”。"

        omitted_str = "、".join(omitted_list)
        if not should_commit:
            self.store.revise(actor, source, draft, revised, now)
            return (f"{omitted_str}不入库。\n" if omitted_str else "") + self._summary(draft["request_id"], revised)
        return self._commit(actor, source, revised, now, draft, omitted=omitted_str)

    def _commit(self, actor: Actor, source: str, actions: List[Dict[str, Any]], now: datetime,
                draft: Optional[dict] = None, *, omitted: str = "") -> str:
        base = draft["source"] if draft else source
        stale_conflict = False
        try:
            with self.store.write(actor) as conn:
                self.store.require_received(conn, actor, source)
                if draft:
                    self.store.consume(conn, actor, draft, now)
                    self.store.status(conn, source, "followup", trace=draft["request_id"])
                versions = conn.execute(
                    "SELECT inventory_ver, schedule_ver FROM households WHERE id=?",
                    (actor.household,),
                ).fetchone()
                for a in actions:
                    if (a["kind"] == "inventory" and a["version"] != versions["inventory_ver"]
                            and a.get("signature") != self.intent.stock_signature(conn, a["items"])):
                        stale_conflict = True
                        raise ValueError("库存已变，请重新盘点。")
                    if a["kind"] == "attendance" and a["version"] != versions["schedule_ver"]:
                        stale_conflict = True
                        raise ValueError("排班已更新，请重新确认用餐人数。")
                replies = [self._apply(conn, actor, a, f"{base}:{i}", now) for i, a in enumerate(actions)]
                count = sum(
                    not a["kind"].endswith("_query") and a["kind"] not in ("study_list", "attendance_note")
                    for a in actions
                )
                self.store.status(conn, base, "done" if actions else "cancelled", count)
        except ValueError as exc:
            # 僵尸单自动作废：遇乐观锁版本冲突时在独立事务中移除陈旧单并标 stale，不再残留卡死
            if draft and stale_conflict:
                try:
                    self.store.mark_stale(actor, draft, now)
                except Exception:
                    pass
                self.store.mark(actor, source, "failed")
                return f"本次未写入。{exc} 陈旧确认单已自动作废，请按最新状态重新发起。"
            self.store.mark(actor, source, "failed")
            return f"本次未写入。{exc}" + (" 原确认单未生效。" if draft else "")

        if not actions:
            return "已取消，未写入。"
        if omitted:
            replies.append(f"{omitted}不入库。")

        # 投影：个人私账仅主人投影到私人库；共享库存和学习清单夫妻任意一方变更均可投影至共享目录
        try:
            if actor.owner and any(a["kind"] in LEDGER_KINDS for a in actions):
                self.ledger.project_pending(actor.member, self.cfg.vault, owner_id=self.identity.owner_id)
            if actor.can_collaborate_family and self.hub and any(a["kind"] in ("inventory", "shopping") for a in actions):
                self.hub.projector.project_inventory_snapshot(self.hub.kitchen)
            if actor.can_collaborate_family and any(a["kind"] in ("study_add", "study_toggle", "study_edit") for a in actions):
                for d_str in sorted({str(a.get("date") or now.date().isoformat()) for a in actions if a["kind"].startswith("study_")}):
                    self.study.project_day_to_obsidian(self.cfg.vault, d_str)
        except Exception:
            self.store.audit("projection_failed", base[:16])
            replies.append("数据已保存，Obsidian 同步待核对。")
        return "\n".join(replies)

    def _apply(self, conn, actor: Actor, action: Dict[str, Any], source: str, now: datetime) -> str:
        kind = action["kind"]
        if kind in LEDGER_KINDS:
            return self.ledger.apply(conn, actor.member, action, source, now)
        if not actor.can_collaborate_family:
            raise PermissionError()
        if kind.startswith("study_"):
            return self.study.apply(conn, actor.member, action, source, now)
        if kind == "shopping":
            return self.hub.shopping.record(conn, actor.member, action, source)
        if kind == "attendance_note":
            return str(action.get("summary") or "")
        if kind == "inventory":
            if not self.hub.kitchen.upsert_inventory_items(action["items"], conn=conn, snapshot=action["snapshot"]):
                raise ValueError("未找到有效食材。")
        elif kind == "attendance":
            att_day = action.get("day") or action.get("date")
            if not att_day:
                raise ValueError("排班日期缺失。")
            conn.execute(
                """INSERT OR REPLACE INTO meal_attendance_overrides
                   (household_id,meal_date,meal_type,diners_json,spec,enabled,note,updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    actor.household,
                    att_day,
                    action["meal"],
                    json.dumps(action["diners"]),
                    action["spec"],
                    int(bool(action["diners"])),
                    f"{actor.member}请假",
                    self.db.now_iso(),
                ),
            )
            self.hub.identity._bump_schedule_version(conn)
        else:
            raise ValueError("未知动作。")
        return "已更新 " + action["summary"]
