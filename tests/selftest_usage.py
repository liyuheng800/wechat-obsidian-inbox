"""离线回归测试。所有 HTTP 响应、CLI 和计量均来自临时目录或内存。"""
import asyncio
import base64
import hashlib
import io
import json
import sys
import tempfile
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ai_gateway import AdaptiveAIRouter, TaskProfile, request_scope
from ai_gateway.planning import proposal
from ai_gateway.providers import CodexCLIProvider, GeminiCLIProvider, LocalOllamaProvider, OpenAICompatibleAPIProvider
from ai_gateway.types import validate_against_schema
from ai_gateway.usage import Tokens, codex_usage, gemini_usage
from storage.db import Database


async def rejected(coroutine):
    try:
        await coroutine
    except (RuntimeError, ValueError) as exc:
        assert "PRIVATE" not in str(exc)
        return
    raise AssertionError("应被拒绝")


class MockHTTP:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def open(self, req, timeout):
        self.calls.append(json.loads(req.data))
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self):
        return json.dumps(self.response).encode()


async def check_api_releases(tmp, remote, policy):
    denied = {"error": {"code": "invalid_api_key", "message": "PRIVATE"}}
    depleted = {"error": {"type": "insufficient_balance", "message": "PRIVATE"}}
    for name, status, body, released in (
        ("preflight", None, {}, True),
        ("unauthorized", 401, dict(denied, billed=False), True),
        ("depleted", 402, dict(depleted, billed=False), True),
        ("zero_reported", 402, dict(depleted, usage={"prompt_tokens": 0, "completion_tokens": 0}), True),
        # V3.1 修复：标准 401/402 错误信封不要求虚构 billed:false，直接释放预留防预算死锁
        ("standard_401_no_billed_field", 401, denied, True),
        ("billed_true_keep", 401, dict(denied, billed=True), False),
        ("not_json", 402, "insufficient_balance", False),
        ("conflict", 402, dict(depleted, billed=False, usage={"total_tokens": 45}), False),
        ("wrong_status", 429, dict(denied, billed=False), False),
        ("network_timeout", None, {}, False),
    ):
        db = Database(tmp / name)
        router = AdaptiveAIRouter(db, {"policy": policy}, providers=[OpenAICompatibleAPIProvider(remote)])
        if name == "preflight":
            fault = patch("urllib.request.build_opener", side_effect=ValueError("PRIVATE"))
        else:
            error = (TimeoutError("PRIVATE") if not status else
                     urllib.error.HTTPError("https://example.invalid", status, "error", {},
                                            io.BytesIO(json.dumps(body).encode())))
            fault = patch.object(MockHTTP, "open", side_effect=error)
        with patch("urllib.request.build_opener", return_value=MockHTTP({})), fault:
            await rejected(router.plan_candidates("study", subject="口算"))
        with db.read() as conn:
            row = conn.execute("SELECT * FROM ai_attempts").fetchone()
            assert row["status"] == "error" and row["reserved_micro"] == 10400
            assert row["estimate_micro"] == (0 if released else None), name
            assert router.usage._monthly(conn, row["usage_day"]) == (0 if released else 10400), name
            if name == "zero_reported":
                assert row["usage_state"] == "complete" and row["total_tokens"] == 0
            else:
                assert row["usage_state"] == "unknown" and row["total_tokens"] is None, name
                assert "合计 未知 Token" in router.format_usage_report()
            assert "PRIVATE" not in "\n".join(conn.iterdump())
    print("✓ 发出前失败和有未计费凭据的拒绝释放预留，普通拒绝、冲突与超时继续占用，未知用量保持空值")


