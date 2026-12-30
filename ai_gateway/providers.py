from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import ssl
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

from .usage import Price, Tokens, api_usage, codex_usage, gemini_usage, receipt
from .types import (
    AudioTranscriptionResult,
    ImageGenerationResult,
    ProviderAuthError,
    ProviderNotSentError,
    ProviderQuotaExhaustedError,
    ProviderRateLimitError,
    ProviderTemporaryError,
    ToolCall,
    ToolResult,
    extract_json_object,
    to_openai_strict_schema,
)


def _verified_wrapper(command: str, digest: str) -> Optional[bytes]:
    """只接受运维核验并固定摘要的独立包装程序，禁止原生 CLI 和符号链接。"""
    path = Path(command)
    if (not path.is_absolute() or path.stem.lower() in {"codex", "gemini"}
            or not re.fullmatch("[a-f0-9]{64}", digest)):
        return None
    try:
        if not path.is_file() or not os.access(path, os.X_OK) or path.is_symlink():
            return None
        with path.open("rb") as stream:
            body = stream.read(1024 * 1024 + 1)
    except OSError:
        return None
    if not body or len(body) > 1024 * 1024 or hashlib.sha256(body).hexdigest() != digest:
        return None
    return body


def _stage_wrapper(command: str, digest: str, directory: Path) -> List[str]:
    body = _verified_wrapper(command, digest)
    if not body:
        raise ProviderTemporaryError("未配置或未通过校验的隔离 CLI 包装程序")
    executable = directory / "wrapper"
    executable.write_bytes(body)
    executable.chmod(0o500)
    return [str(executable), "--family-isolated-v1"]


_RE_CLI_RATE_LIMIT = re.compile(
    r"(\b429\b|rate[-_ ]?limit|quota[-_ ]?exceeded|too many requests|usage[-_ ]?limit|resource[-_ ]?exhausted)",
    re.I,
)
_RE_CLI_QUOTA_EMPTY = re.compile(
    r"(\b402\b|insufficient[-_ ]?balance|payment required|billing hard limit|insufficient[-_ ]?quota)",
    re.I,
)
_RE_CLI_AUTH_ERR = re.compile(
    r"(\b401\b|\b403\b|\bunauthorized\b|\bunauthenticated\b|not logged in|login required|"
    r"invalid api[-_ ]?key|authentication failed|auth[-_ ]?error|token expired|please run .*login)",
    re.I,
)


def _classify_cli_error(exit_code: int, stderr_text: str) -> Exception:
    text = stderr_text or ""
    if _RE_CLI_RATE_LIMIT.search(text):
        return ProviderRateLimitError(f"CLI 触发速率或配额限制 (code={exit_code}): {text[:200]}")
    if _RE_CLI_QUOTA_EMPTY.search(text):
        return ProviderQuotaExhaustedError(f"CLI 账户余额耗尽 (code={exit_code}): {text[:200]}")
    if _RE_CLI_AUTH_ERR.search(text):
        return ProviderAuthError(f"CLI 登录态或鉴权失效 (code={exit_code}): {text[:200]}")
    return ProviderTemporaryError(f"CLI 执行失败 (code={exit_code}): {text[:240]}")


def _classify_http_error(code: int, body_text: str) -> Exception:
    low = (body_text or "").lower()
    if code == 402 or "insufficient_balance" in low or "insufficient balance" in low or "insufficient_quota" in low:
        return ProviderQuotaExhaustedError(f"API 余额耗尽 (HTTP {code}): {body_text[:200]}")
    if code == 429 or "rate_limit" in low:
        return ProviderRateLimitError(f"API 触发速率限制 (HTTP {code}): {body_text[:200]}")
    if code in (401, 403):
        return ProviderAuthError(f"API 密钥鉴权失败 (HTTP {code}): {body_text[:200]}")
    return ProviderTemporaryError(f"API 请求异常 (HTTP {code}): {body_text[:200]}")


def _confirmed_rejection(status: int, raw: str) -> str:
    """
    修复 HTTP 401/402 预留假死锁：
    - 校验标准 JSON 错误信封（无 choices，错误码/类型属于鉴权或余额不足拒绝）；
    - 不再等待标准 API 根本不会返回的 `"billed": false` 字段；
    - 仅当明确声明 `billed: true` 或附带冲突/非零 `usage` 时保守保留预留。
    """
    expected = {
        401: ("invalid_api_key", "authentication_error", "unauthorized", "invalid_request_error"),
        402: ("insufficient_balance", "payment_required", "insufficient_quota", "billing_hard_limit_reached"),
    }
    if status not in expected:
        return ""
    try:
        envelope = json.loads(raw)
    except (ValueError, RecursionError):
        return ""
    if not isinstance(envelope, dict) or envelope.get("choices"):
        return ""
    error = envelope.get("error")
    if not isinstance(error, dict):
        return ""
    code_or_type = error.get("code") or error.get("type")
    if code_or_type not in expected[status]:
        return ""
    if envelope.get("billed") is True:
        return ""
    if envelope.get("usage") is not None:
        tokens = api_usage(envelope)
        if tokens.state == "complete" and tokens.total == 0:
            receipt(tokens)
            return ""
        # 返回了非零或冲突的用量信息时保守不释放
        return ""
    return f"http_{status}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _build_http_opener(
    ssl_ctx: ssl.SSLContext,
    *,
    use_system_proxy: bool = False,
    proxy_url: str = "",
) -> urllib.request.OpenerDirector:
    """按 Provider 独立配置代理：显式 proxy_url 优先，其次 use_system_proxy，默认直连，全程禁重定向。"""
    https = urllib.request.HTTPSHandler(context=ssl_ctx)
    p_url = (proxy_url or "").strip()
    if p_url:
        proxy_handler = urllib.request.ProxyHandler({"http": p_url, "https": p_url})
        return urllib.request.build_opener(proxy_handler, https, _NoRedirect())
    if use_system_proxy:
        return urllib.request.build_opener(https, _NoRedirect())
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), https, _NoRedirect())


