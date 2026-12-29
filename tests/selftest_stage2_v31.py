#!/usr/bin/env python3
"""
V3.1 阶段 2 专项对抗与泛化测试：
1. 单一真源 knowledge/ingredients.py & knowledge/cn_parser.py 精确克重/默认存放区/准确分区/防脏切分
2. 通用草稿修订对抗泛化测试（随机换食材：黄瓜/豆腐/五花肉/小葱/鲜虾，不改金额纯剔除，多食材只剔一件，18.5 无单位，僵尸单自动作废）
3. 记账分句隔离与防误杀测试（买小葱/买小米/8:30打车/书名引号/超预算/买了鸡蛋没买豆腐/跨日多意图/倒装语序/日记撤销）
4. Layer 0 #私密 与证件密码 0 字节外发硬防线
5. Layer 1 Parallel Tool Calling（Mock HTTP Server）+ 本地确定性裁决闸门（raw_span / 分句未来时 / uncertain）
6. 多成人共入口（admin 我 + co_admin 妻子）：共享厨房与学习实时同步，私账互相严格隔离（403）
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bot  # noqa: E402
import weixin_channel as wx  # noqa: E402
from domains.ledger_parse import parse_ledger  # noqa: E402
from knowledge.cn_parser import parse_cn_number, parse_inventory_items, parse_money_cents  # noqa: E402
from knowledge.ingredients import classify_ingredient, default_storage_zone, to_base_amount  # noqa: E402


class MockToolCallingServer(BaseHTTPRequestHandler):
    calls = []
    next_tool_calls = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        MockToolCallingServer.calls.append(json.loads(raw.decode("utf-8")))
        resp = {
            "model": "gpt-4.1-mini",
            "usage": {"prompt_tokens": 180, "completion_tokens": 60, "total_tokens": 240},
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": list(MockToolCallingServer.next_tool_calls),
                }
            }],
        }
        body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Stage2V31Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        sandbox = patch.object(bot, "BASE_DIR", self.root)
        sandbox.start()
        self.addCleanup(sandbox.stop)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), MockToolCallingServer)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.shutdown)
        self.mock_base = f"http://127.0.0.1:{self.srv.server_port}"
        MockToolCallingServer.calls.clear()
        MockToolCallingServer.next_tool_calls = []

        self.cfg = cfg = bot.Config(ROOT / "config.example.toml")
        cfg.vault = self.root / "vault"
        cfg.vault.mkdir()
        cfg.members = [
            {"id": "me", "name": "我", "role": "admin", "age_group": "adult"},
            {"id": "wife", "name": "妻子", "role": "co_admin", "age_group": "adult"},
            {"id": "grandma", "name": "奶奶", "role": "profile_only", "age_group": "elder"},
            {"id": "kid", "name": "宝宝", "role": "profile_only", "age_group": "child", "child_age_years": 6},
        ]
        cfg.family_assistant.update(enabled=True, bindings={"wife_wx": "wife"})
        cfg.weixin_allowed = ["wife_wx"]
        cfg.menu_push = {"web_enabled": False, "web_port": 0}
        cfg.ai = {key: {"enabled": False} for key in ("local_ollama", "gemini_cli", "codex_cli", "deepseek_api")}
        cfg.weixin_token_file.write_text(json.dumps({
            "bot_token": "mock", "ilink_bot_id": "inst_s2", "ilink_user_id": "owner_wx",
        }))
        self.bot = wx.WeixinBot(cfg)
        self.bot.reply_to = AsyncMock(return_value=True)
        self.seq = 0

    async def send(self, text: str, user: str = "owner_wx", kind: str = "text") -> str:
        self.seq += 1
        self.bot.reply_to.reset_mock()
        msg = {
            "message_id": f"m_{self.seq}",
            "from_user_id": user,
            "message_type": wx.MSG_FROM_USER,
            "context_token": f"ctx_{self.seq}",
            "item_list": [{"type": getattr(wx, kind.upper()), f"{kind}_item": {"text": text}}],
        }
        await self.bot.on_weixin_message(msg)
        return self.bot.reply_to.call_args.args[-1] if self.bot.reply_to.called else ""

    def test_single_source_knowledge_and_cn_parser(self):
        # 1. 精确 (食材, 量词) -> 克重（彻底终结 鲜虾10只=4000g）
        self.assertEqual(to_base_amount("鲜虾", 10, "只"), (200.0, "克"))
        self.assertEqual(to_base_amount("豆腐", 1, "盒"), (350.0, "克"))
        self.assertEqual(to_base_amount("排骨", 5, "块"), (300.0, "克"))
        self.assertEqual(to_base_amount("鸡中翅", 8, "个"), (360.0, "克"))
        self.assertEqual(to_base_amount("香菇", 6, "个"), (150.0, "克"))
        self.assertEqual(to_base_amount("牛腩", 1, "袋"), (1.0, "袋"))  # 未知袋装保留待核重

        # 2. 准确分类与默认存放区（彻底终结豆角算肉蛋、菜籽油算绿叶菜）
        self.assertNotEqual(classify_ingredient("豆角")[0], "蛋奶豆制")
        self.assertNotEqual(classify_ingredient("土豆丝")[0], "蛋奶豆制")
        self.assertNotEqual(classify_ingredient("菜籽油")[0], "绿叶蔬菜")
        self.assertNotEqual(classify_ingredient("榨菜")[0], "绿叶蔬菜")
        self.assertNotEqual(classify_ingredient("紫菜")[0], "绿叶蔬菜")
        self.assertEqual(default_storage_zone("牛腩"), "冷冻")
        self.assertEqual(default_storage_zone("鲜虾"), "冷冻")
        self.assertEqual(default_storage_zone("大米"), "常温")

        # 3. 复合中文数词与防脏切分
        self.assertEqual(parse_cn_number("一百二"), 120.0)
        self.assertEqual(parse_cn_number("二百五十"), 250.0)
        self.assertEqual(parse_money_cents("50块整"), 5000)
        self.assertEqual(parse_money_cents("五毛"), 50)
        self.assertEqual(parse_money_cents("18.5"), 1850)

        p1 = parse_inventory_items("两个半西红柿")
        self.assertEqual(p1, [{"name": "西红柿", "quantity": 2.5, "unit": "个", "storage_zone": "冷藏"}])
        p2 = parse_inventory_items("一斤二两鲈鱼")
        self.assertEqual(p2, [{"name": "鲈鱼", "quantity": 600.0, "unit": "克", "storage_zone": "冷藏"}])
        p3 = parse_inventory_items("牛肉二百五十克")
        self.assertEqual(p3, [{"name": "牛肉", "quantity": 250.0, "unit": "克", "storage_zone": "冷冻"}])
        p4 = parse_inventory_items("西红柿两个和黄瓜一根")
        self.assertEqual(len(p4), 2)
        self.assertEqual((p4[0]["name"], p4[0]["quantity"], p4[1]["name"], p4[1]["quantity"]), ("西红柿", 2.0, "黄瓜", 1.0))

    def test_ledger_anti_false_positive_and_clause_isolation(self):
        now = datetime(2026, 12, 29, 15, 30)
        cases = [
            ("买小葱花了5元", 500, "买菜"),
            ("买小米花了20", 2000, "买菜"),
            ("8:30打车花了28元", 2800, "交通"),
            ("买菜：花了38元", 3800, "买菜"),
            ("买了鸡蛋花了18，没买豆腐", 1800, "买菜"),
            ("今天打车花了28，明晚我不吃", 2800, "交通"),
            ("明晚我不吃，今天买了鸡蛋花了18", 1800, "买菜"),
            ("买了一本“小王子”花了35", 3500, "教育"),
            ("超预算了，买衣服花了500", 50000, "购物"),
            ("花了28元买菜", 2800, "买菜"),
            ("付了120元买书", 12000, "教育"),
            ("打车花了28，一共用了半小时", 2800, "交通"),
            ("充了50块整话费", 5000, "居家"),
        ]
        for text, expected_cents, expected_cat in cases:
            with self.subTest(text=text):
                acts = parse_ledger(text, now)
                exps = [a for a in acts if a["kind"] == "expense"]
                self.assertEqual(len(exps), 1, f"{text} -> {acts}")
                self.assertEqual(exps[0]["amount_cents"], expected_cents, text)
                self.assertEqual(exps[0]["category"], expected_cat, text)

        # 未来计划消费依然严格拦截
        for future_txt in ("明天买了10个鸡蛋，花了18", "我买了10个鸡蛋，明天花了18", "如果买了鸡蛋花了18"):
            acts = parse_ledger(future_txt, now)
            self.assertFalse([a for a in acts if a["kind"] == "expense"], f"未来/假设消费不应入账: {future_txt}")

    async def test_adversarial_generic_draft_revision_and_zombie_cleanup(self):
        # 1. 对抗泛化：黄瓜送人了（任意食材、不改金额纯剔除）
        r1 = await self.send("买了黄瓜2根和豆腐2盒花了18元", kind="voice")
        self.assertIn("待确认", r1)
        r2 = await self.send("黄瓜送人了，其他照办", kind="voice")
        self.assertIn("18.00", r2)
        self.assertIn("黄瓜不入库", r2)
        # 校验豆腐正常入库、黄瓜未入库
        stock = await self.send("/库存")
        self.assertIn("豆腐", stock)
        self.assertNotIn("黄瓜", stock)

        # 2. 对抗泛化：五花肉送人了 + 18.5（无“块/元”）
        r3 = await self.send("买了五花肉500克和菠菜一把花了25元")
        self.assertIn("待确认", r3)
        r4 = await self.send("26.5，五花肉送人了，其他照办")
        self.assertIn("26.50", r4)
        self.assertIn("五花肉不入库", r4)
        stock2 = await self.send("/库存")
        self.assertIn("菠菜", stock2)
        self.assertNotIn("五花肉", stock2)

        # 3. 修改任意食材复合数量：“西红柿改成两个半”
        r5 = await self.send("冰箱有西红柿2个")
        self.assertIn("待确认", r5)
        r6 = await self.send("西红柿改成两个半")
        self.assertIn("西红柿2.5个", r6)
        r7 = await self.send("确认")
        self.assertIn("已更新", r7)

        # 4. 僵尸单自动作废：草稿创建后库存被另一操作修改，确认时遇版本冲突自动作废旧草稿
        r8 = await self.send("冰箱有鸡蛋6个")
        self.assertIn("待确认", r8)
        with self.bot.family.db.tx() as conn:
            conn.execute("UPDATE households SET inventory_ver = inventory_ver + 1")
            conn.execute(
                """INSERT INTO ingredients_inventory(household_id,std_name,raw_name,category,quantity,unit,freshness_tier,storage_zone,status,updated_at)
                   VALUES ('home_default','鸡蛋','鸡蛋','蛋奶豆制',110,'克',3,'冷藏','in_stock','2026-12-29T10:00:00')"""
            )
        r9 = await self.send("确认")
        self.assertIn("已自动作废", r9)
        with self.bot.family.db.read() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM family_pending").fetchone()[0], 0)

    async def test_multi_adult_co_admin_and_private_ledger_isolation(self):
        # 1. 妻子(co_admin) 与 丈夫(admin) 共同录入学习任务与勾选完成，实时同步且不被 ledger 劫持！
        r_w1 = await self.send("孩子今天背诵古诗《静夜思》", user="wife_wx")
        self.assertIn("待确认", r_w1)
        r_w2 = await self.send("确认", user="wife_wx")
        self.assertIn("静夜思", r_w2)
        # 丈夫口述进度 “古诗背了两遍” -> 直接勾选完成学习任务，而非写成私人日记！
        r_m1 = await self.send("古诗背了两遍", user="owner_wx")
        self.assertIn("已完成 1/1", r_m1)
        # 夫妻共享厨房库存实时同步
        r_w3 = await self.send("买了鲜虾10只", user="wife_wx")
        self.assertIn("待确认", r_w3)
        await self.send("确认", user="wife_wx")
        stock_owner = await self.send("/库存", user="owner_wx")
        self.assertIn("鲜虾", stock_owner)

        # 2. 行级私账隔离：丈夫记私账 499，妻子记私账 28，家庭公共账 42.5
        await self.send("买键盘花了499元", user="owner_wx")
        await self.send("喝咖啡花了28元", user="wife_wx")
        await self.send("家庭公共买菜花了42.5元", user="wife_wx")
        await self.send("确认", user="wife_wx")

        # 丈夫流水看不到妻子私账 28，妻子流水看不到丈夫私账 499
        led_owner = await self.send("/流水", user="owner_wx")
        led_wife = await self.send("/流水", user="wife_wx")
        self.assertIn("499.00", led_owner)
        self.assertNotIn("28.00", led_owner)
        self.assertIn("28.00", led_wife)
        self.assertNotIn("499.00", led_wife)

        # 服务端行级查询越权必须抛 PermissionError (403)
        with self.assertRaises(PermissionError):
            self.bot.family.ledger.query_entries_for_actor("wife", view="private", owner_filter="me")
        with self.assertRaises(PermissionError):
            self.bot.family.ledger.query_entries_for_actor("me", view="private", owner_filter="wife")
        shared_for_owner = self.bot.family.ledger.query_entries_for_actor("me", view="shared")
        self.assertEqual([r["amount_cents"] for r in shared_for_owner], [4250])

        # 3. 普通日记可撤销
        r_ev = await self.send("/日记 今天带宝宝去公园很开心", user="owner_wx")
        self.assertIn("#", r_ev)
        ev_id = int(r_ev.split("#")[1].split()[0])
        r_void = await self.send(f"/撤账 #{ev_id}", user="owner_wx")
        self.assertIn("待确认", r_void)
        r_void_ok = await self.send("确认", user="owner_wx")
        self.assertIn("已撤销", r_void_ok)

    async def test_layer0_privacy_and_layer1_parallel_tools(self):
        # 启用远程 Layer 1（指向本地 Mock HTTP Server）
        self.bot.family.ai.policy.update(
            allow_api=True, allow_remote_intent=True, allow_loopback_api_for_test=True,
            monthly_budget_usd=90.0, warn_budget_usd=75.0, per_call_budget_usd=0.50,
        )
        from ai_gateway import OpenAIAPIProvider
        mock_openai = OpenAIAPIProvider({
            "enabled": True,
            "base_url": self.mock_base,
            "api_key": "sk-mock-stage2-only",
            "text_model": "gpt-4.1-mini",
            "use_system_proxy": False,
        })
        self.bot.family.ai.providers.insert(0, mock_openai)
        self.bot.family.ai._sync_health_rows_with_config()
        self.bot.family.ai.usage.monthly_limit_usd = 90_000_000
        self.bot.family.ai.usage.call_limit_usd = 500_000

        # 1. Layer 0 隐私硬防线：#私密 与身份证号 0 字节外发远程！
        MockToolCallingServer.calls.clear()
        r_priv1 = await self.send("银行卡密码：88481234 #私密")
        self.assertIn("收件箱", r_priv1)
        r_priv2 = await self.send("我的身份证号 110101199001011234 备忘")
        self.assertIn("收件箱", r_priv2)
        self.assertEqual(len(MockToolCallingServer.calls), 0, "私密信息严禁调用远程模型")

        # 2. Layer 1 Parallel Tool Calling 多意图 + 裁决闸门（同时包含有效消费、入库、以及模型幻觉未来消费被拦截）
        MockToolCallingServer.next_tool_calls = [
            {
                "id": "tc1", "type": "function",
                "function": {
                    "name": "record_ledger",
                    "arguments": json.dumps({
                        "kind": "expense", "amount": 36.5, "category": "买菜",
                        "desc": "买黄瓜和排骨", "date": datetime.now().date().isoformat(),
                        "visibility": "shared", "raw_span": "买了黄瓜和排骨花了36.5元",
                    }, ensure_ascii=False),
                },
            },
            {
                "id": "tc2", "type": "function",
                "function": {
                    "name": "update_inventory",
                    "arguments": json.dumps({
                        "mode": "add",
                        "items": [
                            {"name": "黄瓜", "quantity": 2, "unit": "根", "storage_zone": None},
                            {"name": "排骨", "quantity": 5, "unit": "块", "storage_zone": None},
                        ],
                        "raw_span": "买了黄瓜和排骨",
                    }, ensure_ascii=False),
                },
            },
            {
                "id": "tc3", "type": "function",
                "function": {
                    "name": "record_ledger",
                    "arguments": json.dumps({
                        "kind": "expense", "amount": 999.0, "category": "购物",
                        "desc": "幻觉未来消费", "date": datetime.now().date().isoformat(),
                        "visibility": "private", "raw_span": "明天要花999买电脑",
                    }, ensure_ascii=False),
                },
            },
        ]
        r_t1 = await self.send("今天买了黄瓜和排骨花了36.5元，明天要花999买电脑")
        self.assertIn("36.50", r_t1)
        self.assertIn("黄瓜2根", r_t1)
        self.assertIn("排骨5块", r_t1)
        self.assertNotIn("999", r_t1, "未来消费分句必须被本地确定性裁决闸门拦截")
        self.assertEqual(len(MockToolCallingServer.calls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
