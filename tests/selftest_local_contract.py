"""真实本地适配器对接模拟 /api/chat，所有输入、成员和回执均为合成数据。"""
from __future__ import annotations

import base64
import hashlib
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ai_gateway.providers import LocalOllamaProvider
from ai_gateway.router import AdaptiveAIRouter
from ai_gateway.usage import request_scope
from domains.family_intent import FamilyIntent
from domains.identity import IdentityService
from storage import Database


PRIVATE = "测试隐私内容_仅可本机处理"
SENTENCE = "带孩子散步"
DEFAULT = {"document": "message", "confidence": 0.94,
           "actions": [{"domain": "event", "evidence": SENTENCE}]}


class OllamaFixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, data))
        response = self.server.response
        body = json.dumps({"model": "fixture-vl:received", "done": True, "prompt_eval_count": 57,
                           "eval_count": 13, "prompt_eval_cached_count": 9, "message": {
                               "role": "assistant", "content": response if isinstance(response, str)
                               else json.dumps(response, ensure_ascii=False)}}).encode()
        self.send_response(self.server.code)
        if self.server.code == 307:
            # 重定向指向同一个测试服务器，出现第二次请求即说明传输了原文。
            self.send_header("Location", "/redirected")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LocalContract(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = Database(self.root / "db")
        IdentityService(self.db, {"id": "sandbox"}, [])
        self.server = server = ThreadingHTTPServer(("127.0.0.1", 0), OllamaFixture)
        self.addCleanup(server.server_close)
        server.requests = []
        server.response = DEFAULT
        server.code = 200
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 1)
        self.addCleanup(server.shutdown)
        local = {"model": "fixture-vl:requested", "vision": True,
                 "endpoint": f"http://127.0.0.1:{server.server_port}/api/chat"}
        # 即使用户已开启远程规划，分类任务依然只能使用本地模型。
        wrapper = self.root / "fake-isolated"
        wrapper.write_text("#!/bin/sh\nexit 1\n")
        wrapper.chmod(0o700)
        cli = {"enabled": True, "isolated_subscription": True, "command": str(wrapper),
               "wrapper_sha256": hashlib.sha256(wrapper.read_bytes()).hexdigest()}
        api = {"enabled": True, "api_key": "fake", "base_url": "https://example.invalid",
               "max_tokens": 512, "price_version": "v1", "context_tokens": 4096,
               "input_cny_per_million": 1, "cached_cny_per_million": 1, "output_cny_per_million": 2}
        policy = {"allow_cli": True, "allow_api": True, "monthly_budget_cny": 5, "per_call_budget_cny": 1}
        self.router = AdaptiveAIRouter(self.db, {"local_ollama": local, "gemini_cli": cli,
                                                "codex_cli": cli, "deepseek_api": api, "policy": policy})
        self.external = []
        for provider in self.router.providers:
            if not isinstance(provider, LocalOllamaProvider):
                self.assertTrue(provider.is_configured())
                provider.generate_json = AsyncMock(side_effect=AssertionError("不允许外发"))
                self.external.append(provider.generate_json)
        self.intent = FamilyIntent(None, self.router, None, None, {})

    def tearDown(self):
        for method in self.external:
            method.assert_not_called()
        with self.db.read() as db:
            dump = "\n".join(db.iterdump())
            self.assertNotIn(PRIVATE, dump)
            self.assertNotIn(SENTENCE, dump)
            self.assertFalse(db.execute("SELECT 1 FROM ai_attempts WHERE channel<>'local'").fetchone())

    def attempts(self):
        with self.db.read() as db:
            return [dict(row) for row in db.execute("SELECT * FROM ai_attempts ORDER BY rowid")]

    async def test_text_and_vision_usage(self):
        document = {"document": "pantry", "confidence": 0.97, "actions": [],
                    "items": [{"name": "鸡蛋", "unit": "个", "quantity": 5}]}
        frame = self.root / "frame.jpg"
        Image.new("RGB", (120, 60), "orange").save(frame)
        with request_scope("mock-request"):
            self.assertEqual(await self.intent.classify(SENTENCE), DEFAULT)
            self.server.response = document
            self.assertEqual(await self.intent.classify("盘点", ocr=PRIVATE, frames=[frame]), document)
        self.assertEqual(len(self.server.requests), 2)
        for path, data in self.server.requests:
            self.assertEqual(path, "/api/chat")
            self.assertEqual(data["model"], "fixture-vl:requested")
            self.assertFalse(data["stream"])
            self.assertEqual(set(data["format"]["required"]), {"actions", "document", "confidence"})
            self.assertEqual(data["format"]["properties"]["confidence"]["type"], "number")
        first, second = [data["messages"][1] for _, data in self.server.requests]
        self.assertEqual(json.loads(first["content"]), {"message": SENTENCE, "ocr": ""})
        self.assertNotIn("images", first)
        self.assertEqual(json.loads(second["content"]), {"message": "盘点", "ocr": PRIVATE})
        self.assertEqual(base64.b64decode(second["images"][0]), frame.read_bytes())
        rows = self.attempts()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual((row["request_id"], row["task_name"], row["provider"], row["status"]),
                             ("mock-request", "family_intent", "local_ollama", "ok"))
            self.assertEqual((row["requested_model"], row["actual_model"]),
                             ("fixture-vl:requested", "fixture-vl:received"))
            self.assertEqual((row["usage_state"], row["input_tokens"], row["output_tokens"],
                              row["total_tokens"], row["cached_tokens"]), ("complete", 57, 13, 70, 9))

    async def test_schema_confidence_and_malformed(self):
        for value, status in [
            (dict(DEFAULT, confidence=0.30), "low_confidence"),
            (dict(DEFAULT, confidence=False), "schema_fail"),
            (dict(DEFAULT, actions=[{"domain": "event"}]), "schema_fail"),
            (dict(DEFAULT, actions=[{"domain": "admin", "evidence": PRIVATE}]), "schema_fail"),
            (dict(DEFAULT, text=None), "schema_fail"),
            (dict(DEFAULT, items=None), "schema_fail"),
            (PRIVATE + " broken-json", "error"),
        ]:
            with self.subTest(value=value):
                self.server.response = value
                self.assertEqual(await self.intent.classify(PRIVATE), {})
                row = self.attempts()[-1]
                self.assertEqual((row["status"], row["total_tokens"]), (status, 70))

    async def test_local_failure_does_not_escalate(self):
        self.server.code = 503
        self.assertEqual(await self.intent.classify(PRIVATE), {})
        self.assertEqual(len(self.server.requests), 1)
        row, = self.attempts()
        self.assertEqual((row["status"], row["usage_state"], row["total_tokens"]), ("error", "unknown", None))

    async def test_skip_commands_and_refuse_redirect(self):
        for text in ["/流水 昨天", "／学习", "#日记", "字" * 4097]:
            self.assertEqual(await self.intent.classify(text), {})
        self.assertEqual(self.server.requests, [])
        self.server.code = 307
        self.assertEqual(await self.intent.classify(PRIVATE), {})
        self.assertEqual([path for path, _ in self.server.requests], ["/api/chat"])


if __name__ == "__main__":
    unittest.main()
