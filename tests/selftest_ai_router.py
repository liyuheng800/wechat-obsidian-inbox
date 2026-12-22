#!/usr/bin/env python3
"""
多因子自适应智能 AI 路由网关离线自测（含 P0 Strict Schema 递归校验、Python 3.9 跨事件循环并发、成本硬分层、429/402 熔断与配置变更自动解冻）。
运行：.venv/bin/python tests/selftest_ai_router.py
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_gateway.providers import CodexCLIProvider, _classify_cli_error  # noqa: E402
from ai_gateway.router import AdaptiveAIRouter  # noqa: E402
from ai_gateway.types import ProviderAuthError, ProviderTemporaryError, TaskProfile  # noqa: E402
from domains.kitchen import MENU_PLAN_SCHEMA  # noqa: E402
from storage.db import Database  # noqa: E402


class OfflineRouter(AdaptiveAIRouter):
    """旧版回归使用本机模拟 HTTP 及可执行脚本，无外部服务和费用。

    保留跨适配器回退、阶梯排序与错误恢复测试。生产外发边界由 selftest_usage.py 验证。
    """
    @staticmethod
    def _channel(provider):
        return "local"


class MockAIServers(BaseHTTPRequestHandler):
    ollama_mode = "fast_ok"
    deepseek_mode = "ok"
    ollama_calls = 0
    deepseek_calls = 0

    def log_message(self, *args):
        pass

    def _reply(self, code: int, obj: dict):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        _ = self.rfile.read(length).decode("utf-8", errors="replace")

        if self.path == "/ollama/api/chat":
            MockAIServers.ollama_calls += 1
            if MockAIServers.ollama_mode == "fast_ok":
                return self._reply(200, {"message": {"content": '{"intent":"simple_ledger","amount":18.5,"confidence":0.94}'}})
            if MockAIServers.ollama_mode == "low_conf":
                return self._reply(200, {"message": {"content": '{"intent":"complex_ledger","amount":0,"confidence":0.52}'}})
            return self._reply(500, {"error": "ollama down"})

        if self.path == "/deepseek/v1/chat/completions":
            MockAIServers.deepseek_calls += 1
            if MockAIServers.deepseek_mode == "402_empty":
                return self._reply(402, {"error": {"message": "Insufficient Balance", "type": "insufficient_balance"}})
            return self._reply(200, {
                "choices": [{"message": {"content": '{"dish":"清蒸鲈鱼","tip":"无刺软烂适合宝宝","confidence":0.95}'}}]
            })

        self._reply(404, {"error": "not found"})


def _make_fake_cli(path: Path, script_body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\nimport sys\nassert sys.argv.pop(1) == '--family-isolated-v1'\n" + script_body, "utf-8")
    os.chmod(path, 0o755)
    return path


def wrapper(path):
    return {"enabled": True, "command": str(path), "isolated_subscription": True,
            "wrapper_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def test_python39_cross_loop_semaphore(tmp: Path) -> None:
    """回归验证 P1-2：在 asyncio.run() 之前构造 Provider，在新事件循环中超过并发上限排队绝不抛跨 loop 异常。"""
    fast_cli = _make_fake_cli(
        tmp / "loop-codex",
        """import sys, time, pathlib
