"""V3 个人日记与账务离线自测。运行 .venv/bin/python tests/selftest_ledger.py"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from domains.identity import IdentityService
from domains.ledger import LedgerService, parse_cents
from storage.db import Database


class LedgerTest(unittest.TestCase):
    now = datetime(2026, 12, 15, 22)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.vault = self.root / "private"
        self.vault.mkdir()
        self.db = Database(self.root / "db")
        for hid in ("home", "other"):
            IdentityService(self.db, {"id": hid}, [
                {"name": "我", "id": "me", "role": "admin"},
                {"name": "家人", "id": "member", "role": "member"},
                {"name": "孩子", "id": "kid", "role": "profile_only", "age_group": "child"},
            ])
        self.ledger = LedgerService(self.db, "home")
        self.index = 0

    def candidate(self, text, member="me"):
        (a,) = self.ledger.parse(text, self.now)
        return self.ledger.prepare(member, a, self.now)

    def commit(self, a, member="me", source=None):
        self.index += 1
        with self.db.tx() as conn:
            return self.ledger.apply(conn, member, a, source or f"s{self.index}", self.now)

    def record(self, text, member="me"):
        return self.commit(self.candidate(text, member), member)

    def test_numbers(self):
        for case, expected in [("十八块五", 1850), ("46 块 8", 4680), ("¥12.36", 1236),
                               ("一百零一元二角五分", 10125), ("十二点五元", 1250),
                               ("０.０１", 1), ("两千零五元六分", 200506), ("0.1", 10)]:
            self.assertEqual(parse_cents(case), expected)
        for bad in ("-3", "三十多", "0.001", "1e3", "0", "NaN", "1.0块3", "一百二", "8美元", "12个"):
            with self.assertRaises(ValueError):
                parse_cents(bad)

    def test_informal_language(self):
        a = self.candidate("我买了十个鸡蛋花了十八，今晚我不吃，孩子口算挪到八点")
        self.assertEqual((a["amount_cents"], a["category"]), (1800, "买菜"))
        corrected = self.ledger.correct_pending([a], "十八块五，蛋送人了，其他照办")
        self.assertEqual(corrected[0]["amount_cents"], 1850)
        self.assertEqual(a["amount_cents"], 1800)
        self.assertFalse(self.candidate("买菜花了38")["needs_confirmation"])
        self.assertEqual(self.candidate("我给孩子买书花了38")["category"], "教育")
        self.assertEqual(self.candidate("买了 10 个鸡蛋和两盒豆腐，共 28 元")["amount_cents"], 2800)
        self.assertIn("学习", self.record("今天读了半小时书"))
        self.assertNotIn("净消费", self.record("/流水"))
        for case in ("明天买菜预算 38", "奶奶说今天买菜花了38", "我没花38", "作业题：鸡蛋18元", "工作：午饭18",
                     "小明花了38", "花了两小时", "买了十个鸡蛋", "今天午饭18 #工作", "打车花了38吗？"):
            self.assertEqual(self.ledger.parse(case, self.now), [], case)
        for case in ("给小张200", "午饭花了 12 美元", "午饭花了-8", "午饭花了1.003"):
            a = self.candidate(case)
            self.assertEqual(a["kind"], "ledger_clarify", case)
            with self.assertRaises(ValueError):
                self.commit(a)
        self.assertEqual(self.candidate("上周五买菜花了38")["date"], "2026-12-11")
        self.assertEqual(self.candidate("十二月八日打车花了28")["date"], "2026-12-08")

    def test_complete_pending_amount(self):
        self.assertEqual(self.candidate("打车花了十几块")["kind"], "expense_pending")
        self.assertIn("金额待补", self.record("昨天打车三十多"))
        report = self.record("/流水 昨天")
        self.assertIn("金额待补", report)
        self.assertNotIn("净消费", report)
        self.assertNotIn("打车", self.record("/流水 昨天", "member"))
        self.assertEqual(self.candidate("/共享账 1")["kind"], "ledger_clarify")
        self.assertEqual(self.candidate("昨天打车补记三十五元", "member")["kind"], "ledger_clarify")
        spoken = self.candidate("昨天打车补记三十五元")
        typed = self.candidate("/改账 1 35")
        self.assertEqual(spoken["kind"], "ledger_complete")
        self.assertEqual(typed["kind"], "ledger_complete")
        self.assertTrue(spoken["needs_confirmation"])
        self.assertIn("补记", self.commit(spoken))
        with self.assertRaises(ValueError):
            self.commit(typed)
        report = self.record("/流水 昨天")
        self.assertIn("净消费 35.00 元", report)
        self.assertNotIn("金额待补", report)
        self.assertNotIn("净消费", self.record("/流水 今天"))
        self.assertEqual(self.candidate("交通补记38元")["kind"], "ledger_clarify")

    def test_diary_only(self):
        self.record("买菜花了38")
        self.record("/共享账 1")
        change = self.candidate("刚才那条只留日记")
        self.assertTrue(change["needs_confirmation"])
        self.assertIn("38.00", change["summary"])
        self.assertIn("保留私人日记", change["summary"])
        self.assertIn("净消费 38.00", self.record("/流水"))
        self.assertIn("保留私人日记", self.commit(change))
        report = self.record("/流水")
        self.assertIn("买菜花了38", report)
        self.assertNotIn("净消费", report)
        self.assertNotIn("买菜", self.record("/家庭账", "member"))
        self.assertEqual(self.candidate("/共享账 1")["kind"], "ledger_clarify")

    def test_group(self):
        text = "昨天带孩子去了公园，打车花了28，回家买菜46块8。他第一次自己骑完了一圈。"
        original = self.ledger.parse(text, self.now)
        self.assertTrue(all(a["needs_confirmation"] for a in original))
        self.assertEqual([a["kind"] for a in original], ["event", "expense", "expense", "event"])
        corrected = self.ledger.correct_pending(original, "打车改成二十六，两笔都记上。")
        with self.db.tx() as conn:
            for i, a in enumerate(json.loads(json.dumps(corrected))):
                self.ledger.apply(conn, "me", a, f"r{i}", self.now)
        report = self.record("昨天干了什么")
        self.assertIn("净消费 72.80 元", report)
        self.assertIn("第一次自己骑完", report)
        self.assertIn("净消费 26.00 元", self.record("/查账 昨天 交通"))
        with self.assertRaises(ValueError):
            with self.db.tx() as conn:
                self.ledger.apply(conn, "me", self.candidate("今天买菜花了38"), "today1", self.now)
                self.ledger.apply(conn, "me", dict(corrected[1], amount_cents=-1), "today2", self.now)
        self.assertIn("暂无记录", self.record("今天花了多少"))

    def test_privacy_and_old_data(self):
        with self.db.tx() as conn:
            conn.execute("""INSERT INTO ledger_entries(household_id,member_id,tx_date,amount,category_l1,created_at)
                            VALUES('home','me','2026-12-15',99.97,'历史','old')""")
        self.ledger = LedgerService(self.db, "home")
        self.assertIn("暂无记录", self.record("/流水"))
        self.assertIn("暂无记录", self.record("/家庭账"))
        self.record("/日记 和朋友聊了私事")
        self.record("打车花了38")
        self.assertIn("暂无记录", self.record("/流水", "member"))
        self.assertIn("暂无记录", self.record("/家庭账", "member"))
        with self.assertRaises(ValueError):
            self.record("/流水", "kid")
        self.record("/共享账 2")
        summary = self.record("/家庭账", "member")
        self.assertIn("38.00", summary)
        self.assertNotIn("私事", summary)
        self.assertNotIn("#2", summary)
        other = LedgerService(self.db, "other")
        with self.db.tx() as conn:
            self.assertIn("暂无记录", other.apply(conn, "me", other.parse("/家庭账", self.now)[0], "q", self.now))
        self.record("/取消共享 2")
        self.assertIn("暂无记录", self.record("/家庭账", "member"))
        self.assertEqual(self.candidate("/撤账 2", "member")["kind"], "ledger_clarify")
        self.record("/日记 私人", "member")
        self.record("打车花了38", "member")
        with self.assertRaises(ValueError):
            self.commit(self.candidate("/改账 2 30"), "member")

    def test_duplicates_and_versions(self):
        first = self.candidate("买菜花了38")
        self.assertFalse(first["needs_confirmation"])
        result = self.commit(first, source="voice")
        self.assertEqual(result, self.commit(first, source="voice"))
        with self.assertRaises(ValueError):
            self.commit(dict(first, amount_cents=2560), source="voice")
        duplicate = self.candidate("买菜花了38")
        self.assertTrue(duplicate["needs_confirmation"])
        stale = self.candidate("/撤账 1")
        self.assertIn("36.00", self.record("刚才买菜多记了两块"))
        with self.assertRaises(ValueError):
            self.commit(stale)
        self.commit(duplicate)
        self.assertEqual(self.candidate("刚才是十八块五")["kind"], "ledger_clarify")
        self.assertIn("净消费 74.00", self.record("/流水"))
        self.record("/撤账 1")
        self.assertIn("净消费 38.00", self.record("/流水"))
        self.now += timedelta(minutes=7)
        self.assertEqual(self.candidate("刚才是十八块五")["kind"], "ledger_clarify")
        self.assertIn("18.50", self.record("/改账 2 18.5"))

    def test_financial_directions(self):
        self.record("十一月三十日买菜38")
        self.record("收入1000元")
        self.record("垫付100元")
        self.record("收到报销100元")
        self.record("转账100元")
        self.record("/退款 1 20")
        self.assertIn("净消费 -20.00", self.record("/流水 本月"))
        self.assertIn("净消费 38.00", self.record("上个月买菜花了多少"))
        for cmd in ("/退款 1 20", "/撤账 1", "/改账 1 19", "/退款 6 1", "/共享账 1"):
            self.assertEqual(self.candidate(cmd)["kind"], "ledger_clarify", cmd)
        self.record("/撤账 6")
        self.assertIn("净消费 0.00", self.record("/流水 本月"))

    def test_day_projection(self):
        self.record("打车花了28")
        self.record("/日记 开心！ ![不加载](https://example.invalid/test)")
        with self.assertRaises(ValueError):
            self.ledger.project_pending("member", self.vault)
        (note,) = self.ledger.project_pending("me", self.vault)
        self.assertIn("28.00", note.read_text())
        self.assertNotIn("![不加载]", note.read_text())
        self.assertEqual([], self.ledger.project_pending("me", self.vault))
        with note.open("a") as f:
            f.write("手写保留")
        self.record("/改账 1 26")
        self.ledger.project_pending("me", self.vault)
        original = note.read_text()
        self.assertIn("手写保留", original)
        self.assertIn("26.00", original)
        note.write_text(original.replace("26.00", "12.00"))
        self.record("/撤账 1")
        with self.assertRaises(ValueError):
            self.ledger.project_pending("me", self.vault)
        self.assertIn("12.00", note.read_text())
        note.write_text(original)
        self.assertEqual([note], self.ledger.project_pending("me", self.vault))
        self.assertNotIn("26.00", note.read_text())

    def test_concurrent_replay(self):
        a = self.candidate("打车花了28")
        with ThreadPoolExecutor(3) as pool:
            receipts = list(pool.map(lambda i: self.commit(a, source="same"), range(5)))
        self.assertEqual(len(set(receipts)), 1)
        self.assertIn("净消费 28.00", self.record("/流水"))


if __name__ == "__main__":
    unittest.main()
