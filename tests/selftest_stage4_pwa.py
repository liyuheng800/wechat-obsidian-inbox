#!/usr/bin/env python3
"""V3.1 阶段 4 多角色 PWA 端到端离线验收测试：
覆盖：Magic Ticket 一次性兑换 HttpOnly+SameSite=Strict Cookie、重放拒绝(401)、
4 角色跨端实时同步、服务端强制 RBAC 与行级私账隔离(403)、管理员秒级吊销设备(401)、
帮手细粒度模块开关动态拦截(403)、老人步骤图轮播接口与 WebP 媒体读取、
微信草稿 PWA 一键确认、/api/kitchen/publish 秒回(<200ms)、内网限定公网 XFF 403、
CSP/安全响应头与滑动窗口 Rate Limit (429)。
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from domains.family_assistant import FamilyAssistant, Incoming  # noqa: E402
from domains.kitchen_controller import KitchenHubController  # noqa: E402


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Stage4PWATest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="v31_stage4_pwa_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.data_dir = self.root / "data"

        members = [
            {"id": "me", "name": "我", "age_group": "adult", "role": "admin", "weixin_uid": "u_me"},
            {"id": "wife", "name": "老婆", "age_group": "adult", "role": "co_admin", "weixin_uid": "u_wife"},
            {"id": "grandma", "name": "奶奶", "age_group": "elder", "role": "member", "dietary_notes": "少油软烂"},
            {"id": "kid", "name": "宝宝", "age_group": "child", "child_age_years": 3, "role": "member", "dietary_notes": "免辣 过敏:花生"},
        ]
        cfg_push = {
            "web_enabled": True,
            "web_host": "127.0.0.1",
            "web_port": 0,
            "async_publish": True,
            "generate_mp4_video": False,
        }
        with patch("elder_delivery.media_pipeline.detect_macos_zh_voice", return_value=""), \
             patch("elder_delivery.media_pipeline.resolve_ffmpeg", return_value=""):
            self.hub = KitchenHubController(
                self.data_dir,
                self.vault,
                {"id": "home_default", "name": "测试之家"},
                members,
                {"policy": {"template_weekly_menu": True}},
                cfg_push,
            )

        from types import SimpleNamespace
        fake_cfg = SimpleNamespace(
            data_dir=self.data_dir,
            vault=self.vault,
            channel="weixin",
            household={"id": "home_default", "name": "测试之家"},
            members=members,
            ai={"policy": {"template_weekly_menu": True}},
            family_assistant={"enabled": True, "owner_member_id": "me", "bindings": {"u_wife": "wife"}},
        )
        self.assistant = FamilyAssistant(fake_cfg, hub=self.hub)
        self.hub.web_server.start()
        self.addCleanup(self.hub.stop_background_services)
        self.base = f"http://127.0.0.1:{self.hub.web_server.bound_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def _req(self, method: str, path: str, *, cookie: str = "", body: dict = None, headers: dict = None):
        hdrs = dict(headers or {})
        if cookie:
            hdrs["Cookie"] = cookie
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=5) as resp:
                raw = resp.read()
                return resp.status, dict(resp.headers.items()), raw
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, dict(e.headers.items()), raw

    def _login_as(self, member_id: str, role: str) -> str:
        info = self.hub.sessions.issue_magic_ticket(member_id, role, device_label=f"{member_id}_phone")
        # 1) GET 仅渲染防误烧确认页，绝不消费票据（连续两次 GET 均返回 200）
        st_get1, _, raw1 = self._req("GET", f"/auth/ticket/{info['ticket']}")
        st_get2, _, _ = self._req("GET", f"/auth/ticket/{info['ticket']}")
        self.assertEqual(st_get1, 200)
        self.assertEqual(st_get2, 200)
        self.assertIn("确认在此设备登录", raw1.decode("utf-8"))
        # 2) POST 才原子消费票据并签发 HttpOnly + SameSite=Strict 会话 Cookie
        st, hdrs, _ = self._req("POST", f"/auth/ticket/{info['ticket']}")
        self.assertEqual(st, 302)
        set_cookie = hdrs.get("Set-Cookie") or hdrs.get("set-cookie") or ""
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        cookie_val = set_cookie.split(";", 1)[0]
        # 3) 验证同一一次性票据二次重放必须被拒绝 (401)
        st2, _, _ = self._req("POST", f"/auth/ticket/{info['ticket']}")
        self.assertEqual(st2, 401, "Magic Ticket 必须一次性消费，重放应返回 401")
        st3, _, _ = self._req("GET", f"/auth/ticket/{info['ticket']}")
        self.assertEqual(st3, 401, "已消费票据再次 GET 应返回 401")
        return cookie_val

    def test_01_pwa_shell_security_headers_and_4_roles_rbac_matrix(self):
        # 1) 静态壳与安全响应头校验
        for path in ("/app", "/app/manifest.json", "/app/sw.js"):
            st, hdrs, raw = self._req("GET", path)
            self.assertEqual(st, 200, path)
            low_hdrs = {k.lower(): v for k, v in hdrs.items()}
            self.assertEqual(low_hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(low_hdrs.get("x-frame-options"), "DENY")
            self.assertEqual(low_hdrs.get("referrer-policy"), "no-referrer")
            self.assertIn("default-src 'self'", low_hdrs.get("content-security-policy", ""))
            self.assertGreater(len(raw), 50)

        # 未登录访问受保护 API 返回 401
        st_unauth, _, _ = self._req("GET", "/api/me")
        self.assertEqual(st_unauth, 401)

        # 2) 登录 4 个角色
        c_admin = self._login_as("me", "admin")
        c_wife = self._login_as("wife", "co_admin")
        c_elder = self._login_as("grandma", "elder")
        c_helper = self._login_as("helper", "helper")

        # 3) 账本行级隔离 + 越权探针
        st, _, _ = self._req("POST", "/api/ledger", cookie=c_admin, body={
            "amount": 188, "category": "购物", "text": "给妻子买生日惊喜", "visibility": "private",
        })
        self.assertEqual(st, 200)
        st, _, _ = self._req("POST", "/api/ledger", cookie=c_admin, body={
            "amount": 52.5, "category": "买菜", "text": "全家买菜", "visibility": "shared",
        })
        self.assertEqual(st, 200)
        st, _, _ = self._req("POST", "/api/ledger", cookie=c_wife, body={
            "amount": 99, "category": "购物", "text": "妻子私人护肤", "visibility": "private",
        })
        self.assertEqual(st, 200)

        # 妻子看 mine 只看到自己私账，绝看不到丈夫私账
        st, _, raw = self._req("GET", "/api/ledger?view=mine", cookie=c_wife)
        self.assertEqual(st, 200)
        wife_mine = json.loads(raw.decode())["entries"]
        self.assertTrue(any("妻子私人护肤" in e["evidence"] for e in wife_mine))
        self.assertFalse(any("生日惊喜" in e["evidence"] for e in wife_mine))

        # 妻子看 shared 能看到家庭公共买菜汇总（含金额与分类，但不暴露原话隐私文本）
        st, _, raw = self._req("GET", "/api/ledger?view=shared", cookie=c_wife)
        self.assertEqual(st, 200)
        shared_entries = json.loads(raw.decode())["entries"]
        self.assertTrue(any(e["category"] == "买菜" and e["amount_cents"] == 5250 for e in shared_entries))
        self.assertFalse(any("全家买菜" in (e.get("evidence") or "") for e in shared_entries))

        # 越权探针：妻子查丈夫私账 -> 403；妻子调运维/设备吊销 -> 403
        st_x1, _, _ = self._req("GET", "/api/ledger?view=private&owner=me", cookie=c_wife)
        self.assertEqual(st_x1, 403)
        st_x2, _, _ = self._req("GET", "/api/ops/overview", cookie=c_wife)
        self.assertEqual(st_x2, 403)
        st_x3, _, _ = self._req("GET", "/api/admin/devices", cookie=c_wife)
        self.assertEqual(st_x3, 403)

        # 越权探针：老人/帮手查账本 -> 403
        self.assertEqual(self._req("GET", "/api/ledger", cookie=c_elder)[0], 403)
        self.assertEqual(self._req("GET", "/api/ledger", cookie=c_helper)[0], 403)
        self.assertEqual(self._req("GET", "/api/study", cookie=c_elder)[0], 403)

        # 4) 跨角色学习清单联动 + 帮手模块开关动态生效 + 一键秒级吊销帮手设备
        st, _, raw = self._req("POST", "/api/study", cookie=c_wife, body={"subject": "数学", "title": "口算第12页"})
        self.assertEqual(st, 200)
        tid = json.loads(raw.decode())["task"]["id"]

        # 帮手默认拥有 study 权限，可查看并勾选
        st, _, raw = self._req("GET", "/api/study", cookie=c_helper)
        self.assertEqual(st, 200)
        self.assertEqual(len(json.loads(raw.decode())["tasks"]), 1)
        st, _, _ = self._req("POST", f"/api/study/{tid}/toggle", cookie=c_helper, body={})
        self.assertEqual(st, 200)

        # 管理员实时关闭帮手 study 权限 -> 帮手立刻被 403 拦截
        st, _, _ = self._req("POST", "/api/admin/helper/scopes", cookie=c_admin, body={"scopes": ["shopping"]})
        self.assertEqual(st, 200)
        self.assertEqual(self._req("GET", "/api/study", cookie=c_helper)[0], 403)
        self.assertEqual(self._req("GET", "/api/elder/menu", cookie=c_helper)[0], 403)
        self.assertEqual(self._req("GET", "/api/kitchen/shopping", cookie=c_helper)[0], 200)

        # 管理员一键吊销帮手设备会话（使用非敏感 device_id，绝不暴露 session_id）-> 帮手所有接口立刻 401
        st, _, raw = self._req("GET", "/api/admin/devices", cookie=c_admin)
        self.assertEqual(st, 200)
        sessions_list = json.loads(raw.decode())["sessions"]
        self.assertTrue(all("session_id" not in s and "device_id" in s for s in sessions_list))
        helper_sess = next(s for s in sessions_list if s["role"] == "helper" and s["active"])
        st, _, _ = self._req("POST", f"/api/admin/devices/{helper_sess['device_id']}/revoke", cookie=c_admin, body={})
        self.assertEqual(st, 200)
        self.assertEqual(self._req("GET", "/api/kitchen/shopping", cookie=c_helper)[0], 401)
        self.assertEqual(self._req("GET", "/api/me", cookie=c_helper)[0], 401)

    def test_02_kitchen_publish_fast_elder_steps_media_and_draft_sync(self):
        c_admin = self._login_as("me", "admin")
        c_elder = self._login_as("grandma", "elder")

        # 生成下周菜单草稿
        today = date.today()
        next_mon = today - timedelta(days=today.weekday()) + timedelta(days=7)
        asyncio.run(self.hub.kitchen.generate_weekly_menu(ref_monday=next_mon))

        # PWA 一键定稿必须 < 200ms 秒回
        t0 = time.perf_counter()
        st, _, raw = self._req("POST", "/api/kitchen/publish", cookie=c_admin, body={"week_hint": "下周"})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(st, 200)
        self.assertLess(elapsed_ms, 200.0)
        self.assertIn("已定稿发布", json.loads(raw.decode())["message"])

        # 老人端获取带 steps_media 步骤图列表的已发布菜单，并可成功拉取 WebP 步骤图
        st, _, raw = self._req("GET", "/api/elder/menu", cookie=c_elder)
        self.assertEqual(st, 200)
        meals = json.loads(raw.decode())["meals"]
        self.assertGreater(len(meals), 0)
        first_dish = meals[0]["dishes"][0]
        self.assertGreater(len(first_dish["steps_media"]), 0)
        step_url = first_dish["steps_media"][0]["url"]
        st_img, hdrs_img, img_bytes = self._req("GET", step_url, cookie=c_elder)
        self.assertEqual(st_img, 200)
        self.assertIn("webp", (hdrs_img.get("Content-Type") or "").lower())
        self.assertGreater(len(img_bytes), 50)

        # 用户上传实拍图替换步骤图
        buf = io.BytesIO()
        Image.new("RGB", (200, 150), (180, 90, 60)).save(buf, format="PNG")
        st_up, _, raw_up = self._req("POST", f"/api/recipe_steps/{first_dish['slug']}/upload", cookie=c_admin, body={
            "dish_name": first_dish["name"],
            "step_index": 1,
            "step_title": first_dish["steps"][0],
            "image_base64": base64.b64encode(buf.getvalue()).decode("ascii"),
        })
        self.assertEqual(st_up, 200)
        self.assertEqual(json.loads(raw_up.decode())["step"]["source"], "user_photo")

        # 微信草稿 -> PWA 首页实时协同确认
        replies = []
        async def _reply(msg):
            replies.append(msg)

        async def _load_inc(_tmp):
            return Incoming(text="买了土豆2斤花了8元，今晚我不吃")

        asyncio.run(self.assistant.dispatch(
            "u_me", "u_me", "inst1", "msg_pwa_sync_1", "text", datetime.now(),
            _load_inc,
            lambda: asyncio.sleep(0),
            _reply,
        ))
        st, _, raw = self._req("GET", "/api/drafts", cookie=c_admin)
        self.assertEqual(st, 200)
        drafts = json.loads(raw.decode())["drafts"]
        self.assertEqual(len(drafts), 1, f"应存在 1 条微信待确认草稿，实际回复：{replies}")
        st, _, raw = self._req("POST", f"/api/drafts/{drafts[0]['id']}/approve", cookie=c_admin, body={})
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        self.assertTrue(json.loads(raw.decode())["ok"])

    def test_03_intranet_only_xff_block_audit_and_rate_limit(self):
        c_admin = self._login_as("me", "admin")

        # 本机内网可正常访问 /api/ops/overview 与 /metrics
        self.assertEqual(self._req("GET", "/api/ops/overview", cookie=c_admin)[0], 200)
        self.assertEqual(self._req("GET", "/metrics")[0], 200)

        # 模拟经公网 Funnel 透传带外部 X-Forwarded-For -> 全部强制 403
        pub_hdr = {"X-Forwarded-For": "203.0.113.45"}
        self.assertEqual(self._req("GET", "/api/ops/overview", cookie=c_admin, headers=pub_hdr)[0], 403)
        self.assertEqual(self._req("GET", "/api/admin/devices", cookie=c_admin, headers=pub_hdr)[0], 403)
        self.assertEqual(self._req("GET", "/metrics", headers=pub_hdr)[0], 403)

        # 审计日志中应记录了被拦截的 403 事件
        st, _, raw = self._req("GET", "/api/ops/traces", cookie=c_admin)
        self.assertEqual(st, 200)
        logs = json.loads(raw.decode())["audit_logs"]
        self.assertTrue(any(l["status_code"] == 403 for l in logs))

        # 触发 Rate Limit (429)
        self.hub.web_server.rate_limiter.default_limit = 3
        self.hub.web_server.rate_limiter._buckets.clear()
        codes = [self._req("GET", "/api/me", cookie=c_admin)[0] for _ in range(5)]
        self.assertIn(429, codes, f"超频访问必须触发 429 限流：{codes}")

        # 微信指令 /打开app 可正常签发 60s 一次性链接
        reply = asyncio.run(self.hub.handle_text_command("u_me", "/打开app 奶奶", bot_owner_uid="u_me"))
        self.assertIn("/auth/ticket/", reply)
        self.assertIn("elder", reply)


if __name__ == "__main__":
    unittest.main(verbosity=2)