args = sys.argv[1:]
_ = sys.stdin.read()
time.sleep(0.05)
out = args[args.index("-o") + 1]
pathlib.Path(out).write_text('{"ok": true, "confidence": 0.99}', "utf-8")
""",
    )
    # 在无运行 loop 的同步上下文中先构造（max_concurrency=1 强制第 2、3 个请求进入 Semaphore 等待队列）
    provider = CodexCLIProvider(dict(wrapper(fast_cli), max_concurrency=1))

    async def _burst():
        results = await asyncio.gather(
            provider.generate_json("sys", "req1"),
            provider.generate_json("sys", "req2"),
            provider.generate_json("sys", "req3"),
        )
        assert len(results) == 3 and all(r.get("ok") is True for r in results)

    asyncio.run(_burst())
    print("✓ 0. Python 3.9 跨事件循环 Semaphore 并发排队验证通过")


async def main(tmp: Path):
    # 校验 CLI 错误分类精准度（回归 P2-5：OAuth 状态行超时绝不误判为 6 小时鉴权熔断）
    err_oauth_timeout = _classify_cli_error(1, "Info: Authenticated via OAuth. Error: network socket timeout")
    assert isinstance(err_oauth_timeout, ProviderTemporaryError) and not isinstance(err_oauth_timeout, ProviderAuthError)
    err_real_auth = _classify_cli_error(1, "Error 401: Unauthorized - please run codex login")
    assert isinstance(err_real_auth, ProviderAuthError)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockAIServers)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_http = f"http://127.0.0.1:{srv.server_port}"

    db = Database(tmp / "data")

    gemini_state_file = tmp / "gemini_mode.txt"
    codex_state_file = tmp / "codex_mode.txt"
    gemini_state_file.write_text("ok", "utf-8")
    codex_state_file.write_text("ok", "utf-8")

    fake_gemini = _make_fake_cli(
        tmp / "fake-gemini",
        f"""import sys, os, pathlib
mode = pathlib.Path({str(gemini_state_file)!r}).read_text().strip()
prompt = sys.stdin.read()
if mode == "429":
    sys.stderr.write("Error 429: Resource exhausted / rate limit exceeded\\n")
    sys.exit(1)
if mode == "spicy_violation":
    print('{{"dish":"麻辣水煮鱼","tip":"","confidence":0.9}}')
    sys.exit(0)
if "@img_0" in prompt:
    # 验证图片已被安全复制到当前隔离无空格工作目录
    assert pathlib.Path("img_0.png").is_file(), "Gemini 隔离工作目录中未找到复制的图片附件"
    print('{{"items":[{{"name":"牛腩","quantity":500,"unit":"克","storage_zone":"冷冻"}}],"confidence":0.96}}')
else:
    print('{{"intent":"complex_ledger","amount":260.0,"source":"gemini_cli","confidence":0.93}}')
""",
    )

    fake_codex = _make_fake_cli(
        tmp / "fake-codex",
        f"""import json, sys, pathlib

def assert_openai_strict(node, path="$"):
    if not isinstance(node, dict):
        return
    t = node.get("type")
    if t == "object" or "properties" in node:
        assert node.get("additionalProperties") is False, f"{{path}} 缺少 additionalProperties: false"
        props = node.get("properties") or {{}}
        req = set(node.get("required") or [])
        assert req == set(props.keys()), f"{{path}} required 未覆盖全部属性: {{set(props.keys()) - req}}"
        for k, v in props.items():
            assert_openai_strict(v, f"{{path}}.{{k}}")
    if "items" in node:
        assert_openai_strict(node["items"], f"{{path}}[]")

mode = pathlib.Path({str(codex_state_file)!r}).read_text().strip()
args = sys.argv[1:]
_ = sys.stdin.read()
if "--output-schema" in args:
    sf = pathlib.Path(args[args.index("--output-schema") + 1])
    schema_obj = json.loads(sf.read_text("utf-8"))
    assert_openai_strict(schema_obj)

if mode == "429":
    sys.stderr.write("Usage limit / 429 rate_limit reached\\n")
    sys.exit(1)
out_file = args[args.index("-o") + 1] if "-o" in args else None
has_img = "-i" in args
if "--output-schema" in args and "meals" in (json.loads(pathlib.Path(args[args.index("--output-schema") + 1]).read_text()).get("properties") or {{}}):
    res = json.dumps({{
        "nutrition_note": "strict ok",
        "confidence": 0.96,
        "meals": [{{
            "meal_date": "2026-12-14",
            "meal_type": "lunch",
            "elder_kid_tip": "软烂少盐",
            "dishes": [{{
                "name": "清蒸鳕鱼",
                "steps": ["鳕鱼解冻蒸8分钟"],
                "ingredients": [{{"name": "鳕鱼", "quantity": 300, "unit": "克"}}]
            }}]
        }}]
    }}, ensure_ascii=False)
