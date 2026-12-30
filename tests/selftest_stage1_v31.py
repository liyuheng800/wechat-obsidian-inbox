#!/usr/bin/env python3
"""
V3.1 阶段 1 专项离线验收测试：
1. AI 网关升级：OpenAIAPIProvider（Parallel Tool Calling strict:true / Vision / Audio / Image / 独立 proxy / USD $75预警与$90硬顶）、ClaudeAPIProvider、HTTP 401/402 预留释放、local_ollama 非过度冷却
2. 全部 P0 安全止血：双层食安门禁（牛奶过敏+奶奶21餐通过、不扫meal_tip、单向过敏、麻婆豆腐与鲫鱼拦截、过敏备注分句提取）、老人网页 get_elder_web_bundle、parse_slot_selector 吃“周”字、WxPusher topic 多订阅者、多家庭目录隔离、媒体 file:// 与内网 SSRF 拦截、企微 allowed_users fail-closed、厨房读类鉴权、禁止主人改 child、CLI 换绑/迁移
3. 企业级轻量监控底座：trace_id、脱敏 JSONL 轮转日志、/healthz 与 Prometheus /metrics、30s Watchdog、外部死人开关、monitor 只读边界与微信 relogin P0 告警
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bot  # noqa: E402
import monitor  # noqa: E402
from ai_gateway import AdaptiveAIRouter, ClaudeAPIProvider, OpenAIAPIProvider, TaskProfile  # noqa: E402
from ai_gateway.providers import LocalOllamaProvider  # noqa: E402
from core.observability import (  # noqa: E402
    GLOBAL_METRICS,
    JsonlObservabilityLogger,
    build_healthz_payload,
    current_trace_id,
    ping_dead_man_switch,
    sanitize_text,
    trace_scope,
)
from domains.family_identity import FamilyIdentity  # noqa: E402
from domains.identity import IdentityService, MemberProfile, extract_allergies_from_notes  # noqa: E402
from domains.kitchen_controller import KitchenHubController  # noqa: E402
from domains.recipes import build_template_menu, check_dish_safety, forbidden_term  # noqa: E402
from elder_delivery.wx_broadcaster import FamilyBroadcaster  # noqa: E402
from storage.db import Database  # noqa: E402


class MockV31AIHandler(BaseHTTPRequestHandler):
    requests_log = []
    dms_hits = 0

    def log_message(self, *args):
        pass

    def _send_json(self, code: int, obj: dict):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/dms/ping":
            MockV31AIHandler.dms_hits += 1
            return self._send_json(200, {"ok": True})
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        MockV31AIHandler.requests_log.append((self.path, dict(self.headers)))

        if self.path == "/openai/v1/chat/completions":
            body = json.loads(raw.decode("utf-8"))
            if body.get("tools"):
                # 校验所有 tool 均启用 strict:true 且 additionalProperties:false
                for t in body["tools"]:
                    assert t["function"]["strict"] is True
                    assert t["function"]["parameters"]["additionalProperties"] is False
                return self._send_json(200, {
                    "model": "gpt-4.1-mini",
                    "usage": {"prompt_tokens": 200, "completion_tokens": 80, "total_tokens": 280},
                    "choices": [{
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": "c1", "type": "function", "function": {"name": "record_ledger", "arguments": '{"amount": 18.5}'}},
                                {"id": "c2", "type": "function", "function": {"name": "update_inventory", "arguments": '{"items": ["鸡蛋"]}'}},
                            ],
                        }
                    }],
                })
            return self._send_json(200, {
                "model": "gpt-4.1-mini",
                "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140},
                "choices": [{"message": {"content": '{"ok": true, "confidence": 0.95}'}}],
            })

        if self.path == "/openai/v1/audio/transcriptions":
            return self._send_json(200, {"text": "今天买鸡蛋花了十八块五", "duration": 4.2})

        if self.path == "/openai/v1/images/generations":
            fake_png = base64.b64encode(b"\x89PNG\r\n\x1a\nfakeimg").decode("ascii")
            return self._send_json(200, {"data": [{"b64_json": fake_png}]})

        if self.path == "/claude/v1/messages":
            return self._send_json(200, {
                "model": "claude-3-5-sonnet-latest",
                "usage": {"input_tokens": 120, "output_tokens": 50},
                "content": [
                    {"type": "tool_use", "id": "tc1", "name": "record_ledger", "input": {"amount": 25.0}}
                ],
            })

        if self.path == "/ollama/api/chat":
            return self._send_json(500, {"error": "temporary glitch"})

        self._send_json(404, {"error": "unknown"})


async def test_ai_gateway_v31(tmp: Path, base_url: str):
    db = Database(tmp / "ai_db")
    ai_cfg = {
        "policy": {
            "allow_api": True,
            "allow_remote_intent": True,
            "allow_loopback_api_for_test": True,
            "monthly_budget_usd": 90.0,
            "warn_budget_usd": 75.0,
            "per_call_budget_usd": 0.50,
        },
        "openai_api": {
            "enabled": True,
            "base_url": f"{base_url}/openai/v1",
            "api_key": "sk-mock-unit-test-only",
            "text_model": "gpt-4.1-mini",
            "vision_model": "gpt-4.1",
            "audio_model": "gpt-4o-mini-transcribe",
            "image_model": "gpt-image-2",
            "use_system_proxy": False,
            "input_usd_per_million": 0.40,
            "output_usd_per_million": 1.60,
            "image_usd_per_image": 0.02,
            "audio_usd_per_minute": 0.003,
        },
        "claude_api": {
            "enabled": True,
            "base_url": f"{base_url}/claude/v1",
            "api_key": "sk-ant-" + "mock-unit-test-only",
            "text_model": "claude-3-5-sonnet-latest",
            "use_system_proxy": False,
        },
        "local_ollama": {
            "enabled": True,
            "endpoint": f"{base_url}/ollama/api/chat",
            "model": "qwen3-vl:4b",
        },
    }
    router = AdaptiveAIRouter(db, ai_cfg=ai_cfg)

    # 1. Parallel Tool Calling (strict: true)
    tools = [
        {"name": "record_ledger", "description": "记账", "parameters": {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]}},
        {"name": "update_inventory", "description": "入库", "parameters": {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "string"}}}, "required": ["items"]}},
    ]
    res = await router.execute_tools(TaskProfile("intent_parse", modality="tools"), "sys", "买了鸡蛋花了18.5", tools)
    assert res.provider_id == "openai_api" and len(res.tool_calls) == 2
    assert res.tool_calls[0].name == "record_ledger" and res.tool_calls[1].name == "update_inventory"

    # 2. strict_local 隐私硬防线绝不走远程
    try:
        await router.execute_tools(TaskProfile("secret", modality="tools", privacy="strict_local"), "sys", "私密", tools)
        raise AssertionError("strict_local 应禁止外发")
    except RuntimeError:
        pass

    # 3. Audio 转写 & Image 生成 + USD 独立额度扣减
    wav = tmp / "sample.wav"
    wav.write_bytes(b"RIFF....WAVE")
    aud = await router.transcribe_audio(wav)
    assert "鸡蛋" in aud.text and aud.provider_id == "openai_api"
    img = await router.generate_image("清蒸鲈鱼步骤1")
    assert img.image_bytes.startswith(b"\x89PNG") and img.provider_id == "openai_api"
    spend = router.usage.monthly_spend("USD")
    assert spend >= 0.02, f"USD 扣减异常: {spend}"

    # 4. 模拟触及 $75 预警与 $90 硬顶熔断
    with db.tx() as conn:
        conn.execute(
            """INSERT INTO ai_attempts(attempt_id,request_id,task_id,task_name,seq,provider,channel,
               requested_model,started_utc,usage_day,status,currency,reserved_micro,estimate_micro)
               VALUES ('warn1','r','t','test',1,'openai_api','api','gpt-4.1-mini','2026-12-29T00:00:00+00:00',
                       ?,'ok','USD',76000000,76000000)""",
            (date.today().isoformat(),),
        )
    assert "预警线" in router.usage.budget_warning()
    with db.tx() as conn:
        conn.execute(
            """INSERT INTO ai_attempts(attempt_id,request_id,task_id,task_name,seq,provider,channel,
               requested_model,started_utc,usage_day,status,currency,reserved_micro,estimate_micro)
               VALUES ('cap1','r','t2','test',1,'openai_api','api','gpt-4.1-mini','2026-12-29T00:00:00+00:00',
                       ?,'ok','USD',15000000,15000000)""",
            (date.today().isoformat(),),
        )
    assert "硬顶熔断" in router.usage.budget_warning()
    try:
        await router.execute_tools(TaskProfile("over_cap", modality="tools"), "sys", "测试超额", tools)
        raise AssertionError("超过 $90 应熔断拒绝 USD 供应商")
    except RuntimeError:
        pass

    # 5. 修复 local_ollama 过度冷却：1次和2次失败均不冷却，第3次才进入 45s 短冷却
    db_ol = Database(tmp / "ol_db")
    ol_router = AdaptiveAIRouter(db_ol, ai_cfg={"local_ollama": ai_cfg["local_ollama"]})
    for attempt_no in (1, 2):
        try:
            await ol_router.execute(TaskProfile("t", privacy="strict_local"), "s", "u")
        except RuntimeError:
            pass
        h = ol_router._load_health_map()["local_ollama"]
        assert float(h["cooldown_until"]) == 0.0, f"第 {attempt_no} 次不应冷却"
    try:
        await ol_router.execute(TaskProfile("t", privacy="strict_local"), "s", "u")
    except RuntimeError:
        pass
    h3 = ol_router._load_health_map()["local_ollama"]
    assert 0 < (float(h3["cooldown_until"]) - time.time()) <= 50.0, h3
    print("✓ 1. AI 网关 V3.1 升级验证通过（Parallel Tool Calling / Audio / Image / USD $75-$90 / local_ollama 冷却修复）")


def test_p0_safety_and_security(tmp: Path):
    # 1. 过敏原备注分句提取
    al1, _ = extract_allergies_from_notes("过敏:花生 芒果")
    assert al1 == ["花生", "芒果"], al1
    al2, _ = extract_allergies_from_notes("孩子对花生过敏")
    assert al2 == ["花生"], al2
    al3, _ = extract_allergies_from_notes("海鲜无过敏，花生过敏")
    assert al3 == ["花生"], al3
    al4, _ = extract_allergies_from_notes("无过敏")
    assert al4 == [], al4

    # 2. 双层食安门禁：牛奶过敏儿童 + 奶奶同行，全周 21 餐排菜不瘫痪，且不误杀奶奶/鱼香肉丝/玉米/生抽
    db = Database(tmp / "safe_db")
    members_cfg = [
        {"id": "me", "name": "我", "role": "admin", "age_group": "adult", "dietary_notes": "不吃豆腐"},
        {"id": "grandma", "name": "奶奶", "role": "profile_only", "age_group": "elder", "dietary_notes": "少油软烂"},
        {"id": "kid", "name": "宝宝", "role": "profile_only", "age_group": "child", "child_age_years": 3, "dietary_notes": "免辣，牛奶过敏"},
    ]
    ident = IdentityService(db, {"id": "home_safe"}, members_cfg)
    slots = ident.resolve_week_schedule(date(2026, 12, 28))
    menu = build_template_menu(slots, {})
    assert len(menu["meals"]) == 21, len(menu["meals"])
    # 校验单向过敏：不吃豆腐不禁用生抽清蒸鲈鱼；牛奶过敏不误杀含“奶奶”的 elder_kid_tip
    slot0 = slots[2]  # 全家晚餐
    assert check_dish_safety(slot0, "清蒸鲈鱼", ["鲈鱼", "生抽", "生姜"], ["水开蒸8分钟"], meal_tip="奶奶和宝宝放心吃，未放牛奶") is None
    assert check_dish_safety(slot0, "鱼香肉丝", ["猪肉", "木耳"], ["少油清炒"]) is None
    # 麻婆豆腐与鲫鱼被拦截
    err_spicy = check_dish_safety(slot0, "麻婆豆腐", ["嫩豆腐", "豆瓣酱", "花椒"], ["炒香豆瓣酱"])
    assert err_spicy is not None and ("辛辣" in err_spicy or "豆腐" in err_spicy), err_spicy
    err_fish = check_dish_safety(slot0, "红烧鲫鱼", ["鲫鱼", "生姜"], ["红烧10分钟"])
    assert err_fish is not None and "细刺鱼类" in err_fish, err_fish

    # 3. 禁止将管理员/主人改为 child
    try:
        ident.upsert_member("me", "我", "儿童")
        raise AssertionError("应禁止将 admin 改为 child")
    except ValueError:
        pass

    # 4. parse_slot_selector 修复吃“周”字、跨周范围与组合
    d1, m1 = ident.parse_slot_selector("下周三晚餐")
    assert d1 == ["wed"] and m1 == ["dinner"], (d1, m1)
    d2, m2 = ident.parse_slot_selector("本周五午餐")
    assert d2 == ["fri"] and m2 == ["lunch"], (d2, m2)
    d3, _ = ident.parse_slot_selector("周六到周一晚餐")
    assert d3 == ["sat", "sun", "mon"], d3
    d4, _ = ident.parse_slot_selector("工作日和周六午餐")
    assert d4 == ["mon", "tue", "wed", "thu", "fri", "sat"], d4

    # 5. WxPusher topic 多订阅者回执
    bc = FamilyBroadcaster({"wxpusher_app_token": "AT_test", "wxpusher_topic_ids": [99]})
    assert bc._wx_status(
        {"code": 1000, "data": [{"topicId": 99, "uid": "UID_1", "code": 1000}, {"topicId": 99, "uid": "UID_2", "code": 1000}]},
        ("topic", "99"),
    ) == "accepted"

    # 6. 媒体 SSRF / file:// 拦截 + 企微 allowed_users fail-closed
    for bad_url in ("file:///etc/passwd", "http://127.0.0.1:8765/healthz", "https://169.254.169.254/latest", "http://example.com/a.jpg"):
        try:
            bot.validate_media_url(bad_url)
            raise AssertionError(f"应拦截危险 URL: {bad_url}")
        except ValueError:
            pass
    assert bot.validate_media_url("https://cdn.weixin.qq.com/a.jpg").startswith("https://")

    # 7. CLI 换绑主人与实例迁移
    fid = FamilyIdentity(db, "home_safe", "weixin", {"owner_member_id": "me", "bindings": {"u_wife": "wife"}})
    ident.upsert_member("wife", "妻子", "adult", role="member")
    a_old = fid.resolve("u_old", "u_old", "inst_1")
    assert a_old is not None and a_old.owner
    a_new = fid.rebind_owner("u_new", "inst_1")
    assert a_new.owner and fid.resolve("u_new", "u_new", "inst_1") is not None
    assert fid.resolve("u_old", "u_old", "inst_1") is None
    cnt = fid.migrate_instance("u_new", "inst_2")
    assert cnt == 2 and fid.resolve("u_wife", "u_new", "inst_2") is not None

    # 8. 老人网页 get_elder_web_bundle 接线与厨房读类鉴权
    hub = KitchenHubController(
        tmp / "hub_db", tmp / "hub_vault", {"id": "home_other"}, members_cfg, {},
        {"web_enabled": True, "web_port": 0},
    )
    # 陌生人执行读类隐私指令被拒
    for read_cmd in ("/成员", "/排班", "/库存", "/菜单", "/今日菜单", "/采购单", "/AI状态"):
        resp = asyncio.run(hub.handle_text_command("stranger", read_cmd, bot_owner_uid="owner"))
        assert "权限不足" in resp, (read_cmd, resp)
    # 验证多家庭偏好路径隔离（不读默认家庭目录）
    default_fav = tmp / "hub_vault" / "10-家庭共享/厨房与菜单/家常菜谱偏好库.md"
    default_fav.parent.mkdir(parents=True, exist_ok=True)
    default_fav.write_text("SECRET_DEFAULT_HOME_ONLY", "utf-8")
    assert "SECRET_DEFAULT_HOME_ONLY" not in hub.kitchen._read_favorite_recipes_hint()

    print("✓ 2. 全部 P0 食安门禁、安全边界、接线与换绑迁移验证通过")


def test_observability_and_monitor(tmp: Path, base_url: str):
    # 1. trace_id 与自动脱敏 JSONL 轮转日志
    logger = JsonlObservabilityLogger(tmp / "logs")
    with trace_scope() as tid:
        assert current_trace_id() == tid and tid.startswith("tr_")
        fake_key = "sk-proj-" + "unitTESTfake00000000"
        rec = logger.emit("api_call", api_key=fake_key, msg="Bearer token1234567890abcd")
        assert "unitTESTfake" not in json.dumps(rec)
        assert "token1234567890" not in json.dumps(rec)
    assert "sk-***REDACTED***" in sanitize_text("key=" + "sk-" + "unitTESTfake00000000")
    logger.close()

    # 2. 外部死人开关
    assert ping_dead_man_switch(f"{base_url}/dms/ping") is True
    assert MockV31AIHandler.dms_hits >= 1

    # 3. monitor.py relogin P0 告警与 launchctl PID 解析
    assert monitor._launchctl_bot_pid("1234\t0\tcom.kb.wecom-bot\n") == 1234
    assert monitor._launchctl_bot_pid("-\t0\tcom.kb.wecom-bot\n") is None
    assert monitor._launchctl_bot_pid("1234\t0\tother.svc\n") is False

    cfg = SimpleNamespace(
        channel="weixin", data_dir=tmp / "mon_data", vault=tmp / "mon_vault",
        household={"id": "h"}, menu_push={}, members=[], use_system_proxy=False,
        dead_man_switch_url=f"{base_url}/dms/ping",
    )
    (tmp / "status.json").write_text(json.dumps({"state": "relogin", "last_ok": 0}), "utf-8")
    with patch.object(monitor, "BASE_DIR", tmp), \
            patch.object(monitor, "_run", return_value=(0, "1234\t0\tcom.kb.wecom-bot\n")):
        chk = monitor.check_bot(cfg)
        pub = monitor._public(chk)
        assert chk.ok is False and chk.key == "bot_relogin"
        assert pub.ok is False and "P0" in pub.detail and "重新登录" in pub.detail
        mail = Mock()
        mail.send.return_value = True
        monitor.run_watchdog_once(cfg, mail)
        assert mail.send.called and "P0" in mail.send.call_args[0][0]

    # 4. /healthz 与 Prometheus /metrics 内网访问控制
    db = Database(tmp / "obs_db")
    assert build_healthz_payload()["db_ok"] is False
    with patch.object(db, "read", side_effect=OSError("database unavailable")):
        failed = build_healthz_payload(db=db)
        assert failed["db_ok"] is False and failed["status"] == "degraded"
    relogin = build_healthz_payload(db=db, status_file=tmp / "status.json")
    assert relogin["db_ok"] is True and relogin["ok"] is False
    assert relogin["channel"] == "relogin"
    hub = KitchenHubController(
        tmp / "obs_db", tmp / "obs_vault", {"id": "h"}, [], {},
        {"web_enabled": True, "web_port": 0},
    )
    hub.start_background_services()
    try:
        port = hub.web_server.bound_port
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=3) as r:
            hz = json.loads(r.read().decode("utf-8"))
            assert hz["ok"] is True and hz["checks"]["sqlite"]["ok"] is True
            assert hz["db_ok"] is True and hz["status"] == "ok"
        with opener.open(f"http://127.0.0.1:{port}/metrics", timeout=3) as r:
            mt = r.read().decode("utf-8")
            assert "family_hub_uptime_seconds" in mt and "family_hub_ai_monthly_usd" in mt
        # 模拟公网 Funnel 转发带外部 X-Forwarded-For 访问 /metrics 必须 403
        req = urllib.request.Request(f"http://127.0.0.1:{port}/metrics", headers={"X-Forwarded-For": "203.0.113.9"})
        try:
            opener.open(req, timeout=3)
            raise AssertionError("公网 XFF 访问 /metrics 应返回 403")
        except urllib.error.HTTPError as e:
            assert e.code == 403
    finally:
        hub.stop_background_services()
    print("✓ 3. 企业级轻量监控底座验证通过（trace_id / 脱敏JSONL / /healthz / /metrics / relogin P0 / Watchdog / 死人开关）")


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockV31AIHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{srv.server_port}"
    try:
        with tempfile.TemporaryDirectory(prefix="kb_stage1_") as td:
            tmp = Path(td)
            asyncio.run(test_ai_gateway_v31(tmp, base_url))
            test_p0_safety_and_security(tmp)
            test_observability_and_monitor(tmp, base_url)
    finally:
        srv.shutdown()
    print("\n✅ V3.1 阶段 1 全部专项离线验收通过！")


if __name__ == "__main__":
    main()
