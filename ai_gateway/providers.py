from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import ssl
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from .types import (
    ProviderAuthError,
    ProviderQuotaExhaustedError,
    ProviderRateLimitError,
    ProviderTemporaryError,
    extract_json_object,
)


def _build_cli_env() -> Dict[str, str]:
    """为 launchd 后台守护进程补齐 Homebrew / ~/.local/bin / nvm / npm 全局路径，防止 `env: node` 找不到可执行文件。"""
    env = dict(os.environ)
    extra_dirs: List[str] = [
        str(Path.home() / ".local/bin"),
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/usr/local/bin",
        str(Path.home() / ".npm-global/bin"),
        str(Path.home() / ".bun/bin"),
        str(Path.home() / "Library/pnpm"),
    ]
    nvm_dir = Path.home() / ".nvm/versions/node"
    if nvm_dir.is_dir():
        for p in sorted(nvm_dir.glob("*/bin"), reverse=True):
            extra_dirs.append(str(p))
    cur_paths = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    merged: List[str] = []
    for d in extra_dirs + cur_paths:
        if d not in merged and Path(d).is_dir():
            merged.append(d)
    env["PATH"] = os.pathsep.join(merged)
    return env
def _classify_cli_error(exit_code: int, stderr_text: str) -> Exception:
    low = (stderr_text or "").lower()
    if any(k in low for k in ("429", "rate limit", "rate_limit", "quota", "too many requests", "usage limit")):
        return ProviderRateLimitError(f"CLI 触发速率或配额限制 (code={exit_code}): {stderr_text[:200]}")
    if any(k in low for k in ("402", "insufficient balance", "billing", "payment required")):
        return ProviderQuotaExhaustedError(f"CLI 账户余额耗尽 (code={exit_code}): {stderr_text[:200]}")
    if any(k in low for k in ("401", "403", "unauthorized", "not logged in", "auth", "login required", "api key")):
        return ProviderAuthError(f"CLI 登录态或鉴权失效 (code={exit_code}): {stderr_text[:200]}")
    return ProviderTemporaryError(f"CLI 执行失败 (code={exit_code}): {stderr_text[:240]}")


def _classify_http_error(code: int, body_text: str) -> Exception:
    low = (body_text or "").lower()
    if code == 402 or "insufficient_balance" in low or "insufficient balance" in low:
        return ProviderQuotaExhaustedError(f"API 余额耗尽 (HTTP {code}): {body_text[:200]}")
    if code == 429 or "rate_limit" in low:
        return ProviderRateLimitError(f"API 触发速率限制 (HTTP {code}): {body_text[:200]}")
    if code in (401, 403):
        return ProviderAuthError(f"API 密钥鉴权失败 (HTTP {code}): {body_text[:200]}")
    return ProviderTemporaryError(f"API 请求异常 (HTTP {code}): {body_text[:200]}")


class BaseAIProvider:
    provider_id: str = "base"
    display_name: str = "Base"
    marginal_cost: float = 0.0
    capabilities: Set[str] = {"text"}

    def is_configured(self) -> bool:
        return True

    def capability_fit(self, modality: str, complexity: str) -> float:
        """返回 [0.0, 1.0] 之间的专长匹配分。"""
        if modality == "vision" and "vision" not in self.capabilities:
            return 0.0
        return 0.8

    async def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: Optional[Dict[str, Any]] = None,
        image_paths: Optional[List[Path]] = None,
    ) -> Dict[str, Any]:
        raise NotImplementedError


