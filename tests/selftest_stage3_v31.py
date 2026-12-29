#!/usr/bin/env python3
"""V3.1 阶段 3 专项离线验收测试：
覆盖：64道菜谱库、500菜谱束搜索压测(<1s)、/定稿异步秒回(<200ms)与background_jobs死信/重试、
动态日期分批采购与Tier1独立进位、自定义包装规格、历史未核销餐次预警、按时段核销与全量审计流水、
空格劈参(/换菜与/临时排班)、CRLF与单日坏Marker非阻塞次日投影、FFmpeg超时降级及菜谱步骤图库。
"""
from __future__ import annotations

import asyncio
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_gateway.types import ImageGenerationResult  # noqa: E402
from core.jobs import JobRunner  # noqa: E402
from domains.identity import IdentityService  # noqa: E402
from domains.kitchen import KitchenService, RECIPES, Recipe, build_template_menu  # noqa: E402
from domains.kitchen_controller import KitchenHubController  # noqa: E402
from domains.ledger import LedgerService  # noqa: E402
from domains.ledger_projection import write_day  # noqa: E402
from domains.recipe_visuals import RecipeVisualLibrary, recipe_slug  # noqa: E402
from elder_delivery.media_pipeline import ElderMediaPipeline  # noqa: E402
from storage.db import Database  # noqa: E402


class _FakeImageRouter:
    def __init__(self):
        self.calls = 0

    async def generate_image(self, prompt: str, **kwargs) -> ImageGenerationResult:
        self.calls += 1
        buf = io.BytesIO()
        Image.new("RGB", (256, 256), (40, 140, 90)).save(buf, format="PNG")
        return ImageGenerationResult(
            image_bytes=buf.getvalue(),
            mime_type="image/png",
            provider_id="openai_api",
            model="gpt-image-2",
            latency_ms=12.0,
        )