async def main(tmp):
    db = Database(tmp / "db")
    vision = {"model": "qwen3-vl:4b"}
    remote = {"enabled": True, "api_key": "not-a-real-key", "base_url": "https://example.invalid",
              "max_tokens": 300, "price_version": "v1", "context_tokens": 2000,
              "input_cny_per_million": 4, "cached_cny_per_million": 1,
              "output_cny_per_million": 8}
    policy = {"allow_cli": True, "allow_api": True, "monthly_budget_cny": "0.0104",
              "per_call_budget_cny": "0.0104"}
    schema = {"type": "object", "properties": {
        "doc": {"type": "string", "enum": ["receipt", "pantry"]},
        "items": {"type": "array"}, "text": {"type": "string"},
        "optional": {"type": ["string", "null"]},
    }}
    assert validate_against_schema({"optional": None}, schema) is None
    for bad in ({"items": None}, {"text": None}, {"doc": "other"}, {"optional": 4}):
        assert validate_against_schema(bad, schema)
    assert not LocalOllamaProvider({"endpoint": "https://example.invalid"}).is_configured()
    assert not LocalOllamaProvider({"model": "x:cloud"}).is_configured()
    router = AdaptiveAIRouter(db, {"local_ollama": vision, "deepseek_api": remote, "policy": policy})
    mock = MockHTTP({"model": "qwen3-vl:4b", "prompt_eval_count": 40, "eval_count": 4,
                     "message": {"content": '{"name":"ok"}'}})
    img = tmp / "图.png"
    img.write_bytes(b"image")
    with patch("urllib.request.build_opener", return_value=mock), request_scope("A17"):
        await router.execute(TaskProfile("vision", modality="vision", privacy="strict_local"), "sys", "PRIVATE", [img])
        assert base64.b64decode(mock.calls[0]["messages"][1]["images"][0]) == img.read_bytes()
        mock.response["message"]["content"] = "PRIVATE invalid JSON"
        await rejected(router.execute(TaskProfile("parse"), "sys", "PRIVATE"))
    with db.read() as conn:
        rows = conn.execute("SELECT * FROM ai_attempts ORDER BY rowid").fetchall()
        assert all(r["request_id"] == "A17" and r["total_tokens"] == 44 for r in rows)
        assert [r["status"] for r in rows] == ["ok", "error"]
        assert "PRIVATE" not in "\n".join(conn.iterdump())
    print("✓ 本地图像、错误脱敏、解析失败保留用量")

    with patch("urllib.request.build_opener", side_effect=AssertionError("禁止调用真实服务")) as opener:
        for flag in ({}, {"allow_api": True}, {"allow_cli": True}):
            denied = AdaptiveAIRouter(db, {"policy": flag}, providers=[OpenAICompatibleAPIProvider(remote)])
            await rejected(denied.plan_candidates("meals", ingredients=["鸡蛋"]))
        allowed = AdaptiveAIRouter(db, {"policy": policy}, providers=[OpenAICompatibleAPIProvider(remote)])
        await rejected(allowed.plan_candidates("meals", ingredients=["PRIVATE"]))
        await rejected(allowed.plan_candidates("study", subject="幼儿园 PRIVATE"))
        for privacy in ("normal", "strict_local"):
            await rejected(allowed.execute(TaskProfile("plan_meals", privacy=privacy), "sys", "PRIVATE", [img]))
        opener.assert_not_called()
    print("✓ 明确启用按量 API 也不能发原始消息、附件或自由输入")

    mock = MockHTTP({"model": "deepseek-chat",
                     "usage": {"prompt_tokens": 1200, "completion_tokens": 300, "total_tokens": 1500,
                               "prompt_cache_hit_tokens": 200},
                     "choices": [{"message": {"content": '{"suggestions":["番茄炒蛋"]}'}}]})
    with patch("urllib.request.build_opener", return_value=mock), request_scope("R17"):
        result = await allowed.plan_candidates("meals", ingredients=["番茄", "鸡蛋"])
        assert result.data["suggestions"] == ["番茄炒蛋"]
        assert mock.calls[0]["max_tokens"] == 300
        allowed.reset_provider_health()
        await rejected(allowed.plan_candidates("meals", ingredients=["鸡蛋"]))
        assert len(mock.calls) == 1
    with db.read() as conn:
        row = conn.execute("SELECT * FROM ai_attempts WHERE request_id='R17'").fetchone()
        assert row["estimate_micro"] == 6600 and row["total_tokens"] == 1500
        assert row["reserved_micro"] == 10400
    allowed.usage.save_receipt(row["attempt_id"], Tokens.parse(9, 11), None)
    assert "0.006600" in allowed.format_usage_report()
    print("✓ 缓存拆分按价表核算，重复回报不重复扣款，健康重置不清费用")

    cli = tmp / "mock-cli"
    cli.write_text("""#!/usr/bin/env python3
import sys, os, json
assert sys.argv.pop(1) == '--family-isolated-v1'
assert os.environ["HOME"] == os.getcwd() or os.path.samefile(os.environ["HOME"], os.getcwd())
assert os.environ["PATH"] == "/usr/bin:/bin"
assert '--output-format' in sys.argv and 'PRIVATE' not in sys.stdin.read()
assert 'PRIVATE_TOKEN' not in os.environ
print(json.dumps({'response':'{"suggestions":["口算练习"]}', 'stats': {'models': {'model-a': {
 'tokens': {'prompt': 12, 'cached': 4, 'candidates': 5, 'thoughts': 3, 'total': 20}}}}}))
""", encoding="utf-8")
    cli.chmod(0o700)
    wrapper = {"enabled": True, "isolated_subscription": True, "command": str(cli),
               "wrapper_sha256": hashlib.sha256(cli.read_bytes()).hexdigest()}
    for cmd, provider_cls in (("codex", CodexCLIProvider), ("gemini", GeminiCLIProvider)):
        native = tmp / cmd
        native.write_bytes(cli.read_bytes())
        native.chmod(0o700)
        link = tmp / ("wrapped-" + cmd)
        link.symlink_to(native)
        for bad in (dict(wrapper, command=str(native)), dict(wrapper, command=str(link)),
                    dict(wrapper, wrapper_sha256=""), dict(wrapper, wrapper_sha256="0" * 64),
                    dict(wrapper, args=["--tools"]), dict(wrapper, model="x y"),
                    dict(wrapper, isolated_subscription=False), dict(wrapper, command="~/my-wrapper")):
            assert not provider_cls(bad).is_configured(), bad
    cfg = {"local_ollama": {"enabled": False}, "codex_cli": {"enabled": False}, "policy": policy,
           "gemini_cli": wrapper}
    cli_router = AdaptiveAIRouter(db, cfg)
    with patch.dict("os.environ", PRIVATE_TOKEN="PRIVATE"):
        await rejected(cli_router.execute(TaskProfile("personal"), "", "PRIVATE"))
        await cli_router.plan_candidates("study", subject="口算")
    assert "model-a" in cli_router.format_usage_report()
    ev = json.dumps(dict(type="turn.completed", turn_id="t", usage=dict(input_tokens=10, output_tokens=2)))
    assert codex_usage(ev + "\n" + ev).total == 12
    assert gemini_usage({}).total is None
    assert Tokens.parse(1, 2, 12).state == "conflict"
    print("✓ 隔离 CLI、结构化用量、重放去重和用量未知")

    # 用真实路由策略及两种适配器触发前三次结构化校验失败，第四次才允许按量 API。
    cli.write_text("""#!/usr/bin/env python3
import sys, os, json
assert sys.argv.pop(1) == '--family-isolated-v1'
assert os.path.samefile(os.environ['HOME'], os.getcwd())
assert 'PRIVATE' not in sys.stdin.read()
if '-o' in sys.argv:
    with open(sys.argv[sys.argv.index('-o') + 1], 'w') as out:
        out.write('{"suggestions": []}')
else:
    print(json.dumps({'response':'{"suggestions": []}'}))
""")
    assert not GeminiCLIProvider(wrapper).is_configured(), "封装变更后旧摘要必须失效"
    wrapper = dict(wrapper, wrapper_sha256=hashlib.sha256(cli.read_bytes()).hexdigest())
    chain_db = Database(tmp / "fallback")
    chain = AdaptiveAIRouter(chain_db, {"local_ollama": vision, "codex_cli": wrapper,
                                        "gemini_cli": wrapper, "deepseek_api": remote, "policy": policy})
    with patch.object(LocalOllamaProvider, "_sync_call", return_value={"suggestions": []}), \
            patch("urllib.request.build_opener", return_value=mock), request_scope("chain"):
        prior_calls = len(mock.calls)
        final = await chain.plan_candidates("meals", ingredients=["番茄", "鸡蛋"])
        assert final.provider_id == "deepseek_api" and len(final.escalated_from) == 3
        await rejected(chain.plan_candidates("meals", ingredients=["鸡蛋"]))
        assert len(mock.calls) == prior_calls + 1
    with chain_db.read() as conn:
        attempts = conn.execute("SELECT seq,channel,status FROM ai_attempts ORDER BY rowid").fetchall()
        assert len(attempts) == 7 and tuple(attempts[3]) == (4, "api", "ok")
        assert all(r["status"] == "schema_fail" for r in attempts if r["channel"] != "api")
        assert conn.execute("SELECT count(*) FROM ai_route_decisions WHERE reason='budget_block'").fetchone()[0] == 1
    print("✓ 三个非按量节点失败后按量 API 可用，第二次被余额检查拦截")

    limited_db = Database(tmp / "time")
    limited = AdaptiveAIRouter(limited_db, {"local_ollama": {"enabled": False}, "codex_cli": wrapper,
                                            "gemini_cli": wrapper, "deepseek_api": remote, "policy": policy})
    windows = []
    async def stalled(*, timeout, **kwargs):
        windows.append(timeout)
        await asyncio.sleep(20)

    task, system, prompt = proposal("study", (), 1, "口算", 15)
    task.total_timeout_seconds = 3
    with patch("ai_gateway.router.proposal", return_value=(task, system, prompt)), \
            patch("ai_gateway.providers._run_cli_subprocess", side_effect=stalled), \
            patch("urllib.request.build_opener", return_value=mock):
        result = await limited.plan_candidates("study", subject="口算")
    assert len(windows) == 2 and all(0 < w <= 1.1 for w in windows), windows
    assert result.provider_id == "deepseek_api" and all("timeout" in s for s in result.escalated_from)
    print("✓ 两个订阅 CLI 均等待超时，仍在总截止时间内保留按量兜底窗口")
    await check_api_releases(tmp, remote, policy)

    class Slow(OpenAICompatibleAPIProvider):
        calls = 0

        async def generate_json(self, *args, **kwargs):
            Slow.calls += 1
            await asyncio.sleep(.1)
            return {"suggestions": ["鸡蛋羹"]}

    routers = [AdaptiveAIRouter(Database(tmp / "race"), {"policy": policy}, providers=[Slow(remote)])
               for _ in range(2)]
    results = await asyncio.gather(*(r.plan_candidates("meals") for r in routers), return_exceptions=True)
    assert Slow.calls == 1 and sum(isinstance(r, RuntimeError) for r in results) == 1
    assert "0.010400" in routers[0].format_usage_report()
    assert "100%" in routers[0].get_abnormal_alerts_for_report()[0]
    await rejected(routers[1].plan_candidates("meals"))
    print("✓ 并发预留互斥，未知用量保留预算，达到上限停止新付费调用")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as path:
        asyncio.run(main(Path(path)))