elif has_img:
    res = '{{"items":[{{"name":"菠菜","quantity":300,"unit":"克","storage_zone":"冷藏"}}],"confidence":0.95}}'
else:
    res = '{{"dish":"番茄炖牛腩","tip":"先盛出宝宝软烂清淡份再加辣椒","confidence":0.98}}'

if out_file:
    pathlib.Path(out_file).write_text(res, "utf-8")
else:
    print(res)
""",
    )

    ai_cfg = {
        "local_ollama": {"enabled": True, "endpoint": f"{base_http}/ollama/api/chat", "model": "qwen3:4b"},
        "gemini_cli": wrapper(fake_gemini),
        "codex_cli": wrapper(fake_codex),
        "deepseek_api": {
            "enabled": True,
            "base_url": f"{base_http}/deepseek/v1",
            "api_key": "sk-test-7yuan",
            "text_model": "deepseek-chat",
            "marginal_cost": 0.65,
        },
    }
    router = OfflineRouter(db, ai_cfg=ai_cfg)

    # ── 1. 低复杂度纯文本优先命中 0 成本 local_ollama ──
    t_low = TaskProfile(task_name="simple_parse", modality="text", complexity="low")
    r1 = await router.execute(t_low, "解析记账", "早饭包子 18.5")
    assert r1.provider_id == "local_ollama" and r1.data["amount"] == 18.5, r1
    assert MockAIServers.deepseek_calls == 0
    print("✓ 1. 0成本优先：简单文本自动由 local_ollama 消化，DeepSeek 0 消耗")

    # ── 2. 低置信度自愈升阶 + 成本硬分组验证（即使 CLI 历史慢，现金 DeepSeek 仍严格排在包月组之后）──
    with db.tx() as conn:
        conn.execute(
            "UPDATE ai_provider_health SET avg_latency_ms = 140000.0, total_calls = 4, success_count = 3 WHERE provider_id IN ('codex_cli', 'gemini_cli')"
        )
    ranked = router.score_candidates(TaskProfile(task_name="high_plan", modality="text", complexity="high", latency_sla="tolerant"))
    provider_order = [p.provider_id for _, _, p in ranked]
    assert provider_order.index("codex_cli") < provider_order.index("deepseek_api"), provider_order
    assert provider_order.index("gemini_cli") < provider_order.index("deepseek_api"), provider_order

    MockAIServers.ollama_mode = "low_conf"
    r2 = await router.execute(t_low, "解析复杂报销", "看牙380医保报120")
    assert r2.provider_id in ("gemini_cli", "codex_cli"), r2
    assert MockAIServers.deepseek_calls == 0
    print(f"✓ 2. 成本硬分层与低置信度升阶：包月 CLI 即使高延迟仍优先于现金 API，升阶至 {r2.provider_id}")

    # ── 3. P0 OpenAI Strict Schema 全层级校验（真实三层嵌套 MENU_PLAN_SCHEMA）──
    MockAIServers.ollama_mode = "down"
    gemini_state_file.write_text("429", "utf-8")
    r_strict = await router.execute(
        TaskProfile(task_name="menu_strict_test", modality="text", complexity="high", json_schema=MENU_PLAN_SCHEMA),
        "排菜单",
        "生成菜单",
    )
    assert r_strict.provider_id == "codex_cli" and r_strict.data["meals"][0]["dishes"][0]["name"] == "清蒸鳕鱼"
    print("✓ 3. P0 Strict Schema 验证：三层嵌套 MENU_PLAN_SCHEMA 全部层级 additionalProperties:false 与全字段 required 校验通过")

    # ── 4. 多模态带空格路径图片沙箱隔离 + 429 故障转移 ──
    router.reset_provider_health()
    gemini_state_file.write_text("ok", "utf-8")
    spaced_dir = tmp / "带有 空格 的目录"
    spaced_dir.mkdir(parents=True, exist_ok=True)
    img_p = spaced_dir / "冰箱 照片.png"
    img_p.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    t_vis = TaskProfile(task_name="fridge_vision", modality="vision", complexity="medium")
    r3a = await router.execute(t_vis, "识图", "识别冰箱食材", image_paths=[img_p])
    assert r3a.provider_id == "gemini_cli" and r3a.data["items"][0]["name"] == "牛腩"

    gemini_state_file.write_text("429", "utf-8")
    r3b = await router.execute(t_vis, "识图", "再次识别冰箱食材", image_paths=[img_p])
    assert r3b.provider_id == "codex_cli" and r3b.data["items"][0]["name"] == "菠菜", r3b
    print("✓ 4. 多模态带空格路径隔离与故障转移：Gemini 沙箱识图成功，429 后无感切换至 Codex (-i)")

    # ── 5. 业务不变量门禁自愈 ──
    router.reset_provider_health()
    gemini_state_file.write_text("spicy_violation", "utf-8")
    codex_state_file.write_text("ok", "utf-8")

    def check_kid_safe(d: dict):
        if "麻辣" in d.get("dish", "") and "先盛" not in d.get("tip", ""):
            return "有3岁幼儿同餐，禁止无分盛措施的麻辣菜品"
        return None

    t_menu = TaskProfile(task_name="kid_safe_meal", modality="text", complexity="medium", domain_validator=check_kid_safe)
    r4 = await router.execute(t_menu, "排晚餐", "给全家和3岁宝宝排一道菜")
    assert r4.provider_id == "codex_cli" and "先盛出宝宝" in r4.data["tip"], r4
    assert any("invariant" in x for x in r4.escalated_from), r4
    print("✓ 5. 业务不变量自愈：拦截违规『麻辣水煮鱼』并自动升阶修正为同源分盛安全菜谱")

    # ── 6. 双 CLI 限流 -> DeepSeek 救急 -> 402 熔断 -> 充值换 Key 后自动解冻恢复 ──
    gemini_state_file.write_text("429", "utf-8")
    codex_state_file.write_text("429", "utf-8")
    r5 = await router.execute(t_menu, "救急排菜", "双CLI限流时救急")
    assert r5.provider_id == "deepseek_api" and r5.data["dish"] == "清蒸鲈鱼"

    MockAIServers.deepseek_mode = "402_empty"
    try:
        await router.execute(t_menu, "余额耗尽测试", "触发402")
        assert False
    except RuntimeError:
        pass
    assert "余额耗尽已熔断保护(402)" in router.format_status_report()
    assert any("余额已耗尽" in a for a in router.get_abnormal_alerts_for_report())

    # 模拟充值或更换新 API Key 重启路由器：配置指纹变化应自动解冻 exhausted 状态！
    MockAIServers.deepseek_mode = "ok"
    ai_cfg_recharged = json.loads(json.dumps(ai_cfg))
    ai_cfg_recharged["deepseek_api"]["api_key"] = "sk-recharged-new-key"
    router2 = OfflineRouter(db, ai_cfg=ai_cfg_recharged)
    r6 = await router2.execute(t_menu, "充值后自动恢复", "无需手动重置即可恢复")
    assert r6.provider_id == "deepseek_api", r6
    print("✓ 6. 现金兜底、402 熔断保护与更换配置指纹自动解冻恢复全部通过")

    srv.shutdown()
    print("\n✅ 自适应智能 AI 路由网关全量回归测试通过")


if __name__ == "__main__":
    tmp_root = Path(tempfile.mkdtemp(prefix="kb_test_router_"))
    test_python39_cross_loop_semaphore(tmp_root)
    asyncio.run(main(tmp_root))
