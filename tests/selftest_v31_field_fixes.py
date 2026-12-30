#!/usr/bin/env python3
"""V3.1 真人实测 11 项问题与 Mac mini 生产现场排查 6 大根因全覆盖离线回归测试。"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_gateway.providers import LocalOllamaProvider  # noqa: E402
from ai_gateway.router import AdaptiveAIRouter  # noqa: E402
from core.identity import parse_device_ua  # noqa: E402
from core.observability import emit_obs_event  # noqa: E402
from domains.family_assistant import FamilyAssistant, Incoming  # noqa: E402
from domains.family_identity import Actor, FamilyIdentity  # noqa: E402
from domains.family_intent import FamilyIntent  # noqa: E402
from domains.kitchen_controller import KitchenHubController  # noqa: E402
from knowledge.cn_parser import parse_inventory_items  # noqa: E402
from storage.db import Database  # noqa: E402
from web.pwa_assets import PWA_APP_HTML  # noqa: E402
import weixin_channel  # noqa: E402


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _MockOllamaServer(BaseHTTPRequestHandler):
    requests_log = []
    mode = "ok"

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.server.requests_log.append(body)
        if self.server.mode == "reject_think_once" and "think" in body:
            err = b'{"error": "unknown field think"}'
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return
        if self.server.mode == "slow":
            time.sleep(2.5)
        resp_content = self.server.response_obj
        out = json.dumps({
            "model": body.get("model", "qwen3-vl:4b"),
            "done": True,
            "message": {"role": "assistant", "content": json.dumps(resp_content, ensure_ascii=False)},
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class FieldFixesTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="v31_field_fixes_")
        self.root = Path(self._td.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.data_dir = self.root / "data"
        self.members = [
            {"id": "me", "name": "我", "age_group": "adult", "role": "admin"},
            {"id": "wife", "name": "妻子", "age_group": "adult", "role": "co_admin"},
            {"id": "grandma", "name": "奶奶", "age_group": "elder", "role": "elder"},
            {"id": "kid", "name": "宝宝", "age_group": "child", "child_age_years": 5, "role": "profile_only"},
        ]

    def tearDown(self):
        self._td.cleanup()

    def test_01_ollama_think_false_fallback_timeout_and_jsonl_obs(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockOllamaServer)
        srv.requests_log = []
        srv.mode = "ok"
        srv.response_obj = {"document": "message", "actions": [], "confidence": 0.95}
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            p = LocalOllamaProvider({
                "enabled": True,
                "endpoint": f"http://127.0.0.1:{srv.server_port}/api/chat",
                "model": "qwen3-vl:4b",
            })
            self.assertEqual(p.timeout, 60.0)
            self.assertFalse(p.think)
            self.assertEqual(p.num_predict, 1024)

            res = asyncio.run(p.generate_json("sys", "user"))
            self.assertEqual(res["confidence"], 0.95)
            last_req = srv.requests_log[-1]
            self.assertIs(last_req["think"], False)
            self.assertEqual(last_req["options"]["num_predict"], 1024)

            # 旧版 Ollama 拒绝 think 字段时自动剥除重试成功
            srv.requests_log.clear()
            srv.mode = "reject_think_once"
            res2 = asyncio.run(p.generate_json("sys", "user"))
            self.assertEqual(res2["confidence"], 0.95)
            self.assertEqual(len(srv.requests_log), 2)
            self.assertIn("think", srv.requests_log[0])
            self.assertNotIn("think", srv.requests_log[1])

            # 超时精确抛出 asyncio.TimeoutError（不再模糊归类）
            srv.mode = "slow"
            with self.assertRaises(asyncio.TimeoutError):
                asyncio.run(p.generate_json("sys", "user", timeout_override=1.0))
        finally:
            srv.shutdown()
            srv.server_close()

        # 验证 KitchenHubController 自动挂载脱敏 family_hub.jsonl 日志
        hub = KitchenHubController(
            self.data_dir / "obs_hub", self.vault, {"id": "h_obs"}, self.members,
            {"policy": {"template_weekly_menu": True}}, {"web_enabled": False},
        )
        emit_obs_event("field.test", secret_token="sk-proj-1234567890abcdef", ok=True)
        log_file = hub.db.data_dir / "logs" / "family_hub.jsonl"
        self.assertTrue(log_file.is_file(), "生产启动必须生成 data_dir/logs/family_hub.jsonl")
        content = log_file.read_text("utf-8")
        self.assertIn("field.test", content)
        self.assertNotIn("sk-proj-1234567890abcdef", content)

    def test_02_pork_belly_comma_split_and_non_dict_foods(self):
        # 1) 复现现场 4 秒语音：买了五花肉，一斤花了28
        parsed_direct = parse_inventory_items("五花肉，一斤")
        self.assertIsNotNone(parsed_direct)
        self.assertEqual(parsed_direct[0]["name"], "五花肉")
        self.assertEqual(parsed_direct[0]["quantity"], 1.0)
        self.assertEqual(parsed_direct[0]["unit"], "斤")

        hub = KitchenHubController(
            self.data_dir / "pork", self.vault, {"id": "h_pork"}, self.members,
            {"local_ollama": {"enabled": False}, "policy": {"template_weekly_menu": True}},
            {"web_enabled": False},
        )
        intent = FamilyIntent(hub, hub.ai, hub.ledger, hub.study, {"enabled": True})
        actor = Actor("h_pork", "me", "weixin", "u_me", True, role="admin")
        now = datetime(2026, 12, 30, 12, 5)

        acts = asyncio.run(intent.parse(actor, "买了五花肉，一斤花了28，明早我不吃", now))
        kinds = {a["kind"] for a in acts}
        self.assertIn("expense", kinds, f"应识别28元买菜支出：{acts}")
        self.assertIn("inventory", kinds, f"五花肉，一斤 跨逗号不能再漏入库：{acts}")
        self.assertIn("attendance", kinds, f"应识别明早不吃：{acts}")
        inv = next(a for a in acts if a["kind"] == "inventory")
        self.assertEqual(inv["items"][0]["name"], "五花肉")
        self.assertEqual(inv["items"][0]["quantity"], 1.0)
        self.assertEqual(inv["items"][0]["unit"], "斤")

        # 2) 语音补充非词表熟食/半成品：不再进收件箱，全部识别为食材入库
        acts_sup = asyncio.run(intent.parse(actor, "补充两瓶酸奶，一块猪肉冻，一包杂粮饭团儿", now))
        self.assertTrue(any(a["kind"] == "inventory" for a in acts_sup), f"应识别补充的3项食物：{acts_sup}")
        inv_sup = next(a for a in acts_sup if a["kind"] == "inventory")
        names = [i["name"] for i in inv_sup["items"]]
        self.assertEqual(len(names), 3)
        self.assertIn("酸奶", names)
        self.assertTrue(any("猪肉冻" in n for n in names))
        self.assertTrue(any("饭团" in n for n in names))

    def test_03_long_study_voice_handwritten_image_and_pending_pantry(self):
        hub = KitchenHubController(
            self.data_dir / "study_media", self.vault, {"id": "h_sm"}, self.members,
            {"local_ollama": {"enabled": False}, "policy": {"template_weekly_menu": True}},
            {"web_enabled": False},
        )
        intent = FamilyIntent(hub, hub.ai, hub.ledger, hub.study, {"enabled": True})
        actor = Actor("h_sm", "me", "weixin", "u_me", True, role="admin")
        now = datetime(2026, 12, 30, 13, 20)

        # 1) “截图内容是本周一和今天的学习任务。” 严禁再被误判为查空清单
        stmt = hub.study.parse_rule("截图内容是本周一和今天的学习任务。", now)
        self.assertEqual(stmt, [], f"陈述说明句绝不能误判为查清单：{stmt}")

        # 2) 21 秒学习语音：A) 无模型纯兜底时不腰斩、不丢中间项；B) 有本地 4B 直接消费结构化 study_items
        long_voice = "今天的学习任务是，识字14页儿，读一遍笔顺，点写两行拼音歌，拼读拼音诗，写两行数字9写两行加减法，18页做完，然后读一首古诗。"
        acts_fallback = asyncio.run(intent.parse(actor, long_voice, now))
        self.assertTrue(acts_fallback and acts_fallback[0]["kind"] == "study_add")
        self.assertGreaterEqual(len(acts_fallback[0]["items"]), 6, f"不能再只留尾巴半句：{acts_fallback}")

        async def _fake_local_study(*args, **kwargs):
            return {
                "document": "message",
                "confidence": 0.96,
                "actions": [],
                "study_items": [
                    {"title": "识字14页", "subject": "语文"},
                    {"title": "笔顺点写两行", "subject": "语文"},
                    {"title": "拼读拼音g", "subject": "语文"},
                    {"title": "数字9写两行", "subject": "数学"},
                    {"title": "加减法18页", "subject": "数学"},
                    {"title": "读一首古诗", "subject": "语文"},
                ],
            }

        with patch.object(intent, "classify_local", side_effect=_fake_local_study):
            acts_ai = asyncio.run(intent.parse(actor, long_voice, now))
        self.assertEqual(len(acts_ai[0]["items"]), 6)

        # 3) 手写周计划图（无“作业/练习册”字眼）直接走结构化 study_items，不再被 _HOMEWORK 卡口拦截
        async def _fake_hw_img(*args, **kwargs):
            return {
                "document": "homework",
                "confidence": 0.94,
                "text": "周三 12月30日\n1.识字14页\n2.笔顺点2行\n3.加减法18页\n4.读书",
                "actions": [],
                "study_items": [
                    {"title": "识字14页", "subject": "语文"},
                    {"title": "笔顺点2行", "subject": "语文"},
                    {"title": "加减法18页", "subject": "数学"},
                    {"title": "读书", "subject": "语文"},
                ],
            }

        with patch.object(intent, "classify_local", side_effect=_fake_hw_img):
            acts_img = asyncio.run(intent.parse(actor, "", now, media=True, ocr=""))
        self.assertEqual(len(acts_img), 1)
        self.assertEqual(acts_img[0]["kind"], "study_add")
        self.assertEqual(len(acts_img[0]["items"]), 4)

        # 4) /录入食材 后发冰箱图：pending_intent='pantry' 透传且支持非词表食物入库
        async def _fake_pantry_img(*args, **kwargs):
            self.assertEqual(kwargs.get("pending_hint"), "pantry")
            return {
                "document": "message",  # 故意模拟本地模型忘了标 pantry，pending_intent 仍应救活
                "confidence": 0.92,
                "actions": [],
                "items": [
                    {"name": "酸奶", "quantity": 2, "unit": "瓶", "storage_zone": "冷藏"},
                    {"name": "猪肉冻", "quantity": 1, "unit": "块", "storage_zone": "冷藏"},
                ],
            }

        with patch.object(intent, "classify_local", side_effect=_fake_pantry_img):
            acts_pantry = asyncio.run(intent.parse(actor, "", now, media=True, ocr="", pending_intent="pantry"))
        self.assertEqual(len(acts_pantry), 1)
        self.assertEqual(acts_pantry[0]["kind"], "inventory")
        self.assertFalse(acts_pantry[0]["snapshot"])
        self.assertEqual({i["name"] for i in acts_pantry[0]["items"]}, {"酸奶", "猪肉冻"})

    def test_04_two_step_login_ua_rename_generic_members_and_pwa_fixes(self):
        hub = KitchenHubController(
            self.data_dir / "pwa", self.vault, {"id": "h_pwa"}, self.members,
            {"local_ollama": {"enabled": False}, "policy": {"template_weekly_menu": True}},
            {"web_enabled": True, "web_port": 0, "async_publish": True},
        )
        hub.start_background_services()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        base = f"http://127.0.0.1:{hub.web_server.bound_port}"

        def req(method, path, *, cookie="", body=None, ua="Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) Chrome/131.0"):
            hdrs = {"User-Agent": ua}
            if cookie:
                hdrs["Cookie"] = cookie
            data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
            if data is not None:
                hdrs["Content-Type"] = "application/json"
            r = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
            try:
                with opener.open(r, timeout=5) as resp:
                    return resp.status, dict(resp.headers.items()), resp.read()
            except urllib.error.HTTPError as e:
                return e.code, dict(e.headers.items()), e.read()

        try:
            # 1) 防误烧二步登录 + 真实 UA 识别
            self.assertIn("macOS · Chrome", parse_device_ua("Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/131.0", is_internal=True))
            self.assertIn("iPhone · 微信内置", parse_device_ua("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) MicroMessenger/8.0"))
            tk = hub.sessions.issue_magic_ticket("me", "admin", device_label="我")
            st_g1, _, html_g1 = req("GET", f"/auth/ticket/{tk['ticket']}", ua="Mozilla/5.0 (iPhone) MicroMessenger/8.0")
            st_g2, _, _ = req("GET", f"/auth/ticket/{tk['ticket']}", ua="Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/131.0")
            self.assertEqual(st_g1, 200)
            self.assertEqual(st_g2, 200)
            self.assertIn("确认在此设备登录", html_g1.decode("utf-8"))

            st_p, hdrs_p, _ = req("POST", f"/auth/ticket/{tk['ticket']}", ua="Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/131.0")
            self.assertEqual(st_p, 302)
            admin_cookie = (hdrs_p.get("Set-Cookie") or hdrs_p.get("set-cookie")).split(";", 1)[0]

            # 2) 设备列表展示真实机型 + 当前设备标记 + 重命名
            st_d, _, raw_d = req("GET", "/api/admin/devices", cookie=admin_cookie)
            self.assertEqual(st_d, 200)
            d_obj = json.loads(raw_d.decode("utf-8"))
            cur_dev = next(s for s in d_obj["sessions"] if s["is_current"])
            self.assertIn("macOS · Chrome（本机内网）", cur_dev["device_label"])
            st_ren, _, _ = req("POST", f"/api/admin/devices/{cur_dev['device_id']}/rename", cookie=admin_cookie, body={"device_label": "Mac mini 书房"})
            self.assertEqual(st_ren, 200)

            # 3) 通用多角色成员添加（自动生成 member_id）+ 签发带离线二维码的独立帮手入口 + 删除成员连带吊销
            st_add, _, raw_add = req("POST", "/api/admin/members", cookie=admin_cookie, body={
                "display_name": "张阿姨", "role": "helper", "age_group": "adult", "dietary_notes": "少盐",
            })
            self.assertEqual(st_add, 200)
            aunt_id = json.loads(raw_add.decode("utf-8"))["member_id"]
            self.assertTrue(aunt_id.startswith("helper_"))

            st_tk, _, raw_tk = req("POST", "/api/admin/tickets", cookie=admin_cookie, body={
                "member_id": aunt_id, "role": "helper", "device_label": "张阿姨的手机", "session_ttl_days": 14,
            })
            self.assertEqual(st_tk, 200)
            tk_res = json.loads(raw_tk.decode("utf-8"))
            self.assertEqual(tk_res["member_name"], "张阿姨")
            self.assertTrue(tk_res["qr_data_url"].startswith("data:image/png;base64,"))

            # 张阿姨登录并核验独立归属 + 删除成员自动吊销其会话
            _, hdrs_a, _ = req("POST", tk_res["path"], ua="Mozilla/5.0 (Linux; Android 14) Chrome/131.0")
            aunt_cookie = (hdrs_a.get("Set-Cookie") or hdrs_a.get("set-cookie")).split(";", 1)[0]
            st_me_a, _, raw_me_a = req("GET", "/api/me", cookie=aunt_cookie)
            self.assertEqual(st_me_a, 200)
            self.assertEqual(json.loads(raw_me_a.decode("utf-8"))["display_name"], "张阿姨")

            st_del, _, _ = req("DELETE", f"/api/admin/members/{aunt_id}", cookie=admin_cookie)
            self.assertEqual(st_del, 200)
            st_me_after, _, _ = req("GET", "/api/me", cookie=aunt_cookie)
            self.assertEqual(st_me_after, 401, "移除成员后必须自动吊销其全部设备会话")

            # 4) co_admin 首次面对面激活（尚无私账/未绑微信）放行；一旦记入私账则 403 拒绝代签
            st_w1, _, _ = req("POST", "/api/admin/tickets", cookie=admin_cookie, body={"member_id": "wife", "role": "co_admin"})
            self.assertEqual(st_w1, 200)
            with hub.db.tx() as conn:
                hub.ledger.apply(conn, "wife", {
                    "kind": "expense", "date": "2026-12-30", "category": "购物",
                    "amount_cents": 9900, "text": "私密礼物", "visibility": "private",
                }, "src_w1", datetime.now())
            st_w2, _, _ = req("POST", "/api/admin/tickets", cookie=admin_cookie, body={"member_id": "wife", "role": "co_admin"})
            self.assertEqual(st_w2, 403, "已有个人私账的 co_admin 必须禁止管理员代签")

            # 5) PWA 一键生成本周菜单 + 监控大盘返回 AI 双轨模式与预算信息
            st_gen, _, raw_gen = req("POST", "/api/kitchen/generate", cookie=admin_cookie, body={"week_hint": "本周"})
            self.assertEqual(st_gen, 200)
            self.assertTrue(json.loads(raw_gen.decode("utf-8"))["ok"])

            st_ops, _, raw_ops = req("GET", "/api/ops/overview", cookie=admin_cookie)
            self.assertEqual(st_ops, 200)
            ops = json.loads(raw_ops.decode("utf-8"))
            self.assertIn("ai_runtime", ops)
            self.assertEqual(ops["ai_runtime"]["mode"], "local_only")
            self.assertIn("weixin_accounts", ops)

            # 6) 前端核心修复静态验收（帮手独立纯买菜视图、CSS 左侧居中复选框、按天分组菜单、消除原生 prompt）
            self.assertIn("renderShoppingCardHtml(data, 'renderHelperShopping')", PWA_APP_HTML)
            self.assertIn('class="chk-box"', PWA_APP_HTML)
            self.assertNotIn("⬜", PWA_APP_HTML)
            self.assertIn("day-card", PWA_APP_HTML)
            self.assertIn("generateMenuFromPWA()", PWA_APP_HTML)
            self.assertNotIn("prompt(", PWA_APP_HTML)
        finally:
            hub.stop_background_services()

    def test_05_multi_weixin_account_pool_and_qr_bind(self):
        db = Database(self.data_dir / "wxpool", vault_dir=self.vault)
        hub = KitchenHubController(
            self.data_dir / "wxpool", self.vault, {"id": "h_wx"}, self.members,
            {"local_ollama": {"enabled": False}, "policy": {"template_weekly_menu": True}},
            {"web_enabled": False},
        )
        fid = FamilyIdentity(hub.db, hub.identity.household_id, "weixin", {"owner_member_id": "me"})

        # 模拟网页扫码绑定妻子独立微信账号（含验证码流程 -> confirmed）
        poll_steps = iter([
            {"status": "scaned"},
            {"status": "need_verifycode"},
            {"status": "confirmed", "bot_token": "tok_secret_wife_123", "ilink_bot_id": "bot_wife_99", "ilink_user_id": "wx_u_wife"},
        ])
        bound_events = []

        def _on_bound(mid, uid, inst):
            hub.identity.set_member_weixin_uid(mid, uid)
            fid.bind_member_account(mid, uid, inst)
            bound_events.append((mid, uid, inst))

        mgr = weixin_channel.WeixinQRBindManager(hub.db.data_dir, on_bound_callback=_on_bound)
        with patch.object(weixin_channel, "request_qr", return_value={"qrcode": "qr_k1", "qrcode_img_content": "https://wx.example/qr1"}), \
                patch.object(weixin_channel, "poll_qr", side_effect=lambda *a, **kw: next(poll_steps, {"status": "wait"})):
            st0 = mgr.start_bind("wife", "妻子")
            self.assertTrue(st0["qr_data_url"].startswith("data:image/png;base64,"))
            # 等待进入 need_verifycode 后提交验证码
            for _ in range(40):
                cur = mgr.get_status(st0["bind_id"])
                if cur["status"] == "need_verifycode":
                    self.assertTrue(mgr.submit_verify_code(st0["bind_id"], "1234"))
                    break
                time.sleep(0.05)
            for _ in range(40):
                cur = mgr.get_status(st0["bind_id"])
                if cur["status"] == "confirmed":
                    break
                time.sleep(0.05)
            self.assertEqual(mgr.get_status(st0["bind_id"])["status"], "confirmed")

        self.assertEqual(bound_events, [("wife", "wx_u_wife", "bot_wife_99")])
        # 动态解析无需修改 config.toml 即可直接识别妻子为 co_admin
        actor_wife = fid.resolve("wx_u_wife", "wx_u_wife", "bot_wife_99", bound_member_id="wife")
        self.assertIsNotNone(actor_wife)
        self.assertEqual(actor_wife.member, "wife")
        self.assertEqual(actor_wife.role, "co_admin")
        self.assertFalse(actor_wife.owner)

        # 列出多账号必须严格脱敏（绝不包含 bot_token）
        accs = weixin_channel.list_member_weixin_accounts(hub.db.data_dir)
        wife_acc = next(a for a in accs if a["member_id"] == "wife")
        self.assertTrue(wife_acc["bound"])
        self.assertNotIn("tok_secret_wife_123", json.dumps(accs))

        # 解绑自动清理目录
        self.assertTrue(weixin_channel.unbind_member_weixin(hub.db.data_dir, "wife"))
        self.assertFalse(any(a["member_id"] == "wife" for a in weixin_channel.list_member_weixin_accounts(hub.db.data_dir)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