class Stage3V31Test(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="v31_stage3_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.data_dir = self.root / "data"

    def _make_hub(self, *, async_publish: bool = True) -> KitchenHubController:
        members = [
            {"id": "me", "name": "我", "age_group": "adult", "role": "admin", "weixin_uid": "u_me", "wxpusher_uid": "UID_ME"},
            {"id": "wife", "name": "老婆", "age_group": "adult", "role": "co_admin", "weixin_uid": "u_wife"},
            {"id": "grandma", "name": "奶奶", "age_group": "elder", "role": "member", "dietary_notes": "少油软烂"},
            {"id": "kid", "name": "宝宝", "age_group": "child", "child_age_years": 3, "role": "member", "dietary_notes": "免辣 过敏:花生"},
        ]
        cfg_push = {
            "async_publish": async_publish,
            "wxpusher_app_token": "AT_TEST",
            "web_enabled": False,
            "generate_mp4_video": False,
        }
        with patch("elder_delivery.media_pipeline.detect_macos_zh_voice", return_value=""), \
             patch("elder_delivery.media_pipeline.resolve_ffmpeg", return_value=""):
            hub = KitchenHubController(
                self.data_dir,
                self.vault,
                {"id": "home_default", "name": "测试之家"},
                members,
                {"policy": {"template_weekly_menu": True}},
                cfg_push,
            )
        return hub

    def test_01_recipe_catalog_and_500_beam_search_perf(self):
        self.assertGreaterEqual(len(RECIPES), 60, f"菜谱库应 >= 60 道，实际 {len(RECIPES)}")
        kinds = {r.kind for r in RECIPES}
        self.assertEqual(kinds, {"早", "荤", "素", "汤", "饭"})

        # 构造 500 道菜谱压测 21 餐一周排菜（Top-K 束搜索必须在 < 1.0s 内完成）
        db = Database(self.data_dir / "perf", vault_dir=self.vault)
        ident = IdentityService(
            db,
            {"id": "home_perf"},
            [
                {"id": "me", "name": "我", "age_group": "adult", "role": "admin"},
                {"id": "kid", "name": "宝宝", "age_group": "child", "child_age_years": 3, "role": "member", "dietary_notes": "过敏:花生"},
            ],
        )
        slots = ident.resolve_week_schedule(date(2026, 12, 14))
        big_pool = list(RECIPES)
        for i in range(440):
            base = RECIPES[i % len(RECIPES)]
            big_pool.append(Recipe(base.kind, f"{base.name}_{i}", base.grams, base.steps))
        self.assertGreaterEqual(len(big_pool), 500)

        t0 = time.perf_counter()
        plan = build_template_menu(slots, {"菠菜": 500, "土豆": 800, "鸡胸肉": 600}, recipes=big_pool)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 1.0, f"500 菜谱束搜索 21 餐耗时过高: {elapsed:.3f}s")
        self.assertGreaterEqual(len(plan["meals"]), 15)

    def test_02_async_publish_fast_reply_and_background_jobs_drain(self):
        hub = self._make_hub(async_publish=True)
        pushes = []
        hub.broadcaster._post_json = lambda url, payload: (
            pushes.append(payload),
            {"code": 1000, "data": [{"uid": u, "code": 1000} for u in (payload.get("uids") or [])]},
        )[1]

        today = date.today()
        next_mon = today - timedelta(days=today.weekday()) + timedelta(days=7)
        res_gen = asyncio.run(hub.kitchen.generate_weekly_menu(ref_monday=next_mon))
        self.assertIn("待确认草稿", res_gen)

        # /定稿 必须 < 200ms 秒回，并把重耗时任务落库 background_jobs
        t0 = time.perf_counter()
        res_pub = asyncio.run(hub.publish_and_deliver_latest_plan(week_hint="下周"))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertIn("已定稿发布", res_pub)
        self.assertIn("后台队列", res_pub)
        self.assertLess(elapsed_ms, 200.0, f"/定稿 异步秒回超出 200ms：{elapsed_ms:.1f}ms")

        st_before = hub.jobs.stats()
        self.assertGreaterEqual(st_before["pending"], 3)

        # 同步消费全部后台队列任务
        results = hub.jobs.drain_all(max_steps=200)
        self.assertTrue(all(r["status"] == "done" for r in results), results)
        self.assertEqual(hub.jobs.stats()["pending"], 0)
        self.assertGreaterEqual(len(pushes), 1)
        pub = hub.kitchen.get_published_bundle_for_date(next_mon)
        self.assertIsNotNone(pub)
        self.assertTrue(pub["obsidian_path"], "后台任务应已完成 Obsidian 归档")

    def test_03_job_runner_retry_and_dead_letter_isolation(self):
        db = Database(self.data_dir / "jobs", vault_dir=self.vault)
        runner = JobRunner(db)
        executed = []

        def bad_handler(payload):
            raise RuntimeError("boom")

        def good_handler(payload):
            executed.append(payload["tag"])

        runner.register("bad", bad_handler)
        runner.register("good", good_handler)

        jid_bad = runner.enqueue("bad", "k_bad", {"x": 1}, max_attempts=2)
        runner.enqueue("good", "k_good", {"tag": "ok_after_bad"})

        # 重复同幂等键不会重复创建
        self.assertEqual(jid_bad, runner.enqueue("bad", "k_bad", {"x": 1}, max_attempts=2))

        r1 = runner.run_once(force_due=True)
        self.assertEqual(r1["status"], "pending")
        # 第二条好任务绝不被坏任务阻塞
        r2 = runner.run_once(force_due=True)
        self.assertEqual(r2["job_type"], "good")
        self.assertEqual(executed, ["ok_after_bad"])

        r3 = runner.run_once(force_due=True)
        self.assertEqual(r3["status"], "dead")
        self.assertEqual(runner.stats()["dead"], 1)

        # 管理员手动重试死信任务
        self.assertTrue(runner.retry_dead_job(jid_bad))
        self.assertEqual(runner.stats()["pending"], 1)

    def test_04_dynamic_shopping_tier1_independent_rounding_and_overrides(self):
        hub = self._make_hub(async_publish=False)
        # 在周一(2026-12-14)规划本周：周二用菠菜 120g + 周五用菠菜 120g
        mon = date(2026, 12, 14)
        wk = hub.kitchen.week_key_for_monday(mon)
        pid = hub.kitchen.make_plan_uid(wk, "draft")
        dish_spinach = {"name": "清炒菠菜", "steps": ["焯水快炒"], "ingredients": [{"name": "菠菜", "quantity": 120, "unit": "克"}]}
        dish_beef = {"name": "炖牛腩", "steps": ["炖软"], "ingredients": [{"name": "牛腩", "quantity": 500, "unit": "克"}]}

        with hub.db.tx() as conn:
            conn.execute(
                """INSERT INTO meal_plans(id,household_id,week_key,week_start,week_end,status,revision,plan_json,created_at)
                   VALUES (?,?,?,?,?,'draft',1,'{}',?)""",
                (pid, hub.identity.household_id, wk, mon.isoformat(), (mon + timedelta(days=6)).isoformat(), hub.db.now_iso()),
            )
            conn.execute(
                """INSERT INTO meal_plan_items(plan_id,meal_date,weekday_key,meal_type,diners_json,spec,dishes_json,elder_kid_tip)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (pid, "2026-12-15", "tue", "lunch", '["奶奶"]', "1素", json.dumps([dish_spinach]), ""),
            )
            conn.execute(
                """INSERT INTO meal_plan_items(plan_id,meal_date,weekday_key,meal_type,diners_json,spec,dishes_json,elder_kid_tip)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (pid, "2026-12-18", "fri", "dinner", '["奶奶"]', "1荤1素", json.dumps([dish_spinach, dish_beef]), ""),
            )

            # 1) 在周一(2026-12-14)算采购单：菠菜两批分别 120g -> 各独立进位为 150g，共 300g（而不是总 240g 进位 250g 再拆 150+100）
            rows_mon = hub.kitchen._recompute_shopping_list(conn, pid, today=date(2026, 12, 14))
            spinach = next(r for r in rows_mon if r["std_name"] == "菠菜")
            self.assertEqual(spinach["display_buy_qty"], 300.0)
            self.assertIn("150克", spinach["buy_timing"])
            self.assertNotIn("前一周日", spinach["buy_timing"])

            # 2) 在周三(2026-12-16)看本周采购单：周二已过去，周五菠菜动态提示“周四补鲜”而非“前一周日买”
            rows_wed = hub.kitchen._recompute_shopping_list(conn, pid, today=date(2026, 12, 16))
            spinach_wed = next(r for r in rows_wed if r["std_name"] == "菠菜")
            self.assertEqual(spinach_wed["to_buy_qty"], 120.0)
            self.assertNotIn("周日", spinach_wed["buy_timing"])
            self.assertIn("周四补鲜", spinach_wed["buy_timing"])

        # 3) 家庭自定义包装规格：先入库“牛腩 1袋”（未换算），再配置 牛腩 1袋 = 500克，自动合并为 500克 抵扣完毕
        hub.kitchen.upsert_inventory_items([{"name": "牛腩", "quantity": 1, "unit": "袋"}])
        inv_before = hub.kitchen.list_inventory()
        self.assertEqual(inv_before[0]["unit"], "袋")
        hub.kitchen.set_unit_override("牛腩", "袋", 500.0)
        inv_after = hub.kitchen.list_inventory()
        self.assertEqual(inv_after[0]["unit"], "克")
        self.assertEqual(inv_after[0]["quantity"], 500.0)

        # 4) 验证 /已购 元白菜2斤 不被裸字“元”拦截
        self.assertIsNone(hub.shopping.parse_purchase("买菜花了20元", date(2026, 12, 14)))
        cand_cabbage = hub.shopping.parse_purchase("/已购 元白菜2斤", date(2026, 12, 14))
        self.assertIsNotNone(cand_cabbage)

    def test_05_audit_events_meal_time_deduction_and_past_meal_warning(self):
        hub = self._make_hub(async_publish=False)
        today = date.today()
        mon = today - timedelta(days=today.weekday())
        wk = hub.kitchen.week_key_for_monday(mon)
        pid = hub.kitchen.make_plan_uid(wk, "published")
        dish = {"name": "番茄炒蛋", "steps": ["炒熟"], "ingredients": [{"name": "鸡蛋", "quantity": 110, "unit": "克"}]}

        hub.kitchen.upsert_inventory_items([{"name": "鸡蛋", "quantity": 10, "unit": "个"}, {"name": "菠菜", "quantity": 300, "unit": "克"}])
        hub.kitchen.deduct_inventory("鸡蛋2个")
        hub.kitchen.clear_inventory("菠菜")

        with hub.db.read() as conn:
            actions = [r["action"] for r in conn.execute("SELECT action FROM kitchen_stock_events ORDER BY id").fetchall()]
        self.assertIn("deduct", actions)
        self.assertIn("clear", actions)

        # 构造当天早/晚两餐与昨天未核销一餐
        yesterday = today - timedelta(days=1)
        with hub.db.tx() as conn:
            conn.execute(
                """INSERT INTO meal_plans(id,household_id,week_key,week_start,week_end,status,revision,plan_json,created_at)
                   VALUES (?,?,?,?,?,'published',1,'{}',?)""",
                (pid, hub.identity.household_id, wk, (yesterday if yesterday < mon else mon).isoformat(),
                 (mon + timedelta(days=6)).isoformat(), hub.db.now_iso()),
            )
            conn.execute(
                """INSERT INTO meal_plan_items(plan_id,meal_date,weekday_key,meal_type,diners_json,spec,dishes_json,elder_kid_tip)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (pid, today.isoformat(), "mon", "breakfast", '["我"]', "早", json.dumps([dish]), ""),
            )
            conn.execute(
                """INSERT INTO meal_plan_items(plan_id,meal_date,weekday_key,meal_type,diners_json,spec,dishes_json,elder_kid_tip)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (pid, today.isoformat(), "mon", "dinner", '["我"]', "1荤", json.dumps([dish]), ""),
            )
            conn.execute(
                """INSERT INTO meal_plan_items(plan_id,meal_date,weekday_key,meal_type,diners_json,spec,dishes_json,elder_kid_tip)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (pid, yesterday.isoformat(), "sun", "dinner", '["我"]', "1荤", json.dumps([dish]), ""),
            )

        # 上午 9 点只核销早餐，绝不提前核销晚饭
        msg = hub.kitchen.deduct_published_meals_for_date(today, current_hour=9)
        self.assertIn("早餐", msg)
        self.assertIn("未到点暂不核销：晚餐", msg)

        # 历史未核销餐次预警
        warn = hub.kitchen.get_unrecorded_past_meals_warning(today=today)
        self.assertIn("历史餐次", warn)
        self.assertIn("尚未核销", warn)

    def test_06_command_space_splitting_fixes(self):
        hub = self._make_hub(async_publish=False)
        self.assertEqual(hub._split_swap_args("下周 周三晚餐 换成清蒸鲈鱼"), ("下周周三晚餐", "换成清蒸鲈鱼"))
        self.assertEqual(hub._split_swap_args("周三 晚餐 换成清蒸鲈鱼"), ("周三晚餐", "换成清蒸鲈鱼"))
        self.assertEqual(hub._split_override_args("2026-12-16 晚餐 不做"), ("2026-12-16晚餐", "不做", ""))
        self.assertEqual(hub._split_override_args("下周 周三晚餐 奶奶,宝宝 1荤1素"), ("下周周三晚餐", "奶奶,宝宝", "1荤1素"))

        reply = asyncio.run(hub.handle_text_command("u_me", "/临时排班 2026-12-16 晚餐 不做", bot_owner_uid="u_me"))
        self.assertIn("2026-12-16", reply)
        self.assertIn("不在家", reply)

    def test_07_ledger_crlf_and_nonblocking_daily_projection(self):
        db = Database(self.data_dir / "ledger", vault_dir=self.vault)
        ident = IdentityService(
            db,
            {"id": "home_l"},
            [{"id": "me", "name": "我", "age_group": "adult", "role": "admin"}],
        )
        ledger = LedgerService(db, ident.household_id)

        # 先记两天账：2026-12-10 和 2026-12-11
        with db.tx() as conn:
            ledger.apply(conn, "me", {
                "kind": "expense", "date": "2026-12-10", "category": "外食",
                "amount_cents": 2500, "text": "午饭", "evidence": "午饭25",
            }, "src1", datetime(2026, 12, 10, 12, 0))
            ledger.apply(conn, "me", {
                "kind": "expense", "date": "2026-12-11", "category": "买菜",
                "amount_cents": 3200, "text": "买菜", "evidence": "买菜32",
            }, "src2", datetime(2026, 12, 11, 12, 0))

        # 1) 先正常投影两天，再把 12-10 转成 CRLF 验证增量更新完全兼容 CRLF
        p1, p2 = ledger.project_pending("me", self.vault)
        self.assertTrue(p1.exists() and p2.exists())
        p1.write_bytes(p1.read_text("utf-8").replace("\n", "\r\n").encode("utf-8"))
        with db.tx() as conn:
            ledger.apply(conn, "me", {
                "kind": "expense", "date": "2026-12-10", "category": "买菜",
                "amount_cents": 1000, "text": "加葱", "evidence": "加葱10",
            }, "src3", datetime(2026, 12, 10, 15, 0))
        updated_paths = ledger.project_pending("me", self.vault)
        self.assertEqual(len(updated_paths), 1)
        self.assertIn("10.00", p1.read_text("utf-8"))

        # 2) 手动破坏 12-10 的自动区 marker，同时给 12-10 和 12-11 各新增一笔账
        p1.write_text(p1.read_text("utf-8").replace("25.00", "999.00"), "utf-8")
        with db.tx() as conn:
            ledger.apply(conn, "me", {
                "kind": "expense", "date": "2026-12-10", "category": "外食",
                "amount_cents": 500, "text": "水", "evidence": "水5",
            }, "src4", datetime(2026, 12, 10, 18, 0))
            ledger.apply(conn, "me", {
                "kind": "expense", "date": "2026-12-11", "category": "购物",
                "amount_cents": 1500, "text": "纸巾", "evidence": "纸巾15",
            }, "src5", datetime(2026, 12, 11, 18, 0))

        # 非阻塞投影：12-10 进 background_jobs 死信且保留原文件，但 12-11 必须正常投影不受阻塞！
        ok_paths = ledger.project_pending("me", self.vault, raise_on_error=False)
        self.assertEqual([p.name for p in ok_paths], ["2026-12-11.md"])
        self.assertIn("15.00", p2.read_text("utf-8"))
        self.assertIn("999.00", p1.read_text("utf-8"))
        dead_jobs = JobRunner(db).list_jobs(status="dead")
        self.assertTrue(any(j["job_type"] == "ledger_project" and "2026-12-10" in j["idempotency_key"] for j in dead_jobs))

        # 非法日期防路径穿越
        with self.assertRaises(ValueError):
            write_day(self.vault, ("h", "m"), "../2026-01", "bad")

    def test_08_ffmpeg_timeout_graceful_degrade(self):
        media = ElderMediaPipeline(self.root / "media", {"generate_mp4_video": True})
        media.ffmpeg_bin = "/usr/bin/true"
        media._video_codec_chain = [["-c:v", "h264_videotoolbox"], ["-c:v", "libx264"]]
        img_p = self.root / "s1.png"
        aud_p = self.root / "s1.m4a"
        img_p.write_bytes(b"img")
        aud_p.write_bytes(b"aud")

        with patch("elder_delivery.media_pipeline.subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 60)):
            res = media.compose_slideshow_mp4([(img_p, aud_p)], self.root / "out.mp4")
        self.assertIsNone(res, "FFmpeg 超时时必须安全返回 None 降级文字版而非抛未捕获异常")

    def test_09_recipe_visual_library_fallback_ai_cache_and_user_photo(self):
        db = Database(self.data_dir / "visuals", vault_dir=self.vault)
        fake_ai = _FakeImageRouter()
        lib = RecipeVisualLibrary(db, ai_router=fake_ai)

        # 1) 首次获取自动生成 PIL 降级卡（WebP）
        steps_media = lib.get_recipe_steps_media("清蒸鲈鱼", ["鲈鱼改刀抹盐", "大火蒸8分钟", "淋热油生抽"], ["鲈鱼", "生姜"])
        self.assertEqual(len(steps_media), 3)
        self.assertEqual(steps_media[0]["source"], "pil_fallback")
        p0 = lib.resolve_media_file(steps_media[0]["image_path"])
        self.assertIsNotNone(p0)
        self.assertTrue(p0.exists() and p0.suffix == ".webp")

        # 2) AI 异步生成并缓存（第二次直接命中缓存，不重复扣费调用）
        r_ai1 = asyncio.run(lib.generate_step_image_with_ai("清蒸鲈鱼", 1, "鲈鱼改刀抹盐", ["鲈鱼"]))
        self.assertEqual(r_ai1["source"], "ai_generated")
        self.assertFalse(r_ai1["cache_hit"])
        self.assertEqual(fake_ai.calls, 1)

        r_ai2 = asyncio.run(lib.generate_step_image_with_ai("清蒸鲈鱼", 1, "鲈鱼改刀抹盐", ["鲈鱼"]))
        self.assertTrue(r_ai2["cache_hit"])
        self.assertEqual(fake_ai.calls, 1, "永久缓存命中后绝不应重复调用 AI 生图")

        # 3) 用户实拍图上传替换后，AI 绝不覆盖
        buf = io.BytesIO()
        Image.new("RGB", (320, 240), (200, 80, 60)).save(buf, format="JPEG")
        r_user = lib.upload_user_photo("清蒸鲈鱼", 1, "鲈鱼改刀抹盐", buf.getvalue())
        self.assertEqual(r_user["source"], "user_photo")
        r_after = asyncio.run(lib.generate_step_image_with_ai("清蒸鲈鱼", 1, "鲈鱼改刀抹盐", ["鲈鱼"]))
        self.assertEqual(r_after["source"], "user_photo")
        self.assertEqual(fake_ai.calls, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
