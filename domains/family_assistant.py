"""家庭消息入口。解析和投影在事务外，跨模块写入和确认单消费共用一个事务。"""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from ai_gateway import AdaptiveAIRouter, request_scope
from domains.family_identity import FamilyIdentity, digest
from domains.family_intent import FamilyIntent
from domains.family_store import FamilyStore
from domains.identity import IdentityService
from domains.kitchen import normalize_ingredient_name, try_fast_parse_inventory_text
from domains.ledger import LedgerService, LEDGER_KINDS, MONEY_TYPES
from domains.study import StudyService
from storage import Database

_DENIED = "这个账号没有相应的家庭权限。"
_APPROVE = {"确定", "确认", "是", "好", "好的", "是的", "对", "都确认", "都对", "可以", "照办", "全部确认"}
_CANCEL = {"算了", "取消", "取消确认", "都不要", "别记了", "不要了", "不对"}
_PART = {"只记账", "只入库", "只记流水", "只记学习", "只记第一笔", "只存日记", "只留日记"}
_FAMILY_COMMAND = re.compile(r"^/(?:学习|作业|记账|查账|流水|家庭账|记事|日记|改账|撤账|退款|共享账|取消共享)(?:\s|$)")
_MONITOR = re.compile(r"^/?(使用统计|AI用量|运行告警|外发记录|AI状态)(?:\s*(?:最近)?(\d{1,3})天?)?$", re.I)
_MENU = {"今天吃什么": "/今日菜单", "今天吃啥": "/今日菜单", "今天的菜单": "/今日菜单",
         "家里还缺什么": "/采购单", "需要买什么": "/采购单", "还要买什么": "/采购单",
         "还有什么没买": "/待买", "待买清单": "/待买", "菜单推送状态": "/推送状态",
         "家里还有什么菜": "/库存", "冰箱还有什么": "/库存", "冰箱里有什么": "/库存",
         "冰箱有什么": "/库存", "冰箱里还有什么": "/库存", "看看库存": "/库存",
         "库存": "/库存", "看库存": "/库存", "查库存": "/库存", "查看库存": "/库存",
         "库存还有什么": "/库存", "这周吃什么": "/菜单 本周"}
