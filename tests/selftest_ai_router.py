#!/usr/bin/env python3
"""
多因子自适应智能 AI 路由网关离线自测：
本机模拟 Ollama、Gemini CLI、Codex CLI、DeepSeek API (含 429 限流、402 余额耗尽、低置信度升阶、儿童忌口不变量自愈)，无需任何真实账号。
运行：.venv/bin/python tests/selftest_ai_router.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_gateway.router import AdaptiveAIRouter  # noqa: E402
from ai_gateway.types import TaskProfile  # noqa: E402
from storage.db import Database  # noqa: E402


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
    path.write_text("#!/usr/bin/env python3\n" + script_body, "utf-8")
    os.chmod(path, 0o755)
    return path


async def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockAIServers)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_http = f"http://127.0.0.1:{srv.server_port}"

    tmp = Path(tempfile.mkdtemp(prefix="kb_test_router_"))
    db = Database(tmp / "data")

    gemini_state_file = tmp / "gemini_mode.txt"
    codex_state_file = tmp / "codex_mode.txt"
    gemini_state_file.write_text("ok", "utf-8")
    codex_state_file.write_text("ok", "utf-8")

    fake_gemini = _make_fake_cli(
        tmp / "fake-gemini",
        f"""import sys, pathlib
mode = pathlib.Path({str(gemini_state_file)!r}).read_text().strip()
prompt = sys.stdin.read()
if mode == "429":
    sys.stderr.write("Error 429: Resource exhausted / rate limit exceeded\\n")
    sys.exit(1)
if mode == "spicy_violation":
    print('{{"dish":"麻辣水煮鱼","tip":"","confidence":0.9}}')
    sys.exit(0)
if "@" in prompt:
    print('{{"items":[{{"name":"牛腩","quantity":500,"unit":"克"}}],"confidence":0.96}}')
else:
    print('{{"intent":"complex_ledger","amount":260.0,"source":"gemini_cli","confidence":0.93}}')
""",
    )

    fake_codex = _make_fake_cli(
        tmp / "fake-codex",
        f"""import sys, pathlib
mode = pathlib.Path({str(codex_state_file)!r}).read_text().strip()
args = sys.argv[1:]
_ = sys.stdin.read()
if mode == "429":
    sys.stderr.write("Usage limit / 429 rate_limit reached\\n")
    sys.exit(1)
out_file = None
has_img = "-i" in args
if "-o" in args:
    out_file = args[args.index("-o") + 1]
res = '{{"items":[{{"name":"菠菜","quantity":300,"unit":"克"}}],"confidence":0.95}}' if has_img else '{{"dish":"番茄炖牛腩","tip":"先盛出宝宝软烂清淡份再加辣椒","confidence":0.98}}'
if out_file:
    pathlib.Path(out_file).write_text(res, "utf-8")
else:
    print(res)
