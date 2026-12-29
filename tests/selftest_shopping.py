#!/usr/bin/env python3
"""Exercise procurement and replenishment entirely with local synthetic data."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ai_gateway.usage import request_scope
from domains.kitchen_controller import KitchenHubController


class ShoppingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.today = date.today()
        self.monday = self.today - timedelta(days=self.today.weekday())
        self.members = [
            dict(id="me", name="甲", role="admin", age_group="adult", wxpusher_uid="UID_A"),
            dict(id="buyer", name="乙", role="member", age_group="adult", wxpusher_uid="UID_B"),
            dict(id="other", name="丙", role="member", age_group="adult", wxpusher_uid="UID_C"),
            dict(id="elder", name="老人", role="member", age_group="elder", wxpusher_uid="UID_D"),
            dict(id="kid", name="儿童", role="profile_only", age_group="child", wxpusher_uid="UID_E"),
        ]
        self.cfg = dict(wxpusher_app_token="TEST", wxpusher_topic_ids=[100], pushplus_token="TEST",
                        shopping_member_ids=["me", "buyer", "elder", "kid"])
        self.calls = []
        self.refused = set()
        root = Path(tmp.name)
        with patch("elder_delivery.media_pipeline.detect_macos_zh_voice", return_value=""), \
             patch("elder_delivery.media_pipeline.resolve_ffmpeg", return_value=""):
            self.hub = KitchenHubController(root/"db", root/"vault", {"id": "test"}, self.members, {}, self.cfg)
        self.shop = self.hub.shopping
        self.db = self.hub.db
        self.k = self.hub.kitchen

        def send(target, title, lines):
            self.calls.append((target, title, lines))
            return "failed" if target[1] in self.refused else "accepted"

        self.hub.broadcaster.send_target = send
        self.pid = self.seed(self.monday)

    def seed(self, monday, status="published"):
        week = self.k.week_key_for_monday(monday)
        pid = self.k.make_plan_uid(week, status)
        slots = self.hub.identity.resolve_week_schedule(monday)
        meals = json.dumps([dict(name="蛋汤", steps=["煮熟"],
            ingredients=[dict(name="鸡蛋", quantity=1, unit="个"),
                         dict(name="豆腐", quantity=2, unit="盒"),
                         dict(name="土豆", quantity=50, unit="克")])])
        with self.db.tx() as conn:
            conn.execute("""INSERT INTO meal_plans
                (id,household_id,week_key,week_start,week_end,status,revision,plan_json,created_at)
                VALUES(?,'test',?,?,?,?,1,'{}',?)""",
                         (pid, week, monday.isoformat(), (monday+timedelta(days=6)).isoformat(),
                          status, self.db.now_iso()))
            for slot in slots:
                if slot.enabled:
                    conn.execute("""INSERT INTO meal_plan_items
                        (plan_id,meal_date,weekday_key,meal_type,diners_json,spec,dishes_json)
                        VALUES(?,?,?,?,?,?,?)""", (pid, slot.meal_date, slot.weekday_key, slot.meal_type,
                                                 json.dumps(slot.diner_names), slot.spec, meals))
        return pid

    def test_purchases_have_provenance(self):
        self.assertIn("鸡蛋", self.shop.waiting(self.today))
        candidate = self.shop.parse_purchase("买到两盒豆腐，土豆没买到", self.today)
        self.assertTrue(candidate["needs_confirmation"])
        with self.db.tx() as conn:
            result = self.shop.record(conn, "buyer", candidate, "first")
        self.assertIn("仍缺 土豆", result)
        with self.db.tx() as conn:
            self.assertEqual(result, self.shop.record(conn, "buyer", candidate, "first"))
        with self.db.read() as conn:
            stock = list(conn.execute("SELECT * FROM kitchen_stock_events"))
            self.assertEqual(1, len(stock))
            # V3.1 单一真源：豆腐 2盒 精确折算为 700克
            self.assertEqual(700.0, stock[0]["quantity"])
            receipts = conn.execute("SELECT * FROM shopping_receipts").fetchall()
            self.assertEqual([stock[0]["id"]], json.loads(receipts[0]["stock_event_ids"]))
            self.assertEqual(["土豆"], json.loads(receipts[0]["missing_items"]))
        before = self.k.get_plan_bundle(self.pid)
        self.assertEqual(700.0, next(s["in_stock_qty"] for s in before["shopping"] if s["std_name"] == "豆腐"))
        with self.assertRaisesRegex(ValueError, "已变动"), self.db.tx() as conn:
            self.shop.record(conn, "buyer", candidate, "stale")
        self.assertIsNone(self.shop.parse_purchase("买了十个鸡蛋花了十八，今晚我不吃，孩子口算挪到八点", self.today))
        self.assertIsNone(self.shop.parse_purchase("买到了鸡蛋两个，花了30元", self.today))
        for text in ("已购鸡蛋", "已购鸡蛋两个吗？", "已购鸡蛋两个，鸡蛋没买到", "已购牛奶1升"):
            self.assertEqual("shopping_clarify", self.shop.parse_purchase(text, self.today)["kind"], text)

    def test_command_and_rollback(self):
        def command(text):
            return asyncio.run(self.hub.handle_text_command("owner", text, bot_owner_uid="owner"))

        self.assertIn("鸡蛋", command("/待买 本周"))
        with request_scope("receipt_demo"):
            first = command("/已购 鸡蛋30个")
            self.assertIn("已登记", first)
            self.assertEqual(first, command("/已购 鸡蛋30个"))
        self.assertNotIn("鸡蛋 建议", command("/待买"))
        action = self.shop.parse_purchase("已购土豆一斤", self.today)
        for actor in ("other", "elder", "kid", "unknown"):
            with self.assertRaises(PermissionError), self.db.tx() as conn:
                self.shop.record(conn, actor, action, "denied")
        with self.assertRaises(RuntimeError), self.db.tx() as conn:
            self.shop.record(conn, "me", action, "test")
            raise RuntimeError("rollback")
        with self.db.read() as conn:
            self.assertEqual(1, conn.execute("SELECT count(*) FROM shopping_receipts").fetchone()[0])
            self.assertEqual(1, conn.execute("SELECT count(*) FROM kitchen_stock_events").fetchone()[0])

    def test_unweighed_stock_is_not_a_buy_suggestion(self):
        # V3.1：牛腩需求以克计，冷冻实物以“袋”计（未定克重），保留已知克重抵扣并提示待核重，不猜测每袋重量。
        dish = [dict(name="炖牛腩", steps=["炖软"], ingredients=[dict(name="牛腩", quantity=100, unit="克")])]
        with self.db.tx() as conn:
            conn.execute("UPDATE meal_plan_items SET dishes_json=? WHERE plan_id=?", (json.dumps(dish), self.pid))
        self.k.upsert_inventory_items([dict(name="牛腩", quantity=2, unit="袋"),
                                       dict(name="牛腩", quantity=50, unit="克")])
        plan = self.k.get_plan_bundle(self.pid)
        row, = plan["shopping"]
        self.assertIn("已抵50克", row["stock_check"])
        self.assertEqual(0, row["display_buy_qty"])
        self.assertTrue(self.hub.push_shopping_reminder())
        text = self.hub.projector.project_weekly_menu(plan).read_text("utf-8")
        for output in (self.shop.waiting(self.today), str(self.calls), text):
            self.assertIn("待核重", output)
            self.assertIn("2袋未换算", output)
            self.assertNotIn("建议买", output)
            self.assertNotIn("周三补", output)
            self.assertNotIn("无需额外采购", output)
        self.k.deduct_inventory("牛腩2袋")
        self.assertIn("牛腩 建议买", self.shop.waiting(self.today))
        self.assertNotIn("待核重", self.shop.waiting(self.today))
        self.assertNotIn("未计入重量", self.k.get_plan_bundle(self.pid)["low_stock_reason"])

    def test_targeted_reminders(self):
        self.refused.add("UID_B")
        self.assertFalse(self.hub.push_shopping_reminder())
        self.refused.clear()
        self.assertTrue(self.hub.push_shopping_reminder())
        self.assertTrue(self.hub.push_shopping_reminder())
        self.assertCountEqual([("uid", "UID_A"), ("uid", "UID_B"), ("uid", "UID_B")],
                              [item[0] for item in self.calls])
        self.assertEqual(("uid", "UID_B"), self.calls[-1][0])
        self.assertNotIn("老人", str(self.calls))
        self.assertIn("鸡蛋 建议", str(self.calls))
        self.shop.purchase("me", "鸡蛋30个", "buy")
        self.assertTrue(self.hub.push_shopping_reminder())
        self.assertEqual(5, len(self.calls))
        self.assertNotIn("鸡蛋", str(self.calls[-1]))
        self.shop.purchase("me", "豆腐60盒，土豆2公斤", "resolved")
        self.assertFalse(self.hub.push_shopping_reminder())
        self.assertEqual(5, len(self.calls))
        with self.db.read() as conn:
            audit = list(conn.execute("SELECT * FROM menu_push_attempts WHERE purpose='shopping'"))
            self.assertEqual(5, len(audit))

    def test_scope_and_version_race(self):
        self.shop.buyers.clear()
        self.assertFalse(self.hub.push_shopping_reminder())
        self.shop.buyers.add("buyer")
        with self.db.tx() as conn:
            conn.execute("UPDATE members SET wxpusher_uid='UID_B' WHERE id='elder'")
        self.assertFalse(self.hub.push_shopping_reminder())
        self.shop.buyers.add("me")
        real_claim = self.hub.deliveries._claim

        def race(*args, **kwargs):
            with self.db.tx() as conn:
                conn.execute("UPDATE meal_plans SET revision=revision+1")
            return real_claim(*args, **kwargs)

        with patch.object(self.hub.deliveries, "_claim", side_effect=race):
            self.assertFalse(self.hub.push_shopping_reminder())
        self.assertEqual([], self.calls)
        with self.db.tx() as conn:
            conn.execute("UPDATE meal_plans SET status='draft'")
        self.assertFalse(self.hub.push_shopping_reminder())
        future = self.seed(self.monday + timedelta(days=14))
        self.assertFalse(self.hub.push_shopping_reminder())
        self.assertTrue(self.shop.remind(self.today, self.k.get_plan_bundle(future)))
        self.assertEqual(1, len(self.calls))


if __name__ == "__main__":
    unittest.main(verbosity=2)