class LocalOllamaProvider(BaseAIProvider):
    """Tier 1 本地零成本小模型节点（如 Mac mini 16GB+ 上的 Ollama Qwen3-4B，空闲 5 分钟释放内存）。"""

    provider_id = "local_ollama"
    display_name = "本地小模型(Ollama)"
    marginal_cost = 0.00
    capabilities = {"text", "fast_json", "privacy_safe"}

    def __init__(self, cfg: Dict[str, Any]):
        self.enabled = bool(cfg.get("enabled", True))
        self.endpoint = str(cfg.get("endpoint", "http://127.0.0.1:11434/api/chat")).strip()
        self.model = str(cfg.get("model", "qwen3:4b")).strip()
        self.keep_alive = str(cfg.get("keep_alive", "5m")).strip()
        self.timeout = float(cfg.get("timeout_seconds", 25))

    def is_configured(self) -> bool:
        return self.enabled and bool(self.endpoint and self.model)

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality == "vision":
            return 0.0
        # 小模型最擅长低复杂度高频任务；高复杂度（如排 21 顿菜单）主动降权让位给包月 CLI
        if complexity == "low":
            return 1.00
        if complexity == "medium":
            return 0.58
        return 0.12

    def _sync_call(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
            raise _classify_http_error(e.code, body)
        except Exception as e:
            raise ProviderTemporaryError(f"连接本地 Ollama 失败：{e}")

        parsed = json.loads(raw)
        content = ((parsed.get("message") or {}).get("content")) or parsed.get("response") or ""
        return extract_json_object(content)

    async def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: Optional[Dict[str, Any]] = None,
        image_paths: Optional[List[Path]] = None,
    ) -> Dict[str, Any]:
        if image_paths:
            raise ProviderTemporaryError("本地文本小模型不支持图片输入")
        schema_hint = ""
        if schema:
            schema_hint = f"\n请严格按以下 JSON Schema 输出 JSON 对象，并附带 0~1 的 confidence 字段：\n{json.dumps(schema, ensure_ascii=False)}"
        payload: Dict[str, Any] = {
            "model": self.model,
            "stream": False,
            "keep_alive": self.keep_alive,
            "format": schema if schema else "json",
            "messages": [
                {"role": "system", "content": system_prompt + schema_hint},
                {"role": "user", "content": user_prompt},
            ],
            "options": {"temperature": 0.2},
        }
        return await asyncio.to_thread(self._sync_call, payload)


class CodexCLIProvider(BaseAIProvider):
    """包月订阅节点：Codex CLI（原生支持 stdin 输入、-i 多模态图片、--output-schema JSON 强约束）。"""

    provider_id = "codex_cli"
    display_name = "Codex订阅(CLI)"
    marginal_cost = 0.05
    capabilities = {"text", "vision", "strict_schema", "deep_planning"}

    def __init__(self, cfg: Dict[str, Any]):
        self.enabled = bool(cfg.get("enabled", True))
        raw_cmd = str(cfg.get("command", "codex")).strip()
        self.command = self._resolve_bin(raw_cmd)
        self.model = str(cfg.get("model", "")).strip()
        self.timeout = float(cfg.get("timeout_seconds", 180))
        self._sem = asyncio.Semaphore(int(cfg.get("max_concurrency", 2)))

    @staticmethod
    def _resolve_bin(cmd: str) -> str:
        if os.path.isabs(cmd) and os.access(cmd, os.X_OK):
            return cmd
        cli_env = _build_cli_env()
        found = shutil.which(cmd, path=cli_env.get("PATH"))
        if found:
            return found
        return ""

    def is_configured(self) -> bool:
        return self.enabled and bool(self.command)

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality == "vision":
            return 0.92
        if complexity == "high":
            return 1.00
        if complexity == "medium":
            return 0.90
        return 0.72

    async def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: Optional[Dict[str, Any]] = None,
        image_paths: Optional[List[Path]] = None,
    ) -> Dict[str, Any]:
        if not self.is_configured():
            raise ProviderTemporaryError("未检测到可用的 codex CLI")

        async with self._sem:
            with tempfile.TemporaryDirectory(prefix="kb_codex_") as tmpdir:
                tmp_p = Path(tmpdir)
                out_file = tmp_p / "last_msg.json"
                args = [
                    self.command,
                    "exec",
                    "-",
                    "-s",
                    "read-only",
                    "--ephemeral",
                    "--skip-git-repo-check",
                    "--color",
                    "never",
                    "-o",
                    str(out_file),
                ]
                if self.model:
                    args.extend(["-m", self.model])
                if schema:
                    # Codex --output-schema 要求顶层 additionalProperties: false
                    strict_schema = dict(schema)
                    if strict_schema.get("type") == "object" and "additionalProperties" not in strict_schema:
                        strict_schema["additionalProperties"] = False
                    schema_file = tmp_p / "schema.json"
                    schema_file.write_text(json.dumps(strict_schema, ensure_ascii=False), "utf-8")
                    args.extend(["--output-schema", str(schema_file)])
                for img in image_paths or []:
                    args.extend(["-i", str(img)])

                full_prompt = (
                    f"【系统指令】\n{system_prompt}\n\n"
                    f"【任务输入】\n{user_prompt}\n\n"
                    "请只输出合法的 JSON 对象，不要包含任何多余解释文字。"
                )
                proc = await asyncio.create_subprocess_exec(
                    *args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=_build_cli_env(),
                )
                try:
                    stdout_b, stderr_b = await asyncio.wait_for(
                        proc.communicate(full_prompt.encode("utf-8")),
                        timeout=self.timeout,
                    )
                except asyncio.TimeoutError:
                    proc.kill()
                    raise ProviderTemporaryError(f"Codex CLI 执行超时 (>{self.timeout}s)")

                stderr_txt = stderr_b.decode("utf-8", errors="replace")
                stdout_txt = stdout_b.decode("utf-8", errors="replace")
                if proc.returncode != 0:
                    raise _classify_cli_error(proc.returncode or 1, stderr_txt or stdout_txt)

                raw_out = out_file.read_text("utf-8") if out_file.exists() else stdout_txt
                try:
                    return extract_json_object(raw_out)
                except ValueError as e:
                    raise ProviderTemporaryError(str(e))


