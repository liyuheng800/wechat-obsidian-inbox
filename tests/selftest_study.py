#!/usr/bin/env python3
"""Exercise study planning with temporary SQLite and synthetic fixtures only."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from domains.identity import IdentityService
from domains.study import StudyService
from storage import Database


class StudyTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.now = datetime(2026, 12, 15, 15, 30)
        self.db = Database(Path(td.name))
        self.ids = IdentityService(self.db, {"id": "house"})
        self.study = StudyService(self.db, "house")

    def parse(self, text, **kwargs):
        parsed = self.study.parse(text, self.now, **kwargs)
        self.assertEqual(1, len(parsed), text)
        return json.loads(json.dumps(parsed[0]))

    def apply(self, action, source=None, actor="me"):
        with self.db.tx() as conn:
            return self.study.apply(conn, actor, action, source or uuid.uuid4().hex, self.now)

    def tell(self, text, **kwargs):
        return self.apply(self.parse(text, **kwargs))

    def test_ocr_deadline_and_rest(self):
        material = "明早交数学练习册第 12 页，语文课文朗读两遍"
        self.assertEqual("study_clarify", self.parse(material, source="ocr")["kind"])
        action = self.parse(material, source="ocr", notice_date=self.now.date())
        self.assertTrue(action["needs_confirmation"])
        reply = self.apply(action)
        self.assertIn("19:00–19:15 数学练习册第12页", reply)
        self.assertIn("19:20–19:30 语文课文朗读两遍", reply)
        self.assertIn("截止 2026-12-16 早上", reply)
        self.assertIn("已完成 0/2", self.tell(material, source="ocr", notice_date=self.now.date()))
        self.assertIn("19:00–19:30", self.tell("今晚七点开始，最多半小时，英语先不做"))
        reply = self.tell("今天只剩20分钟")
        self.assertIn("未排", reply)
        self.assertIn("课文", reply)
        self.assertIn("已完成 0/2", reply)
        self.assertIn("截止时间已过", self.tell("明早交数学课本第22页", source="ocr",
                                       notice_date=self.now.date() - timedelta(days=2)))

    def test_feedback_replay_and_stale(self):
        self.tell("孩子数学第3页，课文朗读三遍")
        move = self.parse("孩子课文改到八点")
        report = self.parse("数学做完了，课文只读了一遍")
        reply = self.apply(report, "report")
        self.assertIn("已完成 1/2", reply)
        self.assertIn("1/3遍", reply)
        self.assertEqual(reply, self.apply(report, "report"))
        with self.assertRaisesRegex(ValueError, "已有变化"):
            self.apply(move)
        self.assertIn("2/3遍", self.tell("课文又读了一遍"))
        self.assertIn("2/3遍", self.tell("课文一共读了两遍"))
        self.assertIn("已完成 2/2", self.tell("课文读完了"))
        self.assertIn("已完成 2/2", self.tell("孩子数学第3页，课文朗读三遍"))
        self.assertIn("已完成 2/2", self.tell("/学习"))
        self.assertEqual([], self.study.parse("我读了半小时书", self.now))
        self.assertEqual([], self.study.parse("孩子去公园买冰淇淋花了18元", self.now))
        self.assertEqual([], self.study.parse("今天只有十个鸡蛋", self.now))

    def test_receipt_fingerprint_and_migration(self):
        # Construct a separate, pre-fingerprint receipt table as on an upgrade.
        with self.db.tx() as conn:
            conn.execute("ALTER TABLE study_receipts RENAME TO unused_receipts")
            conn.execute("""CREATE TABLE study_receipts (
                household_id TEXT,actor_id TEXT,source_id TEXT,child_id TEXT,
                day TEXT,kind TEXT,reply TEXT,created_at TEXT,
                PRIMARY KEY(household_id,actor_id,source_id))""")
            conn.execute("""INSERT INTO study_receipts VALUES
                ('house','me','legacy','kid','2026-12-15','study_plan','old reply','2026-12-15')""")
        self.study = StudyService(self.db, "house")
        action = self.parse("孩子课文朗读三遍")
        with self.assertRaisesRegex(ValueError, "旧版学习记录"):
            self.apply(action, "legacy")
        result = self.apply(action, "new")
        self.study = StudyService(self.db, "house")
        reordered = dict(reversed(list(action.items())))
        self.assertEqual(result, self.apply(reordered, "new"))
        changed = json.loads(json.dumps(action))
        changed["items"][0]["minutes"] += 10
        with self.assertRaisesRegex(ValueError, "同一来源"):
            self.apply(changed, "new")
        with self.db.read() as conn:
            rows = conn.execute("SELECT reply,action_hash FROM study_receipts ORDER BY source_id").fetchall()
            self.assertEqual("old reply", rows[0]["reply"])
            self.assertRegex(rows[1]["action_hash"], "^[a-f0-9]{64}$")
            self.assertEqual(1, conn.execute("SELECT COUNT(*) FROM study_versions").fetchone()[0])

    def test_ocr_requires_homework_instruction(self):
        for text in ("图书小票 数学练习册 单价 18.80", "语文作业本\n实付金额 ￥16.80", "口算练习册 15 元",
                     "今天没有作业", "数学老师说今天无书面作业", "英语作业已取消", "已完成数学作业",
                     "今日作业已经全部完成", "数学作业做完了", "课文朗读了两遍"):
            with self.subTest(text=text):
                action = self.parse(text, source="ocr", notice_date=self.now.date())
                self.assertEqual("study_clarify", action["kind"])
        self.assertIn("没有学习任务", self.tell("/学习"))
        action = self.parse("请完成数学练习册第12页", source="ocr")
        self.assertEqual("study_plan", action["kind"])
        self.assertTrue(action["items"][0]["required"])
        self.assertTrue(action["needs_confirmation"])
        self.assertIn("数学练习册第12页", self.apply(action))

    def test_partial_progress_survives_changes(self):
        self.tell("孩子课文朗读三遍")
        self.assertIn("1/3遍", self.tell("课文只读了一遍"))
        result = self.tell("今晚八点开始，最多半小时")
        self.assertIn("20:00–20:10 课文朗读三遍 1/3遍", result)
        self.assertIn("20:15–20:25 课文朗读三遍 1/3遍", self.tell("课文改到20:15"))
        self.assertIn("未排（已暂缓，必做仍保留） 课文朗读三遍 1/3遍", self.tell("今天先停"))
        self.assertIn("20:00–20:10 课文朗读三遍 1/3遍", self.tell("今天恢复学习"))
        self.assertIn("未排（已暂缓，必做仍保留） 课文朗读三遍 1/3遍", self.tell("课文先不做"))
        self.assertIn("未排（已暂缓，必做仍保留） 课文朗读三遍 2/3遍", self.tell("课文又读了一遍"))
        self.assertIn("已完成 1/1", self.tell("课文读完了"))
        self.assertIn("已完成 课文朗读三遍 3/3遍", self.tell("今天先停"))

    def test_priority_and_move(self):
        self.tell("孩子选做英语听读十分钟")
        self.tell("孩子今天口算十分钟")
        self.assertIn("19:00–19:10 口算", self.tell("今天学习计划"))
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.tell("口算改到19:15")
        self.assertIn("20:00–20:10 口算", self.tell("孩子口算挪到八点"))
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.tell("今晚只有半小时")
        self.assertIn("20:00–20:10 口算", self.tell("今天学习计划"))
        self.assertIn("今天跳过", self.tell("英语先不做"))
        self.assertEqual("study_clarify", self.parse("孩子口算改到25:30")["kind"])
        self.assertIn("19:00–19:15 第12页", self.tell("今天只做第12页，读十分钟绘本，别加别的。"))

    def test_questions_and_page_numbers(self):
        result = self.tell("明早八点交数学练习册第13页", source="ocr", notice_date=self.now.date())
        self.assertIn("截止 2026-12-16 08:00", result)
        for text in ("数学做完了吗", "数学做完没有", "孩子数学是不是完成了？", "数学改到八点吗"):
            self.assertEqual("study_query", self.parse(text)["kind"])
            self.assertIn("已完成 0/1", self.tell(text))
        with self.assertRaisesRegex(ValueError, "没有找到"):
            self.tell("数学第3页做完了")
        self.tell("孩子数学练习册第3页")
        self.assertIn("已完成 1/2", self.tell("数学第3页做完了"))
        self.assertIn("暂停", self.tell("今天先停"))
        self.assertNotIn("暂停", self.tell("今天恢复学习"))
        self.assertEqual("study_clarify", self.parse("明早交数学第7页，周五交语文第22页")["kind"])

    def test_goal_and_ai(self):
        self.assertEqual("study_clarify", self.study.suggest("朗读", self.now)[0]["kind"])
        self.tell("工作日想让孩子养成每天读书的习惯，家里有这几本书。")
        self.assertIn("读书，说说读到的内容", self.tell("今天学习计划"))
        self.assertIn("家庭目标·可选", self.tell("按目标安排今天的学习"))
        action = self.study.suggest("选一个角色，讲讲它的故事", self.now)[0]
        self.assertTrue(action["needs_confirmation"])
        self.assertIn("AI 建议·可选", self.apply(action))
        self.assertIn("没有学习任务", self.tell("/学习 2026-12-19"))
        self.tell("暂停学习目标")
        self.assertIn("没有学习任务", self.tell("明天的学习计划"))

    def test_scope_and_rollback(self):
        self.ids.upsert_member("other", "姐姐", "child")
        self.assertEqual("study_clarify", self.parse("孩子今天口算十分钟")["kind"])
        action = self.parse("姐姐口算十分钟")
        self.assertEqual("other", action["child_id"])
        with self.assertRaises(PermissionError):
            self.apply(action, actor="grandma")
        with self.assertRaises(PermissionError):
            self.apply(action, actor="kid")
        IdentityService(self.db, {"id": "other-house"})
        other = StudyService(self.db, "other-house")
        with self.assertRaises(PermissionError), self.db.tx() as conn:
            other.apply(conn, "me", action, "q", self.now)
        with self.assertRaises(RuntimeError), self.db.tx() as conn:
            self.study.apply(conn, "me", action, "rollback", self.now)
            raise RuntimeError()
        self.assertIn("没有学习任务", self.tell("/学习 姐姐"))
        self.apply(action)
        self.assertIn("口算", self.tell("/学习 姐姐"))
        self.assertIn("没有学习任务", self.tell("/学习", child_id="kid"))

    def test_shared_companion(self):
        self.ids.upsert_member("other", "妹妹", "child")
        self.tell("妹妹老人陪读绘本十分钟")
        self.assertIn("19:10–19:20", self.tell("老人陪读绘本十分钟", child_id="kid"))
        with self.db.tx() as conn:
            self.study.set_busy(conn, "me", "grandma", self.now.date(), [(1140, 1200)], self.now)
        q1 = self.tell("/学习", child_id="kid")
        q2 = self.tell("/学习 妹妹")
        self.assertTrue(any("20:00–20:10" in q for q in (q1, q2)))
        self.assertTrue(any("20:10–20:20" in q for q in (q1, q2)))
        self.assertNotIn("19:00–19:10", q1 + q2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
