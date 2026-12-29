#!/usr/bin/env python3
"""V3.1 极简每日学习任务清单自测（单表 study_tasks + 4 动作 + 作业图废话过滤 + Obsidian Checkbox 投影）。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from domains.identity import IdentityService
from domains.study_tasks import StudyTasksService, extract_clean_homework_items
from storage import Database


class StudyTasksV31Test(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.now = datetime(2026, 12, 29, 15, 30)
        self.db = Database(self.root / "data")
        self.ids = IdentityService(
            self.db,
            {"id": "house"},
            [
                {"id": "me", "name": "我", "role": "admin", "age_group": "adult"},
                {"id": "wife", "name": "妻子", "role": "co_admin", "age_group": "adult"},
                {"id": "grandma", "name": "奶奶", "role": "profile_only", "age_group": "elder"},
                {"id": "kid", "name": "宝宝", "role": "profile_only", "age_group": "child", "child_age_years": 6},
            ],
        )
        self.study = StudyTasksService(self.db, "house")

    def test_homework_noise_filtering(self):
        ocr_text = (
            "各位家长好，今天作业如下：\n"
            "1. 数学练习册第 12 页\n"
            "2. 英语没有作业\n"
            "3. 背诵古诗《静夜思》\n"
            "4. 完成后请家长群里打卡签字\n"
            "5. 英语单词听写 10 个"
        )
        items = extract_clean_homework_items(ocr_text)
        titles = [i["title"] for i in items]
        self.assertEqual(len(titles), 3, titles)
        self.assertTrue(any("数学练习册第 12 页" in t for t in titles))
        self.assertTrue(any("静夜思" in t for t in titles))
        self.assertTrue(any("单词听写" in t for t in titles))
        self.assertFalse(any("没有作业" in t or "打卡" in t for t in titles))

    def test_four_actions_co_admin_and_obsidian_projection(self):
        today = self.now.date().isoformat()
        with self.db.tx() as conn:
            # 1. add（妻子录入）
            r_add = self.study.apply(
                conn,
                "wife",
                {
                    "kind": "study_add",
                    "op": "add",
                    "date": today,
                    "items": [
                        {"title": "数学练习册第12页", "subject": "数学"},
                        {"title": "背诵古诗《静夜思》", "subject": "语文"},
                    ],
                },
                "src1",
                self.now,
            )
            self.assertIn("已记录 2 项", r_add)

            # 2. toggle（丈夫勾选完成）
            r_tog = self.study.apply(
                conn,
                "me",
                {"kind": "study_toggle", "op": "toggle", "date": today, "keyword": "古诗", "done": True},
                "src2",
                self.now,
            )
            self.assertIn("已完成 1/2", r_tog)

            # 3. edit（修改与删除）
            tasks = self.study.list_tasks(today, conn=conn)
            math_id = tasks[0]["id"]
            r_ed = self.study.apply(
                conn,
                "wife",
                {"kind": "study_edit", "op": "edit", "date": today, "task_id": math_id, "title": "数学练习册第12-13页"},
                "src3",
                self.now,
            )
            self.assertIn("第12-13页", r_ed)

            # 4. list
            r_ls = self.study.apply(conn, "me", {"kind": "study_list", "op": "list", "date": today}, "src4", self.now)
            self.assertIn("已完成 1/2", r_ls)

            # 5. 权限隔离：child 与 profile_only 禁止写操作
            with self.assertRaises(PermissionError):
                self.study.apply(conn, "grandma", {"kind": "study_add", "op": "add", "date": today, "items": [{"title": "测试"}]}, "src5", self.now)

        # 6. Obsidian Markdown Checkbox 投影
        vault = self.root / "vault"
        vault.mkdir()
        md_path = self.study.project_day_to_obsidian(vault, today)
        content = md_path.read_text("utf-8")
        self.assertIn("- [ ] [数学] 数学练习册第12-13页", content)
        self.assertIn("- [x] [语文] 背诵古诗《静夜思》", content)


if __name__ == "__main__":
    unittest.main(verbosity=2)
