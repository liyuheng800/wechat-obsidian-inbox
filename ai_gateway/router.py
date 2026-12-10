from __future__ import annotations

import logging
import ssl
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from storage.db import Database

from .providers import (
    BaseAIProvider,
    CodexCLIProvider,
    GeminiCLIProvider,
    LocalOllamaProvider,
    OpenAICompatibleAPIProvider,
)
from .types import (
    AIResult,
    ProviderAuthError,
    ProviderError,
    ProviderQuotaExhaustedError,
    ProviderRateLimitError,
    ProviderTemporaryError,
    TaskProfile,
    validate_against_schema,
)

log = logging.getLogger("kb-bot")


class AdaptiveAIRouter:
    """
    多因子成本与能力感知的自适应智能 AI 路由引擎：
    1. 硬能力与健康熔断过滤（剔除不支持模态、处于 429 冷却期、402 余额耗尽或 401 鉴权失效的节点）
    2. 动态效用评分选路（优先消耗 0 成本本地小模型与 0.05 沉没成本包月 CLI，死保 DeepSeek ¥7 现金余额）
    3. 质量门禁与业务不变量自愈升阶（Schema + 置信度 + 领域规则如儿童免辣约束，不过关自动携带诊断信息升级重算）
    """

    def __init__(
        self,
        db: Database,
        ai_cfg: Optional[Dict[str, Any]] = None,
        providers: Optional[Sequence[BaseAIProvider]] = None,
        ssl_ctx: Optional[ssl.SSLContext] = None,
        use_proxy: bool = False,
        alert_callback: Optional[Callable[[str, str], None]] = None,
    ):
        self.db = db
        self.cfg = ai_cfg or {}
        self.alert_callback = alert_callback
        if providers is not None:
            self.providers: List[BaseAIProvider] = list(providers)
        else:
            self.providers = self._build_default_providers(self.cfg, ssl_ctx, use_proxy)
        self._ensure_health_rows()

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

        codex_cfg = dict(cfg.get("codex_cli") or {})
        gemini_cfg = dict(cfg.get("gemini_cli") or {})
        api_cfg = dict(cfg.get("deepseek_api") or cfg.get("api") or {})

        return [
            LocalOllamaProvider(local_cfg),
            GeminiCLIProvider(gemini_cfg),
            CodexCLIProvider(codex_cfg),
            OpenAICompatibleAPIProvider(api_cfg, ssl_ctx=ssl_ctx, use_proxy=use_proxy),
        ]

    def _ensure_health_rows(self) -> None:
        now = self.db.now_iso()
        with self.db.tx() as conn:
            for p in self.providers:
                conn.execute(
                    """INSERT OR IGNORE INTO ai_provider_health(
                       provider_id, status, fail_count, success_count, total_calls, avg_latency_ms, cooldown_until, updated_at)
                       VALUES (?, 'healthy', 0, 0, 0, 800.0, 0.0, ?)""",
                    (p.provider_id, now),
                )

    def _load_health_map(self) -> Dict[str, Dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM ai_provider_health").fetchall()
        return {r["provider_id"]: dict(r) for r in rows}

    def reset_provider_health(self, provider_id: Optional[str] = None) -> None:
        """手动或充值后解除熔断状态并清空历史故障扣分（如 DeepSeek 充值后恢复）。"""
        now = self.db.now_iso()
        with self.db.tx() as conn:
            if provider_id:
                conn.execute(
                    """UPDATE ai_provider_health
                       SET status = 'healthy', fail_count = 0, success_count = 0, total_calls = 0,
                           cooldown_until = 0.0, last_error = '', updated_at = ?
                       WHERE provider_id = ?""",
                    (now, provider_id),
                )
            else:
                conn.execute(
                    """UPDATE ai_provider_health
                       SET status = 'healthy', fail_count = 0, success_count = 0, total_calls = 0,
                           cooldown_until = 0.0, last_error = '', updated_at = ?""",
                    (now,),
                )

    def score_candidates(self, task: TaskProfile) -> List[Tuple[float, BaseAIProvider]]:
        """执行 Step 1 硬过滤与 Step 2 多因子效用评分，返回按得分从高到低排序的候选节点。"""
        health_map = self._load_health_map()
        now_ts = time.time()
        scored: List[Tuple[float, BaseAIProvider]] = []

        for p in self.providers:
            if not p.is_configured():
                continue
            if task.privacy == "strict_local" and "privacy_safe" not in p.capabilities:
                continue
            cap_fit = p.capability_fit(task.modality, task.complexity)
            if cap_fit <= 0.0:
                continue

            h = health_map.get(p.provider_id) or {}
            status = h.get("status", "healthy")
            cooldown_until = float(h.get("cooldown_until") or 0.0)
            # 永久耗尽状态（如 402 余额为 0）直接跳过
            if status == "exhausted":
                continue
            # 仍在冷却窗口内直接跳过；冷却到期自动半开恢复尝试
            if cooldown_until > now_ts:
                continue

            total = int(h.get("total_calls") or 0)
            succ = int(h.get("success_count") or 0)
            recent_health = (succ / total) if total >= 3 else 0.95
            avg_lat_ms = float(h.get("avg_latency_ms") or 1200.0)
            sla_ms = 4500.0 if task.latency_sla == "interactive" else 30000.0
            lat_penalty = min(1.0, avg_lat_ms / sla_ms)

            # 核心效用评分公式: Score = 40*CapFit - 30*Cost - 15*LatencyPenalty + 15*Health
            score = (
                40.0 * cap_fit
                - 30.0 * p.marginal_cost
                - 15.0 * lat_penalty
                + 15.0 * recent_health
            )
            scored.append((score, p))

        scored.sort(key=lambda x: x[0], reverse=True)
        return scored

    def _record_success(self, provider_id: str, latency_ms: float) -> None:
        now = self.db.now_iso()
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT avg_latency_ms, success_count, total_calls FROM ai_provider_health WHERE provider_id = ?",
                (provider_id,),
            ).fetchone()
            old_lat = float(row["avg_latency_ms"]) if row else latency_ms
            new_lat = 0.7 * old_lat + 0.3 * latency_ms
            conn.execute(
                """UPDATE ai_provider_health
                   SET status = 'healthy',
                       fail_count = 0,
                       success_count = success_count + 1,
                       total_calls = total_calls + 1,
                       avg_latency_ms = ?,
                       cooldown_until = 0.0,
                       updated_at = ?
                   WHERE provider_id = ?""",
                (new_lat, now, provider_id),
            )

    def _record_failure(self, provider: BaseAIProvider, err: Exception) -> None:
        now_ts = time.time()
        now_iso = self.db.now_iso()
        err_msg = str(err)[:300]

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
                # 15m -> 30m -> 60m 指数退避冷却
                mins = min(60, 15 * (2 ** min(fails - 1, 2)))
                cooldown_until = now_ts + mins * 60
                log.warning("AI 节点 %s 触发配额限流，自动冷却 %d 分钟", provider.provider_id, mins)
            elif isinstance(err, ProviderAuthError):
                new_status = "auth_error"
                cooldown_until = now_ts + 6 * 3600
                log.error("AI 节点 %s 鉴权/登录失效，冷却 6 小时：%s", provider.provider_id, err_msg)
                if self.alert_callback:
                    self.alert_callback(
                        f"⚠️ 知识库 AI 节点需要重新认证：{provider.display_name}",
                        f"节点 {provider.provider_id} 报错：\n{err_msg}\n\n路由器已自动切换至备用节点，业务未中断。",
                    )
            else:
                new_status = "degraded" if fails >= 3 else "healthy"
                # 本地 Ollama 未启动时轻度冷却 3 分钟免刷日志，其余临时网络异常满 3 次冷却 5 分钟
                if provider.provider_id == "local_ollama":
                    cooldown_until = now_ts + 180
                else:
                    cooldown_until = (now_ts + 300) if fails >= 3 else 0.0

            conn.execute(
                """UPDATE ai_provider_health
                   SET status = ?,
                       fail_count = ?,
                       total_calls = total_calls + 1,
                       cooldown_until = ?,
                       last_error = ?,
                       updated_at = ?
                   WHERE provider_id = ?""",
                (new_status, fails, cooldown_until, err_msg, now_iso, provider.provider_id),
            )

    def _log_call(
        self,
        task: TaskProfile,
        provider_id: str,
        escalated_from: Sequence[str],
        latency_ms: float,
        status: str,
        detail: str = "",
    ) -> None:
        with self.db.tx() as conn:
            conn.execute(
                """INSERT INTO ai_call_logs(
                   created_at, task_name, modality, complexity, chosen_provider,
                   escalated_from, latency_ms, status, detail)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    self.db.now_iso(),
                    task.task_name,
                    task.modality,
                    task.complexity,
                    provider_id,
                    ",".join(escalated_from),
                    round(latency_ms, 1),
                    status,
                    detail[:300],
                ),
            )

    async def execute(
        self,
        task: TaskProfile,
        system_prompt: str,
        user_prompt: str,
        image_paths: Optional[List[Path]] = None,
    ) -> AIResult:
        """执行自适应选路、故障转移与业务不变量自愈升阶。"""
        candidates = self.score_candidates(task)
        if not candidates:
            raise RuntimeError(
                "当前没有可用的 AI 算力节点（请检查本地 Ollama、Codex/Gemini CLI 或 API 配置，或查看 /AI状态）。"
            )

        escalated_from: List[str] = []
        diagnostic_feedback = ""
        last_err = ""

        for score, provider in candidates:
            t0 = time.monotonic()
            effective_prompt = user_prompt
            if diagnostic_feedback:
                effective_prompt += (
                    f"\n\n【重要修正要求】上一节点输出存在以下问题，请严格修正：\n{diagnostic_feedback}"
                )
            try:
                data = await provider.generate_json(
                    system_prompt=system_prompt,
                    user_prompt=effective_prompt,
                    schema=task.json_schema,
                    image_paths=image_paths,
                )
                lat_ms = (time.monotonic() - t0) * 1000.0
            except Exception as e:
                lat_ms = (time.monotonic() - t0) * 1000.0
                self._record_failure(provider, e)
                self._log_call(task, provider.provider_id, escalated_from, lat_ms, "error", str(e))
                escalated_from.append(f"{provider.provider_id}(error)")
                last_err = f"{provider.display_name}: {e}"
                continue

            # 质量门禁 1：Schema 结构校验
            schema_err = validate_against_schema(data, task.json_schema)
            if schema_err:
                self._log_call(task, provider.provider_id, escalated_from, lat_ms, "schema_fail", schema_err)
                escalated_from.append(f"{provider.provider_id}(schema)")
                diagnostic_feedback = f"JSON Schema 校验未通过：{schema_err}"
                last_err = diagnostic_feedback
                continue

            # 质量门禁 2：自评置信度门槛（针对低阶小模型主动谦让升阶）
            conf = 1.0
            if "confidence" in data and isinstance(data["confidence"], (int, float)):
                conf = float(data["confidence"])
            if provider.marginal_cost == 0.0 and conf < task.confidence_threshold:
                self._record_success(provider.provider_id, lat_ms)
                self._log_call(
                    task, provider.provider_id, escalated_from, lat_ms, "low_confidence", f"conf={conf:.2f}"
                )
                escalated_from.append(f"{provider.provider_id}(conf={conf:.2f})")
                diagnostic_feedback = "任务语义较复杂，请给出高精度完整结构化结果。"
                last_err = f"本地小模型置信度不足 ({conf:.2f} < {task.confidence_threshold})"
                continue

            # 质量门禁 3：领域业务不变量校验（如幼儿同餐出现辣椒且无分盛提示）
            if task.domain_validator:
                domain_err = task.domain_validator(data)
                if domain_err:
                    self._log_call(task, provider.provider_id, escalated_from, lat_ms, "invariant_fail", domain_err)
                    escalated_from.append(f"{provider.provider_id}(invariant)")
                    diagnostic_feedback = f"违反家庭业务硬约束：{domain_err}"
                    last_err = diagnostic_feedback
                    continue

            self._record_success(provider.provider_id, lat_ms)
            self._log_call(task, provider.provider_id, escalated_from, lat_ms, "ok")
            return AIResult(
                data=data,
                provider_id=provider.provider_id,
                latency_ms=lat_ms,
                escalated_from=escalated_from,
                confidence=conf,
            )

        raise RuntimeError(f"所有候选 AI 节点均未能完成任务（最后诊断：{last_err}）")

    def format_status_report(self, since_date: Optional[str] = None) -> str:
        """输出路由器各节点健康度、熔断状态与成本保护统计（供微信 /AI状态 与每日早报调用）。"""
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

            if not cfg_ok:
                badge = "⚪ 未启用/未安装"
            elif st == "exhausted":
                badge = "🛑 余额耗尽已熔断保护(402)"
            elif cd > now_ts:
                rem_m = int((cd - now_ts) / 60) + 1
                badge = f"⏳ 冷却中({st}, 剩 {rem_m} 分钟)"
            else:
                badge = "✅ 在线健康"
            lines.append(
                f"- {p.display_name} (`{p.provider_id}`)：{badge}｜成本权重 {p.marginal_cost:.2f}"
                + (f"｜成功 {succ}/{calls}｜均耗 {lat:.0f}ms" if calls else "")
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
