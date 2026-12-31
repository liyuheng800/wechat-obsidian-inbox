#!/usr/bin/env python3
"""V3.1 第二轮真人实测全部问题与防呆机制全覆盖离线回归测试。

覆盖范围：
1. 微信同微信号重复绑定防呆拦截（主号冲突 + 其他成员冲突 + 禁止在网页重复绑主管理员）；
2. 主管理员本机自签手机登录二维码（放行本人，严禁代签他人管理员/已绑定 co_admin）+ 删绑成员无外键阻断；
3. 微信内置浏览器二步登录防误烧提示 + 离线 PWA PNG 图标与 manifest.json；
4. 合并设备凭证与按成员独立模块权限开关（多帮手互不干扰 + co_admin 实时权限收敛 + 防越权赋权）；
5. 排班请假防呆（不在默认排班不再静默吞掉 + 添加成员一键加入默认排班 + Layer 1 合并排班 day 键修复）；
6. 全局文案升级（设置 / 成员与开通管理 / 记录）+ 记录双轨（账本记录 / 事情记录，均支持私密与公共 + 关键词检索）；
7. 库存每餐时间点过后自动幂等消减（早 10:00 / 午 14:00 / 晚 21:00，不扣负数，写审计流水）。
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_gateway import ToolCall  # noqa: E402
from domains.family_assistant import FamilyAssistant, Incoming  # noqa: E402
from domains.family_identity import Actor, FamilyIdentity  # noqa: E402
from domains.family_intent import FamilyIntent  # noqa: E402
from domains.kitchen_controller import KitchenHubController  # noqa: E402
from web.pwa_assets import PWA_APP_HTML  # noqa: E402
import weixin_channel  # noqa: E402


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Round2FixesTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="v31_round2_")
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.data_dir = self.root / "data"
        self.members = [
            {"id": "me", "name": "我", "age_group": "adult", "role": "admin", "weixin_uid": "wx_u_owner"},
            {"id": "wife", "name": "妻子", "age_group": "adult", "role": "co_admin"},
            {"id": "grandma", "name": "奶奶", "age_group": "elder", "role": "elder"},
            {"id": "kid", "name": "宝宝", "age_group": "child", "child_age_years": 5, "role": "profile_only"},
        ]

    def _make_hub(self, name: str, *, web: bool = True) -> KitchenHubController:
        hub = KitchenHubController(
            self.data_dir / name,
            self.vault,
            {"id": f"h_{name}", "name": "幸福小家"},
            self.members,
            {"local_ollama": {"enabled": False}, "policy": {"template_weekly_menu": True}},
            {"web_enabled": web, "web_port": 0, "async_publish": True, "auto_deduct_inventory": False},
        )
        if web:
            hub.start_background_services()
            self.addCleanup(hub.stop_background_services)
        return hub

    def _make_client(self, hub: KitchenHubController):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        base = f"http://127.0.0.1:{hub.web_server.bound_port}"

        def req(method: str, path: str, *, cookie: str = "", body=None, ua: str = "Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/131.0"):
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

        def login(member_id: str, role: str, ua: str = "Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/131.0") -> str:
            tk = hub.sessions.issue_magic_ticket(member_id, role, device_label=member_id)
            st, hdrs, _ = req("POST", f"/auth/ticket/{tk['ticket']}", ua=ua)
            self.assertEqual(st, 302)
            return (hdrs.get("Set-Cookie") or hdrs.get("set-cookie")).split(";", 1)[0]

        return req, login

    def test_01_duplicate_weixin_bind_guard_and_clean_delete(self):
        hub = self._make_hub("wx_guard", web=True)
        req, login = self._make_client(hub)
        c_admin = login("me", "admin")

        # 1) 同一微信号（主管理员 wx_u_owner）试图绑定到扩展成员 wife 时必须被防呆拦截，且绝不落盘 token.json
        bound_calls = []

        def _conflict_check(target_mid, wx_uid):
            return weixin_channel.find_weixin_uid_conflict(
                hub.db.data_dir,
                target_mid,
                wx_uid,
                owner_member_id="me",
                primary_owner_uid="wx_u_owner",
                members_list=hub.identity.list_members(),
            )

        mgr = weixin_channel.WeixinQRBindManager(
            hub.db.data_dir,
            on_bound_callback=lambda *a: bound_calls.append(a),
            owner_member_id="me",
            conflict_checker=_conflict_check,
        )
        hub.web_server.weixin_bind_manager = mgr
        hub.web_server.weixin_data_dir = hub.db.data_dir

        # 网页端禁止为主管理员 me 再次启动扩展微信绑定
        st_owner_bind, _, raw_ob = req("POST", "/api/admin/weixin/bind/start", cookie=c_admin, body={"member_id": "me"})
        self.assertEqual(st_owner_bind, 400)
        self.assertIn("主管理员", raw_ob.decode("utf-8"))

        poll_dup = iter([
            {"status": "confirmed", "bot_token": "tok_dup", "ilink_bot_id": "bot_dup", "ilink_user_id": "wx_u_owner"},
        ])
        with patch.object(weixin_channel, "request_qr", return_value={"qrcode": "q_dup", "qrcode_img_content": "https://wx.example/dup"}), \
                patch.object(weixin_channel, "poll_qr", side_effect=lambda *a, **kw: next(poll_dup, {"status": "wait"})):
            st0 = mgr.start_bind("wife", "妻子")
            for _ in range(40):
                cur = mgr.get_status(st0["bind_id"])
                if cur["status"] in ("error", "confirmed"):
                    break
                time.sleep(0.05)
            cur = mgr.get_status(st0["bind_id"])
            self.assertEqual(cur["status"], "error")
            self.assertIn("防呆拦截", cur["message"])
            self.assertEqual(bound_calls, [])
            self.assertFalse((hub.db.data_dir / "weixin_accounts" / "wife" / "token.json").exists())

        # 2) 已绑定独立微信并写入 family_accounts 的扩展成员，移除成员时必须平滑清理外键不报错
        fid = FamilyIdentity(hub.db, hub.identity.household_id, "weixin", {"owner_member_id": "me"})
        st_add, _, raw_add = req("POST", "/api/admin/members", cookie=c_admin, body={
            "display_name": "测试分身", "role": "co_admin", "age_group": "adult",
        })
        self.assertEqual(st_add, 200)
        dup_id = json.loads(raw_add.decode("utf-8"))["member_id"]
        fid.bind_member_account(dup_id, "wx_u_temp", "bot_temp")
        # 3) 验证：已绑定微信时，只删除 channel='weixin' 不误删 channel='wecom'；
        #    以及有外键约束阻止删除成员时，family_accounts 与 member_module_scopes 原子回滚不丢失！
        _, _, raw_fk = req("POST", "/api/admin/members", cookie=c_admin, body={
            "display_name": "采购员", "role": "co_admin", "age_group": "adult",
        })
        fk_id = json.loads(raw_fk.decode("utf-8"))["member_id"]
        fid.bind_member_account(fk_id, "wx_fk_u", "bot_fk")
        fid_wecom = FamilyIdentity(hub.db, hub.identity.household_id, "wecom", {"owner_member_id": "me"})
        fid_wecom.bind_member_account(fk_id, "wecom_fk_u", "wecom_bot")
        hub.sessions.set_member_scopes(fk_id, "co_admin", ["ledger_mine"])
        # 解绑微信只删 weixin，保留 wecom
        st_ub, _, _ = req("POST", f"/api/admin/weixin/{fk_id}/unbind", cookie=c_admin, body={})
        self.assertEqual(st_ub, 200)
        with hub.db.read() as conn:
            chans = {r["channel"] for r in conn.execute(
                "SELECT channel FROM family_accounts WHERE household_id=? AND member_id=?",
                (hub.identity.household_id, fk_id),
            ).fetchall()}
        self.assertEqual(chans, {"wecom"}, "解绑微信绝不可误删企微绑定")

        # 插入 shopping_receipts 外键记录后再删成员 -> 必须返回 400 且 wecom 绑定与自定义 scopes 均保持完整
        with hub.db.tx() as conn:
            conn.execute(
                """INSERT INTO shopping_receipts(household_id, member_id, source_id, created_at, action_hash,
                   received_items, missing_items, stock_event_ids, reply)
                   VALUES (?, ?, 'src_fk_1', ?, 'h1', '[]', '[]', '[]', 'ok')""",
                (hub.identity.household_id, fk_id, datetime.now().isoformat()),
            )
        st_del_fk, _, _ = req("DELETE", f"/api/admin/members/{fk_id}", cookie=c_admin)
        self.assertEqual(st_del_fk, 400)
        with hub.db.read() as conn:
            still_wecom = conn.execute(
                "SELECT 1 FROM family_accounts WHERE household_id=? AND member_id=? AND channel='wecom'",
                (hub.identity.household_id, fk_id),
            ).fetchone()
            still_scope = conn.execute(
                "SELECT scopes_json FROM member_module_scopes WHERE household_id=? AND member_id=?",
                (hub.identity.household_id, fk_id),
            ).fetchone()
        self.assertIsNotNone(still_wecom, "成员删除失败时渠道绑定必须原子回滚保留")
        self.assertIsNotNone(still_scope, "成员删除失败时自定义权限必须原子回滚保留")

        # 4) 验证 bindings 冲突检查 + 并发扫码同一微信号串行化防呆（仅一方可成功）
        self.assertIsNotNone(weixin_channel.find_weixin_uid_conflict(
            hub.db.data_dir, "other_m", "cfg_wx_u", bindings={"cfg_wx_u": "wife"},
        ))
        m_a = json.loads(req("POST", "/api/admin/members", cookie=c_admin, body={"display_name": "并测A", "role": "co_admin"})[2].decode())["member_id"]
        m_b = json.loads(req("POST", "/api/admin/members", cookie=c_admin, body={"display_name": "并测B", "role": "co_admin"})[2].decode())["member_id"]
        barrier = __import__("threading").Barrier(2)

        def _sync_poll(*args, **kwargs):
            try:
                barrier.wait(timeout=2.0)
            except Exception:
                pass
            return {"status": "confirmed", "bot_token": "tok_race", "ilink_bot_id": "bot_race", "ilink_user_id": "wx_race_same"}

        mgr_race = weixin_channel.WeixinQRBindManager(hub.db.data_dir, owner_member_id="me")
        with patch.object(weixin_channel, "request_qr", side_effect=[
            {"qrcode": "qr_a", "qrcode_img_content": "https://wx.example/a"},
            {"qrcode": "qr_b", "qrcode_img_content": "https://wx.example/b"},
        ]), patch.object(weixin_channel, "poll_qr", side_effect=_sync_poll):
            sa = mgr_race.start_bind(m_a, "并测A")
            sb = mgr_race.start_bind(m_b, "并测B")
            for _ in range(60):
                va = mgr_race.get_status(sa["bind_id"])["status"]
                vb = mgr_race.get_status(sb["bind_id"])["status"]
                if va in ("confirmed", "error") and vb in ("confirmed", "error"):
                    break
                time.sleep(0.05)
            statuses = sorted([mgr_race.get_status(sa["bind_id"])["status"], mgr_race.get_status(sb["bind_id"])["status"]])
            self.assertEqual(statuses, ["confirmed", "error"], "并发扫码同一微信号必须且只能有一方成功")

    def test_02_admin_self_qr_wechat_warning_pwa_icons_and_copy(self):
        hub = self._make_hub("pwa_ux", web=True)
        req, login = self._make_client(hub)
        c_admin = login("me", "admin")

        # 1) 主管理员在本机内网可为自己(me)签发扫码登录二维码；禁止代签其他管理员 ID
        st_self, _, raw_self = req("POST", "/api/admin/tickets", cookie=c_admin, body={
            "member_id": "me", "role": "admin", "device_label": "我的手机",
        })
        self.assertEqual(st_self, 200, raw_self.decode("utf-8"))
        tk_info = json.loads(raw_self.decode("utf-8"))
        self.assertTrue(tk_info["qr_data_url"].startswith("data:image/png;base64,"))

        st_other_admin, _, _ = req("POST", "/api/admin/tickets", cookie=c_admin, body={
            "member_id": "other_admin", "role": "admin",
        })
        self.assertEqual(st_other_admin, 403)

        # 2) 微信内置浏览器打开二步确认页：置顶防呆提醒“先用默认浏览器打开”，且 GET 不消费票据
        st_wx, _, html_wx = req("GET", tk_info["path"], ua="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) MicroMessenger/8.0")
        self.assertEqual(st_wx, 200)
        body_wx = html_wx.decode("utf-8")
        self.assertIn("在默认浏览器打开", body_wx)
        self.assertIn("确认在此设备登录", body_wx)
        # 切到 Chrome 依然可正常兑换
        st_chr, _, _ = req("POST", tk_info["path"], ua="Mozilla/5.0 (Linux; Android 14) Chrome/131.0")
        self.assertEqual(st_chr, 302)

        # 3) PWA 离线 PNG 图标与 manifest icons + /api/me 返回永久首页地址
        for icon_path in ("/app/icon-192.png", "/app/icon-512.png"):
            st_i, hdrs_i, raw_i = req("GET", icon_path)
            self.assertEqual(st_i, 200)
            self.assertTrue(raw_i.startswith(b"\x89PNG"))
            self.assertIn("image/png", (hdrs_i.get("Content-Type") or hdrs_i.get("content-type") or ""))
        st_mf, _, raw_mf = req("GET", "/app/manifest.json")
        self.assertEqual(st_mf, 200)
        mf = json.loads(raw_mf.decode("utf-8"))
        self.assertEqual(len(mf["icons"]), 2)

        st_me, _, raw_me = req("GET", "/api/me", cookie=c_admin)
        self.assertEqual(st_me, 200)
        self.assertTrue(json.loads(raw_me.decode("utf-8"))["public_app_url"].endswith("/app"))

        # 4) 全局文案升级与合并校验
        self.assertIn("成员与开通管理", PWA_APP_HTML)
        self.assertIn("设置", PWA_APP_HTML)
        self.assertIn("记录", PWA_APP_HTML)
        self.assertIn("账本记录", PWA_APP_HTML)
        self.assertIn("事情记录", PWA_APP_HTML)
        self.assertIn("openPwaInstallGuide", PWA_APP_HTML)
        self.assertNotIn("成员与开通入口", PWA_APP_HTML)
        self.assertNotIn("设备管理与帮手权限", PWA_APP_HTML)
        self.assertNotIn("家庭监控", PWA_APP_HTML)

    def test_03_merged_member_devices_and_per_member_live_scopes(self):
        hub = self._make_hub("scopes", web=True)
        req, login = self._make_client(hub)
        c_admin = login("me", "admin")

        # 添加两位独立帮手
        _, _, r1 = req("POST", "/api/admin/members", cookie=c_admin, body={"display_name": "张阿姨", "role": "helper", "age_group": "adult"})
        _, _, r2 = req("POST", "/api/admin/members", cookie=c_admin, body={"display_name": "李叔叔", "role": "helper", "age_group": "adult"})
        h1_id = json.loads(r1.decode("utf-8"))["member_id"]
        h2_id = json.loads(r2.decode("utf-8"))["member_id"]

        c_h1 = login(h1_id, "helper")
        c_h2 = login(h2_id, "helper")
        c_wife = login("wife", "co_admin")

        # 1) GET /api/admin/members 合并返回每个成员的活跃设备、可配置权限与排班状态
        st_m, _, raw_m = req("GET", "/api/admin/members", cookie=c_admin)
        self.assertEqual(st_m, 200)
        m_list = json.loads(raw_m.decode("utf-8"))["members"]
        h1_obj = next(m for m in m_list if m["id"] == h1_id)
        self.assertEqual(len(h1_obj["active_sessions"]), 1)
        self.assertGreaterEqual(len(h1_obj["editable_scopes"]), 3)

        # 2) 仅收紧张阿姨的权限为 [shopping] -> 张阿姨访问 /api/study 立刻 403，但李叔叔依然 200（独立生效！）
        st_sc, _, _ = req("POST", f"/api/admin/members/{h1_id}/scopes", cookie=c_admin, body={"scopes": ["shopping", "admin", "ops"]})
        self.assertEqual(st_sc, 200)
        self.assertEqual(req("GET", "/api/study", cookie=c_h1)[0], 403)
        self.assertEqual(req("GET", "/api/kitchen/shopping", cookie=c_h1)[0], 200)
        self.assertEqual(req("GET", "/api/admin/members", cookie=c_h1)[0], 403)  # 越权传 admin/ops 必须被白名单过滤
        self.assertEqual(req("GET", "/api/study", cookie=c_h2)[0], 200)

        # 3) 对共同管理员 wife 动态关闭 study 与 kitchen -> 立即 403，保留 ledger_mine/ledger_shared 正常 200
        st_ws, _, _ = req("POST", "/api/admin/members/wife/scopes", cookie=c_admin, body={"scopes": ["ledger_mine", "ledger_shared"]})
        self.assertEqual(st_ws, 200)
        self.assertEqual(req("GET", "/api/study", cookie=c_wife)[0], 403)
        self.assertEqual(req("GET", "/api/kitchen/menu", cookie=c_wife)[0], 403)
        self.assertEqual(req("GET", "/api/ledger?view=mine", cookie=c_wife)[0], 200)

        # 4) P1-1: 关闭 kitchen 权限后，wife 不得在 /api/drafts 看到或审批库存草稿（必须 403 拦截）
        fake_cfg = SimpleNamespace(
            data_dir=hub.db.data_dir, vault=self.vault, channel="weixin",
            household={"id": hub.identity.household_id, "name": "幸福小家"},
            members=self.members, ai={"policy": {"template_weekly_menu": True}},
            family_assistant={"enabled": True, "owner_member_id": "me"}, routes=[],
        )
        assistant = FamilyAssistant(fake_cfg, hub=hub)
        asyncio.run(assistant.dispatch(
            "wx_u_owner", "wx_u_owner", "inst_1", "msg_inv_draft_1", "text", datetime.now(),
            lambda _tmp: asyncio.sleep(0, result=Incoming(text="买了黄瓜2根")),
            lambda *a: asyncio.sleep(0, result="legacy"),
            lambda s: asyncio.sleep(0, result=None),
        ))
        w_drafts = json.loads(req("GET", "/api/drafts", cookie=c_wife)[2].decode("utf-8"))["drafts"]
        self.assertEqual(w_drafts, [], "关闭菜与购权限后不得在草稿箱看到库存草稿")
        a_drafts = json.loads(req("GET", "/api/drafts", cookie=c_admin)[2].decode("utf-8"))["drafts"]
        self.assertEqual(len(a_drafts), 1)
        self.assertEqual(
            req("POST", f"/api/drafts/{a_drafts[0]['id']}/approve", cookie=c_wife, body={})[0],
            403,
            "关闭菜与购权限后直接 POST 审批库存草稿必须返回 403",
        )

        # 5) P1-4: 成员角色由 helper 升为 co_admin 时，旧 helper 会话必须立即被吊销（401），严禁跨角色继承权限
        st_up, _, _ = req("POST", "/api/admin/members", cookie=c_admin, body={
            "id": h1_id, "display_name": "张阿姨", "role": "co_admin", "age_group": "adult",
        })
        self.assertEqual(st_up, 200)
        self.assertEqual(req("GET", "/api/kitchen/shopping", cookie=c_h1)[0], 401, "角色变更后旧角色会话必须立即失效")

        # 6) P1-6: 普通成年成员(member) 发 /打开app 应签发 member 角色（含记录权限），绝不降级成 elder
        _, _, r_std = req("POST", "/api/admin/members", cookie=c_admin, body={
            "display_name": "哥哥", "role": "member", "age_group": "adult",
        })
        std_id = json.loads(r_std.decode("utf-8"))["member_id"]
        tk_std = hub.issue_magic_ticket_link(std_id, "member")
        p_std = hub.sessions.redeem_magic_ticket(tk_std.split("/")[-1])
        self.assertIsNotNone(p_std)
        self.assertEqual(p_std.role, "member")
        self.assertIn("ledger_mine", p_std.scopes)

        # 7) P2-4 & P2-2 & P2-3 & P2-12: 排班接口返回结构化 template，前端具备防竞态与隐式帮手权限控件
        st_sc_get, _, raw_sc_get = req("GET", "/api/admin/schedule", cookie=c_admin)
        self.assertEqual(st_sc_get, 200)
        self.assertIn("template", json.loads(raw_sc_get.decode("utf-8")))
        self.assertIn("syncScheduleCheckboxes", PWA_APP_HTML)
        self.assertIn("saveLegacyHelperScopes", PWA_APP_HTML)
        self.assertIn("scopeSyncState", PWA_APP_HTML)

    def test_04_dual_track_records_finance_and_events_with_privacy(self):
        hub = self._make_hub("records", web=True)
        req, login = self._make_client(hub)
        c_admin = login("me", "admin")
        c_wife = login("wife", "co_admin")

        # 1) 丈夫记：1 笔私密账、1 笔公共账、1 条私密事情、1 条公共事情
        self.assertEqual(req("POST", "/api/ledger", cookie=c_admin, body={
            "kind": "expense", "amount": 380, "category": "购物", "text": "私密机械键盘", "visibility": "private",
        })[0], 200)
        self.assertEqual(req("POST", "/api/ledger", cookie=c_admin, body={
            "kind": "expense", "amount": 45, "category": "买菜", "text": "菜市场买鲜虾和豆腐", "visibility": "shared",
        })[0], 200)
        self.assertEqual(req("POST", "/api/ledger", cookie=c_admin, body={
            "kind": "event", "category": "工作", "text": "私密年度复盘笔记", "visibility": "private",
        })[0], 200)
        self.assertEqual(req("POST", "/api/ledger", cookie=c_admin, body={
            "kind": "event", "category": "亲子", "text": "宝宝今天第一次独立骑完一圈自行车", "visibility": "shared",
        })[0], 200)

        # 2) 按类型与关键词追溯过滤
        _, _, r_ev = req("GET", "/api/ledger?view=mine&type=event", cookie=c_admin)
        ev_rows = json.loads(r_ev.decode("utf-8"))["entries"]
        self.assertEqual(len(ev_rows), 2)
        self.assertTrue(all(e["kind"] == "event" for e in ev_rows))

        _, _, r_fin = req("GET", "/api/ledger?view=mine&type=finance", cookie=c_admin)
        fin_rows = json.loads(r_fin.decode("utf-8"))["entries"]
        self.assertEqual(len(fin_rows), 2)
        self.assertTrue(all(e["kind"] != "event" for e in fin_rows))

        _, _, r_q = req("GET", "/api/ledger?view=mine&q=%E8%87%AA%E8%A1%8C%E8%BD%A6", cookie=c_admin)
        q_rows = json.loads(r_q.decode("utf-8"))["entries"]
        self.assertEqual(len(q_rows), 1)
        self.assertIn("自行车", q_rows[0]["evidence"])

        # 3) 妻子查看家庭公共记录：能看公共事情原文 + 公共账单分类/金额（不露原话），绝对看不到丈夫任何私密账或私密事情！
        _, _, r_sh = req("GET", "/api/ledger?view=shared", cookie=c_wife)
        sh_rows = json.loads(r_sh.decode("utf-8"))["entries"]
        self.assertEqual(len(sh_rows), 2)
        sh_ev = next(e for e in sh_rows if e["kind"] == "event")
        sh_fin = next(e for e in sh_rows if e["kind"] != "event")
        self.assertIn("独立骑完一圈自行车", sh_ev["evidence"])
        self.assertEqual(sh_fin["category"], "买菜")
        self.assertEqual(sh_fin["amount_cents"], 4500)
        self.assertNotIn("鲜虾和豆腐", sh_fin["evidence"])
        self.assertFalse(any("私密" in (e.get("evidence") or "") for e in sh_rows))

        # 4) P2-9: 仅记了公共事情(visibility='shared', shared=0) 且未绑微信的 co_admin，依然允许本机签发首次扫码入口（200）；
        #    一旦记入私密事情(visibility='private')，则立即 403 拒绝管理员代签！
        _, _, r_ca = req("POST", "/api/admin/members", cookie=c_admin, body={"display_name": "新共管", "role": "co_admin"})
        ca_id = json.loads(r_ca.decode("utf-8"))["member_id"]
        c_ca = login(ca_id, "co_admin")
        self.assertEqual(req("POST", "/api/ledger", cookie=c_ca, body={
            "kind": "event", "category": "家务", "text": "已预约周六上门清洗油烟机", "visibility": "shared",
        })[0], 200)
        self.assertEqual(req("POST", "/api/admin/tickets", cookie=c_admin, body={
            "member_id": ca_id, "role": "co_admin",
        })[0], 200, "仅有公共事情记录不应误判为已有私账")
        self.assertEqual(req("POST", "/api/ledger", cookie=c_ca, body={
            "kind": "event", "category": "心情", "text": "私人心情日记", "visibility": "private",
        })[0], 200)
        self.assertEqual(req("POST", "/api/admin/tickets", cookie=c_admin, body={
            "member_id": ca_id, "role": "co_admin",
        })[0], 403, "有私密事情记录后必须禁止管理员代签")

        # 5) P1-2 & P2-10: AI Tool 产出 event 时保留合法事件分类(如 工作)，且无明确公开意图时强守 private 并明示可见性
        intent = FamilyIntent(hub, hub.ai, hub.ledger, hub.study, {"enabled": True})
        actor_me = Actor(hub.identity.household_id, "me", "weixin", "wx_u_owner", True, role="admin")
        tc_priv = ToolCall(id="tc_ev_1", name="record_ledger", arguments={
            "kind": "event", "amount": None, "category": "工作",
            "desc": "完成了季度复盘", "date": "2026-12-31", "visibility": "shared", "raw_span": "完成了季度复盘",
        })
        _, acts_priv = intent.adjudicate_tool_calls(actor_me, "今天完成了季度复盘", datetime(2026, 12, 31, 18, 0), [tc_priv])
        self.assertEqual(acts_priv[0]["category"], "工作")
        self.assertEqual(acts_priv[0]["visibility"], "private")
        self.assertIn("仅自己可见", acts_priv[0]["summary"])

        _, acts_pub = intent.adjudicate_tool_calls(actor_me, "全家共享：完成了季度复盘", datetime(2026, 12, 31, 18, 0), [tc_priv])
        self.assertEqual(acts_pub[0]["category"], "工作")
        self.assertEqual(acts_pub[0]["visibility"], "shared")
        self.assertIn("家庭公共可见", acts_pub[0]["summary"])

    def test_05_attendance_no_silent_drop_and_join_default_schedule(self):
        hub = self._make_hub("sched", web=False)
        # 新建一个默认未入排班的共同管理员成员
        prof_out = hub.identity.upsert_member("", "小姑", age_group="adult", role="co_admin", join_default_schedule=False)
        self.assertFalse(hub.identity.is_member_in_default_schedule(prof_out.id))

        fake_cfg = SimpleNamespace(
            data_dir=hub.db.data_dir,
            vault=self.vault,
            channel="weixin",
            household={"id": hub.identity.household_id, "name": "幸福小家"},
            members=self.members,
            ai={"policy": {"template_weekly_menu": True}},
            family_assistant={"enabled": True, "owner_member_id": "me"},
            routes=[],
        )
        assistant = FamilyAssistant(fake_cfg, hub=hub)
        assistant.identity.bind_member_account(prof_out.id, "wx_out", "inst_out")

        # 1) 不在默认排班里说“买了黄瓜2根花了10元，明晚我不吃” -> 不得静默丢掉请假意图，应给出友好提示！
        replies = []

        async def _send_msg(text: str, mid: str):
            replies.clear()
            await assistant.dispatch(
                "wx_out", "wx_out", "inst_out", mid, "text", datetime(2026, 12, 31, 10, 30),
                lambda _tmp: asyncio.sleep(0, result=Incoming(text=text)),
                lambda *a: asyncio.sleep(0, result="legacy"),
                lambda s: asyncio.sleep(0, result=replies.append(s)),
                bound_member_id=prof_out.id,
            )
            return "\n".join(replies)

        r_draft = asyncio.run(_send_msg("买了黄瓜2根花了10元，明晚我不吃", "m_att_1"))
        self.assertIn("待确认", r_draft)
        self.assertIn("原本未安排", r_draft)
        r_ok = asyncio.run(_send_msg("确认", "m_att_2"))
        self.assertIn("10.00", r_ok)
        self.assertIn("原本未安排", r_ok)

        # 2) 一键加入默认排班后，再说“明晚我不吃”即正常生成真正的排班请假动作
        hub.identity.set_member_in_default_schedule(prof_out.id, True)
        self.assertTrue(hub.identity.is_member_in_default_schedule(prof_out.id))
        intent = FamilyIntent(hub, hub.ai, hub.ledger, hub.study, {"enabled": True})
        actor_out = Actor(hub.identity.household_id, prof_out.id, "weixin", "acc_out", False, role="co_admin")
        acts = asyncio.run(intent.parse(actor_out, "明晚我不吃", datetime(2026, 12, 31, 10, 30)))
        self.assertTrue(any(a["kind"] == "attendance" for a in acts), acts)

        # 3) 验证 Layer 1 _build_merged_attendance_action 含有 day 键且可正常 _apply 不报 KeyError
        merged = intent._build_merged_attendance_action(date(2027, 1, 1), "dinner", [(prof_out.id, "absent")])
        self.assertIsNotNone(merged)
        self.assertEqual(merged["kind"], "attendance")
        self.assertEqual(merged["day"], "2027-01-01")
        with hub.db.tx() as conn:
            res_txt = assistant._apply(conn, actor_out, merged, "src_merged_1", datetime(2026, 12, 31, 10, 30))
        self.assertIn("已更新", res_txt)

        # 4) P2-5: 已关闭的餐次（enabled=False 但残留 diners），移出成员时绝不可意外将其重新启用
        tpl = hub.identity.get_default_schedule()
        tpl["mon"]["breakfast"]["enabled"] = False
        tpl["mon"]["breakfast"]["diners"] = [prof_out.id, "me"]
        hub.identity._save_default_schedule(tpl)
        hub.identity.set_member_in_default_schedule(prof_out.id, False)
        self.assertFalse(hub.identity.get_default_schedule()["mon"]["breakfast"]["enabled"])

    def test_06_auto_deduct_inventory_after_meal_times(self):
        hub = self._make_hub("autodeduct", web=False)
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        asyncio.run(hub.kitchen.generate_weekly_menu(ref_monday=monday))
        asyncio.run(hub.publish_and_deliver_latest_plan(week_hint="本周", async_mode=True))

        # 查出今天早/午/晚餐所需食材，先把冰箱补足
        pub = hub.kitchen.get_published_bundle_for_date(today)
        self.assertIsNotNone(pub)
        today_items = [it for it in pub["items"] if it["meal_date"] == today.isoformat()]
        self.assertGreaterEqual(len(today_items), 2)

        # P1-5: 模拟在今天 11:30 发布本周菜单 -> 之前已过去的昨日餐次及今天 10:00 早餐绝不可倒扣当前库存！
        with hub.db.tx() as conn:
            conn.execute(
                "UPDATE meal_plans SET published_at = ? WHERE id = ?",
                (datetime(today.year, today.month, today.day, 11, 30, 0).isoformat(timespec="seconds"), pub["id"]),
            )
        ing_seeds = []
        for it in today_items:
            for d in it["dishes"]:
                for ing in d.get("ingredients") or []:
                    ing_seeds.append({"name": ing["name"], "quantity": 2000, "unit": "克"})
        hub.kitchen.upsert_inventory_items(ing_seeds[:8])
        res_midweek = hub.kitchen.auto_deduct_past_meals(now=datetime(today.year, today.month, today.day, 12, 0))
        self.assertEqual(res_midweek["deducted_count"], 0, f"周中发布后不得倒扣发布前已过去餐次：{res_midweek}")

        # 将 published_at 改回清晨 06:00，正常按餐后时间点消减
        with hub.db.tx() as conn:
            conn.execute(
                "UPDATE meal_plans SET published_at = ? WHERE id = ?",
                (datetime(today.year, today.month, today.day, 6, 0, 0).isoformat(timespec="seconds"), pub["id"]),
            )

        # 1) 上午 9:00：未过早餐 10:00 消减点，今天餐次不得提前扣减
        res_9 = hub.kitchen.auto_deduct_past_meals(now=datetime(today.year, today.month, today.day, 9, 0))
        self.assertFalse(any(m.startswith(today.isoformat()) for m in res_9["meals"]))

        # 2) 上午 10:30：已过早餐 10:00，自动消减今日早餐且不扣午/晚餐；再次调用 100% 幂等
        res_10 = hub.kitchen.auto_deduct_past_meals(now=datetime(today.year, today.month, today.day, 10, 30))
        self.assertIn(f"{today.isoformat()} breakfast", res_10["meals"])
        self.assertNotIn(f"{today.isoformat()} dinner", res_10["meals"])
        res_10_dup = hub.kitchen.auto_deduct_past_meals(now=datetime(today.year, today.month, today.day, 10, 45))
        self.assertEqual(res_10_dup["deducted_count"], 0)

        # 3) P2-11 & P2-1: 刻意把晚餐第一样主食材库存设为 1 克（小于配方量），再给第二样食材写入 21:10 的局部盘点快照；
        #    晚上 21:30 消减时：1 克食材必须记实际扣减 -1.0（绝非整份配方量），21:10 盘点后的食材必须保留盘点余额不被倒扣！
        dinner_item = next(it for it in today_items if it["meal_type"] == "dinner")
        dinner_ings = [ing for d in dinner_item["dishes"] for ing in (d.get("ingredients") or [])]
        low_ing = dinner_ings[0]["name"]
        snap_ing = dinner_ings[1]["name"] if len(dinner_ings) > 1 else ""
        hub.kitchen.upsert_inventory_items([{"name": low_ing, "quantity": 1, "unit": "克"}], snapshot=True)
        with hub.db.tx() as conn:
            # 把 low_ing 的 snapshot 时间拨回到 18:00（晚餐前）以便测试实际扣减 1g
            conn.execute(
                "UPDATE kitchen_stock_events SET recorded_at = ? WHERE household_id = ? AND action = 'snapshot'",
                (datetime(today.year, today.month, today.day, 18, 0, 0).isoformat(timespec="seconds"), hub.identity.household_id),
            )
        if snap_ing and snap_ing != low_ing:
            hub.kitchen.upsert_inventory_items([{"name": snap_ing, "quantity": 555, "unit": "克"}], snapshot=True)
            with hub.db.tx() as conn:
                conn.execute(
                    """UPDATE kitchen_stock_events SET recorded_at = ?
                       WHERE id = (SELECT MAX(id) FROM kitchen_stock_events WHERE household_id = ? AND action = 'snapshot')""",
                    (datetime(today.year, today.month, today.day, 21, 10, 0).isoformat(timespec="seconds"), hub.identity.household_id),
                )

        res_21 = hub.run_auto_deduct_once(now=datetime(today.year, today.month, today.day, 21, 30))
        self.assertTrue(any("dinner" in m for m in res_21["meals"]))
        with hub.db.read() as conn:
            ev_rows = conn.execute(
                "SELECT std_name, quantity, balance FROM kitchen_stock_events WHERE household_id = ? AND action = 'auto_meal_deduct'",
                (hub.identity.household_id,),
            ).fetchall()
            self.assertGreater(len(ev_rows), 0)
            from knowledge.ingredients import normalize_ingredient_name
            low_std = normalize_ingredient_name(low_ing)
            low_evs = [r for r in ev_rows if r["std_name"] == low_std]
            self.assertTrue(low_evs and low_evs[-1]["quantity"] == -1.0 and low_evs[-1]["balance"] == 0.0, f"1g 扣空必须记 -1.0：{low_evs}")
            if snap_ing and snap_ing != low_ing:
                snap_std = normalize_ingredient_name(snap_ing)
                snap_row = conn.execute(
                    "SELECT quantity FROM ingredients_inventory WHERE household_id = ? AND std_name = ?",
                    (hub.identity.household_id, snap_std),
                ).fetchone()
                self.assertIsNotNone(snap_row)
                self.assertEqual(snap_row["quantity"], 555.0, "餐后盘点快照余额不得被历史餐次倒扣")


if __name__ == "__main__":
    unittest.main(verbosity=2)