class GeminiCLIProvider(BaseAIProvider):
    """包月订阅节点：Gemini CLI（擅长多模态识图、小票/冰箱解析与常规复杂中文推理）。"""

    provider_id = "gemini_cli"
    display_name = "Gemini订阅(CLI)"
    marginal_cost = 0.05
    capabilities = {"text", "vision", "long_context"}

    def __init__(self, cfg: Dict[str, Any]):
        self.enabled = bool(cfg.get("enabled", True))
        raw_cmd = str(cfg.get("command", "gemini")).strip()
        self.command = CodexCLIProvider._resolve_bin(raw_cmd)
        self.model = str(cfg.get("model", "")).strip()
        self.extra_args = [str(a) for a in (cfg.get("args") or [])]
        self.timeout = float(cfg.get("timeout_seconds", 180))
        self._sem = asyncio.Semaphore(int(cfg.get("max_concurrency", 2)))

    def is_configured(self) -> bool:
        return self.enabled and bool(self.command)

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality == "vision":
            return 1.00
        if complexity == "high":
            return 0.92
        if complexity == "medium":
            return 0.95
        return 0.78

    async def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: Optional[Dict[str, Any]] = None,
        image_paths: Optional[List[Path]] = None,
    ) -> Dict[str, Any]:
        if not self.is_configured():
            raise ProviderTemporaryError("未检测到可用的 gemini CLI")

        async with self._sem:
            args = [self.command]
            if self.model:
                args.extend(["-m", self.model])
            if self.extra_args:
                args.extend(self.extra_args)
            else:
                args.extend(["-p", "请根据标准输入中的指令与 JSON Schema 输出纯 JSON 对象。"])

            img_refs = ""
            if image_paths:
                img_refs = "\n待识别的本地图片文件：" + " ".join(f"@{p}" for p in image_paths)
            schema_txt = f"\nJSON Schema 约束：\n{json.dumps(schema, ensure_ascii=False)}" if schema else ""
            full_prompt = (
                f"{system_prompt}{schema_txt}{img_refs}\n\n"
                f"{user_prompt}\n\n"
                "请只输出严格合法的 JSON 对象（不要带 Markdown 解释）。"
            )
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_build_cli_env(),
            )
            try:
                stdout_b, stderr_b = await asyncio.wait_for(
                    proc.communicate(full_prompt.encode("utf-8")),
                    timeout=self.timeout,
                )
            except asyncio.TimeoutError:
                proc.kill()
                raise ProviderTemporaryError(f"Gemini CLI 执行超时 (>{self.timeout}s)")

            stdout_txt = stdout_b.decode("utf-8", errors="replace")
            stderr_txt = stderr_b.decode("utf-8", errors="replace")
            if proc.returncode != 0:
                raise _classify_cli_error(proc.returncode or 1, stderr_txt or stdout_txt)
            try:
                return extract_json_object(stdout_txt)
            except ValueError as e:
                raise ProviderTemporaryError(str(e))


