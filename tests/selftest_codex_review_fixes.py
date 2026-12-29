#!/usr/bin/env python3
"""针对 Codex 高强度代码审查 33 项发现的专项回归测试套件。"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_gateway.types import ToolCall  # noqa: E402
from ai_gateway.usage import Price  # noqa: E402
from core.identity import SessionManager  # noqa: E402
from core.jobs import JobRunner  # noqa: E402
from domains.family_assistant import FamilyAssistant, Incoming  # noqa: E402
from domains.family_identity import Actor  # noqa: E402
from domains.family_intent import FamilyIntent, is_strict_private_note  # noqa: E402
from domains.identity import IdentityService, MemberProfile, ResolvedMealSlot  # noqa: E402
from domains.kitchen.planner import RECIPES  # noqa: E402
from domains.kitchen.safety import check_dish_safety, forbidden_term  # noqa: E402
from domains.kitchen_controller import KitchenHubController  # noqa: E402
from domains.ledger import LedgerService  # noqa: E402
from domains.ledger_parse import parse_ledger  # noqa: E402
from domains.recipe_visuals import RecipeVisualLibrary  # noqa: E402
from domains.study_tasks import StudyTasksService  # noqa: E402
from storage.db import Database  # noqa: E402


class CodexReviewFixesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="codex_fixes_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.data_dir = self.root / "data"

    def test_01_safety_negation_does_not_strip_allergen_after_qu(self):
        kid = MemberProfile(
            id="kid", household_id="h1", display_name="宝宝", age_group="child", role="member",
            child_age_years=3, allergies=("花生",), avoid_spicy=True,
        )
        slot = ResolvedMealSlot(
            meal_date="2026-12-20", weekday_key="sun", weekday_cn="周日",
            meal_type="dinner", meal_cn="晚餐", diners=[kid], spec="1素", enabled=True,
        )
        # 复现 Codex P1：去皮后加花生碎 绝对不能被“去”字误删
        self.assertTrue(forbidden_term(kid, "凉拌菜 黄瓜 黄瓜 去皮后加花生碎"))
        err = check_dish_safety(slot, "凉拌黄瓜", ["黄瓜"], ["去皮后加花生碎"])
        self.assertIsNotNone(err)
        self.assertIn("花生", err)
        # 明确否定短语“未放花生”仍不应误伤
        self.assertIsNone(check_dish_safety(slot, "凉拌黄瓜", ["黄瓜"], ["切块拌匀，未放花生"]))

    def test_02_privacy_tag_punctuation_and_ocr_gate(self):
        self.assertTrue(is_strict_private_note("#私密：这是秘密"))
        self.assertTrue(is_strict_private_note("#私密:银行卡号"))
        self.assertTrue(is_strict_private_note("＃私密，不外发"))

        db = Database(self.data_dir / "priv", vault_dir=self.vault)
        ident = IdentityService(db, {"id": "h1"}, [{"id": "me", "name": "我", "age_group": "adult", "role": "admin"}])
        ledger = LedgerService(db, "h1")
        study = StudyTasksService(db, "h1")

        class _BoomAI:
            policy = {"allow_api": True, "allow_remote_intent": True}
            async def execute_tools(self, *a, **kw):
                raise AssertionError("含敏感 OCR 的图片绝不应发送到远程模型")

        intent = FamilyIntent(None, _BoomAI(), ledger, study, {"enabled": True})
        actor = Actor("h1", "me", "weixin", "acc_me", True, role="admin")
        # 空文本 + 含身份证 OCR 必须被拦截返回 None，0 字节外发
        res = asyncio.run(intent.parse_with_tools(
            actor, "", datetime(2026, 12, 20, 12, 0),
            ocr="身份证号 110101199001011234", frames=[self.root / "fake.png"],
        ))
        self.assertIsNone(res)

    def test_03_ledger_per_clause_visibility_and_generation_projection(self):
        now = datetime(2026, 12, 20, 14, 0)
        # 买家用电器 / 不是公账 绝不能误标 shared
        a1 = parse_ledger("买家用电器花了300元", now)
        self.assertEqual(a1[0]["visibility"], "private")
        a2 = parse_ledger("不是公账打车花了20元", now)
        self.assertEqual(a2[0]["visibility"], "private")
        # 混合分句：第一句公账，第二句个人私账
        a3 = parse_ledger("家庭公账买菜花了50元，我自己买咖啡花了28元", now)
        self.assertEqual(len(a3), 2)
        self.assertEqual(a3[0]["visibility"], "shared")
        self.assertTrue(a3[0]["needs_confirmation"])
        self.assertEqual(a3[1]["visibility"], "private")

    def test_04_session_household_isolation_and_no_secret_in_list(self):
        db = Database(self.data_dir / "sess", vault_dir=self.vault)
        sm_a = SessionManager(db, household_id="home_A")
        sm_b = SessionManager(db, household_id="home_B")

        tk_a = sm_a.issue_magic_ticket("me", "admin")
        # 家庭 B 绝不能兑换家庭 A 的票据
        self.assertIsNone(sm_b.redeem_magic_ticket(tk_a["ticket"]))
        p_a = sm_a.redeem_magic_ticket(tk_a["ticket"])
        self.assertIsNotNone(p_a)
        # 家庭 B 绝不能接受家庭 A 的会话 Cookie
        self.assertIsNone(sm_b.authenticate_session(p_a.session_id))
        # list_sessions 绝不暴露 session_id 凭证
        listed = sm_a.list_sessions()
        self.assertEqual(len(listed), 1)
        self.assertNotIn("session_id", listed[0])
        self.assertTrue(listed[0]["device_id"].startswith("dev_"))
        self.assertTrue(sm_a.revoke_session(listed[0]["device_id"]))
        self.assertIsNone(sm_a.authenticate_session(p_a.session_id))

    def test_05_coadmin_bindings_openapp_and_admin_only_publish(self):
        members = [
            {"id": "me", "name": "我", "age_group": "adult", "role": "admin"},
            {"id": "wife", "name": "老婆", "age_group": "adult", "role": "co_admin"},
            {"id": "grandma", "name": "奶奶", "age_group": "elder", "role": "member"},
        ]
        with patch("elder_delivery.media_pipeline.detect_macos_zh_voice", return_value=""), \
             patch("elder_delivery.media_pipeline.resolve_ffmpeg", return_value=""):
            hub = KitchenHubController(
                self.data_dir / "hub", self.vault, {"id": "home_default", "name": "家"},
                members, {"policy": {"template_weekly_menu": True}},
                {"web_enabled": True, "web_port": 0, "generate_mp4_video": False},
            )
        cfg = SimpleNamespace(
            data_dir=self.data_dir / "hub", vault=self.vault, channel="weixin",
            household={"id": "home_default", "name": "家"}, members=members,
            ai={"policy": {"template_weekly_menu": True}},
            family_assistant={"enabled": True, "owner_member_id": "me", "bindings": {"u_wife": "wife"}},
            routes=[],
        )
        fa = FamilyAssistant(cfg, hub=hub)

        async def _send(uid: str, text: str, mid: str) -> str:
            out = []
            async def _load(_t): return Incoming(text=text)
            async def _rep(m): out.append(m)
            await fa.dispatch(uid, "u_me", "inst1", mid, "text", datetime.now(), _load, lambda *a: asyncio.sleep(0), _rep)
            return out[0] if out else ""

        # 1) co_admin 无 members.weixin_uid 仅靠 family_assistant.bindings，调 /库存 必须成功
        r_inv = asyncio.run(_send("u_wife", "/库存", "m1"))
        self.assertNotIn("权限不足", r_inv)
        self.assertIn("库存", r_inv)

        # 2) /打开app 返回真正的 /auth/ticket/ 一次性链接，而非旧 /m/ 链接
        r_app = asyncio.run(_send("u_me", "/打开app", "m2"))
        self.assertIn("/auth/ticket/", r_app)
        # 管理员尝试代签妻子私密账号被拦截
        r_imp = asyncio.run(_send("u_me", "/打开app 老婆", "m3"))
        self.assertIn("不可代签", r_imp)

        # 3) co_admin 自然语言定稿必须被拒绝（与 /定稿 和 PWA 一致，仅 admin 可定稿）
        asyncio.run(hub.kitchen.generate_weekly_menu())
        r_pub_deny = asyncio.run(_send("u_wife", "定稿菜单", "m4"))
        self.assertIn("仅限家庭管理员", r_pub_deny)

    def test_06_jobs_recover_stale_running_and_recipe_visual_invalidation(self):
        db = Database(self.data_dir / "jobs", vault_dir=self.vault)
        runner = JobRunner(db)
        jid = runner.enqueue("demo", "k1", {"x": 1}, max_attempts=3)
        old_ts = (datetime.now() - timedelta(minutes=10)).isoformat(timespec="seconds")
        with db.tx() as conn:
            conn.execute("UPDATE background_jobs SET status='running', attempts=1, updated_at=? WHERE id=?", (old_ts, jid))
        recovered = runner.recover_stale_running(lease_seconds=300)
        self.assertEqual(recovered, 1)
        self.assertEqual(runner.stats()["pending"], 1)

        # 菜谱同名但步骤改变时，必须返回最新权威 step_title 且重新生成降级卡
        rvis = RecipeVisualLibrary(db)
        s1 = rvis.ensure_step_fallback("番茄炒蛋", 1, 2, "番茄切丁炒熟", ["西红柿", "鸡蛋"])
        s2 = rvis.ensure_step_fallback("番茄炒蛋", 1, 2, "番茄去皮切丁，先盛出宝宝清淡份", ["西红柿", "鸡蛋"])
        self.assertEqual(s2["step_title"], "番茄去皮切丁，先盛出宝宝清淡份")
        self.assertNotEqual(s1["image_path"], s2["image_path"])

    def test_07_parallel_attendance_merge_query_period_price_key_and_recipes(self):
        # 1) Price.load 读取文档中的 image_usd_per_call
        p = Price.load({"currency": "USD", "image_usd_per_call": 0.045, "price_version": "v31"})
        self.assertEqual(p.image_cost_micro, 45000)

        # 2) 并行两人同一晚餐请假必须合并为单条动作
        db = Database(self.data_dir / "att", vault_dir=self.vault)
        members = [
            {"id": "me", "name": "我", "age_group": "adult", "role": "admin"},
            {"id": "wife", "name": "老婆", "age_group": "adult", "role": "co_admin"},
            {"id": "grandma", "name": "奶奶", "age_group": "elder", "role": "member"},
        ]
        ident = IdentityService(db, {"id": "h_att"}, members)
        ledger = LedgerService(db, "h_att")
        study = StudyTasksService(db, "h_att")
        hub_stub = SimpleNamespace(db=db, identity=ident)
        intent = FamilyIntent(hub_stub, None, ledger, study, {"enabled": True})
        actor = Actor("h_att", "me", "weixin", "acc_me", True, role="admin")
        calls = [
            ToolCall("c1", "set_meal_attendance", {"date": "2026-12-21", "meal": "dinner", "member": "我", "status": "absent"}),
            ToolCall("c2", "set_meal_attendance", {"date": "2026-12-21", "meal": "dinner", "member": "老婆", "status": "absent"}),
        ]
        kind, acts = intent.adjudicate_tool_calls(actor, "明晚我和老婆都不吃", datetime(2026, 12, 20, 18, 0), calls)
        self.assertEqual(kind, "actions")
        self.assertEqual(len(acts), 1)
        self.assertNotIn("me", acts[0]["diners"])
        self.assertNotIn("wife", acts[0]["diners"])
        self.assertIn("grandma", acts[0]["diners"])

        # 3) query_info 支持 period=上月，且 inventory 查询返回 None 回退本地路由
        q_calls = [ToolCall("q1", "query_info", {"domain": "ledger", "period": "上月"})]
        _, q_acts = intent.adjudicate_tool_calls(actor, "查上月账单", datetime(2026, 12, 20, 18, 0), q_calls)
        self.assertTrue(q_acts[0]["date"].startswith("2026-11-"))
        inv_q = intent.adjudicate_tool_calls(actor, "看看库存", datetime(2026, 12, 20, 18, 0), [ToolCall("q2", "query_info", {"domain": "inventory", "period": ""})])
        self.assertIsNone(inv_q)

        # 4) 核对离线菜谱银耳/海带/紫菜配料齐全
        by_name = {r.name: r for r in RECIPES}
        self.assertIn("银耳", by_name["银耳莲藕软粥"].grams)
        self.assertIn("海带", by_name["海带冬瓜汤"].grams)
        self.assertIn("紫菜", by_name["紫菜嫩豆腐蛋汤"].grams)


if __name__ == "__main__":
    unittest.main(verbosity=2)