def _encode_image_b64_safe(path: Path, max_side: int = 1536) -> Tuple[str, str]:
    """安全读取并按需缩放图片至最长边 <= max_side，返回 (mime, base64_str)。非真实图像字节回退原字节。"""
    raw = path.read_bytes()
    ext = path.suffix.lower()
    default_mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
    try:
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as img:
            w, h = img.size
            if max(w, h) > max_side:
                scale = max_side / float(max(w, h))
                nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
                img = img.convert("RGB").resize((nw, nh), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=85, optimize=True)
                return "image/jpeg", base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        pass
    return default_mime, base64.b64encode(raw).decode("ascii")


async def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    pgid: Optional[int] = None
    if hasattr(os, "getpgid"):
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = None

    try:
        if pgid is not None and hasattr(os, "killpg"):
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass

    try:
        await asyncio.wait_for(proc.wait(), timeout=0.6)
        return
    except asyncio.TimeoutError:
        pass

    try:
        if pgid is not None and hasattr(os, "killpg"):
            os.killpg(pgid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass

    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        pass


async def _run_cli_subprocess(
    args: Sequence[str],
    stdin_bytes: bytes,
    timeout: float,
    cwd: Optional[Path] = None,
) -> Tuple[int, str, str]:
    env = {"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"}
    if cwd is not None:
        env.update(HOME=str(cwd), TMPDIR=str(cwd), CODEX_HOME=str(cwd / ".codex"))
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(cwd) if cwd else None,
        env=env,
        start_new_session=True,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(stdin_bytes),
            timeout=max(1.0, timeout),
        )
    except asyncio.TimeoutError:
        await _terminate_process_group(proc)
        raise ProviderTemporaryError(f"CLI 执行超时 (>{timeout:.0f}s)")
    except BaseException:
        await _terminate_process_group(proc)
        raise

    return (
        proc.returncode if proc.returncode is not None else 1,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


class _LoopBoundSemaphoreMixin:
    def _init_concurrency(self, raw_val: Any) -> None:
        val = int(raw_val if raw_val is not None else 2)
        if val < 1:
            raise ValueError(f"max_concurrency 必须 >= 1（当前配置为 {val}）")
        self._max_concurrency = val
        self._bound_loop: Optional[asyncio.AbstractEventLoop] = None
        self._sem: Optional[asyncio.Semaphore] = None

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._sem is None or self._bound_loop is not loop:
            self._bound_loop = loop
            self._sem = asyncio.Semaphore(self._max_concurrency)
        return self._sem


class BaseAIProvider:
    provider_id: str = "base"
    display_name: str = "Base"
    marginal_cost: float = 0.0
    capabilities: Set[str] = {"text"}

    def is_configured(self) -> bool:
        return True

    def config_fingerprint(self) -> str:
        return hashlib.sha256(self.provider_id.encode("utf-8")).hexdigest()[:16]

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality == "vision" and "vision" not in self.capabilities:
            return 0.0
        if modality == "tools" and "tools" not in self.capabilities:
            return 0.0
        if modality == "audio" and "audio" not in self.capabilities:
            return 0.0
        if modality == "image" and "image" not in self.capabilities:
            return 0.0
        return 0.8

    async def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: Optional[Dict[str, Any]] = None,
        image_paths: Optional[List[Path]] = None,
        timeout_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        raise NotImplementedError

    async def generate_tools(
        self,
        system_prompt: str,
        user_prompt: str,
        tools: List[Dict[str, Any]],
        image_paths: Optional[List[Path]] = None,
        parallel_tool_calls: bool = True,
        timeout_override: Optional[float] = None,
    ) -> ToolResult:
        raise ProviderNotSentError(f"节点 {self.provider_id} 不支持原生 Tool Calling")


def _loopback(endpoint: str) -> bool:
    try:
        u = urlsplit(endpoint)
        return (u.scheme in ("http", "https") and not u.username and not u.password
                and not u.query and not u.fragment
                and (u.hostname == "localhost" or ipaddress.ip_address(u.hostname or "").is_loopback))
    except ValueError:
        return False


class LocalOllamaProvider(BaseAIProvider):
    """本地零成本小模型节点（离线/超额/隐私兜底）。"""

    provider_id = "local_ollama"
    display_name = "本地小模型(Ollama)"
    marginal_cost = 0.00
    capabilities = {"text", "fast_json", "privacy_safe"}

    def __init__(self, cfg: Dict[str, Any]):
        self.enabled = bool(cfg.get("enabled", True))
        self.endpoint = str(cfg.get("endpoint", "http://127.0.0.1:11434/api/chat")).strip()
        self.model = str(cfg.get("model", "qwen3:4b")).strip()
        self.keep_alive = str(cfg.get("keep_alive", "5m")).strip()
        # 默认 60s（覆盖冷启动加载与高分辨率视觉编码），避免 25s 硬掐断正在生成的推理任务
        self.timeout = float(cfg.get("timeout_seconds", 60))
        # Qwen3/Qwen3-VL 等思考模型默认关闭冗长思维链，将结构化 JSON 响应从 25s+ 降至数秒
        self.think = bool(cfg.get("think", False))
        self.num_predict = max(256, int(cfg.get("num_predict", 1024)))
        self.capabilities = set(type(self).capabilities)
        if cfg.get("vision", "vl" in self.model.lower()) is True:
            self.capabilities.add("vision")

    def is_configured(self) -> bool:
        return (self.enabled and _loopback(self.endpoint)
                and bool(re.fullmatch(r"[A-Za-z0-9_.:/-]+", self.model))
                and "cloud" not in self.model.lower())

    def config_fingerprint(self) -> str:
        raw = f"ollama|{self.enabled}|{self.endpoint}|{self.model}|{self.think}|{self.num_predict}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality == "vision":
            return 1.0 if "vision" in self.capabilities else 0.0
        if modality in ("audio", "image", "tools"):
            return 0.0
        if complexity == "low":
            return 1.00
        if complexity == "medium":
            return 0.58
        return 0.12

    def _sync_call(self, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

        def _post(body_obj: Dict[str, Any]) -> str:
            data = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                self.endpoint,
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8")

        try:
            raw = _post(payload)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
            # 兼容不支持顶层 think 参数的旧版 Ollama 或特定模型：自动剥除 think 重试一次
            if e.code == 400 and "think" in payload and "think" in body.lower():
                fallback_payload = {k: v for k, v in payload.items() if k != "think"}
                try:
                    raw = _post(fallback_payload)
                except urllib.error.HTTPError as e2:
                    body2 = e2.read().decode("utf-8", errors="replace") if e2.fp else str(e2)
                    raise _classify_http_error(e2.code, body2)
                except (TimeoutError, socket.timeout):
                    raise asyncio.TimeoutError("本地 Ollama 推理超时")
                except Exception as e2:
                    if isinstance(getattr(e2, "reason", None), (TimeoutError, socket.timeout)) or "timed out" in str(e2).lower():
                        raise asyncio.TimeoutError("本地 Ollama 推理超时")
                    raise ProviderTemporaryError(f"连接本地 Ollama 失败：{e2}")
            else:
                raise _classify_http_error(e.code, body)
        except (TimeoutError, socket.timeout):
            raise asyncio.TimeoutError("本地 Ollama 推理超时")
        except Exception as e:
            if isinstance(getattr(e, "reason", None), (TimeoutError, socket.timeout)) or "timed out" in str(e).lower():
                raise asyncio.TimeoutError("本地 Ollama 推理超时")
            raise ProviderTemporaryError(f"连接本地 Ollama 失败：{e}")

        parsed = json.loads(raw)
        receipt(Tokens.parse(parsed.get("prompt_eval_count"), parsed.get("eval_count"),
                             cached=parsed.get("prompt_eval_cached_count"), model=parsed.get("model")))
        content = ((parsed.get("message") or {}).get("content")) or parsed.get("response") or ""
        return extract_json_object(content)

    async def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: Optional[Dict[str, Any]] = None,
        image_paths: Optional[List[Path]] = None,
        timeout_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not self.is_configured():
            raise ProviderTemporaryError("仅支持已启用的本机 Ollama 节点")
        if image_paths and "vision" not in self.capabilities:
            raise ProviderTemporaryError("当前本地模型未启用视觉能力")
        eff_timeout = min(self.timeout, timeout_override) if timeout_override else self.timeout
        schema_hint = ""
        if schema:
            schema_hint = f"\n请严格按以下 JSON Schema 输出 JSON 对象，并附带 0~1 的 confidence 字段：\n{json.dumps(schema, ensure_ascii=False)}"
        # 若是大菜单规划等复杂输出，适当放大 num_predict 上限，防止 JSON 截断
        predict_cap = max(self.num_predict, 2048) if (schema and "meals" in (schema.get("properties") or {})) else self.num_predict
        payload: Dict[str, Any] = {
            "model": self.model,
            "stream": False,
            "think": self.think,
            "keep_alive": self.keep_alive,
            "format": schema if schema else "json",
            "messages": [
                {"role": "system", "content": system_prompt + schema_hint},
                {"role": "user", "content": user_prompt},
            ],
            "options": {"temperature": 0.2, "num_predict": predict_cap},
        }
        if image_paths:
            if len(image_paths) > 12 or sum(p.stat().st_size for p in image_paths) > 32 * 1024 * 1024:
                raise ProviderTemporaryError("图片或视频帧超出本地处理上限")
            payload["messages"][1]["images"] = await asyncio.to_thread(
                lambda: [base64.b64encode(p.read_bytes()).decode("ascii") for p in image_paths])
        return await asyncio.to_thread(self._sync_call, payload, max(1.0, eff_timeout))


class CodexCLIProvider(BaseAIProvider, _LoopBoundSemaphoreMixin):
    provider_id = "codex_cli"
    display_name = "Codex订阅(CLI)"
    marginal_cost = 0.05
    capabilities = {"text", "vision", "strict_schema", "deep_planning"}

    def __init__(self, cfg: Dict[str, Any]):
        self.enabled = bool(cfg.get("enabled", True))
        self.command = str(cfg.get("command", "")).strip()
        self.isolated_subscription = cfg.get("isolated_subscription") is True
        self.wrapper_sha256 = str(cfg.get("wrapper_sha256", "")).strip().lower()
        self.model = str(cfg.get("model", "")).strip()
        self.extra_args = [str(a) for a in (cfg.get("args") or [])]
        self.timeout = float(cfg.get("timeout_seconds", 180))
        self._init_concurrency(cfg.get("max_concurrency", 2))

    def is_configured(self) -> bool:
        return (self.enabled and self.isolated_subscription and not self.extra_args
                and re.fullmatch(r"[A-Za-z0-9_.:/-]*", self.model) is not None
                and _verified_wrapper(self.command, self.wrapper_sha256) is not None)

    def config_fingerprint(self) -> str:
        raw = f"codex|{self.enabled}|{self.command}|{self.model}|{self.wrapper_sha256}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality in ("audio", "image", "tools"):
            return 0.0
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
        timeout_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not self.is_configured():
            raise ProviderTemporaryError("未检测到隔离的 codex 包装程序")

        eff_timeout = min(self.timeout, timeout_override) if timeout_override else self.timeout
        async with self._get_semaphore():
            with tempfile.TemporaryDirectory(prefix="kb_codex_") as tmpdir:
                tmp_p = Path(tmpdir)
                out_file = tmp_p / "last_msg.json"
                args = _stage_wrapper(self.command, self.wrapper_sha256, tmp_p) + [
                    "exec", "-", "-s", "read-only", "--ephemeral", "--json",
                    "--skip-git-repo-check", "--color", "never", "-o", str(out_file),
                ]
                if self.model:
                    args.extend(["-m", self.model])
                if schema:
                    strict_schema = to_openai_strict_schema(schema)
                    schema_file = tmp_p / "schema.json"
                    schema_file.write_text(json.dumps(strict_schema, ensure_ascii=False), "utf-8")
                    args.extend(["--output-schema", str(schema_file)])
                for idx, img in enumerate(image_paths or []):
                    ext = img.suffix.lower() or ".png"
                    staged_img = tmp_p / f"input_{idx}{ext}"
                    shutil.copy2(img, staged_img)
                    args.extend(["-i", str(staged_img)])

                full_prompt = (
                    f"【系统指令】\n{system_prompt}\n\n"
                    f"【任务输入】\n{user_prompt}\n\n"
                    "请只输出合法的 JSON 对象，不要包含任何多余解释文字。"
                )
                rc, stdout_txt, stderr_txt = await _run_cli_subprocess(
                    args=args, stdin_bytes=full_prompt.encode("utf-8"), timeout=eff_timeout, cwd=tmp_p
                )
                receipt(codex_usage(stdout_txt))
                if rc != 0:
                    raise _classify_cli_error(rc, stderr_txt or stdout_txt)
                if not out_file.is_file() or out_file.is_symlink():
                    raise ProviderTemporaryError("CLI 未提供最终结果")
                raw_out = out_file.read_text("utf-8")
                try:
                    return extract_json_object(raw_out)
                except ValueError as e:
                    raise ProviderTemporaryError(str(e))


class GeminiCLIProvider(BaseAIProvider, _LoopBoundSemaphoreMixin):
    provider_id = "gemini_cli"
    display_name = "Gemini订阅(CLI)"
    marginal_cost = 0.05
    capabilities = {"text", "vision", "long_context"}

    def __init__(self, cfg: Dict[str, Any]):
        self.enabled = bool(cfg.get("enabled", True))
        self.command = str(cfg.get("command", "")).strip()
        self.isolated_subscription = cfg.get("isolated_subscription") is True
        self.wrapper_sha256 = str(cfg.get("wrapper_sha256", "")).strip().lower()
        self.model = str(cfg.get("model", "")).strip()
        self.extra_args = [str(a) for a in (cfg.get("args") or [])]
        self.timeout = float(cfg.get("timeout_seconds", 180))
        self._init_concurrency(cfg.get("max_concurrency", 2))

    def is_configured(self) -> bool:
        return (self.enabled and self.isolated_subscription and not self.extra_args
                and re.fullmatch(r"[A-Za-z0-9_.:/-]*", self.model) is not None
                and _verified_wrapper(self.command, self.wrapper_sha256) is not None)

    def config_fingerprint(self) -> str:
        raw = f"gemini|{self.enabled}|{self.command}|{self.model}|{self.wrapper_sha256}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality in ("audio", "image", "tools"):
            return 0.0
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
        timeout_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not self.is_configured():
            raise ProviderTemporaryError("未检测到隔离的 gemini 包装程序")

        eff_timeout = min(self.timeout, timeout_override) if timeout_override else self.timeout
        async with self._get_semaphore():
            with tempfile.TemporaryDirectory(prefix="kb_gemini_") as tmpdir:
                tmp_p = Path(tmpdir)
                args = _stage_wrapper(self.command, self.wrapper_sha256, tmp_p) + ["--output-format", "json"]
                if self.model:
                    args.extend(["-m", self.model])
                args.extend(["-p", "请根据标准输入中的指令与 JSON Schema 输出纯 JSON 对象。"])

                staged_refs: List[str] = []
                for idx, img in enumerate(image_paths or []):
                    ext = img.suffix.lower() or ".png"
                    safe_name = f"img_{idx}{ext}"
                    shutil.copy2(img, tmp_p / safe_name)
                    staged_refs.append(f"@{safe_name}")

                img_refs = ("\n待识别的图片附件：" + " ".join(staged_refs)) if staged_refs else ""
                schema_txt = f"\nJSON Schema 约束：\n{json.dumps(schema, ensure_ascii=False)}" if schema else ""
                full_prompt = (
                    f"{system_prompt}{schema_txt}{img_refs}\n\n"
                    f"{user_prompt}\n\n"
                    "请只输出严格合法的 JSON 对象（不要带 Markdown 解释）。"
                )
                rc, stdout_txt, stderr_txt = await _run_cli_subprocess(
                    args=args, stdin_bytes=full_prompt.encode("utf-8"), timeout=eff_timeout, cwd=tmp_p
                )
                try:
                    envelope = json.loads(stdout_txt)
                except ValueError:
                    envelope = {}
                if isinstance(envelope, dict) and ("response" in envelope or "error" in envelope):
                    receipt(gemini_usage(envelope.get("stats")))
                    if rc or envelope.get("error"):
                        raise _classify_cli_error(rc, stderr_txt or stdout_txt)
                    stdout_txt = envelope.get("response", "")
                if rc != 0:
                    raise _classify_cli_error(rc, stderr_txt or stdout_txt)
                try:
                    return extract_json_object(stdout_txt)
                except ValueError as e:
                    raise ProviderTemporaryError(str(e))


class OpenAICompatibleAPIProvider(BaseAIProvider):
    """OpenAI 兼容 API 节点（如 DeepSeek API 人民币兜底层，支持独立代理与 Tool Calling）。"""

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
        self.price = Price.load(cfg)
        self.marginal_cost = float(cfg.get("marginal_cost", 0.65))
        self.timeout = float(cfg.get("timeout_seconds", 40))
        self.ssl_ctx = ssl_ctx or ssl.create_default_context()
        self.use_proxy = bool(cfg.get("use_system_proxy", use_proxy))
        self.proxy_url = str(cfg.get("proxy_url", "")).strip()
        caps = {"text", "low_latency", "tools"}
        if self.vision_model:
            caps.add("vision")
        self.capabilities = caps

    def is_configured(self) -> bool:
        return (
            self.enabled
            and bool(self.base_url and self.api_key and self.text_model)
            and "填" not in self.api_key
        )

    def config_fingerprint(self) -> str:
        raw = f"api|{self.provider_id}|{self.enabled}|{self.base_url}|{self.text_model}|{self.vision_model}|{self.api_key}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality in ("audio", "image"):
            return 0.0
        if modality == "vision":
            return 0.88 if self.vision_model else 0.0
        if modality == "tools":
            return 0.85
        if complexity == "high":
            return 0.88
        if complexity == "medium":
            return 0.90
        return 0.85

    def _raw_post_json(self, path: str, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        try:
            url = f"{self.base_url}/{path.lstrip('/')}"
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
            opener = _build_http_opener(
                self.ssl_ctx, use_system_proxy=self.use_proxy, proxy_url=self.proxy_url
            )
        except Exception as exc:
            raise ProviderNotSentError("API 请求构造失败，未发出") from exc
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
            error = _classify_http_error(e.code, body)
            if (url.startswith("https://") and self.ssl_ctx.check_hostname
                    and self.ssl_ctx.verify_mode == ssl.CERT_REQUIRED):
                error.unbilled_reason = _confirmed_rejection(e.code, body)
            raise error
        except Exception as e:
            raise ProviderTemporaryError(f"API 网络调用异常：{e}")

        parsed = json.loads(raw)
        if isinstance(parsed, dict) and parsed.get("usage"):
            receipt(api_usage(parsed))
        return parsed

    def _sync_call(self, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        parsed = self._raw_post_json("/chat/completions", payload, timeout)
        choices = parsed.get("choices") or []
        if not choices:
            raise ProviderTemporaryError("API 未返回有效 choices")
        content = ((choices[0].get("message") or {}).get("content")) or ""
        return extract_json_object(content)

    @staticmethod
    def _build_user_content_sync(user_prompt: str, image_paths: Optional[List[Path]]) -> Any:
        if not image_paths:
            return user_prompt
        content: List[Dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        for p in image_paths:
            mime, b64 = _encode_image_b64_safe(p)
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        return content

    async def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: Optional[Dict[str, Any]] = None,
        image_paths: Optional[List[Path]] = None,
        timeout_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        if image_paths and not self.vision_model:
            raise ProviderNotSentError("当前 API 节点未配置视觉模型")

        eff_timeout = min(self.timeout, timeout_override) if timeout_override else self.timeout
        model = self.vision_model if image_paths else self.text_model
        schema_txt = f"\n请严格遵循此 JSON Schema 输出 JSON 对象：\n{json.dumps(schema, ensure_ascii=False)}" if schema else ""
        user_content = await asyncio.to_thread(self._build_user_content_sync, user_prompt, image_paths)

        payload: Dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt + schema_txt},
                {"role": "user", "content": user_content},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
        }
        if self.price is not None:
            payload["max_tokens"] = self.price.max_tokens
        return await asyncio.to_thread(self._sync_call, payload, max(1.0, eff_timeout))

    async def generate_tools(
        self,
        system_prompt: str,
        user_prompt: str,
        tools: List[Dict[str, Any]],
        image_paths: Optional[List[Path]] = None,
        parallel_tool_calls: bool = True,
        timeout_override: Optional[float] = None,
    ) -> ToolResult:
        if image_paths and not self.vision_model:
            raise ProviderNotSentError("当前 API 节点未配置视觉模型")
        eff_timeout = min(self.timeout, timeout_override) if timeout_override else self.timeout
        model = self.vision_model if image_paths else self.text_model
        user_content = await asyncio.to_thread(self._build_user_content_sync, user_prompt, image_paths)
        payload: Dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "tools": tools,
            "tool_choice": "auto",
            "temperature": 0.1,
        }
        if self.price is not None:
            payload["max_tokens"] = self.price.max_tokens
        t0 = time.monotonic()
        parsed = await asyncio.to_thread(self._raw_post_json, "/chat/completions", payload, max(1.0, eff_timeout))
        choices = parsed.get("choices") or []
        if not choices:
            raise ProviderTemporaryError("API 未返回有效 choices")
        msg = choices[0].get("message") or {}
        calls: List[ToolCall] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            args_obj = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args if isinstance(raw_args, dict) else {})
            calls.append(ToolCall(id=str(tc.get("id") or uuid.uuid4().hex[:8]), name=str(fn.get("name") or ""), arguments=args_obj))
        return ToolResult(
            tool_calls=calls,
            text=str(msg.get("content") or ""),
            provider_id=self.provider_id,
            model=str(parsed.get("model") or model),
            latency_ms=(time.monotonic() - t0) * 1000.0,
        )


def _uses_completion_tokens(model: str) -> bool:
    m = (model or "").lower()
    return m.startswith(("gpt-5", "o1", "o3", "o4"))


def _format_openai_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """确保所有工具定义符合 OpenAI Strict Parallel Tool Calling 规范。"""
    out: List[Dict[str, Any]] = []
    for t in tools:
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            fn = dict(t["function"])
            if "parameters" in fn and isinstance(fn["parameters"], dict):
                fn["parameters"] = to_openai_strict_schema(fn["parameters"])
            fn["strict"] = True
            out.append({"type": "function", "function": fn})
        elif "name" in t:
            params = to_openai_strict_schema(t.get("parameters") or {"type": "object", "properties": {}})
            out.append({
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": params,
                    "strict": True,
                },
            })
    return out


