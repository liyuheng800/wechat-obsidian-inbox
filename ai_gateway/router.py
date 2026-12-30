from __future__ import annotations

import asyncio
import json
import logging
import math
import ssl
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.observability import GLOBAL_METRICS, emit_obs_event
from storage.db import Database

from .planning import proposal
from .usage import UsageLedger, capture_usage, current_request
from .providers import (
    BaseAIProvider,
    ClaudeAPIProvider,
    CodexCLIProvider,
    GeminiCLIProvider,
    LocalOllamaProvider,
    OpenAIAPIProvider,
    OpenAICompatibleAPIProvider,
)
from .types import (
    AIResult,
    AudioTranscriptionResult,
    ImageGenerationResult,
    ProviderAuthError,
    ProviderError,
    ProviderNotSentError,
    ProviderQuotaExhaustedError,
    ProviderRateLimitError,
    TaskProfile,
    ToolResult,
    validate_against_schema,
)

log = logging.getLogger("kb-bot")

CASH_COST_TIER_THRESHOLD = 0.25
MAX_ATTEMPTS = 4


class AdaptiveAIRouter:
    """
    V3.1 多模型成本与能力感知的自适应智能 AI 路由引擎：
    1. 支持多远程供应商注册表（openai_api / claude_api / deepseek_api）+ 本地 local_ollama（离线/超额/隐私兜底）
    2. 原生支持 Parallel Tool Calling (`execute_tools`)、Vision、Audio (`transcribe_audio`) 与 Image (`generate_image`)
    3. 双币种额度桶（USD $90 硬顶/$75 预警 + CNY 预算），HTTP 401/402 预留即时释放，修复 local_ollama 过度冷却
    4. 隐私硬防线：`privacy == "strict_local"` 永远禁止任何远程节点
    """

    def __init__(
        self,
        db: Database,
        ai_cfg: Optional[Dict[str, Any]] = None,
        providers: Optional[Sequence[BaseAIProvider]] = None,
        ssl_ctx: Optional[ssl.SSLContext] = None,
        use_proxy: bool = False,
        alert_callback: Optional[Callable[[str, str], Any]] = None,
    ):
        self.db = db
        self.cfg = ai_cfg or {}
        self.alert_callback = alert_callback
        if providers is not None:
            self.providers: List[BaseAIProvider] = list(providers)
        else:
            self.providers = self._build_default_providers(self.cfg, ssl_ctx, use_proxy)
        self.policy = dict(self.cfg.get("policy") or {})
        self.usage = UsageLedger(db, self.policy)
        self._sync_health_rows_with_config()

    @staticmethod
    def _build_default_providers(
        cfg: Dict[str, Any],
        ssl_ctx: Optional[ssl.SSLContext],
        use_proxy: bool,
    ) -> List[BaseAIProvider]:
        local_cfg = dict(cfg.get("local_ollama") or {})
        if "local_slm_enabled" in cfg and "enabled" not in local_cfg:
            local_cfg["enabled"] = cfg["local_slm_enabled"]
        if "local_slm_endpoint" in cfg and "endpoint" not in local_cfg:
            local_cfg["endpoint"] = cfg["local_slm_endpoint"]
        if "local_slm_model" in cfg and "model" not in local_cfg:
            local_cfg["model"] = cfg["local_slm_model"]

        openai_cfg = dict(cfg.get("openai_api") or {})
        claude_cfg = dict(cfg.get("claude_api") or {})
        codex_cfg = dict(cfg.get("codex_cli") or {})
        gemini_cfg = dict(cfg.get("gemini_cli") or {})
        api_cfg = dict(cfg.get("deepseek_api") or cfg.get("api") or {})

        items: List[BaseAIProvider] = []
        if openai_cfg:
            items.append(OpenAIAPIProvider(openai_cfg, ssl_ctx=ssl_ctx, use_proxy=use_proxy))
        if claude_cfg:
            items.append(ClaudeAPIProvider(claude_cfg, ssl_ctx=ssl_ctx, use_proxy=use_proxy))
        items.extend([
            LocalOllamaProvider(local_cfg),
            GeminiCLIProvider(gemini_cfg),
            CodexCLIProvider(codex_cfg),
            OpenAICompatibleAPIProvider(api_cfg, ssl_ctx=ssl_ctx, use_proxy=use_proxy),
        ])
        return items

    def _sync_health_rows_with_config(self) -> None:
        now = self.db.now_iso()
        with self.db.tx() as conn:
            for p in self.providers:
                fp = p.config_fingerprint()
                row = conn.execute(
                    "SELECT config_hash, status FROM ai_provider_health WHERE provider_id = ?",
                    (p.provider_id,),
                ).fetchone()
                if not row:
                    conn.execute(
                        """INSERT INTO ai_provider_health(
                           provider_id, status, fail_count, success_count, total_calls,
                           avg_latency_ms, cooldown_until, config_hash, state_epoch, updated_at)
                           VALUES (?, 'healthy', 0, 0, 0, 800.0, 0.0, ?, 0, ?)""",
                        (p.provider_id, fp, now),
                    )
                elif row["config_hash"] != fp:
                    conn.execute(
                        """UPDATE ai_provider_health
                           SET status = 'healthy', fail_count = 0, cooldown_until = 0.0,
                               config_hash = ?, state_epoch = state_epoch + 1, last_error = '', updated_at = ?
                           WHERE provider_id = ?""",
                        (fp, now, p.provider_id),
                    )

    def _load_health_map(self) -> Dict[str, Dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM ai_provider_health").fetchall()
        return {r["provider_id"]: dict(r) for r in rows}

    def reset_provider_health(self, provider_id: Optional[str] = None) -> None:
        now = self.db.now_iso()
        with self.db.tx() as conn:
            if provider_id:
                conn.execute(
                    """UPDATE ai_provider_health
                       SET status = 'healthy', fail_count = 0, success_count = 0, total_calls = 0,
                           cooldown_until = 0.0, state_epoch = state_epoch + 1, last_error = '', updated_at = ?
                       WHERE provider_id = ?""",
                    (now, provider_id),
                )
            else:
                conn.execute(
                    """UPDATE ai_provider_health
                       SET status = 'healthy', fail_count = 0, success_count = 0, total_calls = 0,
                           cooldown_until = 0.0, state_epoch = state_epoch + 1, last_error = '', updated_at = ?
                       WHERE provider_id = ?""",
                    (now, provider_id),
                ) if provider_id else conn.execute(
                    """UPDATE ai_provider_health
                       SET status = 'healthy', fail_count = 0, success_count = 0, total_calls = 0,
                           cooldown_until = 0.0, state_epoch = state_epoch + 1, last_error = '', updated_at = ?""",
                    (now,),
                )

    @staticmethod
    def _is_node_usable_now(h: Dict[str, Any], now_ts: float) -> bool:
        if h.get("status") == "exhausted":
            return False
        if float(h.get("cooldown_until") or 0.0) > now_ts:
            return False
        return True

    @staticmethod
    def _channel(provider: BaseAIProvider) -> str:
        if isinstance(provider, LocalOllamaProvider):
            return "local"
        if isinstance(provider, (CodexCLIProvider, GeminiCLIProvider)):
            return "cli"
        if isinstance(provider, (OpenAIAPIProvider, ClaudeAPIProvider, OpenAICompatibleAPIProvider)):
            return "api"
        return "unknown"

    def _remote_api_allowed(self, p: BaseAIProvider) -> bool:
        if self.policy.get("allow_api") is not True:
            return False
        price = getattr(p, "price", None)
        base_url = getattr(p, "base_url", "")
        if price is None or not base_url:
            return False
        # 允许生产 https:// 以及测试期显式回环 Mock HTTP Server (127.0.0.1/localhost)
        is_safe_url = base_url.startswith("https://") or (
            self.policy.get("allow_loopback_api_for_test") is True
            and (base_url.startswith("http://127.0.0.1") or base_url.startswith("http://localhost"))
        )
        if not is_safe_url:
            return False
        monthly_lim, call_lim = self.usage.limits_for(price.currency)
        return monthly_lim > 0 and call_lim > 0

    def _permitted(self, p: BaseAIProvider, task: TaskProfile, planning: bool, *, remote_direct: bool = False) -> bool:
        channel = self._channel(p)
        if channel == "local":
            return True
        if task.privacy == "strict_local":
            return False
        allow_remote = planning or (remote_direct and self.policy.get("allow_remote_intent") is True)
        if not allow_remote:
            return False
        if channel == "cli":
            return (self.policy.get("allow_cli") is True and p.isolated_subscription
                    and not getattr(p, "extra_args", None))
        if channel == "api":
            return self._remote_api_allowed(p)
        return False

    def score_candidates(
        self,
        task: TaskProfile,
        *,
        planning: bool = False,
        remote_direct: bool = False,
        prefer_remote_first: bool = False,
    ) -> List[Tuple[int, float, BaseAIProvider]]:
        health_map = self._load_health_map()
        now_ts = time.time()
        scored: List[Tuple[int, float, BaseAIProvider]] = []

        for p in self.providers:
            if not p.is_configured():
                continue
            if not self._permitted(p, task, planning, remote_direct=remote_direct):
                continue
            cap_fit = p.capability_fit(task.modality, task.complexity)
            if cap_fit <= 0.0:
                continue

            h = health_map.get(p.provider_id) or {}
            if not self._is_node_usable_now(h, now_ts):
                continue

            total = int(h.get("total_calls") or 0)
            succ = int(h.get("success_count") or 0)
            recent_health = (succ / total) if total >= 3 else 0.95
            avg_lat_ms = float(h.get("avg_latency_ms") or 1200.0)
            sla_ms = 4500.0 if task.latency_sla == "interactive" else 30000.0
            lat_penalty = min(1.0, avg_lat_ms / sla_ms)

            channel = self._channel(p)
            if prefer_remote_first and remote_direct:
                # Layer 1 主力顺序：openai_api (0) -> claude_api (1) -> deepseek_api (2) -> local (3)
                rank_map = {"openai_api": 0, "claude_api": 1, "deepseek_api": 2}
                cost_tier = rank_map.get(p.provider_id, 3 if channel == "local" else 2)
            else:
                cost_tier = int(channel == "api" or p.marginal_cost >= CASH_COST_TIER_THRESHOLD)

            score = (
                40.0 * cap_fit
                - 30.0 * p.marginal_cost
                - 15.0 * lat_penalty
                + 15.0 * recent_health
            )
            scored.append((cost_tier, score, p))

        scored.sort(key=lambda x: (x[0], -x[1]))
        return scored

    def _check_provider_ready_epoch(self, provider_id: str) -> Optional[int]:
        now_ts = time.time()
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT status, cooldown_until, state_epoch FROM ai_provider_health WHERE provider_id = ?",
                (provider_id,),
            ).fetchone()
        if not row:
            return 0
        if not self._is_node_usable_now(dict(row), now_ts):
            return None
        return int(row["state_epoch"] or 0)

    def _record_success(self, provider_id: str, latency_ms: float, start_epoch: int) -> None:
        now = self.db.now_iso()
        now_ts = time.time()
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT avg_latency_ms, state_epoch, status, cooldown_until FROM ai_provider_health WHERE provider_id = ?",
                (provider_id,),
            ).fetchone()
            old_lat = float(row["avg_latency_ms"]) if row else latency_ms
            new_lat = 0.7 * old_lat + 0.3 * latency_ms
            if row and int(row["state_epoch"] or 0) == start_epoch and row["status"] != "exhausted" and float(row["cooldown_until"] or 0.0) <= now_ts:
                conn.execute(
                    """UPDATE ai_provider_health
                       SET status = 'healthy', fail_count = 0, success_count = success_count + 1,
                           total_calls = total_calls + 1, avg_latency_ms = ?, cooldown_until = 0.0, updated_at = ?
                       WHERE provider_id = ? AND state_epoch = ?""",
                    (new_lat, now, provider_id, start_epoch),
                )
            else:
                conn.execute(
                    """UPDATE ai_provider_health
                       SET success_count = success_count + 1, total_calls = total_calls + 1,
                           avg_latency_ms = ?, updated_at = ?
                       WHERE provider_id = ?""",
                    (new_lat, now, provider_id),
                )

    async def _record_failure(self, provider: BaseAIProvider, err: Exception) -> None:
        now_ts = time.time()
        now_iso = self.db.now_iso()
        err_msg = self._error_code(err)
        alert_payload: Optional[Tuple[str, str]] = None

        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT fail_count FROM ai_provider_health WHERE provider_id = ?",
                (provider.provider_id,),
            ).fetchone()
            fails = (int(row["fail_count"]) if row else 0) + 1

            if isinstance(err, ProviderQuotaExhaustedError):
                new_status = "exhausted"
                cooldown_until = 0.0
                log.warning("AI 节点 %s 余额已耗尽，已自动熔断保护：%s", provider.provider_id, err_msg)
            elif isinstance(err, ProviderRateLimitError):
                new_status = "cooldown_429"
                mins = min(60, 15 * (2 ** min(fails - 1, 2)))
                cooldown_until = now_ts + mins * 60
                log.warning("AI 节点 %s 触发配额限流，自动冷却 %d 分钟", provider.provider_id, mins)
            elif isinstance(err, ProviderAuthError):
                new_status = "auth_error"
                cooldown_until = now_ts + 6 * 3600
                log.error("AI 节点 %s 鉴权/登录失效，冷却 6 小时：%s", provider.provider_id, err_msg)
                if self.alert_callback:
                    alert_payload = (
                        f"⚠️ 知识库 AI 节点需要重新认证：{provider.display_name}",
                        f"节点 {provider.provider_id} 报错：\n{err_msg}\n\n将按授权范围选择可用节点，请核对任务结果。",
                    )
            else:
                new_status = "degraded" if fails >= 3 else "healthy"
                # 修复 local_ollama 过度冷却：单次冷启动超时/非 JSON 不再直接停摆 3 分钟，连续 >=3 次才短冷却 45 秒
                if provider.provider_id == "local_ollama":
                    cooldown_until = (now_ts + 45) if fails >= 3 else 0.0
                else:
                    cooldown_until = (now_ts + 180) if fails >= 3 else 0.0

            conn.execute(
                """UPDATE ai_provider_health
                   SET status = ?, fail_count = ?, total_calls = total_calls + 1,
                       cooldown_until = ?, state_epoch = state_epoch + 1, last_error = ?, updated_at = ?
                   WHERE provider_id = ?""",
                (new_status, fails, cooldown_until, err_msg, now_iso, provider.provider_id),
            )

        if alert_payload and self.alert_callback:
            try:
                await asyncio.to_thread(self.alert_callback, alert_payload[0], alert_payload[1])
            except Exception:
                log.warning("发送 AI 鉴权告警失败")

    @staticmethod
    def _error_code(err):
        if isinstance(err, ProviderQuotaExhaustedError):
            return "quota_exhausted"
        if isinstance(err, ProviderRateLimitError):
            return "rate_limit"
        if isinstance(err, ProviderAuthError):
            return "auth_error"
        if isinstance(err, asyncio.TimeoutError):
            return "timeout"
        return "provider_error"

    def _log_call(self, ref, task, provider, escalated, latency, status, code, unbilled=""):
        GLOBAL_METRICS.inc("family_hub_ai_calls_total", provider=provider.provider_id, status=status)
        if status == "ok":
            GLOBAL_METRICS.observe_latency(f"ai_{provider.provider_id}", latency)
        emit_obs_event(
            "ai.call",
            level="INFO" if status == "ok" else "WARNING",
            task=task.task_name,
            modality=task.modality,
            provider=provider.provider_id,
            status=status,
            code=code,
            latency_ms=round(latency, 1),
            escalated=",".join(escalated),
        )
        with self.db.tx() as conn:
            self.usage.finish(conn, ref, status, latency, unbilled)
            conn.execute(
                """INSERT INTO ai_call_logs(
                   created_at, task_name, modality, complexity, chosen_provider,
                   escalated_from, latency_ms, status, detail)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (self.db.now_iso(), task.task_name, task.modality, task.complexity,
                 provider.provider_id, ",".join(escalated), round(latency, 1), status, code),
            )

    @staticmethod
    def _validate(task, data):
        if not isinstance(data, dict):
            return "schema_fail", 0.0
        try:
            if validate_against_schema(data, task.json_schema):
                return "schema_fail", 0.0
            conf = data.get("confidence", 1.0)
            if (type(conf) not in (int, float) or not 0 <= conf <= 1 or not math.isfinite(conf)):
                return "invalid_conf", 0.0
            if conf < task.confidence_threshold:
                return "low_confidence", conf
            if task.domain_validator and task.domain_validator(data):
                return "invariant_fail", conf
        except Exception:
            return "invariant_fail", 0.0
        return "ok", conf

    async def execute(
        self,
        task: TaskProfile,
        system_prompt: str,
        user_prompt: str,
        image_paths: Optional[List[Path]] = None,
        *,
        allow_remote: bool = False,
    ) -> AIResult:
        """通用结构化 JSON 推理入口。隐私 strict_local 永远仅走本地；常规任务按 policy 决定是否直连远程。"""
        remote_direct = bool(allow_remote and self.policy.get("allow_remote_intent") is True and task.privacy != "strict_local")
        return await self._dispatch(
            task, system_prompt, user_prompt, image_paths,
            planning=False, remote_direct=remote_direct, prefer_remote_first=remote_direct,
        )

    async def plan_candidates(self, kind: str, *, ingredients=(), servings=1,
                              subject="", minutes=20) -> AIResult:
        try:
            task, system, prompt = proposal(kind, ingredients, servings, subject, minutes)
        except ValueError:
            self.usage.decision(current_request(), "planning", "", "invalid_fields")
            raise
        return await self._dispatch(task, system, prompt, None, planning=True)

    async def execute_tools(
        self,
        task: TaskProfile,
        system_prompt: str,
        user_prompt: str,
        tools: List[Dict[str, Any]],
        image_paths: Optional[List[Path]] = None,
        parallel_tool_calls: bool = True,
    ) -> ToolResult:
        """Layer 1 主力 Parallel Tool Calling 统一入口，支持自动降级链（openai_api -> claude_api -> deepseek_api）。"""
        if task.privacy == "strict_local":
            raise RuntimeError("strict_local 隐私任务禁止外发至远程 Tool Calling 模型")
        request_id, task_id = current_request(), uuid.uuid4().hex
        tool_task = TaskProfile(
            task_name=task.task_name,
            modality="tools",
            complexity=task.complexity,
            latency_sla=task.latency_sla,
            privacy=task.privacy,
            total_timeout_seconds=task.total_timeout_seconds,
        )
        candidates = self.score_candidates(
            tool_task, planning=False, remote_direct=True, prefer_remote_first=True
        )
        if not candidates:
            self.usage.decision(request_id, task.task_name, "", "no_tool_candidate")
            raise RuntimeError("当前没有可用的支持 Tool Calling 的已授权 AI 节点")

        est_tokens = max(256, int((len(system_prompt) + len(user_prompt) + len(json.dumps(tools, ensure_ascii=False))) * 0.6))
        if image_paths:
            est_tokens += 1200 * len(image_paths)
        deadline = time.monotonic() + max(5.0, float(task.total_timeout_seconds or 45.0))
        escalated: List[str] = []
        last = "no_candidate"

        for _, _, provider in candidates:
            channel = self._channel(provider)
            start_epoch = self._check_provider_ready_epoch(provider.provider_id)
            if start_epoch is None:
                continue
            price = getattr(provider, "price", None) if channel == "api" else None
            model = (getattr(provider, "vision_model", "") if image_paths else "") or getattr(provider, "text_model", "") or getattr(provider, "model", "")
            ref = self.usage.start(
                request_id, task_id, task.task_name, len(escalated) + 1,
                provider.provider_id, channel, model, price,
                estimated_input_tokens=est_tokens,
            )
            if ref is None:
                last = "budget_block"
                self.usage.decision(request_id, task.task_name, provider.provider_id, last)
                continue
            start = time.monotonic()
            status = code = "cancelled"
            unbilled = ""

            def on_receipt(tokens, ref=ref, price=price):
                self.usage.save_receipt(ref, tokens, price)

            try:
                remaining = deadline - start
                if remaining <= 0.5:
                    raise ProviderNotSentError("发送前已到截止时间")
                with capture_usage(on_receipt):
                    res = await asyncio.wait_for(
                        provider.generate_tools(
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            tools=tools,
                            image_paths=image_paths,
                            parallel_tool_calls=parallel_tool_calls,
                            timeout_override=remaining,
                        ),
                        timeout=remaining,
                    )
                status = code = "ok"
            except Exception as exc:
                if channel == "api" and isinstance(exc, ProviderError):
                    unbilled = exc.unbilled_reason
                code = self._error_code(exc)
                status = "error"
                await self._record_failure(provider, exc)
                res = None
            finally:
                latency = (time.monotonic() - start) * 1000.0
                self._log_call(ref, tool_task, provider, escalated, latency, status, code, unbilled)
            if status == "ok" and res is not None:
                self._record_success(provider.provider_id, latency, start_epoch)
                res.escalated_from = list(escalated)
                return res
            escalated.append(f"{provider.provider_id}({code})")
            last = code

        raise RuntimeError(f"Tool Calling 全部候选节点均未完成（{last}）")

    async def transcribe_audio(
        self,
        audio_path: Path,
        language: str = "zh",
        prompt: str = "",
        timeout_seconds: float = 60.0,
    ) -> AudioTranscriptionResult:
        """调用支持音频转写的远程供应商（OpenAI gpt-4o-mini-transcribe）。"""
        request_id, task_id = current_request(), uuid.uuid4().hex
        task = TaskProfile(task_name="audio_transcribe", modality="audio", total_timeout_seconds=timeout_seconds)
        candidates = self.score_candidates(task, remote_direct=True, prefer_remote_first=True)
        for _, _, provider in candidates:
            if not hasattr(provider, "transcribe_audio"):
                continue
            start_epoch = self._check_provider_ready_epoch(provider.provider_id)
            if start_epoch is None:
                continue
            price = getattr(provider, "price", None)
            fixed_res = max(3000, price.audio_per_min_micro if price else 3000)
            model = getattr(provider, "audio_model", "gpt-4o-mini-transcribe")
            ref = self.usage.start(
                request_id, task_id, task.task_name, 1,
                provider.provider_id, "api", model, price,
                fixed_reserve_micro=fixed_res,
            )
            if ref is None:
                self.usage.decision(request_id, task.task_name, provider.provider_id, "budget_block")
                continue
            t0 = time.monotonic()
            status = code = "ok"
            unbilled = ""

            def on_receipt(tokens, ref=ref, price=price):
                self.usage.save_receipt(ref, tokens, price)

            try:
                with capture_usage(on_receipt):
                    res = await provider.transcribe_audio(audio_path, language=language, prompt=prompt, timeout_override=timeout_seconds)
                mins = max(0.1, (res.duration_seconds or 15.0) / 60.0)
                if price:
                    self.usage.save_fixed_receipt(ref, int(round(mins * (price.audio_per_min_micro or 3000))), model)
                self._record_success(provider.provider_id, (time.monotonic() - t0) * 1000.0, start_epoch)
                self._log_call(ref, task, provider, [], (time.monotonic() - t0) * 1000.0, "ok", "ok")
                return res
            except Exception as exc:
                if isinstance(exc, ProviderError):
                    unbilled = exc.unbilled_reason
                code = self._error_code(exc)
                await self._record_failure(provider, exc)
                self._log_call(ref, task, provider, [], (time.monotonic() - t0) * 1000.0, "error", code, unbilled)
        raise RuntimeError("当前无可用的远程语音转写节点")

    async def generate_image(
        self,
        prompt: str,
        size: str = "1024x1024",
        quality: str = "low",
        timeout_seconds: float = 90.0,
        task_name: str = "recipe_step_image",
    ) -> ImageGenerationResult:
        """调用支持图像生成的远程供应商（OpenAI gpt-image-2），并自动按美元桶扣减。"""
        request_id, task_id = current_request(), uuid.uuid4().hex
        task = TaskProfile(task_name=task_name, modality="image", total_timeout_seconds=timeout_seconds)
        candidates = self.score_candidates(task, remote_direct=True, prefer_remote_first=True)
        for _, _, provider in candidates:
            if not hasattr(provider, "generate_image"):
                continue
            start_epoch = self._check_provider_ready_epoch(provider.provider_id)
            if start_epoch is None:
                continue
            price = getattr(provider, "price", None)
            img_micro = (price.image_cost_micro if price and price.image_cost_micro else 20000)
            model = getattr(provider, "image_model", "gpt-image-2")
            ref = self.usage.start(
                request_id, task_id, task.task_name, 1,
                provider.provider_id, "api", model, price,
                fixed_reserve_micro=img_micro,
            )
            if ref is None:
                self.usage.decision(request_id, task.task_name, provider.provider_id, "budget_block")
                continue
            t0 = time.monotonic()
            unbilled = ""
            try:
                res = await provider.generate_image(prompt, size=size, quality=quality, timeout_override=timeout_seconds)
                self.usage.save_fixed_receipt(ref, img_micro, model)
                self._record_success(provider.provider_id, (time.monotonic() - t0) * 1000.0, start_epoch)
                self._log_call(ref, task, provider, [], (time.monotonic() - t0) * 1000.0, "ok", "ok")
                return res
            except Exception as exc:
                if isinstance(exc, ProviderError):
                    unbilled = exc.unbilled_reason
                code = self._error_code(exc)
                await self._record_failure(provider, exc)
                self._log_call(ref, task, provider, [], (time.monotonic() - t0) * 1000.0, "error", code, unbilled)
        raise RuntimeError("当前无可用的图像生成节点或美元预算已达上限")

    async def _dispatch(self, task, system, prompt, images, *, planning, remote_direct=False, prefer_remote_first=False):
        request_id, task_id = current_request(), uuid.uuid4().hex
        candidates = self.score_candidates(
            task, planning=planning, remote_direct=remote_direct, prefer_remote_first=prefer_remote_first
        )
        if planning:
            for p in self.providers:
                if p.is_configured() and not self._permitted(p, task, planning):
                    self.usage.decision(request_id, task.task_name, p.provider_id, "policy_block")
        if not candidates:
            self.usage.decision(request_id, task.task_name, "", "no_candidate")
            raise RuntimeError("当前没有可用且已授权的 AI 节点，请检查本地模型或 /AI状态。")
        deadline = time.monotonic() + max(1.0, float(task.total_timeout_seconds or 240))
        escalated = []
        attempted = set()
        api_attempted = False
        last = "no_candidate"
        # 仅在 remote_direct（Layer 1）按实际 prompt 估算预留，planning 保持向后兼容整窗预留契约
        est_input = max(256, int((len(system) + len(prompt)) * 0.6)) if remote_direct else None
        if est_input and images:
            est_input += 1200 * len(images)

        for index, (_, _, provider) in enumerate(candidates):
            if len(attempted) >= MAX_ATTEMPTS:
                break
            channel = self._channel(provider)
            if provider.provider_id in attempted or (channel == "api" and api_attempted and not remote_direct):
                continue
            remaining = deadline - time.monotonic()
            if remaining < 0.5:
                last = "timeout"
                break
            start_epoch = self._check_provider_ready_epoch(provider.provider_id)
            if start_epoch is None or not self._permitted(provider, task, planning, remote_direct=remote_direct):
                continue

            price = getattr(provider, "price", None) if channel == "api" else None
            model = getattr(provider, "model", "") or (
                getattr(provider, "vision_model", "") if images else getattr(provider, "text_model", "")
            )
            ref = self.usage.start(
                request_id, task_id, task.task_name, len(escalated) + 1,
                provider.provider_id, channel, model, price,
                estimated_input_tokens=est_input,
            )
            if ref is None:
                last = "budget_block"
                self.usage.decision(request_id, task.task_name, provider.provider_id, last)
                continue
            attempted.add(provider.provider_id)
            if channel == "api":
                api_attempted = True
            start = time.monotonic()
            status = code = "cancelled"
            unbilled = ""

            def on_receipt(tokens, ref=ref, price=price):
                self.usage.save_receipt(ref, tokens, price)

            try:
                remaining = deadline - start
                if remaining <= 0:
                    raise ProviderNotSentError("发送前已到截止时间")
                slots = min(MAX_ATTEMPTS - len(escalated), len(candidates) - index)
                window = remaining if channel == "api" else remaining / max(1, slots)
                with capture_usage(on_receipt):
                    data = await asyncio.wait_for(provider.generate_json(
                        system_prompt=system, user_prompt=prompt, schema=task.json_schema,
                        image_paths=images, timeout_override=window), timeout=window)
                status, conf = self._validate(task, data)
                code = status
            except Exception as exc:
                if channel == "api" and isinstance(exc, ProviderError):
                    unbilled = exc.unbilled_reason
                code = self._error_code(exc)
                status = "error"
                await self._record_failure(provider, exc)
            finally:
                latency = (time.monotonic() - start) * 1000
                self._log_call(ref, task, provider, escalated, latency, status, code, unbilled)
            if status != "error":
                self._record_success(provider.provider_id, latency, start_epoch)
            if status == "ok":
                return AIResult(data=data, provider_id=provider.provider_id, latency_ms=latency,
                                escalated_from=escalated, confidence=conf)
            escalated.append(f"{provider.provider_id}({code})")
            last = code
        raise RuntimeError(f"本次模型任务未完成（{last}），请检查 /AI状态。")

    def format_usage_report(self, days=1):
        return self.usage.report(days)

    def get_abnormal_alerts_for_report(self) -> List[str]:
        health_map = self._load_health_map()
        now_ts = time.time()
        notes: List[str] = []
        warning = self.usage.budget_warning()
        if warning:
            notes.append(warning)
        for p in self.providers:
            if not p.is_configured():
                continue
            h = health_map.get(p.provider_id) or {}
            st = h.get("status", "healthy")
            cd = float(h.get("cooldown_until") or 0.0)
            if st == "exhausted":
                notes.append(f"🛑 AI 节点 {p.display_name} 余额已耗尽自动熔断保护（充值或更新配置后自动恢复）")
            elif st == "auth_error" and cd > now_ts:
                notes.append(f"⚠️ AI 节点 {p.display_name} 登录态或密钥失效")
        return notes

    def has_remote_provider(self, modality: str = "text") -> bool:
        """判断当前是否存在已配置、已授权且处于可用状态的远程 AI 节点（非本地 Ollama）。"""
        if self.policy.get("allow_api") is not True and self.policy.get("allow_cli") is not True:
            return False
        health_map = self._load_health_map()
        now_ts = time.time()
        probe = TaskProfile(task_name="probe", modality=modality, privacy="standard")
        for p in self.providers:
            if self._channel(p) == "local":
                continue
            if not p.is_configured():
                continue
            if not self._permitted(p, probe, planning=False, remote_direct=True):
                continue
            if p.capability_fit(modality, "medium") <= 0.0:
                continue
            h = health_map.get(p.provider_id) or {}
            if self._is_node_usable_now(h, now_ts):
                return True
        return False

    def runtime_mode_summary(self) -> Dict[str, Any]:
        """返回供内网监控大盘与管理端直显的脱敏 AI 运行模式、开关状态与月度预算进度。"""
        health_map = self._load_health_map()
        now_ts = time.time()
        remote_ready: List[str] = []
        local_ready: List[str] = []
        providers_view: List[Dict[str, Any]] = []
        for p in self.providers:
            ch = self._channel(p)
            cfg_ok = p.is_configured()
            h = health_map.get(p.provider_id) or {}
            usable = cfg_ok and self._is_node_usable_now(h, now_ts)
            if ch == "local" and usable:
                local_ready.append(p.provider_id)
            elif ch != "local" and usable and self.policy.get("allow_api" if ch == "api" else "allow_cli") is True:
                remote_ready.append(p.provider_id)
            providers_view.append({
                "provider_id": p.provider_id,
                "display_name": p.display_name,
                "channel": ch,
                "configured": cfg_ok,
                "status": str(h.get("status") or "healthy"),
                "cooldown_remaining_s": max(0, int(float(h.get("cooldown_until") or 0.0) - now_ts)),
                "total_calls": int(h.get("total_calls") or 0),
                "success_count": int(h.get("success_count") or 0),
                "fail_count": int(h.get("fail_count") or 0),
                "avg_latency_ms": round(float(h.get("avg_latency_ms") or 0.0), 1),
                "last_error": str(h.get("last_error") or ""),
            })
        remote_intent = bool(self.policy.get("allow_remote_intent") is True)
        remote_active = bool(remote_ready and remote_intent)
        month_prefix = datetime.now().strftime("%Y-%m") + "%"
        monthly_usd = 0.0
        monthly_cny = 0.0
        try:
            with self.db.read() as conn:
                for cur, attr in (("USD", "usd"), ("CNY", "cny")):
                    v = conn.execute(
                        """SELECT COALESCE(SUM(COALESCE(estimate_micro, reserved_micro)), 0)
                           FROM ai_attempts WHERE usage_day LIKE ? AND currency = ?""",
                        (month_prefix, cur),
                    ).fetchone()[0]
                    if attr == "usd":
                        monthly_usd = round(float(v or 0) / 1_000_000.0, 4)
                    else:
                        monthly_cny = round(float(v or 0) / 1_000_000.0, 4)
        except Exception:
            pass
        usd_limit = round(float(self.usage.monthly_limit_usd or 0) / 1_000_000.0, 2)
        usd_warn = round(float(self.usage.warn_limit_usd or 0) / 1_000_000.0, 2)
        return {
            "mode": "cloud_enhanced" if remote_active else "local_only",
            "mode_label": "云端增强（OpenAI 主力 + 本地兜底）" if remote_active else "纯本地离线（免费本地模型）",
            "allow_api": bool(self.policy.get("allow_api") is True),
            "allow_remote_intent": remote_intent,
            "template_weekly_menu": bool(self.policy.get("template_weekly_menu") is True),
            "remote_providers_ready": remote_ready,
            "local_providers_ready": local_ready,
            "monthly_usd": monthly_usd,
            "monthly_cny": monthly_cny,
            "monthly_budget_usd": usd_limit,
            "warn_budget_usd": usd_warn,
            "budget_warning": self.usage.budget_warning() or "",
            "providers": providers_view,
        }

    def format_status_report(self, since_date: Optional[str] = None) -> str:
        health_map = self._load_health_map()
        now_ts = time.time()
        lines = ["⚡ 【自适应 AI 路由网关状态】"]
        for p in self.providers:
            cfg_ok = p.is_configured()
            h = health_map.get(p.provider_id) or {}
            st = h.get("status", "healthy")
            cd = float(h.get("cooldown_until") or 0.0)
            calls = int(h.get("total_calls") or 0)
            succ = int(h.get("success_count") or 0)
            lat = float(h.get("avg_latency_ms") or 0.0)
            tier_label = "优先组" if p.marginal_cost < CASH_COST_TIER_THRESHOLD else "现金兜底组"

            if not cfg_ok:
                badge = "⚪ 未启用/未安装"
            elif not self._permitted(p, TaskProfile("status"), True):
                badge = "未授权或缺少安全配置"
            elif st == "exhausted":
                badge = "🛑 余额耗尽已熔断保护(402)"
            elif cd > now_ts:
                rem_m = int((cd - now_ts) / 60) + 1
                badge = f"⏳ 冷却中({st}, 剩 {rem_m} 分钟)"
            else:
                badge = "未冷却" if calls else "已配置，暂无样本"
            lines.append(
                f"- {p.display_name} (`{p.provider_id}`)：{badge}｜{tier_label}(权重 {p.marginal_cost:.2f})"
                + (f"｜服务返回 {succ}/{calls}｜平滑耗时 {lat:.0f}ms" if calls else "")
            )

        day_prefix = since_date or datetime.now().strftime("%Y-%m-%d")
        with self.db.read() as conn:
            rows = conn.execute(
                """SELECT chosen_provider, COUNT(*) AS cnt
                   FROM ai_call_logs
                   WHERE status = 'ok' AND created_at LIKE ?
                   GROUP BY chosen_provider""",
                (f"{day_prefix}%",),
            ).fetchall()
        if rows:
            stats = "，".join(f"{r['chosen_provider']} 消化 {r['cnt']} 次" for r in rows)
            lines.append(f"📊 今日（{day_prefix}）成功路由分布：{stats}")
        return "\n".join(lines)