_WEEK_VIEW = re.compile(r"(?:查一下|查看|看一下|看看)?(?:(下周|本周|这周)的?)?(菜单|采购单|备货单)(?:第?([1-9]\d?|[一二三四五六七八九])页)?")
_FOLLOWUP_CUE = re.compile(r"其[他它余]照办|不入库|(?:鸡?蛋|单)送人|^(?:改成|改为|刚才是|实际是|应该是|[零一二三四五六七八九十百两\d.]+[块元])")
# 先拆出完整修订指令，再交给流水解析器核对金额。禁止忽略尾部的否定或未识别操作。
_REVISION = re.compile(
    r"(?P<amount>[^，,。；;、!?！？]+?)"
    r"(?:[，,。；;、]?(?P<omit>(?:鸡?蛋|单)送人了?|(?:鸡?蛋)?不入库))?"
    r"(?:[，,。；;、]?(?P<apply>其[他它余]照办))?")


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
        self.ledger, self.study = LedgerService(self.db, hid), StudyService(self.db, hid)
        self.intent = FamilyIntent(hub, self.ai, self.ledger, self.study, cfg.family_assistant)
        self._locks = {}
        self._listed = {}

    async def dispatch(self, uid, owner, instance, mid, modality, now, load, legacy, reply):
        actor = self.identity.resolve(uid, owner, instance)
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
            # 失败重试仍按首次收件日解释“昨天”“明天”。
            received = datetime.fromisoformat(row["received"])
            with request_scope(row["request_id"]), tempfile.TemporaryDirectory(dir=self.db.data_dir) as tmp:
                try:
                    msg = await load(Path(tmp))
                    if msg.origin:
                        self.store.update_voice(source, msg.origin)
                    result = await self._route(actor, source, row["request_id"], received, now, msg, legacy)
                except PermissionError:
                    self.store.audit("denied", row["request_id"])
                    with self.db.tx() as conn:
                        conn.execute("UPDATE family_receipts SET status='denied' WHERE source=? AND status='received'",
                                     (source,))
                    result = _DENIED
                except Exception as exc:
                    # 错误对象可能包含路径、令牌或请求正文。
                    self.store.audit("processing_" + type(exc).__name__, row["request_id"])
                    with self.db.tx() as conn:
                        conn.execute("UPDATE family_receipts SET status='failed' WHERE source=? AND status='received'",
                                     (source,))
                    result = "处理没有正常结束，请先核对记录再重发。"
            if result:
                try:
                    ok = await reply(result)
                except Exception:
                    ok = False
                self.store.delivery(source, "unknown" if ok is False else "submitted")

    def _retain(self, source, files):
        folder = self.db.data_dir / "unprocessed"
        if folder.is_symlink():
            raise ValueError("无效暂存路径")
        folder.mkdir(mode=0o700, exist_ok=True)
        for idx, path in enumerate(files):
            if path.is_file():
                dest = folder / f"{source}-{idx}{path.suffix}"
                path.chmod(0o600)
                path.replace(dest)

    async def _route(self, actor, source, trace, received, now, msg, legacy):
        text = msg.text.strip().replace("／", "/")
        simple = text.rstrip("。！？!? ").strip()
        def finish(answer, state="read"):
            self.store.mark(actor, source, state)
            return answer

        async def original(command=None):
            if not actor.owner:
                self.store.audit("legacy_denied", trace)
                return finish(_DENIED, "denied")
            first = (command or text).lstrip("/").split(maxsplit=1)
            kitchen = self.hub and ((first and self.hub.is_kitchen_command(first[0].lower()))
                                    or re.match(r"^(?:食材|库存|加菜)[：:]", text))
            self.store.features(source, ["厨房" if kitchen else "知识库"])
            self.store.mark(actor, source, "legacy_started")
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
                    # 混合操作和多张确认单都要先看全单，避免只看到库存就确认其他操作。
                    single = len(drafts) == 1 and len(drafts[0]) == 1
                    hint = "核对后说“确认”或“取消”。" if single else "请说“查看待确认”核对完整内容。"
                    result += "\n库存变更未确认\n" + "\n".join(details) + "\n" + hint
                elif changes:
                    result = "还有库存变更未确认，本次只使用已确认的库存。可说“查看待确认”。\n" + result
            return result

        if msg.media and msg.legacy and msg.text and actor.owner and any(
                tag and tag.lower() in text.lower() for r in self.cfg.routes for tag in r["tags"]):
            return await original()
        if msg.origin == "failed":
            self._retain(source, msg.files)
            status = "原音已暂存本机。" if msg.files else "未取得原音。"
            return finish(status + "没能听清，请再说一次。", "failed")
        if not msg.media:
            if msg.uncertain and (simple in _APPROVE | _CANCEL | _PART or re.search("定稿|确认|取消|照办", simple)):
                return finish("这段语音未听清，请再确认一次。", "clarify")
            if answer := await self._followup(actor, source, simple, now, voice=bool(msg.origin),
                                              question=text.endswith(("?", "？")), uncertain=bool(msg.uncertain)):
                return answer
            stats_phrase = {"最近七天我用了几次": "使用统计7天", "我今天用了几次": "使用统计",
                            "今天用了多少token": "AI用量", "最近七天用了多少token": "AI用量7天",
                            "模型调用情况": "AI用量", "今天有异常吗": "运行告警",
                            "今天有哪些外部调用": "外发记录"}.get(simple.lower().replace(" ", ""), simple)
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
            if plan := re.fullmatch(r"(?:请|帮我|麻烦|给我|请帮我)?(?:安排|生成|排|做|规划|制定)(?:一份|个|一下)?(下周|这周|本周|一周|下星期)?(?:的)?(?:菜单|食谱|三餐)", simple):
                cmd = "/生成菜单 " + ("下周" if (plan[1] or "").startswith("下") else "本周")
            if actor.owner and self.hub and re.fullmatch(
                    r"(?:(?:确认|发布|定稿)(?:本周|这周|下周)?(?:的)?菜单|(?:本周|这周|下周)?(?:的)?菜单定稿|定稿)", simple):
                week = "下周" if "下周" in simple else "本周" if "周" in simple else ""
                bundle = self.hub.kitchen.get_plan_bundle(week_hint=week)
                if not bundle or bundle["status"] != "draft":
                    return finish("请先生成要定稿的菜单草稿。")
                action = dict(kind="publish_menu", week=week, version=self._menu_version(bundle),
                              summary=f"定稿 {bundle['week_start']} 至 {bundle['week_end']} 的菜单，"
                                      f"共 {len(bundle['items'])} 餐，按配置通知家人和采购人。")
                self.store.features(source, ["厨房"])
                self.store.draft(actor, source, [action], now)
                return self._summary(trace, [action])
            if cmd:
                if not self.hub:
                    return finish("厨房模块未启用。")
                return await original(cmd)
            if simple in ("家庭今天", "今天家里还有什么事", "今天家里有什么事") and actor.owner:
                self.store.features(source, ["学习", "厨房"] if self.hub else ["学习"])
                return finish(self._today(actor, now))
        if not msg.media and re.search(r"(?:别用|不要|不想|不用|取消|拒绝).*AI.*(?:学习|活动|作业)", simple, re.I):
            return finish("没有发起 AI 学习规划，已有计划保持不变。")
        if (not msg.media and actor.owner and not text.startswith("/")
                and re.search(r"AI.*(?:学习|作业|活动)|(?:学习|作业).*AI", simple, re.I)
                and not re.search("不用|不想|不要|别用|取消|关闭|拒绝|花了|支出|退款", simple)):
            actions = await self.intent.suggest_study(text, received)
        else:
            actions = await self.intent.parse(actor, text, received, media=msg.media, ocr=msg.ocr, frames=msg.frames)
        if actions:
            self.store.features(source, {"流水" if a["kind"] in LEDGER_KINDS else
                                        "学习" if a["kind"].startswith("study_") else
                                        "知识库" if a["kind"] == "attachment_note" else "厨房" for a in actions})
        questions = [a["summary"] for a in actions if a["kind"].endswith("_clarify")]
        if questions:
            if len(actions) == 1 and actions[0].get("notice_text"):
                self.store.draft(actor, source, actions, now)
                return "暂未写入。" + questions[0] + "可直接说“今天发的”或“昨天发的”。"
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

    def _today(self, actor, now):
        lines = ["今天家里"]
        if self.hub:
            kitchen = self.hub.kitchen
            lines.append(kitchen.format_today_menu(now.date()))
            bundle = kitchen.get_published_bundle_for_date(now.date())
            if bundle and bundle.get("shopping"):
                lines.append(kitchen.format_shopping_list(bundle["shopping"], week_start=bundle["week_start"]))
        for child in self.profiles.list_members():
            if child.age_group == "child":
                for a in self.study.parse("/学习", now, child_id=child.id):
                    if a["kind"] == "study_query":
                        with self.store.write(actor) as conn:
                            lines.append(self.study.apply(conn, actor.member, a, "today", now))
        return "\n".join(lines)

    @staticmethod
    def _summary(trace, actions):
        if any(a["kind"].endswith("_clarify") for a in actions):
            return "待补充 " + trace[:6] + " " + actions[0]["summary"]
        if actions[0]["kind"] == "publish_menu":
            return f"待确认 {trace[:6]}（15 分钟内有效）\n" + actions[0]["summary"] + "请说“确认定稿”或“取消”。"
        hint = "可直接说“确认”或“取消”。"
        if any(a["kind"] in MONEY_TYPES and a["kind"] != "ledger_refund" for a in actions):
            hint = "可直接说“确认”“取消”或更正金额。"
        return ("待确认 " + trace[:6] + "（15 分钟内有效）\n" +
                "\n".join(f"{n}. {a['summary']}" for n, a in enumerate(actions, 1)) +
                "\n" + hint)

    def _menu_version(self, bundle):
        return digest(json.dumps(bundle, ensure_ascii=False, sort_keys=True),
                      str(self.profiles.get_schedule_version()))

    async def _publish(self, actor, source, draft, action, now):
        # 发布包含文件和外部通知，领取确认后才调用控制器。中断后由推送状态核对，禁止盲目重试。
        if not actor.owner or not self.hub:
            raise PermissionError()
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

    async def _followup(self, actor, source, text, now, *, voice=False, question=False, uncertain=False):
        code = re.fullmatch(r"(.+?)\s*#?([0-9a-fA-F]{6})", text)
        cmd = (code[1] if code else text).lstrip("/").strip()
        ordinal = re.fullmatch(r"(确认定稿|确认|取消|只记账|只入库)第([一二三四五1-5])(?:个|项|条|张|份)", cmd)
        if ordinal:
            cmd = ordinal[1]
        notice = re.fullmatch(r"(?:老师|通知是|是)?(今天|昨天|前天)(?:发的|发来?的?通知|刚发的)?", cmd)
        compact = re.sub(r"\s+", "", cmd)
        correction = _FOLLOWUP_CUE.search(compact)
        if not notice and cmd not in _APPROVE | _CANCEL | _PART | {"待确认", "查看待确认", "确认定稿"} and not (
                correction or re.search(r"改成|改为|刚才是|实际是|应该是", cmd)):
            return None
        rows = self.store.pending(actor, now)
        if not rows and cmd not in _APPROVE | _PART | {"待确认", "查看待确认", "确认定稿"} and not ordinal and not re.search(
                r"其[他它余]照办", compact):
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
        if notice and not any('"notice_text"' in r["actions"] for r in rows):
            return None
        if len(rows) != 1 or "待确认" in cmd:
            self.store.mark(actor, source, "followup")
            if not rows:
                return "没有符合的待确认事项，可能已处理或过期。"
            self._listed[actor.account] = order
            return "按最新在前，可说“确认第一条”或“取消第二条”，也可以回复编号。\n" + "\n".join(
                f"第{i}条 " + self._summary(r["request_id"], json.loads(r["actions"]))
                for i, r in enumerate(rows[:5], 1))
        draft = rows[0]
        actions = json.loads(draft["actions"])
        if uncertain:
            self.store.mark(actor, source, "clarify")
            return "这段语音未听清，原确认单已保留，尚未执行。\n" + self._summary(draft["request_id"], actions)
        if question:
            self.store.mark(actor, source, "followup")
            return "原确认单已保留，尚未执行。\n" + self._summary(draft["request_id"], actions)
        if cmd in _CANCEL:
            return self._commit(actor, source, [], now, draft)
        if actions[0]["kind"] == "publish_menu":
            if cmd == "确认定稿":
                return await self._publish(actor, source, draft, actions[0], now)
            self.store.mark(actor, source, "followup")
            return self._summary(draft["request_id"], actions)
        if cmd == "确认定稿":
            self.store.mark(actor, source, "followup")
            return "没有对应的菜单确认单，请先核对菜单。"
        if actions[0].get("notice_text"):
            if not notice:
                self.store.mark(actor, source, "followup")
                return self._summary(draft["request_id"], actions)
            issued = now.date() - timedelta(days=("今天", "昨天", "前天").index(notice[1]))
            revised = self.study.parse(actions[0]["notice_text"], now, source="ocr", notice_date=issued)
            if len(revised) != 1 or revised[0]["kind"] != "study_plan":
                self.store.mark(actor, source, "followup")
                return "仍需核对通知，请补充完整的学习安排。"
            self.store.revise(actor, source, draft, revised, now)
            return self._summary(draft["request_id"], revised)
        if notice:
            return None
        if cmd in _PART:
            chosen = [a for a in actions if (cmd == "只入库" and a["kind"] in ("inventory", "shopping"))
                      or (cmd == "只记学习" and a["kind"].startswith("study_"))
                      or (cmd == "只记流水" and a["kind"] in LEDGER_KINDS)
                      or (cmd in ("只存日记", "只留日记") and a["kind"] == "event")
                      or (cmd in ("只记账", "只记第一笔") and a["kind"] in MONEY_TYPES)]
            if cmd == "只记第一笔":
                chosen = chosen[:1]
            if not chosen:
                self.store.mark(actor, source, "followup")
                return "没有对应的候选，原确认单已保留。"
            actions = chosen
        elif cmd not in _APPROVE:
            if self.hub and (changes := re.fullmatch(r"(.{1,10}?)(?:改成|改为|实际是|应该是)(.+)", cmd)):
                ingredient = normalize_ingredient_name(changes[1])
                for action in actions:
                    if action["kind"] != "inventory":
                        continue
                    hits = [i for i in action["items"] if normalize_ingredient_name(i["name"]) == ingredient]
                    if len(hits) != 1:
                        continue
                    items = try_fast_parse_inventory_text(changes[1] + changes[2])
                    if not items or len(items) != 1 or normalize_ingredient_name(items[0]["name"]) != ingredient:
                        self.store.mark(actor, source, "followup")
                        return "请带上食材数量和单位，例如“鸡蛋改成六个”。"
                    hits[0].update(items[0])
                    action["summary"] = self.intent.inventory(action["items"], action["snapshot"])["summary"]
                    self.store.revise(actor, source, draft, actions, now)
                    return self._summary(draft["request_id"], actions)

            def clarify():
                self.store.mark(actor, source, "followup")
                return "没能确定要改的金额或食材，原确认单已保留。可说“查看待确认”，或取消后分开录入。"

            edit = _REVISION.fullmatch(compact)
            if not edit:
                return clarify() if correction else None
            revised = self.ledger.correct_pending(actions, edit["amount"], strict=True)
            if not revised:
                return clarify() if correction else None
            omitted = ""
            if edit["omit"]:
                # 仅允许从一笔明确的采购中移除唯一的新增食材，不改盘点或其他食材。
                stock = [a for a in actions if a["kind"] == "inventory"]
                money = [a for a in actions if a["kind"] in MONEY_TYPES]
                if (len(stock) != 1 or stock[0]["snapshot"] or len(stock[0]["items"]) != 1
                        or len(money) != 1 or money[0]["kind"] != "expense"
                        or any(a["kind"] == "shopping" for a in actions)):
                    return clarify()
                omitted = stock[0]["items"][0]["name"]
                if edit["omit"] != "不入库" and normalize_ingredient_name(omitted) != "鸡蛋":
                    return clarify()
                if edit["omit"].startswith("单") and (not voice or money[0].get("category") != "买菜"):
                    return clarify()
                revised = [a for a in revised if a["kind"] != "inventory"]
            actions = revised
            if not edit["apply"]:
                self.store.revise(actor, source, draft, actions, now)
                return (f"{omitted}不入库。\n" if omitted else "") + self._summary(draft["request_id"], actions)
            return self._commit(actor, source, actions, now, draft, omitted=omitted)
        return self._commit(actor, source, actions, now, draft)

    def _commit(self, actor, source, actions, now, draft=None, *, omitted=""):
        base = draft["source"] if draft else source
        try:
            with self.store.write(actor) as conn:
                self.store.require_received(conn, actor, source)
                if draft:
                    self.store.consume(conn, actor, draft, now)
                    self.store.status(conn, source, "followup", trace=draft["request_id"])
                # 同一次确认可以既有增量又有按实盘点，校验的是事务开始前的同一版本。
                versions = conn.execute("SELECT inventory_ver, schedule_ver FROM households WHERE id=?",
                                        (actor.household,)).fetchone()
                for a in actions:
                    if (a["kind"] == "inventory" and a["version"] != versions["inventory_ver"]
                            and a.get("signature") != self.intent.stock_signature(conn, a["items"])):
                        raise ValueError("库存已变，请重新盘点。")
                    if a["kind"] == "attendance" and a["version"] != versions["schedule_ver"]:
                        raise ValueError("排班已更新，请重新确认用餐人数。")
                replies = [self._apply(conn, actor, a, f"{base}:{i}", now) for i, a in enumerate(actions)]
                count = sum(not a["kind"].endswith("_query") for a in actions)
                self.store.status(conn, base, "done" if actions else "cancelled", count)
        except ValueError as exc:
            self.store.mark(actor, source, "failed")
            return f"本次未写入。{exc}" + (" 原确认单未生效。" if draft else "")
        if not actions:
            return "已取消，未写入。"
        if omitted:
            replies.append(f"{omitted}不入库。")
        if actor.owner:
            try:
                if any(a["kind"] in LEDGER_KINDS for a in actions):
                    self.ledger.project_pending(actor.member, self.cfg.vault, owner_id=self.identity.owner_id)
                if any(a["kind"] in ("inventory", "shopping") for a in actions):
                    self.hub.projector.project_inventory_snapshot(self.hub.kitchen)
            except Exception:
                self.store.audit("projection_failed", base[:16])
                replies.append("数据已保存，Obsidian 同步待核对。")
        return "\n".join(replies)

    def _apply(self, conn, actor, action, source, now):
        kind = action["kind"]
        if kind in LEDGER_KINDS:
            return self.ledger.apply(conn, actor.member, action, source, now)
        if not actor.owner:
            raise PermissionError()
        if kind.startswith("study_"):
            return self.study.apply(conn, actor.member, action, source, now)
        if kind == "shopping":
            return self.hub.shopping.record(conn, actor.member, action, source)
        if kind == "inventory":
            if not self.hub.kitchen.upsert_inventory_items(action["items"], conn=conn, snapshot=action["snapshot"]):
                raise ValueError("未找到有效食材。")
        elif kind == "attendance":
            conn.execute("""INSERT OR REPLACE INTO meal_attendance_overrides
                (household_id,meal_date,meal_type,diners_json,spec,enabled,note,updated_at)
                VALUES (?,?,?,?,?,?,?,?)""", (actor.household, action["day"], action["meal"],
                json.dumps(action["diners"]), action["spec"], int(bool(action["diners"])), "本人请假", self.db.now_iso()))
            self.hub.identity._bump_schedule_version(conn)
        else:
            raise ValueError("未知动作。")
        return "已更新 " + action["summary"]