class OpenAICompatibleAPIProvider(BaseAIProvider):
    """按量余额 API 节点（如 DeepSeek API ¥7 现金池：高成本权重保护，仅作高速救急与双 CLI 限流备胎）。"""

    provider_id = "deepseek_api"
    display_name = "DeepSeek/API(余额兜底)"

    def __init__(self, cfg: Dict[str, Any], ssl_ctx: Optional[ssl.SSLContext] = None, use_proxy: bool = False):
        self.enabled = bool(cfg.get("enabled", True))
        self.provider_id = str(cfg.get("id", "deepseek_api")).strip()
        self.display_name = str(cfg.get("name", "DeepSeek API(余额保护)")).strip()
        self.base_url = str(cfg.get("base_url", "https://api.deepseek.com/v1")).rstrip("/")
        self.api_key = str(cfg.get("api_key", "")).strip()
        self.text_model = str(cfg.get("text_model", "deepseek-chat")).strip()
        self.vision_model = str(cfg.get("vision_model", "")).strip()
        self.marginal_cost = float(cfg.get("marginal_cost", 0.65))
        self.timeout = float(cfg.get("timeout_seconds", 35))
        self.ssl_ctx = ssl_ctx or ssl.create_default_context()
        self.use_proxy = use_proxy
        caps = {"text", "low_latency"}
        if self.vision_model:
            caps.add("vision")
        self.capabilities = caps

    def is_configured(self) -> bool:
        return (
            self.enabled
            and bool(self.base_url and self.api_key and self.text_model)
            and "填" not in self.api_key
        )

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality == "vision":
            return 0.88 if self.vision_model else 0.0
        if complexity == "high":
            return 0.88
        if complexity == "medium":
            return 0.90
        return 0.85

    def _sync_call(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{self.base_url}/chat/completions"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        https = urllib.request.HTTPSHandler(context=self.ssl_ctx)
        opener = (
            urllib.request.build_opener(https)
            if self.use_proxy
            else urllib.request.build_opener(urllib.request.ProxyHandler({}), https)
        )
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
            raise _classify_http_error(e.code, body)
        except Exception as e:
            raise ProviderTemporaryError(f"API 网络调用异常：{e}")

        parsed = json.loads(raw)
        choices = parsed.get("choices") or []
        if not choices:
            raise ProviderTemporaryError(f"API 未返回有效 choices：{raw[:200]}")
        content = ((choices[0].get("message") or {}).get("content")) or ""
        return extract_json_object(content)

    async def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: Optional[Dict[str, Any]] = None,
        image_paths: Optional[List[Path]] = None,
    ) -> Dict[str, Any]:
        if image_paths and not self.vision_model:
            raise ProviderTemporaryError("当前 API 节点未配置视觉模型")

        model = self.vision_model if image_paths else self.text_model
        schema_txt = f"\n请严格遵循此 JSON Schema 输出 JSON 对象：\n{json.dumps(schema, ensure_ascii=False)}" if schema else ""

        if image_paths:
            user_content: Any = [{"type": "text", "text": user_prompt}]
            for p in image_paths:
                mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
                b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                user_content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        else:
            user_content = user_prompt

        payload: Dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt + schema_txt},
                {"role": "user", "content": user_content},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
        }
        return await asyncio.to_thread(self._sync_call, payload)