""",
    )

    ai_cfg = {
        "local_ollama": {"enabled": True, "endpoint": f"{base_http}/ollama/api/chat", "model": "qwen3:4b"},
        "gemini_cli": {"enabled": True, "command": str(fake_gemini)},
        "codex_cli": {"enabled": True, "command": str(fake_codex)},
        "deepseek_api": {
            "enabled": True,
            "base_url": f"{base_http}/deepseek/v1",
            "api_key": "sk-test-7yuan",
            "text_model": "deepseek-chat",
            "marginal_cost": 0.65,
        },
    }
    router = AdaptiveAIRouter(db, ai_cfg=ai_cfg)

    # ── 1. 低复杂度纯文本：应优先命中 0 成本 local_ollama，绝不花 DeepSeek 现金 ──
    t_low = TaskProfile(task_name="simple_parse", modality="text", complexity="low")
    r1 = await router.execute(t_low, "解析记账", "早饭包子 18.5")
    assert r1.provider_id == "local_ollama" and r1.data["amount"] == 18.5, r1
    assert MockAIServers.deepseek_calls == 0, "低复杂度任务不应消耗 DeepSeek 余额"
    print("✓ 1. 0成本优先：简单文本自动由 local_ollama 消化，DeepSeek 0 消耗")

    # ── 2. 本地小模型自评置信度不足 (<0.82)：自动升阶至包月订阅 CLI，仍保护 DeepSeek 现金 ──
    MockAIServers.ollama_mode = "low_conf"
    r2 = await router.execute(t_low, "解析复杂报销", "看牙380医保报120")
    assert r2.provider_id in ("gemini_cli", "codex_cli"), r2
    assert any("local_ollama(conf=" in x for x in r2.escalated_from), r2
    assert MockAIServers.deepseek_calls == 0
    print(f"✓ 2. 低置信度自愈升阶：local_ollama(0.52) -> {r2.provider_id}，DeepSeek 仍 0 消耗")

    # ── 3. 多模态识图 + Gemini 429 限流冷却 -> 自动 Failover 至支持 -i 的 Codex CLI ──
    img_p = tmp / "fridge.png"
    img_p.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    t_vis = TaskProfile(task_name="fridge_vision", modality="vision", complexity="medium")
    r3a = await router.execute(t_vis, "识图", "识别冰箱食材", image_paths=[img_p])
    assert r3a.provider_id == "gemini_cli" and r3a.data["items"][0]["name"] == "牛腩"

    gemini_state_file.write_text("429", "utf-8")
    r3b = await router.execute(t_vis, "识图", "再次识别冰箱食材", image_paths=[img_p])
    assert r3b.provider_id == "codex_cli" and r3b.data["items"][0]["name"] == "菠菜", r3b
    print("✓ 3. 多模态过滤与故障转移：Gemini CLI 429 自动冷却 15 分钟并无感切换至 Codex CLI (-i)")

    # ── 4. 业务不变量门禁自愈：第一候选违反“儿童免辣”约束 -> 自动携带错误反馈升阶修正 ──
    router.reset_provider_health()
    MockAIServers.ollama_mode = "down"
    gemini_state_file.write_text("spicy_violation", "utf-8")
    codex_state_file.write_text("ok", "utf-8")

    def check_kid_safe(d: dict):
        if "麻辣" in d.get("dish", "") and "先盛" not in d.get("tip", ""):
            return "有3岁幼儿同餐，禁止无分盛措施的麻辣菜品"
        return None

    t_menu = TaskProfile(
        task_name="kid_safe_meal",
        modality="text",
        complexity="medium",
        domain_validator=check_kid_safe,
    )
    r4 = await router.execute(t_menu, "排晚餐", "给全家和3岁宝宝排一道菜")
    assert r4.provider_id == "codex_cli" and "先盛出宝宝" in r4.data["tip"], r4
    assert any("invariant" in x for x in r4.escalated_from), r4
    print("✓ 4. 业务不变量自愈：拦截违规『麻辣水煮鱼』并自动升阶修正为同源分盛安全菜谱")

    # ── 5. 双 CLI 全部限流 -> DeepSeek 现金池救急顶上；随后模拟 ¥7 用尽 (HTTP 402) 永久熔断 ──
    gemini_state_file.write_text("429", "utf-8")
    codex_state_file.write_text("429", "utf-8")
    r5 = await router.execute(t_menu, "救急排菜", "双CLI限流时救急")
    assert r5.provider_id == "deepseek_api" and r5.data["dish"] == "清蒸鲈鱼", r5
    print("✓ 5. 战略备胎激活：当本地与双包月 CLI 均不可用时，DeepSeek API 瞬时顶上保障不中断")

    MockAIServers.deepseek_mode = "402_empty"
    try:
        await router.execute(t_menu, "余额耗尽测试", "触发402")
        assert False, "所有节点耗尽时应抛出明确提示"
    except RuntimeError:
        pass
    report = router.format_status_report()
    assert "余额耗尽已熔断保护(402)" in report, report
    print("✓ 6. ¥7 耗尽熔断保护：捕获 HTTP 402 自动将 DeepSeek 置为 EXHAUSTED 保护态\n")
    print(report)

    srv.shutdown()
    print("\n✅ 自适应智能 AI 路由网关测试全部通过")


if __name__ == "__main__":
    asyncio.run(main())
