"""临时状态库和模拟通知，禁止访问实际配置、外部服务和桌面应用。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor
from ai_gateway.usage import UsageLedger
from domains.family_store import FamilyStore
from storage import Database

SECRET = "合成私密内容-SECRET"


class MonitorV3Tests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.now = datetime(2026, 11, 18, 9)
        self.cfg = SimpleNamespace(
            family_assistant={"enabled": True}, data_dir=self.root / "data", vault=self.root / "vault",
            household={"id": "home"}, menu_push={"morning_push_hour": 23}, members=[], use_system_proxy=False,
            backup_hour=3, report_hour=8, media_keep_days=14, ai={"policy": {"monthly_budget_cny": 1}},
        )
        folder = self.cfg.vault / SECRET
        folder.mkdir(parents=True)
        (folder / "2026-11-17 昨天.md").write_text(SECRET)
        self.db = Database(self.cfg.data_dir, vault_dir=self.cfg.vault)
        FamilyStore(self.db, SimpleNamespace(hid="home"))
        UsageLedger(self.db, {})
        private = patch.object(monitor, "BASE_DIR", self.root)
        private.start()
        self.addCleanup(private.stop)

    @staticmethod
    def _attempt(db, key, channel="local", day="2026-11-17", status="ok", reserved=0, cost=None):
        db.execute("""INSERT INTO ai_attempts(attempt_id,request_id,task_id,task_name,seq,
                   provider,channel,requested_model,started_utc,usage_day,status,reserved_micro,estimate_micro)
                   VALUES (?,?,?, ?,1,?,?, ?,?,?, ?,?,?)""",
                   (key, key, key, SECRET, SECRET, channel, SECRET, day + "T01:00:00+00:00",
                    day, status, reserved, cost))

    def test_aggregate_only(self):
        with self.db.tx() as db:
            db.executemany("""INSERT INTO family_receipts(source,household,member,request_id,received,
                        status,modality,transcription,updated,action_count)
                        VALUES (?,?,'me',?, ?,?,'voice','weixin','',?)""", [
                ("1", "home", SECRET, "2026-11-17T00:00:00", "done", 2),
                ("2", "home", SECRET, "2026-11-17T12:00:00", "followup", 21),
                ("3", "home", "q", "2026-11-17T23:59:59", "stats", 42),
                ("4", "home", "today", "2026-11-18T00:00:00", "done", 48),
                ("5", "other", "other", "2026-11-17T11:00:00", "done", 96)])
            self._attempt(db, "1")
            self._attempt(db, "2", "cli")
            self._attempt(db, "3", "api", status="failed")
            self._attempt(db, "4", "cli", day="2026-11-18")
            self._attempt(db, "5", SECRET)
            db.execute("""UPDATE ai_attempts SET usage_state='complete', total_tokens=42,
                       input_tokens=11, output_tokens=31 WHERE attempt_id='1'""")
            db.execute("""UPDATE ai_attempts SET usage_state='total_only',total_tokens=88 WHERE attempt_id='2'""")
        title, body = monitor.build_report(self.cfg, [monitor.Check("bot", SECRET, False, SECRET)], self.now)
        self.assertIn("1 项异常", title)
        for value in ("新增 1 篇", "请求 1 次，生效动作 2 项", "微信 1 次", "CLI 通过 1/1",
                      "本地 通过 1/1", "API 通过 0/1", "Token 42", "已知输入 11，输出 31", "Token 88",
                      "用量覆盖 0/1", "Token 未知"):
            self.assertIn(value, body)
        self.assertNotIn(SECRET, title + body)
        self.assertNotIn(str(self.root), body)

    def test_incomplete_disabled(self):
        self.cfg.data_dir = self.root / "missing"
        title, body = monitor.build_report(self.cfg, [], self.now)
        self.assertIn("监控不完整", body)
        self.assertNotIn("一切正常", title)
        self.assertFalse(self.cfg.data_dir.exists())
        del self.cfg.family_assistant
        self.assertEqual(monitor.family_checks(self.cfg, self.now), [])
        self.assertEqual(monitor.cleanup_family(self.cfg, self.now), (0, 0))
        title, body = monitor.build_report(self.cfg, [], self.now)
        self.assertNotIn("家庭助手", body)
        self.assertNotIn(SECRET, body)

    def test_usage_alerts(self):
        self.assertEqual(monitor.family_checks(self.cfg, self.now), [])
        with self.db.tx() as db:
            self._attempt(db, "API", "api", reserved=800000)
            db.execute("""INSERT INTO family_receipts(source,household,member,request_id,received,status,modality,updated)
                       VALUES ('source','home','me','id','2026-11-17T23:59:59','legacy_started','voice','')""")
            db.executemany("""INSERT INTO family_audit(household,created,decision,request_id)
                           VALUES ('home','2026-11-18T08:45:00',?,?)""",
                           [(kind, SECRET) for kind in ("denied", "chat_denied", "unbound")])
            db.execute("""INSERT INTO ai_provider_health(provider_id,status,updated_at)
                       VALUES (?,'exhausted','')""", (SECRET,))
        alarms = monitor.family_checks(self.cfg, self.now)
        self.assertEqual({c.key for c in alarms}, {
            "family_ai", "family_queue", "family_budget", "family_pending", "family_denied"})
        self.assertNotIn(SECRET, monitor.build_report(self.cfg, alarms, self.now)[1])

    def test_alert_safety_and_recovery(self):
        mail = Mock()
        mail.send.return_value = True
        unsafe = monitor.Check("bot", SECRET, False, SECRET)
        healthy = monitor.Check("bot", SECRET, True, SECRET, fixed=SECRET)
        with patch.object(monitor, "run_checks", side_effect=[[unsafe], [unsafe], [healthy]]), \
                patch.object(monitor, "do_backup", side_effect=[OSError(SECRET), True]), \
                self.assertLogs("kb-bot", level="INFO") as logs:
            for _ in range(3):
                monitor.run(self.cfg, mail, self.now)
        self.assertEqual(sum("日报" in call.args[0] for call in mail.send.call_args_list), 1)
        self.assertEqual(sum("告警：机器人" in call.args[0] for call in mail.send.call_args_list), 1)
        self.assertIn("已恢复：机器人", str(mail.send.call_args_list))
        self.assertNotIn(SECRET, str(mail.send.call_args_list) + str(logs.output) + str(monitor.load_state()))

    def test_retention_and_safety(self):
        self.cfg.family_assistant.update(telemetry_keep_days=3, unprocessed_keep_days=2)
        with self.db.tx() as db:
            self._attempt(db, "last", day="2026-10-30")
            self._attempt(db, "month", day="2026-11-01")
            self._attempt(db, "pending", "cli", "2026-10-30", status="pending")
            self._attempt(db, "api", "api", "2026-10-30", reserved=10)
            self._attempt(db, "paid", "api", "2026-10-30", reserved=10, cost=4)
            db.execute("INSERT INTO family_audit(household,created,decision,request_id) VALUES ('home','2020-01-01','denied','')")
            db.execute("INSERT INTO ai_route_decisions(request_id,task_name,provider,reason,created_utc) VALUES ('','','','','2026-10-01')")
        folder = self.cfg.data_dir / "unprocessed"
        folder.mkdir()
        old, new, link = [folder / ("a"*64 + f"-{n}.jpg") for n in range(3)]
        other = folder / "untouched.jpg"
        cutoff = (self.now - timedelta(days=4)).timestamp()
        for f in (old, new, other):
            f.write_bytes(b"x")
            stamp = self.now.timestamp() if f == new else cutoff
            os.utime(f, (stamp, stamp))
        link.symlink_to(other)
        self.assertEqual(monitor.cleanup_family(self.cfg, self.now), (3, 1))
        self.assertFalse(old.exists())
        self.assertTrue(new.exists() and link.is_symlink() and other.exists())
        with self.db.read() as db:
            self.assertEqual({r[0] for r in db.execute("SELECT attempt_id FROM ai_attempts")}, {"api", "month", "pending"})
            self.assertEqual(db.execute("SELECT count(*) FROM family_audit").fetchone()[0], 1)
        safe = self.root / "safe"
        folder.rename(safe)
        folder.symlink_to(safe, target_is_directory=True)
        with self.assertRaises(ValueError):
            monitor.cleanup_family(self.cfg, self.now)
        self.assertTrue((safe / new.name).exists())
        self.cfg.family_assistant["telemetry_keep_days"] = False
        with self.assertRaises(ValueError):
            monitor.cleanup_family(self.cfg, self.now)

    def test_morning_rechecks_and_shopping(self):
        self.cfg.menu_push.update(morning_push_hour=7, shopping_member_ids=["m"], shopping_reminder_time="08:15")
        state = {"last_menu_push": "2026-11-18"}
        with patch("domains.kitchen_controller.KitchenHubController") as controller:
            hub = controller.return_value
            hub.broadcaster.wxpusher_configured = True
            monitor._push_meals(self.cfg, self.now.replace(hour=8, minute=14), state)
            hub.push_shopping_reminder.assert_not_called()
            monitor._push_meals(self.cfg, self.now, state)
            self.assertEqual(hub.push_daily_meal_card.call_count, 2)
            hub.push_shopping_reminder.assert_called_once_with(self.now.date())
            self.cfg.menu_push.pop("shopping_member_ids")
            monitor._push_meals(self.cfg, self.now, state)
            self.assertEqual(hub.push_shopping_reminder.call_count, 1)


if __name__ == "__main__":
    unittest.main()