class OpenAIAPIProvider(OpenAICompatibleAPIProvider):
    """
    V3.1 Layer 1 原生主力 OpenAI API 供应商：
    - Parallel Tool Calling (strict: true)
    - Vision 多模态图片（自动安全缩放 <=1536px）
    - Audio 原生语音转写 (/v1/audio/transcriptions, gpt-4o-mini-transcribe)
    - Image 菜谱步骤图生成 (/v1/images/generations, gpt-image-2)
    - 独立 use_system_proxy 与 proxy_url（不干扰微信直连）
    - 美元独立额度桶（USD）
    """

    provider_id = "openai_api"
    display_name = "OpenAI API(主力)"

    def __init__(self, cfg: Dict[str, Any], ssl_ctx: Optional[ssl.SSLContext] = None, use_proxy: bool = False):
        cfg_norm = dict(cfg or {})
        cfg_norm.setdefault("id", "openai_api")
        cfg_norm.setdefault("name", "OpenAI API(主力)")
        cfg_norm.setdefault("base_url", "https://api.openai.com/v1")
        cfg_norm.setdefault("text_model", "gpt-4.1-mini")
        cfg_norm.setdefault("vision_model", "gpt-4.1")
        cfg_norm.setdefault("currency", "USD")
        cfg_norm.setdefault("marginal_cost", 0.20)
        cfg_norm.setdefault("timeout_seconds", 45)
        super().__init__(cfg_norm, ssl_ctx=ssl_ctx, use_proxy=use_proxy)
        self.audio_model = str(cfg_norm.get("audio_model", "gpt-4o-mini-transcribe")).strip()
        self.image_model = str(cfg_norm.get("image_model", "gpt-image-2")).strip()
        self.price = Price.load(cfg_norm, default_currency="USD")
        self.capabilities = {"text", "vision", "tools", "strict_schema", "low_latency"}
        if self.audio_model:
            self.capabilities.add("audio")
        if self.image_model:
            self.capabilities.add("image")

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality == "audio":
            return 1.0 if "audio" in self.capabilities else 0.0
        if modality == "image":
            return 1.0 if "image" in self.capabilities else 0.0
        if modality == "tools":
            return 1.0
        if modality == "vision":
            return 0.98 if self.vision_model else 0.0
        return 0.96

    def _apply_token_limit(self, payload: Dict[str, Any], model: str, max_tokens: Optional[int] = None) -> None:
        tok = max_tokens or (self.price.max_tokens if self.price else 1024)
        if _uses_completion_tokens(model):
            payload["max_completion_tokens"] = tok
            payload.pop("max_tokens", None)
        else:
            payload["max_tokens"] = tok

    async def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: Optional[Dict[str, Any]] = None,
        image_paths: Optional[List[Path]] = None,
        timeout_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        if image_paths and not self.vision_model:
            raise ProviderNotSentError("OpenAI 节点未配置视觉模型")
        eff_timeout = min(self.timeout, timeout_override) if timeout_override else self.timeout
        model = self.vision_model if image_paths else self.text_model
        user_content = await asyncio.to_thread(self._build_user_content_sync, user_prompt, image_paths)

        payload: Dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        if not _uses_completion_tokens(model):
            payload["temperature"] = 0.1
        if schema:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "structured_output",
                    "strict": True,
                    "schema": to_openai_strict_schema(schema),
                },
            }
        else:
            payload["response_format"] = {"type": "json_object"}
        self._apply_token_limit(payload, model)
        return await asyncio.to_thread(self._sync_call, payload, max(1.0, eff_timeout))

    async def generate_tools(
        self,
        system_prompt: str,
        user_prompt: str,
        tools: List[Dict[str, Any]],
        image_paths: Optional[List[Path]] = None,
        parallel_tool_calls: bool = True,
        timeout_override: Optional[float] = None,
    ) -> ToolResult:
        if image_paths and not self.vision_model:
            raise ProviderNotSentError("OpenAI 节点未配置视觉模型")
        eff_timeout = min(self.timeout, timeout_override) if timeout_override else self.timeout
        model = self.vision_model if image_paths else self.text_model
        user_content = await asyncio.to_thread(self._build_user_content_sync, user_prompt, image_paths)

        payload: Dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "tools": _format_openai_tools(tools),
            "tool_choice": "auto",
            "parallel_tool_calls": bool(parallel_tool_calls),
        }
        if not _uses_completion_tokens(model):
            payload["temperature"] = 0.1
        self._apply_token_limit(payload, model)

        t0 = time.monotonic()
        parsed = await asyncio.to_thread(self._raw_post_json, "/chat/completions", payload, max(1.0, eff_timeout))
        choices = parsed.get("choices") or []
        if not choices:
            raise ProviderTemporaryError("OpenAI 未返回有效 choices")
        msg = choices[0].get("message") or {}
        calls: List[ToolCall] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                args_obj = json.loads(raw_args) if isinstance(raw_args, str) else (
                    raw_args if isinstance(raw_args, dict) else {}
                )
            except Exception as exc:
                raise ProviderTemporaryError(f"Tool arguments JSON 解析失败：{exc}") from exc
            calls.append(ToolCall(
                id=str(tc.get("id") or uuid.uuid4().hex[:8]),
                name=str(fn.get("name") or ""),
                arguments=args_obj,
            ))
        return ToolResult(
            tool_calls=calls,
            text=str(msg.get("content") or ""),
            provider_id=self.provider_id,
            model=str(parsed.get("model") or model),
            latency_ms=(time.monotonic() - t0) * 1000.0,
        )

    def _sync_transcribe(self, audio_path: Path, language: str, prompt: str, timeout: float) -> AudioTranscriptionResult:
        t0 = time.monotonic()
        boundary = f"----FamilyHubBoundary{uuid.uuid4().hex}"
        body_parts: List[bytes] = []

        def _add_field(name: str, val: str) -> None:
            body_parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode("utf-8")
            )

        _add_field("model", self.audio_model)
        if language:
            _add_field("language", language)
        if prompt:
            _add_field("prompt", prompt)

        fname = audio_path.name or "audio.wav"
        raw_audio = audio_path.read_bytes()
        body_parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{fname}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
        )
        body_parts.append(raw_audio)
        body_parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        payload = b"".join(body_parts)

        url = f"{self.base_url}/audio/transcriptions"
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        opener = _build_http_opener(self.ssl_ctx, use_system_proxy=self.use_proxy, proxy_url=self.proxy_url)
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
            error = _classify_http_error(e.code, body)
            if url.startswith("https://") and self.ssl_ctx.check_hostname and self.ssl_ctx.verify_mode == ssl.CERT_REQUIRED:
                error.unbilled_reason = _confirmed_rejection(e.code, body)
            raise error
        except Exception as e:
            raise ProviderTemporaryError(f"OpenAI 音频转写网络异常：{e}")

        parsed = json.loads(raw) if raw.strip().startswith("{") else {"text": raw.strip()}
        if isinstance(parsed, dict) and parsed.get("usage"):
            receipt(api_usage(parsed))
        return AudioTranscriptionResult(
            text=str(parsed.get("text") or "").strip(),
            provider_id=self.provider_id,
            model=self.audio_model,
            latency_ms=(time.monotonic() - t0) * 1000.0,
            duration_seconds=float(parsed.get("duration") or 0.0),
        )

    async def transcribe_audio(
        self,
        audio_path: Path,
        language: str = "zh",
        prompt: str = "",
        timeout_override: Optional[float] = None,
    ) -> AudioTranscriptionResult:
        if not self.audio_model:
            raise ProviderNotSentError("OpenAI 节点未配置音频转写模型")
        eff_timeout = min(max(self.timeout, 60.0), timeout_override) if timeout_override else max(self.timeout, 60.0)
        return await asyncio.to_thread(self._sync_transcribe, Path(audio_path), language, prompt, max(1.0, eff_timeout))

    def _sync_generate_image(self, prompt: str, size: str, quality: str, timeout: float) -> ImageGenerationResult:
        t0 = time.monotonic()
        payload: Dict[str, Any] = {
            "model": self.image_model,
            "prompt": prompt,
            "size": size,
            "n": 1,
        }
        if quality and self.image_model.startswith("gpt-image"):
            payload["quality"] = quality
        parsed = self._raw_post_json("/images/generations", payload, timeout)
        data_list = parsed.get("data") or []
        if not data_list or not isinstance(data_list[0], dict):
            raise ProviderTemporaryError("OpenAI 图像生成未返回有效 data")
        item = data_list[0]
        if item.get("b64_json"):
            img_bytes = base64.b64decode(item["b64_json"])
            return ImageGenerationResult(
                image_bytes=img_bytes,
                mime_type="image/png",
                provider_id=self.provider_id,
                model=self.image_model,
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
        if item.get("url"):
            img_url = str(item["url"])
            if not img_url.startswith("https://"):
                raise ProviderTemporaryError("图像下载地址非 HTTPS")
            opener = _build_http_opener(self.ssl_ctx, use_system_proxy=self.use_proxy, proxy_url=self.proxy_url)
            req = urllib.request.Request(img_url, headers={"User-Agent": "family-hub/3.1"})
            with opener.open(req, timeout=timeout) as resp:
                img_bytes = resp.read(20 * 1024 * 1024 + 1)
                if len(img_bytes) > 20 * 1024 * 1024:
                    raise ProviderTemporaryError("生成图像超过体积上限")
            return ImageGenerationResult(
                image_bytes=img_bytes,
                mime_type="image/png",
                provider_id=self.provider_id,
                model=self.image_model,
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
        raise ProviderTemporaryError("OpenAI 图像生成响应缺少 b64_json 和 url")

    async def generate_image(
        self,
        prompt: str,
        size: str = "1024x1024",
        quality: str = "low",
        timeout_override: Optional[float] = None,
    ) -> ImageGenerationResult:
        if not self.image_model:
            raise ProviderNotSentError("OpenAI 节点未配置生图模型")
        eff_timeout = min(max(self.timeout, 90.0), timeout_override) if timeout_override else max(self.timeout, 90.0)
        return await asyncio.to_thread(self._sync_generate_image, prompt, size, quality, max(1.0, eff_timeout))


class ClaudeAPIProvider(BaseAIProvider):
    """可选 Anthropic Claude API 供应商（作为 OpenAI 之后的第一顺位远程降级链，支持独立代理与 Tool Use）。"""

    provider_id = "claude_api"
    display_name = "Claude API(备用)"

    def __init__(self, cfg: Dict[str, Any], ssl_ctx: Optional[ssl.SSLContext] = None, use_proxy: bool = False):
        cfg_norm = dict(cfg or {})
        self.enabled = bool(cfg_norm.get("enabled", False))
        self.provider_id = str(cfg_norm.get("id", "claude_api")).strip()
        self.display_name = str(cfg_norm.get("name", "Claude API(备用)")).strip()
        self.base_url = str(cfg_norm.get("base_url", "https://api.anthropic.com/v1")).rstrip("/")
        self.api_key = str(cfg_norm.get("api_key", "")).strip()
        self.text_model = str(cfg_norm.get("text_model", "claude-3-5-sonnet-latest")).strip()
        self.vision_model = str(cfg_norm.get("vision_model", self.text_model)).strip()
        cfg_norm.setdefault("currency", "USD")
        self.price = Price.load(cfg_norm, default_currency="USD")
        self.marginal_cost = float(cfg_norm.get("marginal_cost", 0.35))
        self.timeout = float(cfg_norm.get("timeout_seconds", 45))
        self.ssl_ctx = ssl_ctx or ssl.create_default_context()
        self.use_proxy = bool(cfg_norm.get("use_system_proxy", use_proxy))
        self.proxy_url = str(cfg_norm.get("proxy_url", "")).strip()
        self.capabilities = {"text", "vision", "tools", "low_latency"}

    def is_configured(self) -> bool:
        return (
            self.enabled
            and bool(self.base_url and self.api_key and self.text_model)
            and "填" not in self.api_key
        )

    def config_fingerprint(self) -> str:
        raw = f"claude|{self.enabled}|{self.base_url}|{self.text_model}|{self.api_key}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality in ("audio", "image"):
            return 0.0
        if modality in ("tools", "vision"):
            return 0.94
        return 0.92

    def _post_messages(self, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        try:
            url = f"{self.base_url}/messages"
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                },
                method="POST",
            )
            opener = _build_http_opener(self.ssl_ctx, use_system_proxy=self.use_proxy, proxy_url=self.proxy_url)
        except Exception as exc:
            raise ProviderNotSentError("Claude 请求构造失败，未发出") from exc
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
            error = _classify_http_error(e.code, body)
            if url.startswith("https://") and self.ssl_ctx.check_hostname and self.ssl_ctx.verify_mode == ssl.CERT_REQUIRED:
                error.unbilled_reason = _confirmed_rejection(e.code, body)
            raise error
        except Exception as e:
            raise ProviderTemporaryError(f"Claude 网络调用异常：{e}")

        parsed = json.loads(raw)
        if isinstance(parsed, dict) and parsed.get("usage"):
            receipt(api_usage(parsed))
        return parsed

    @staticmethod
    def _build_user_content_sync(user_prompt: str, image_paths: Optional[List[Path]]) -> Any:
        if not image_paths:
            return user_prompt
        blocks: List[Dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        for p in image_paths:
            mime, b64 = _encode_image_b64_safe(p)
            blocks.append({
                "type": "image",
                "source": {"type": "base64", "media_type": mime, "data": b64},
            })
        return blocks

    async def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: Optional[Dict[str, Any]] = None,
        image_paths: Optional[List[Path]] = None,
        timeout_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        eff_timeout = min(self.timeout, timeout_override) if timeout_override else self.timeout
        model = self.vision_model if image_paths else self.text_model
        schema_txt = f"\n请只输出严格符合此 JSON Schema 的 JSON 对象：\n{json.dumps(schema, ensure_ascii=False)}" if schema else ""
        user_content = await asyncio.to_thread(self._build_user_content_sync, user_prompt, image_paths)
        payload = {
            "model": model,
            "max_tokens": self.price.max_tokens if self.price else 1024,
            "system": system_prompt + schema_txt,
            "messages": [{"role": "user", "content": user_content}],
            "temperature": 0.1,
        }
        parsed = await asyncio.to_thread(self._post_messages, payload, max(1.0, eff_timeout))
        text_parts = [b.get("text", "") for b in (parsed.get("content") or []) if isinstance(b, dict) and b.get("type") == "text"]
        return extract_json_object("\n".join(text_parts))

    async def generate_tools(
        self,
        system_prompt: str,
        user_prompt: str,
        tools: List[Dict[str, Any]],
        image_paths: Optional[List[Path]] = None,
        parallel_tool_calls: bool = True,
        timeout_override: Optional[float] = None,
    ) -> ToolResult:
        eff_timeout = min(self.timeout, timeout_override) if timeout_override else self.timeout
        model = self.vision_model if image_paths else self.text_model
        user_content = await asyncio.to_thread(self._build_user_content_sync, user_prompt, image_paths)
        anthropic_tools = []
        for t in tools:
            fn = t.get("function") if t.get("type") == "function" else t
            if isinstance(fn, dict) and fn.get("name"):
                anthropic_tools.append({
                    "name": fn["name"],
                    "description": fn.get("description", ""),
                    "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
                })
        payload = {
            "model": model,
            "max_tokens": self.price.max_tokens if self.price else 1024,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_content}],
            "tools": anthropic_tools,
            "temperature": 0.1,
        }
        t0 = time.monotonic()
        parsed = await asyncio.to_thread(self._post_messages, payload, max(1.0, eff_timeout))
        calls: List[ToolCall] = []
        texts: List[str] = []
        for b in parsed.get("content") or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                calls.append(ToolCall(
                    id=str(b.get("id") or uuid.uuid4().hex[:8]),
                    name=str(b.get("name") or ""),
                    arguments=dict(b.get("input") or {}),
                ))
            elif b.get("type") == "text":
                texts.append(str(b.get("text") or ""))
        return ToolResult(
            tool_calls=calls,
            text="\n".join(texts),
            provider_id=self.provider_id,
            model=str(parsed.get("model") or model),
            latency_ms=(time.monotonic() - t0) * 1000.0,
        )
