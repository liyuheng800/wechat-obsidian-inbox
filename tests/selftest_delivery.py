#!/usr/bin/env python3
"""Offline delivery tests. No provider, real home, microphone or model access."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from domains.kitchen_controller import KitchenHubController
from elder_delivery.media_pipeline import ElderMediaPipeline


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.today = date.today()
        self.monday = self.today - timedelta(days=self.today.weekday())
        self.cfg = dict(wxpusher_app_token="TEST", wxpusher_topic_ids=[42, 42],
                        web_enabled=True, web_port=0, public_base_url="https://menu.invalid")
        self.hub = self.make_hub()
        self.menu = self.hub.kitchen
        self.day = self.seed(self.monday)
        self.calls = []
        self.responses = {}

        def post(url, payload):
            field = "uid" if "uids" in payload else "topicId"
            dest = payload[field+"s"][0]
            self.calls.append((dest, payload))
            code = self.responses.get(dest, 1000)
            if code == "timeout":
                raise TimeoutError("never log payloads")
            return {"code": 1000, "data": [{field: dest, "code": code}]}

        self.hub.broadcaster._post_json = post

    def make_hub(self):
        with patch("elder_delivery.media_pipeline.detect_macos_zh_voice", return_value=""), \
             patch("elder_delivery.media_pipeline.resolve_ffmpeg", return_value=""):
            return KitchenHubController(
                self.root / "db", self.root / "vault", {"id": "home"},
                [{"id": uid, "name": "家庭成员"+uid, "age_group": "adult",
                  "wxpusher_uid": "UID_"+uid} for uid in "ABC"],
                {}, self.cfg)

    def seed(self, monday, status="published"):
        week = self.menu.week_key_for_monday(monday)
        pid = self.menu.make_plan_uid(week, status)
        slots = self.hub.identity.resolve_week_schedule(monday)
        dish = {"name": "豆腐汤", "steps": ["煮熟"], "ingredients": [{"name": "豆腐", "quantity": 1, "unit": "盒"}]}
        with self.hub.db.tx() as conn:
            conn.execute("""INSERT INTO meal_plans
                (id,household_id,week_key,week_start,week_end,status,revision,plan_json,created_at,video_path)
                VALUES(?,'home',?,?,?,?,1,'{}',?,'week.mp4')""",
                         (pid, week, monday.isoformat(), (monday+timedelta(days=6)).isoformat(),
                          status, self.hub.db.now_iso()))
            for slot in slots:
                if not slot.enabled:
                    continue
                conn.execute("""INSERT INTO meal_plan_items
                    (plan_id,meal_date,weekday_key,meal_type,diners_json,spec,dishes_json,elder_kid_tip,audio_path)
                    VALUES(?,?,?,?,?,?,?,'专属提示',?)""",
                             (pid, slot.meal_date, slot.weekday_key, slot.meal_type,
                              json.dumps(slot.diner_names), slot.spec, json.dumps([dish]),
                              slot.meal_date + ".mp3"))
        return self.menu.get_plan_bundle(pid)

    def test_failures_unknown_and_restart(self):
        self.responses.update(UID_B=2001, UID_C="timeout")
        self.assertFalse(self.hub.push_daily_meal_card())
        self.assertEqual(4, len(self.calls))
        report = self.hub.delivery_report()
        for word in ["已受理", "明确失败", "状态未知"]:
            self.assertIn(word, report)
        self.assertNotIn("UID_", report)
        restart = self.make_hub()
        restart.broadcaster._post_json = self.hub.broadcaster._post_json
        self.responses.clear()
        self.assertIn("补发 1 条", restart.retry_failed_deliveries())
        self.assertEqual("UID_B", self.calls[-1][0])
        self.assertFalse(restart.push_daily_meal_card())
        self.assertEqual(5, len(self.calls))
        self.assertIn("补发 0 条", restart.retry_failed_deliveries())
        with self.hub.db.read() as conn:
            for table in ("menu_deliveries", "menu_push_attempts"):
                rows = [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]
                self.assertEqual(4 if table == "menu_deliveries" else 5, len(rows))
                self.assertNotIn("UID_", str(rows))
                self.assertNotIn("豆腐", str(rows))
        for command in ("/补发菜单", "/推送状态"):
            result = asyncio.run(self.hub.handle_text_command("stranger", command, bot_owner_uid="owner"))
            self.assertIn("权限不足", result)

    def test_bounded_retry_new_version_and_unsubscribe(self):
        self.responses["UID_B"] = 2002
        for _ in range(6):
            self.assertFalse(self.hub.push_daily_meal_card())
        self.assertEqual(3, sum(dest == "UID_B" for dest, _ in self.calls))
        token = self.calls[0][1]["url"].split("/")[-1]
        with self.hub.db.tx() as conn:
            conn.execute("UPDATE members SET wxpusher_uid='' WHERE id='B'")
        self.assertTrue(self.hub.push_daily_meal_card())
        self.assertEqual(6, len(self.calls))
        with self.hub.db.tx() as conn:
            conn.execute("UPDATE meal_plans SET revision=2")
        self.assertIsNone(self.hub.deliveries.resolve_link(token))
        self.assertEqual(0, self.hub.deliveries.dispatch(self.day, self.today, ""))
        self.assertTrue(self.hub.push_daily_meal_card())
        self.assertEqual(9, len(self.calls))
        self.assertFalse(self.hub.push_daily_meal_card(self.monday+timedelta(days=7)))
        self.assertEqual(9, len(self.calls))

    def test_concurrent_schedulers_and_crash(self):
        other = self.make_hub()
        other.broadcaster._post_json = self.hub.broadcaster._post_json
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda hub: hub.push_daily_meal_card(), (self.hub, other)))
        self.assertTrue(self.hub.push_daily_meal_card())
        self.assertEqual(4, len(self.calls))
        with patch.object(self.hub.deliveries, "_finish", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.hub.deliveries.dispatch(self.day, None, "")
        self.assertEqual(3, other.deliveries.dispatch(self.day, None, ""))
        self.assertEqual(8, len(self.calls))
        self.assertIn("状态未知", other.delivery_report())

    def test_links_and_channel_scope(self):
        self.hub.start_background_services()
        self.addCleanup(self.hub.stop_background_services)
        self.assertTrue(self.hub.push_daily_meal_card())
        tokens = {key: body["url"].split("/")[-1] for key, body in self.calls}
        self.assertEqual(4, len(set(tokens.values())))
        self.assertNotIn(self.hub.identity.get_share_token(), str(self.calls))
        self.assertNotIn("专属提示", str(self.calls))
        self.assertNotIn("家庭成员", str(self.calls))
        base = f"http://127.0.0.1:{self.hub.web_server.bound_port}/m/"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def get(key, suffix=""):
            with opener.open(base + tokens[key] + suffix, timeout=3) as resp:
                return resp.read().decode()

        self.assertIn("专属提示", get("UID_A"))
        public = get(42)
        for word in ("家庭成员", "专属提示", ".mp3", "week.mp4"):
            self.assertNotIn(word, public)
        self.assertIn("豆腐汤", public)
        self.assertIn("localService", public)
        media = self.hub.db.media_cache_dir
        (media / "week.mp4").write_bytes(b"weekly")
        audio = self.today.isoformat() + ".mp3"
        (media / audio).write_bytes(b"daily")
        self.assertEqual("daily", get("UID_A", "/media/"+audio))
        with self.assertRaises(urllib.error.HTTPError):
            get(42, "/media/"+audio)
        with self.assertRaises(urllib.error.HTTPError):
            get("UID_A", "/media/week.mp4")
        future = self.seed(self.monday+timedelta(days=7))
        self.hub.deliveries.dispatch(future, None, self.hub.mobile_reachable_elder_url())
        future_token = self.calls[-4][1]["url"].split("/")[-1]
        self.assertEqual(future["id"], self.hub.deliveries.resolve_link(future_token)["id"])
        with self.hub.db.tx() as conn:
            conn.execute("UPDATE households SET share_token='rotated'")
        with self.assertRaises(urllib.error.HTTPError):
            get("UID_A")
        self.assertTrue(self.hub.push_daily_meal_card())
        self.assertEqual(8, len(self.calls))

    def test_publication_rechecks_safety(self):
        draft = self.seed(self.monday, "draft")
        build = AsyncMock(return_value={"video_rel": "", "item_assets": {}})
        with patch.object(self.hub.media, "build_plan_media_assets", build), \
             patch.object(self.menu, "validate_bundle", side_effect=["食材禁用", None, "排班已变化"]):
            self.assertIn("食材禁用", asyncio.run(self.hub.publish_and_deliver_latest_plan()))
            build.assert_not_called()
            self.assertIn("排班已变化", asyncio.run(self.hub.publish_and_deliver_latest_plan()))
            self.assertEqual(1, build.call_count)
        self.assertIsNotNone(self.menu.get_plan_bundle(draft["id"]))
        self.assertEqual([], self.calls)

    def test_text_publication_survives_media_and_projection_errors(self):
        draft = self.seed(self.monday, "draft")
        with self.hub.db.tx() as conn:
            conn.execute("UPDATE meal_plans SET revision=2 WHERE id=?", (draft["id"],))
        with patch.object(self.hub.media, "build_plan_media_assets", AsyncMock(side_effect=OSError)), \
             patch.object(self.hub.projector, "project_weekly_menu", side_effect=OSError):
            result = asyncio.run(self.hub.publish_and_deliver_latest_plan())
        self.assertIn("已定稿发布", result)
        self.assertIn("未生成音频", result)
        self.assertIn("同步未完成", result)
        self.assertEqual(4, len(self.calls))
        self.assertIn("已归档", asyncio.run(self.hub.publish_and_deliver_latest_plan()))
        self.assertEqual(4, len(self.calls))
        current = self.menu.get_published_bundle_for_date(self.today)
        self.assertEqual(2, current["revision"])
        self.assertTrue(current["obsidian_path"])
        self.assertFalse(current["video_path"])

    def test_response_requires_individual_receipt(self):
        b = self.hub.broadcaster
        for reply in ({}, {"code": 1000}, {"code": 1000, "data": [{"uid": "other", "code": 1000}]}):
            self.assertEqual("unknown", b._wx_status(reply, ("uid", "UID_A")))
        self.assertEqual("unknown", b._wx_status(
            {"code": 2001, "data": [{"uid": "UID_A", "code": 1000}]}, ("uid", "UID_A")))
        self.responses["UID_B"] = 2002
        result = b.broadcast_menu_card("测试", [], member_wxpusher_uids=["UID_A", "UID_B", "UID_A"])
        self.assertFalse(result["sent"])
        self.assertEqual(3, len(self.calls))

    def test_tts_permission_and_audit(self):
        fake = Mock()

        async def save(path):
            Path(path).write_bytes(b"x"*300)

        fake.Communicate.return_value.save = save
        with patch.dict(sys.modules, {"edge_tts": fake}), \
             patch("elder_delivery.media_pipeline.detect_macos_zh_voice", return_value=""), \
             patch("elder_delivery.media_pipeline.resolve_ffmpeg", return_value=""):
            for allow in (False, None, "true", 1, True):
                cfg = {"allow_online_tts": allow} if allow is not None else {}
                media = ElderMediaPipeline(self.root, cfg, audit_tts=self.hub.deliveries.audit_tts)
                audio = asyncio.run(media.synthesize_speech_audio("私人提示", self.root/"test", online_text="菜单"))
                self.assertEqual(allow is True, bool(audio))
            self.assertEqual(1, fake.Communicate.call_count)
            self.assertEqual("菜单", fake.Communicate.call_args.kwargs["text"])
            with patch.object(media, "audit_tts", side_effect=RuntimeError):
                self.assertIsNone(asyncio.run(media.synthesize_speech_audio("菜单", self.root/"test")))
            self.assertEqual(1, fake.Communicate.call_count)
            with self.hub.db.read() as conn:
                rows = [dict(r) for r in conn.execute("SELECT * FROM menu_tts_attempts")]
                self.assertEqual(["success"], [r["status"] for r in rows])
                self.assertNotIn("菜单", str(rows))


if __name__ == "__main__":
    unittest.main()
