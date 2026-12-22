from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import re
import shutil
import signal
import ssl
import tempfile
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .usage import Price, Tokens, api_usage, codex_usage, gemini_usage, receipt
from .types import (
    ProviderAuthError,
    ProviderNotSentError,
    ProviderQuotaExhaustedError,
    ProviderRateLimitError,
    ProviderTemporaryError,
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
    # 只运行刚核验过的字节，避免核验后原路径被替换。具体契约见 CLI_WRAPPER.md。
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
    r"(\b402\b|insufficient[-_ ]?balance|payment required|billing hard limit)",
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
    if code == 402 or "insufficient_balance" in low or "insufficient balance" in low:
        return ProviderQuotaExhaustedError(f"API 余额耗尽 (HTTP {code}): {body_text[:200]}")
    if code == 429 or "rate_limit" in low:
        return ProviderRateLimitError(f"API 触发速率限制 (HTTP {code}): {body_text[:200]}")
    if code in (401, 403):
        return ProviderAuthError(f"API 密钥鉴权失败 (HTTP {code}): {body_text[:200]}")
    return ProviderTemporaryError(f"API 请求异常 (HTTP {code}): {body_text[:200]}")


def _confirmed_rejection(status: int, raw: str) -> str:
    """只解释供应商错误信封里的拒绝码和计费元数据，不依据错误文案推断。"""
    expected = {
        401: ("invalid_api_key", "authentication_error", "unauthorized"),
        402: ("insufficient_balance", "payment_required"),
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
    if not isinstance(error, dict) or (error.get("code") or error.get("type")) not in expected[status]:
        return ""
    if "billed" in envelope and envelope["billed"] is not False:
        return ""
    if envelope.get("usage") is not None:
        # 确实有完整的零用量回报时才允许把 Token 记为 0。
        tokens = api_usage(envelope)
        if tokens.state == "complete" and tokens.total == 0:
            receipt(tokens)
        return ""
    return f"http_{status}" if envelope.get("billed") is False else ""


async def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    """终止并彻底回收整个子进程组（包含 Node 启动器派生的孙进程），防止后台残留孤儿进程。"""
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
    """在独立进程会话中运行 CLI，支持超时与协程取消时的进程组完整清理回收。"""
    # 不继承宿主账号的 PATH、登录目录、代理或其他应用凭证。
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
    """兼容 Python 3.9：延迟在当前正在运行的事件循环内实例化 Semaphore，防止跨 loop 抛错。"""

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
        """生成不含明文密钥的 16 位配置指纹，用于配置变更/充值后自动解除旧熔断。"""
        return hashlib.sha256(self.provider_id.encode("utf-8")).hexdigest()[:16]

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality == "vision" and "vision" not in self.capabilities:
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _loopback(endpoint: str) -> bool:
    try:
        u = urlsplit(endpoint)
        return (u.scheme in ("http", "https") and not u.username and not u.password
                and not u.query and not u.fragment
                and (u.hostname == "localhost" or ipaddress.ip_address(u.hostname or "").is_loopback))
    except ValueError:
        return False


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
        self.capabilities = set(type(self).capabilities)
        if cfg.get("vision", "vl" in self.model.lower()) is True:
            self.capabilities.add("vision")

    def is_configured(self) -> bool:
        return (self.enabled and _loopback(self.endpoint)
                and bool(re.fullmatch(r"[A-Za-z0-9_.:/-]+", self.model))
                and "cloud" not in self.model.lower())

    def config_fingerprint(self) -> str:
        raw = f"ollama|{self.enabled}|{self.endpoint}|{self.model}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality == "vision":
            return 1.0 if "vision" in self.capabilities else 0.0
        if complexity == "low":
            return 1.00
        if complexity == "medium":
            return 0.58
        return 0.12

    def _sync_call(self, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
            raise _classify_http_error(e.code, body)
        except Exception as e:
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
        if image_paths:
            if len(image_paths) > 12 or sum(p.stat().st_size for p in image_paths) > 32 * 1024 * 1024:
                raise ProviderTemporaryError("图片或视频帧超出本地处理上限")
            payload["messages"][1]["images"] = await asyncio.to_thread(
                lambda: [base64.b64encode(p.read_bytes()).decode("ascii") for p in image_paths])
        return await asyncio.to_thread(self._sync_call, payload, max(1.0, eff_timeout))


class CodexCLIProvider(BaseAIProvider, _LoopBoundSemaphoreMixin):
    """包月订阅节点：Codex CLI（原生支持 stdin 输入、-i 多模态图片、--output-schema Strict JSON 约束）。"""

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
                    "exec",
                    "-",
                    "-s",
                    "read-only",
                    "--ephemeral",
                    "--json",
                    "--skip-git-repo-check",
                    "--color",
                    "never",
                    "-o",
                    str(out_file),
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
                    args=args,
                    stdin_bytes=full_prompt.encode("utf-8"),
                    timeout=eff_timeout,
                    cwd=tmp_p,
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
    """包月订阅节点：Gemini CLI（隔离无空格图片沙箱工作目录，擅长多模态识图与常规复杂推理）。"""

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
                    args=args,
                    stdin_bytes=full_prompt.encode("utf-8"),
                    timeout=eff_timeout,
                    cwd=tmp_p,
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
    """按量余额 API 节点（如 DeepSeek API ¥7 现金池：严格置于现金兜底层级，仅在免费/包月层全部不可用时激活）。"""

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

    def config_fingerprint(self) -> str:
        raw = f"api|{self.enabled}|{self.base_url}|{self.text_model}|{self.vision_model}|{self.api_key}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def capability_fit(self, modality: str, complexity: str) -> float:
        if modality == "vision":
            return 0.88 if self.vision_model else 0.0
        if complexity == "high":
            return 0.88
        if complexity == "medium":
            return 0.90
        return 0.85

    def _sync_call(self, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        try:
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
                urllib.request.build_opener(https, _NoRedirect())
                if self.use_proxy
                else urllib.request.build_opener(urllib.request.ProxyHandler({}), https, _NoRedirect())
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
        receipt(api_usage(parsed))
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
        timeout_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        if image_paths and not self.vision_model:
            raise ProviderNotSentError("当前 API 节点未配置视觉模型")

        eff_timeout = min(self.timeout, timeout_override) if timeout_override else self.timeout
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
        if self.price is not None:
            payload["max_tokens"] = self.price.max_tokens
        return await asyncio.to_thread(self._sync_call, payload, max(1.0, eff_timeout))
