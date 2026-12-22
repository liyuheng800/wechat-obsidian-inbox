"""V3 跨域测试。临时家庭、账号和仓库，禁止调用真实模型、账单、微信及推送。"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import bot
import weixin_channel as wx
from domains.local_media import LocalMedia


class Afternoon(datetime):
    """将模拟手机的收件时间固定在晚间计划开始前。"""
    @classmethod
    def now(cls, tz=None):
        return super().now(tz).replace(hour=15, minute=30, second=0, microsecond=0)


class FamilyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().slow_callback_duration = 3.0
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        clock = patch.object(wx, "datetime", Afternoon)
        clock.start()
        self.addCleanup(clock.stop)
        sandbox = patch.object(bot, "BASE_DIR", self.root)
        sandbox.start()
        self.addCleanup(sandbox.stop)
        self.cfg = cfg = bot.Config(ROOT / "config.example.toml")
        cfg.vault = self.root / "vault"
        cfg.vault.mkdir()
        cfg.family_assistant.update(enabled=True, bindings={"extra": "wife"})
        cfg.weixin_allowed = ["extra", "kid", "unknown"]
        cfg.menu_push = {"web_enabled": False, "web_port": 0}
        cfg.ai = {key: {"enabled": False} for key in ("local_ollama", "gemini_cli", "codex_cli", "deepseek_api")}
        cfg.weixin_token_file.write_text(json.dumps({"bot_token": "mock", "ilink_bot_id": "test",
                                                     "ilink_user_id": "primary"}))
        self.bot = wx.WeixinBot(cfg)
        self.assertIsNotNone(self.bot.kitchen_hub, self.bot.kitchen_init_error)
        self.family = self.bot.family
        self.db = self.family.db
        self.bot.reply_to = AsyncMock(return_value=True)
        self.seq = 0

    def message(self, text="", user="primary", seq=None, kind="text"):
        self.seq += 1
        return {"message_id": str(self.seq) if seq is None else seq, "from_user_id": user,
                "message_type": wx.MSG_FROM_USER, "context_token": "ctx",
                "item_list": [{"type": getattr(wx, kind.upper()), kind+"_item": {"text": text}}]}

    async def send(self, *args, **kwargs):
        self.bot.reply_to.reset_mock()
        await self.bot.on_weixin_message(self.message(*args, **kwargs))
        return self.bot.reply_to.call_args.args[-1] if self.bot.reply_to.called else ""

    def rows(self, table):
        with self.db.read() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM " + table)]

    def records(self):
        return self.rows("ledger_records_v3")

    async def test_voice(self):
        with patch.object(wx, "download_media", return_value=b"test") as get, \
                patch.object(LocalMedia, "transcribe", new=AsyncMock(return_value="打车花了38元")) as transcribe:
            answer = await self.send("打车花了28元", kind="voice")
            self.assertIn("28.00", answer)
            get.assert_not_called()
            transcribe.assert_not_called()
            self.assertIn("38.00", await self.send(" ", kind="voice"))
            transcribe.assert_awaited_once()
            self.assertEqual(1, get.call_count)
            transcribe.return_value = ""
            self.assertIn("暂存", await self.send("", kind="voice"))
            self.assertEqual(1, len(list((self.db.data_dir/"unprocessed").glob("*.silk"))))
            self.assertFalse(list(self.cfg.vault.rglob("*.silk")))
        usage = await self.send("/使用统计")
        self.assertIn("微信转写 1", usage)
        self.assertIn("本地补转成功 1", usage)
        self.assertIn("补转失败 1", usage)
        self.assertIn("AI 用量", await self.send("/AI用量"))
        self.assertIn("无记录", await self.send("/外发记录"))
        self.assertIn("暂无模型告警", await self.send("/运行告警"))

    async def test_batch_restart_and_duplicate(self):
        batch = dict(msgs=[self.message("午饭花了15元"), self.message("午饭花了15元")], get_updates_buf="ok")
        with patch.object(self.bot.cursor_file.__class__, "replace", side_effect=OSError):
            with self.assertRaises(OSError):
                await self.bot.accept_batch(batch)
        self.assertFalse(self.bot.cursor)
        self.assertEqual(1, len(self.records()))
        # 模拟提交后游标写失败再启动，原消息只入账一次，另一条同额有重复提示。
        self.bot = wx.WeixinBot(self.cfg)
        self.bot.reply_to = AsyncMock()
        await self.bot.accept_batch(batch)
        self.assertEqual("ok", self.bot.cursor)
        self.bot.reply_to.assert_not_called()
        self.assertEqual(1, len(self.rows("family_pending")))
        self.assertIn("已取消", await self.send("取消"))
        msg = self.message("打车花了8元")
        with patch.object(self.bot.family.store, "receive", side_effect=OSError):
            with self.assertRaises(OSError):
                await self.bot.accept_batch(dict(msgs=[msg], get_updates_buf="next"))
        self.assertEqual("ok", self.bot.cursor)
        await asyncio.gather(self.bot.on_weixin_message(msg), self.bot.on_weixin_message(msg))
        self.assertEqual(2, len(self.records()))

    async def test_identity(self):
        for user in ("unknown", "kid", "intruder", ""):
            with patch.object(wx, "download_media") as get:
                self.assertEqual("", await self.send("", user, kind="image"))
                get.assert_not_called()
        self.assertIn("编号", await self.send("花了3元", seq=""))
        self.assertIn("13.00", await self.send("打车花了13元", seq="same"))
        self.assertIn("39.00", await self.send("打车花了39元", "extra", seq="same"))
        self.assertNotIn("13.00", await self.send("/流水", "extra"))
        self.assertNotIn("39.00", await self.send("/流水"))
        for cmd in ("/今天", "/目录", "/成员", "/AI用量", "/撤销", "孩子今天口算十分钟"):
            self.assertIn("权限", await self.send(cmd, "extra"))
        notes = list(self.cfg.vault.rglob("*.md"))
        self.assertEqual(1, len(notes))
        self.assertNotIn("39.00", notes[0].read_text())
        self.bot.instance = "other"
        self.assertEqual("", await self.send("打车花了28元"))

    async def test_trial_entry(self):
        help_text = await self.send("/帮助")
        self.assertTrue(help_text.startswith("【家庭助手 V3】"))
        self.assertLess(len(help_text), 260)
        self.assertIn("/帮助 笔记", help_text)
        self.assertIn("普通随手记", help_text)
        self.assertNotIn("知识库机器人 使用说明", help_text)
        self.cfg.routes = [dict(tags=["#试用笔记"], prefixes=[], dir="01-试用笔记")]
        notes = await self.send("/帮助 笔记")
        self.assertIn("#试用笔记 → 01-试用笔记", notes)
        self.assertNotIn("#AI", notes)
        self.assertIn("查看和修改", await self.send("/帮助 浏览"))
        self.cfg.family_assistant["help_label"] = "复测 02"
        self.assertTrue((await self.send("/帮助")).startswith("【家庭助手 V3 · 复测 02】"))
        self.assertFalse(self.rows("family_pending"))
        self.assertFalse(list(self.cfg.vault.rglob("*.md")))

    async def test_after_hours_voice(self):
        class Evening(datetime):
            @classmethod
            def now(cls, tz=None):
                return super().now(tz).replace(hour=21, minute=2, second=0, microsecond=0)

        with patch.object(wx, "datetime", Evening):
            self.assertIn("28.00", await self.send("打车花了28", kind="voice"))
            self.assertIn("同额", await self.send("打车花了28元", kind="voice"))
            self.assertIn("取消", await self.send("取消"))
            self.assertIn("待确认", await self.send("孩子明天口算十分钟"))
            self.assertIn("19:00", await self.send("确认", kind="voice"))
            draft = await self.send("我买了10个鸡蛋，花了18。明晚我不吃，孩子明天口算挪到8点", kind="voice")
            for item in ("买菜", "18.00", "晚餐", "鸡蛋10个", "口算改到 20:00"):
                self.assertIn(item, draft)
            answer = await self.send("18块5蛋送人了，其他照办", kind="voice")
            for item in ("18.50", "20:00", "不入库"):
                self.assertIn(item, answer)
            self.assertIn("46.50", await self.send("今天花了多少钱", kind="voice"))
            self.assertIn("已确认库存为空", await self.send("库存", kind="voice"))
            tomorrow = (Evening.now().date() + timedelta(days=1)).isoformat()
            self.assertEqual(tomorrow, self.rows("study_versions")[-1]["day"])
            self.assertEqual(tomorrow, self.rows("meal_attendance_overrides")[0]["meal_date"])
            self.assertFalse(self.rows("ingredients_inventory"))
            self.assertFalse(self.rows("family_pending"))

    async def test_future_expense_not_booked(self):
        for text in ("明天买了10个鸡蛋，花了18，明晚我不吃", "我买了10个鸡蛋，明天花了18，明晚我不吃",
                     "如果我买了10个鸡蛋，花了18。明晚我不吃", "我买了10个鸡蛋，花了18，明天别记，明晚我不吃"):
            await self.send(text, kind="voice")
            for row in self.rows("family_pending"):
                self.assertNotIn("expense", [a["kind"] for a in json.loads(row["actions"])], text)
            self.assertFalse(self.records())
            await self.send("取消")
        hints = {"actions": [{"domain": "expense", "evidence": "打车花了28元"}]}
        with patch.object(self.family.intent, "classify", new=AsyncMock(return_value=hints)):
            await self.send("明天打车花了28元", kind="voice")
        self.assertFalse(self.rows("family_pending"))
        self.assertFalse(self.records())

    async def test_multi_domain(self):
        answer = await self.send("孩子今天口算十分钟")
        if "待确认" in answer:
            answer = await self.send("确认")
        self.assertIn("口算", answer)
        answer = await self.send("我买了十个鸡蛋花了十八，今晚我不吃，孩子口算挪到八点", kind="voice")
        for part in ("待确认", "18.00", "鸡蛋", "晚餐", "口算"):
            self.assertIn(part, answer)
        self.assertFalse(self.records())
        self.assertIn("没有", await self.send("确认", "extra"))
        answer = await self.send("十八块五，蛋送人了，其他照办", kind="voice")
        self.assertIn("18.50", answer)
        self.assertIn("20:00", answer)
        self.assertEqual(1850, self.records()[0]["amount_cents"])
        self.assertFalse(self.rows("ingredients_inventory"))
        self.assertEqual(1, len(self.rows("meal_attendance_overrides")))
        self.assertFalse(self.rows("family_pending"))
        self.assertIn("口算", await self.send("今天家里还有什么事"))

    async def test_voice_trial_followup(self):
        await self.send("打车花了28元", kind="voice")
        self.assertIn("待确认", await self.send("孩子今天口算十分钟"))
        self.assertIn("19:00", await self.send("确认", kind="voice"))
        before = json.loads(self.rows("study_versions")[-1]["body"])
        answer = await self.send("我买了10个鸡蛋花了18今晚我不吃孩子口算到8点", kind="voice")
        self.assertIn("口算改到 20:00", answer)
        self.assertEqual(4, len(json.loads(self.rows("family_pending")[0]["actions"])))
        answer = await self.send("18块5单送人了，其他照办", kind="voice")
        for part in ("18.50", "20:00", "鸡蛋", "不入库"):
            self.assertIn(part, answer)
        self.assertEqual([2800, 1850], [r["amount_cents"] for r in self.records()])
        self.assertFalse(self.rows("ingredients_inventory"))
        self.assertFalse(self.rows("family_pending"))
        self.assertEqual(1, len(self.rows("meal_attendance_overrides")))
        after = json.loads(self.rows("study_versions")[-1]["body"])
        self.assertEqual(before["window"], after["window"])
        self.assertEqual([("口算", 1200)], [(t["title"], t["start"]) for t in after["tasks"]])
        self.assertIn("46.50", await self.send("/流水"))
        self.assertIn("没有", await self.send("18块5单送人了，其他照办", kind="voice"))
        self.assertEqual(2, len(self.records()))

    async def test_voice_trial_guardrails(self):
        self.assertIn("没有找到", await self.send("孩子口算到八点", kind="voice"))
        self.assertFalse(self.rows("study_versions"))
        self.assertIn("待确认", await self.send("买了10个鸡蛋和两盒豆腐花了18元"))
        old = self.rows("family_pending")
        for cmd in ("18块5单送人了，其他照办", "18块5豆腐送人了其他照办",
                    "18块5蛋送人了，其他照办吗？", "18块5，别入库，其他照办"):
            self.assertIn("保留", await self.send(cmd, kind="voice"))
            self.assertEqual(old, self.rows("family_pending"))
            self.assertFalse(self.records())
        await self.send("取消")
        await self.send("买了10个鸡蛋花了18元")
        for cmd in ("不是18块5，其他照办", "他说是18块5其他照办", "18块5蛋送人了其他照办？", "18块5单送人了其他照办吗"):
            self.assertIn("保留", await self.send(cmd, kind="voice"))
        self.assertIn("保留", await self.send("18块5单送人了，其他照办"))
        self.assertNotIn("不入库", await self.send("查看待确认"))
        self.assertFalse(self.records())
        self.assertIn("待确认", await self.send("十八块五蛋送人了", kind="voice"))
        self.assertFalse(self.records())
        self.assertIn("18.50", await self.send("确认"))
        self.assertFalse(self.rows("ingredients_inventory"))

    async def test_voice_trial_pantry(self):
        self.assertIn("库存为空", await self.send("库存", kind="voice"))
        self.assertIn("权限", await self.send("库存", user="extra", kind="voice"))
        self.assertIn("暂未写入", await self.send("冰箱有6个鸡蛋，两盒儿不明食物", kind="voice"))
        self.assertFalse(self.rows("family_pending"))
        answer = await self.send("冰箱有6个鸡蛋和两盒儿豆腐", kind="voice")
        for part in ("待确认", "鸡蛋6个", "豆腐2盒"):
            self.assertIn(part, answer)
        self.assertNotIn("更正金额", answer)
        self.assertFalse(self.rows("ingredients_inventory"))
        before = self.rows("family_pending")
        pending = await self.send("库存", kind="voice")
        for part in ("已确认库存为空", "库存变更未确认", "盘点", "鸡蛋6个", "豆腐2盒", "确认", "取消"):
            self.assertIn(part, pending)
        self.assertNotIn("录入方式", pending)
        self.assertNotIn("鸡蛋", await self.send("/库存", user="extra"))
        self.assertEqual(before, self.rows("family_pending"))
        self.assertFalse(self.rows("ingredients_inventory"))
        await self.send("确认", kind="voice")
        answer = await self.send("库存", kind="voice")
        self.assertIn("鸡蛋 6个", answer)
        self.assertIn("豆腐 2盒", answer)
        self.assertIn("食材重量", answer)
        self.assertIn("豆腐2盒未计入重量", answer)
        self.assertNotIn("蛋白偏少", answer)
        self.assertNotIn("库存变更未确认", answer)
        report = await self.send("帮我排下周菜单", kind="voice")
        for part in ("待确认草稿", "21 餐", "/菜单 下周", "/采购单 下周"):
            self.assertIn(part, report)
        for part in ("推送", "短视频", "主食材为空", "周二", "建议买"):
            self.assertNotIn(part, report)
        self.assertLess(len(report), 450)
        self.assertIn("1 项待核重", report)
        self.assertIn("周日", await self.send("下周菜单", kind="voice"))
        shop = await self.send("下周采购单", kind="voice")
        self.assertIn("备货清单", shop)
        self.assertNotIn("本周", shop)
        if "/采购单 下周 2" in shop:
            second = await self.send("下周采购单第二页", kind="voice")
            self.assertIn("第 2/", second)
            shop += "\n" + second
        self.assertIn("2盒未换算", shop)
        self.assertIn("待核重", shop)
        self.assertEqual(1, shop.count("豆腐"))
        self.assertNotRegex(shop, r"豆腐.*(?:备齐|周三补|建议买)")
        self.assertIn("已抵6个", shop)
        plan = self.family.hub.kitchen.get_plan_bundle(week_hint="下周")
        eggs = [r for r in plan["shopping"] if r["std_name"] == "鸡蛋"]
        self.assertEqual([330], [r["in_stock_qty"] for r in eggs])

    async def test_inventory_query_does_not_offer_blind_confirmation(self):
        await self.send("买了10个鸡蛋花了18元")
        query = await self.send("/库存")
        self.assertIn("新增 鸡蛋10个", query)
        self.assertIn("查看待确认", query)
        self.assertNotIn("核对后说", query)
        await self.send("冰箱有两盒豆腐")
        query = await self.send("库存", kind="voice")
        self.assertIn("盘点 豆腐2盒", query)
        self.assertIn("查看待确认", query)
        self.assertEqual(2, len(self.rows("family_pending")))
        self.assertFalse(self.rows("ingredients_inventory"))
        self.assertFalse(self.records())

    async def test_voice_trial_missing_context(self):
        await self.send("买了2盒豆腐花了18元")
        self.assertIn("保留", await self.send("18块5单送人了其他照办", kind="voice"))
        await self.send("买了10个鸡蛋花了18元")
        self.assertIn("编号", await self.send("18块5单送人了其他照办", kind="voice"))
        self.assertEqual(2, len(self.rows("family_pending")))
        self.assertFalse(self.records())
        self.assertFalse(self.rows("ingredients_inventory"))

    async def test_voice_trial_template(self):
        k = self.family.hub.kitchen
        k.ai.policy.update(template_weekly_menu=True, meal_candidates=True)
        with patch.object(k.ai, "execute", new=AsyncMock()) as generate, \
                patch.object(k.ai, "plan_candidates", new=AsyncMock()) as suggest:
            self.assertIn("本地家常模板", await k.generate_weekly_menu("下周"))
            generate.assert_not_awaited()
            suggest.assert_not_awaited()

    async def test_voice_trial_batches(self):
        k = self.family.hub.kitchen
        await self.send("帮我排下周菜单")
        plan = k.get_plan_bundle(week_hint="下周")
        with self.db.tx() as conn:
            for weekday, grams in (("mon", 218), ("thu", 469)):
                dish = [{"name": "菠菜", "ingredients": [{"name": "菠菜", "quantity": grams, "unit": "克"}]}]
                conn.execute("UPDATE meal_plan_items SET dishes_json=? WHERE plan_id=? AND weekday_key=? AND meal_type='dinner'",
                             (json.dumps(dish), plan["id"], weekday))
            conn.execute("DELETE FROM meal_plan_items WHERE plan_id=? AND (weekday_key NOT IN ('mon','thu') OR meal_type!='dinner')",
                         (plan["id"],))
            rows = k._recompute_shopping_list(conn, plan["id"])
        self.assertEqual(1, len(rows))
        self.assertEqual(687, rows[0]["to_buy_qty"])
        self.assertEqual(700, rows[0]["display_buy_qty"])
        self.assertIn("250克 + 周三补450克", rows[0]["buy_timing"])
        k.upsert_inventory_items([dict(name="菠菜", quantity=218, unit="克")])
        row = k.get_plan_bundle(plan["id"])["shopping"][0]
        self.assertEqual(500, row["display_buy_qty"])
        self.assertNotIn("周日买", row["buy_timing"])
        self.assertIn("周三补", row["buy_timing"])

    async def test_stale_and_rollback(self):
        self.assertIn("待确认", await self.send("买了十个鸡蛋花了十八元，今晚我不吃"))
        self.family.hub.kitchen.upsert_inventory_items([dict(name="鸡蛋", quantity=2, unit="个")])
        self.assertIn("未写入", await self.send("确认"))
        self.assertFalse(self.records())
        self.assertFalse(self.rows("meal_attendance_overrides"))
        self.assertIn("已取消", await self.send("取消"))
        await self.send("买了十个鸡蛋花了十八元")
        self.assertIn("鸡蛋", await self.send("只入库"))
        self.assertFalse(self.records())
        for qty in (6, 6):
            self.assertIn("盘点", await self.send(f"冰箱还有{qty}个鸡蛋"))
            self.assertIn("已更新", await self.send("确认"))
        self.assertEqual(6 * 55, self.rows("ingredients_inventory")[0]["quantity"])

    async def test_selection_and_expiration(self):
        await self.send("买了两个鸡蛋花了三元")
        await self.send("买了两盒豆腐花了五元")
        self.assertIn("编号", await self.send("确认"))
        code = self.rows("family_receipts")[0]["request_id"][:6]
        self.assertIn("3.00", await self.send("只记账 " + code))
        with self.db.tx() as conn:
            conn.execute("UPDATE family_pending SET expires=?", ((datetime.now()-timedelta(days=1)).isoformat(),))
        self.assertIn("过期", await self.send("确认"))
        self.assertEqual(1, len(self.records()))

    async def test_ocr_and_vision(self):
        with patch.object(wx, "download_media", return_value=b"image"), \
                patch.object(LocalMedia, "extract", new=AsyncMock(return_value=("实付金额 ￥35.50\n/撤账 1", []))) as ocr:
            self.assertIn("35.50", await self.send("", kind="image"))
            self.assertFalse(self.records())
            self.assertIn("已记", await self.send("确认"))
            ocr.return_value = ("数学练习册第12页，课文朗读两遍", [])
            self.assertIn("待确认", await self.send("", kind="image"))
            self.assertIn("12页", await self.send("确认"))
            self.assertEqual(1, len(self.records()))
            ocr.return_value = ("", ["frame"])
            data = dict(confidence=.95, document="pantry", actions=[], items=[
                dict(name="鸡蛋", quantity=4, unit="个"), dict(name="可疑", quantity=999, unit="件")])
            with patch.object(self.family.ai, "execute", new=AsyncMock(return_value=SimpleNamespace(data=data))) as model, \
                    patch.object(wx, "download_media_to_file", return_value=1):
                self.assertIn("盘点", await self.send("", kind="video"))
                self.assertEqual("strict_local", model.call_args.args[0].privacy)
                self.assertEqual("vision", model.call_args.args[0].modality)
                self.assertIn("鸡蛋", await self.send("确认"))
                self.assertEqual(4 * 55, self.rows("ingredients_inventory")[0]["quantity"])

    async def test_evidence_and_legacy(self):
        data = dict(document="message", actions=[dict(domain="event", evidence="我今天做了陶艺")], confidence=.96)
        with patch.object(self.family.ai, "execute", new=AsyncMock(return_value=SimpleNamespace(data=data))) as classify:
            answer = await self.send("我今天做了陶艺")
            self.assertIn("待确认", answer)
            self.assertIn("已记", await self.send("确认"))
            self.assertIn("存入", await self.send("这是一条普通笔记"))
            self.assertEqual(2, classify.await_count)
            self.assertIn("存入", await self.send("我今天打车花了28元 #AI"))
            self.assertEqual(2, classify.await_count)
        self.assertEqual(1, len(self.records()))
        self.assertEqual(3, len(list(self.cfg.vault.rglob("*.md"))))

    async def test_menu(self):
        answer = await self.send("帮我排下周菜单")
        self.assertIn("草稿", answer)
        self.assertEqual(21, len(self.family.hub.kitchen.get_plan_bundle(week_hint="下周")["items"]))
        self.assertFalse(self.family.hub.kitchen.get_latest_published_bundle())
        self.assertRegex(await self.send("还要买什么"), "备货|采购|待买")
        self.assertIn("确认定稿", await self.send("下周菜单定稿", kind="voice"))
        self.assertIn("确认定稿", await self.send("确认"))
        with self.db.tx() as conn:
            conn.execute("UPDATE households SET schedule_ver=schedule_ver+1")
        self.assertIn("已变", await self.send("确认定稿"))
        self.assertIn("确认定稿", await self.send("下周菜单定稿", kind="voice"))
        with patch.object(self.family.hub.media, "build_plan_media_assets", new=AsyncMock(side_effect=OSError)), \
                patch.object(self.family.hub.deliveries, "dispatch", return_value=None):
            self.assertIn("已定稿", await self.send("确认定稿", kind="voice"))
        self.assertIsNotNone(self.family.hub.kitchen.get_latest_published_bundle())
        self.assertIn("鸡蛋", await self.send("还有什么没买"))
        self.assertIn("待确认", await self.send("买到两个鸡蛋", kind="voice"))
        self.assertIn("已登记", await self.send("确认"))
        self.assertEqual(1, len(self.rows("kitchen_stock_events")))
        self.assertIn("已定稿", await self.send("还有什么没买"))

    async def test_notice_followup(self):
        with patch.object(wx, "download_media", return_value=b"image"), patch.object(
            LocalMedia, "extract", new=AsyncMock(return_value=("图1文字：明早交数学练习册第12页", []))):
            self.assertIn("原始日期", await self.send("", kind="image"))
        self.assertIn("待补充", await self.send("确认"))
        self.assertIn("待确认", await self.send("今天发的", kind="voice"))
        self.assertIn("12页", await self.send("确认", kind="voice"))

    async def test_mixed_inventory(self):
        await self.send("买了鸡蛋2个，牛奶1盒")
        await self.send("确认")
        receipt = await self.send("今天买了鸡蛋2个，冰箱还有牛奶1盒")
        self.assertIn("新增库存", receipt)
        self.assertIn("盘点", receipt)
        self.assertIn("鸡蛋3个", await self.send("鸡蛋改成三个", kind="voice"))
        self.assertIn("已更新", await self.send("确认"))
        items = {r["std_name"]: r["quantity"] for r in self.rows("ingredients_inventory")}
        self.assertEqual(5 * 55, items["鸡蛋"])
        self.assertEqual(1, items["牛奶"])
        self.assertIn("最终剩余量", await self.send("买了两个鸡蛋，冰箱还有六个鸡蛋"))

    async def test_denial_terminal(self):
        with patch.object(self.family, "_apply", side_effect=PermissionError):
            self.assertIn("权限", await self.send("打车花了38元", seq="no"))
        self.assertEqual("denied", self.rows("family_receipts")[0]["status"])
        self.assertEqual("", await self.send("打车花了38元", seq="no"))
        self.assertFalse(self.records())

    async def test_multiple_foods(self):
        answer = await self.send("买了 10 个鸡蛋和两盒豆腐，共 28 元")
        for part in ("待确认", "鸡蛋10个", "豆腐2盒", "28.00"):
            self.assertIn(part, answer)
        self.assertIn("已记", await self.send("确认"))
        self.assertEqual(2, len(self.rows("kitchen_stock_events")))
        self.assertEqual(1, len(self.records()))

    async def test_no_punctuation(self):
        answer = await self.send("我买了十个鸡蛋花了十八今晚我不吃孩子口算挪到八点", kind="voice")
        for part in ("待确认", "鸡蛋10个", "18.00", "晚餐", "口算"):
            self.assertIn(part, answer)
        self.assertFalse(self.records())

    async def test_no_keyboard_report(self):
        await self.send("买了十个鸡蛋花了18元", kind="voice")
        await self.send("确认", kind="voice")
        answer = await self.send("最近七天我用了几次", kind="voice")
        for key in ("本人发起 1 次", "流水 1", "厨房 1", "全程无文字输入 1/1", "微信转写 2"):
            self.assertIn(key, answer)
        self.assertNotIn("鸡蛋", answer)
        self.assertIn("AI 用量", await self.send("今天用了多少Token", kind="voice"))

    async def test_multiple_drafts_by_voice(self):
        for ingredient in ("两个鸡蛋", "两盒豆腐"):
            await self.send(f"买了{ingredient}", kind="voice")
        self.assertIn("第1条", await self.send("查看待确认", kind="voice"))
        self.assertIn("鸡蛋", await self.send("确认第二条", kind="voice"))
        self.assertIn("已变化", await self.send("确认第一条", kind="voice"))
        self.assertIn("豆腐", await self.send("确认", kind="voice"))

    async def test_projection_and_incomplete_expense(self):
        self.assertIn("待补", await self.send("昨天打车三十多"))
        self.assertIn("待确认", await self.send("昨天打车补记三十五元"))
        await self.send("确认")
        self.assertIn("35.00", await self.send("/查账 昨天"))
        self.assertIn("待确认", await self.send("刚才那条只留日记"))
        await self.send("确认")
        self.assertEqual("event", self.records()[0]["kind"])
        self.assertEqual(1, len(self.records()))

    async def test_book_receipt_is_not_homework(self):
        with patch.object(wx, "download_media", return_value=b"image"), patch.object(
            LocalMedia, "extract", new=AsyncMock(return_value=("图1文字：数学练习册\n实付金额 25.80", []))):
            answer = await self.send("", kind="image")
            self.assertIn("教育", answer)
            self.assertIn("25.80", answer)
            self.assertFalse(self.records())
            self.assertIn("已记", await self.send("确认"))
            self.assertFalse(self.rows("study_receipts"))

    async def test_ai_study(self):
        await self.send("孩子每天读绘本十分钟", kind="voice")
        self.assertIn("目标", await self.send("确认", kind="voice"))
        result = SimpleNamespace(data={"suggestions": ["选一个角色讲故事"]})
        with patch.object(self.family.ai, "plan_candidates", new=AsyncMock(return_value=result)) as proposal:
            answer = await self.send("让AI安排今天的阅读学习活动", kind="voice")
            self.assertIn("待确认", answer)
            self.assertIn("角色", answer)
            proposal.assert_awaited_once_with("study", subject="阅读", minutes=15)
            self.assertIn("可选", await self.send("确认", kind="voice"))
            await self.send("不要让AI安排今天的阅读学习活动")
            proposal.assert_awaited_once()

    async def test_wecom(self):
        self.cfg.channel = "wecom"
        self.cfg.bot_id = "wecom-bot"
        self.cfg.allowed_users = ["primary", "extra"]
        wc = bot.Bot(self.cfg)
        wc.reply = AsyncMock()
        body = {"msgid": "m", "from": {"userid": "primary"}, "msgtype": "voice",
                "chattype": "group", "voice": {"content": "打车花了29元"}}
        req = {"headers": {"req_id": "r"}, "body": body}
        await wc.on_message(req)
        wc.reply.assert_not_awaited()
        body["chattype"] = "single"
        await wc.on_message(req)
        self.assertIn("29.00", wc.reply.call_args.args[-1])
        await wc.on_message(req)
        wc.reply.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
