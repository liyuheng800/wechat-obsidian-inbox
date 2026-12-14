from __future__ import annotations

import asyncio
import logging
import math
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
    ProviderQuotaExhaustedError,
    ProviderRateLimitError,
    TaskProfile,
    validate_against_schema,
)

log = logging.getLogger("kb-bot")

CASH_COST_TIER_THRESHOLD = 0.25


class AdaptiveAIRouter:
    """
    多因子成本与能力感知的自适应智能 AI 路由引擎：
    1. 硬能力与健康熔断过滤 + 配置指纹变更自动解冻（更换 Key / 充值后重启自动解除旧熔断）
    2. 严格成本层级分组（组 0 免费本地/包月 CLI 永远优先于 组 1 按量现金 API）+ 组内多因子效用评分
    3. 代次状态锁（state_epoch）防并发旧请求清除新触发的 429/402 熔断，事务外异步发送告警不阻塞事件循环
    4. 递归 Schema 校验 + 全节点置信度门禁 + 领域业务不变量自愈升阶 + 调用链总截止时间控制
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

        codex_cfg = dict(cfg.get("codex_cli") or {})
        gemini_cfg = dict(cfg.get("gemini_cli") or {})
        api_cfg = dict(cfg.get("deepseek_api") or cfg.get("api") or {})

        return [
            LocalOllamaProvider(local_cfg),
            GeminiCLIProvider(gemini_cfg),
            CodexCLIProvider(codex_cfg),
            OpenAICompatibleAPIProvider(api_cfg, ssl_ctx=ssl_ctx, use_proxy=use_proxy),
        ]

    def _sync_health_rows_with_config(self) -> None:
        """初始化健康表；若检测到某节点的配置指纹发生变化（如更新了 API Key），自动解除旧熔断。"""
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

    def score_candidates(self, task: TaskProfile) -> List[Tuple[int, float, BaseAIProvider]]:
        """
        返回按 (cost_tier ASC, score DESC) 排序的候选节点列表：
        - cost_tier == 0: 免费本地算力与包月沉没成本 CLI（永远排在第一梯队）
        - cost_tier == 1: 按量现金 API（严格限定为第一梯队全部不可用或质量未过关后的最后备选兜底）
        """
        health_map = self._load_health_map()
        now_ts = time.time()
        scored: List[Tuple[int, float, BaseAIProvider]] = []

        for p in self.providers:
            if not p.is_configured():
                continue
            if task.privacy == "strict_local" and "privacy_safe" not in p.capabilities:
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

            cost_tier = 0 if p.marginal_cost < CASH_COST_TIER_THRESHOLD else 1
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
        """在真正发起调用前二次核对最新熔断状态，并返回发起时刻的 state_epoch 代次。"""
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
        """仅当 state_epoch 未被并发新熔断推进时才清除冷却状态，防止慢请求覆盖新触发的 429/402 熔断。"""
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
                       SET status = 'healthy',
                           fail_count = 0,
                           success_count = success_count + 1,
                           total_calls = total_calls + 1,
                           avg_latency_ms = ?,
                           cooldown_until = 0.0,
                           updated_at = ?
                       WHERE provider_id = ? AND state_epoch = ?""",
                    (new_lat, now, provider_id, start_epoch),
                )
            else:
                # 并发期间已发生新熔断：仅累计成功计数与平均耗时，绝不冲掉熔断状态
                conn.execute(
                    """UPDATE ai_provider_health
                       SET success_count = success_count + 1,
                           total_calls = total_calls + 1,
                           avg_latency_ms = ?,
                           updated_at = ?
                       WHERE provider_id = ?""",
                    (new_lat, now, provider_id),
                )

    async def _record_failure(self, provider: BaseAIProvider, err: Exception) -> None:
        now_ts = time.time()
        now_iso = self.db.now_iso()
        err_msg = str(err)[:300]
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
                        f"节点 {provider.provider_id} 报错：\n{err_msg}\n\n路由器已自动切换至备用节点，业务未中断。",
                    )
            else:
                new_status = "degraded" if fails >= 3 else "healthy"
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
                       state_epoch = state_epoch + 1,
                       last_error = ?,
                       updated_at = ?
                   WHERE provider_id = ?""",
                (new_status, fails, cooldown_until, err_msg, now_iso, provider.provider_id),
            )

        # 退出数据库事务锁后再在后台线程发送 SMTP 邮件告警，避免阻塞微信异步事件循环
        if alert_payload and self.alert_callback:
            try:
                await asyncio.to_thread(self.alert_callback, alert_payload[0], alert_payload[1])
            except Exception as cb_err:
                log.warning("发送 AI 鉴权告警失败：%s", cb_err)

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
        candidates = self.score_candidates(task)
        if not candidates:
            raise RuntimeError(
                "当前没有可用的 AI 算力节点（请检查本地 Ollama、Codex/Gemini CLI 或 API 配置，或查看 /AI状态）。"
            )

        chain_deadline = time.monotonic() + max(5.0, float(task.total_timeout_seconds or 240.0))
        escalated_from: List[str] = []
        diagnostic_feedback = ""
        last_err = ""

        for _tier, _score, provider in candidates:
            remaining = chain_deadline - time.monotonic()
            if remaining <= 0.5:
                last_err = f"超出任务总截止时间预算 ({task.total_timeout_seconds:.0f}s)"
                break

            start_epoch = self._check_provider_ready_epoch(provider.provider_id)
            if start_epoch is None:
                continue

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
                    timeout_override=remaining,
                )
                lat_ms = (time.monotonic() - t0) * 1000.0
            except Exception as e:
                lat_ms = (time.monotonic() - t0) * 1000.0
                await self._record_failure(provider, e)
                self._log_call(task, provider.provider_id, escalated_from, lat_ms, "error", str(e))
                escalated_from.append(f"{provider.provider_id}(error)")
                last_err = f"{provider.display_name}: {e}"
                continue

            # 质量门禁 1：全深度递归 Schema 与数值合法性校验
            schema_err = validate_against_schema(data, task.json_schema)
            if schema_err:
                self._log_call(task, provider.provider_id, escalated_from, lat_ms, "schema_fail", schema_err)
                escalated_from.append(f"{provider.provider_id}(schema)")
                diagnostic_feedback = f"JSON Schema 校验未通过：{schema_err}"
                last_err = diagnostic_feedback
                continue

            # 质量门禁 2：全节点统一置信度校验（凡提供或要求 confidence 的任务对所有节点一致把关）
            conf = 1.0
            has_conf_field = "confidence" in data and data["confidence"] is not None
            schema_requires_conf = bool(
                task.json_schema and "confidence" in ((task.json_schema.get("properties") or {}))
            )
            if has_conf_field or schema_requires_conf:
                raw_c = data.get("confidence")
                if isinstance(raw_c, bool) or not isinstance(raw_c, (int, float)) or not math.isfinite(float(raw_c)) or not (0.0 <= float(raw_c) <= 1.0):
                    self._log_call(task, provider.provider_id, escalated_from, lat_ms, "invalid_conf", str(raw_c))
                    escalated_from.append(f"{provider.provider_id}(invalid_conf)")
                    diagnostic_feedback = "confidence 字段必须是 0.0 到 1.0 之间的合法数值。"
                    last_err = diagnostic_feedback
                    continue
                conf = float(raw_c)
                if conf < task.confidence_threshold:
                    self._record_success(provider.provider_id, lat_ms, start_epoch)
                    self._log_call(
                        task, provider.provider_id, escalated_from, lat_ms, "low_confidence", f"conf={conf:.2f}"
                    )
                    escalated_from.append(f"{provider.provider_id}(conf={conf:.2f})")
                    diagnostic_feedback = "任务语义较复杂，请给出高置信度完整结构化结果。"
                    last_err = f"{provider.display_name} 置信度不足 ({conf:.2f} < {task.confidence_threshold})"
                    continue

            # 质量门禁 3：领域业务不变量校验（同步捕获校验函数内部异常转为质量失败升阶）
            if task.domain_validator:
                try:
                    domain_err = task.domain_validator(data)
                except Exception as val_exc:
                    domain_err = f"业务校验异常：{val_exc}"
                if domain_err:
                    self._log_call(task, provider.provider_id, escalated_from, lat_ms, "invariant_fail", domain_err)
                    escalated_from.append(f"{provider.provider_id}(invariant)")
                    diagnostic_feedback = f"违反家庭业务硬约束：{domain_err}"
                    last_err = diagnostic_feedback
                    continue

            self._record_success(provider.provider_id, lat_ms, start_epoch)
            self._log_call(task, provider.provider_id, escalated_from, lat_ms, "ok")
            return AIResult(
                data=data,
                provider_id=provider.provider_id,
                latency_ms=lat_ms,
                escalated_from=escalated_from,
                confidence=conf,
            )

        raise RuntimeError(f"所有候选 AI 节点均未能完成任务（最后诊断：{last_err}）")

    def get_abnormal_alerts_for_report(self) -> List[str]:
        """供 monitor.py 每日早报披露余额耗尽(402)或登录失效(auth_error)的 AI 节点。"""
        health_map = self._load_health_map()
        now_ts = time.time()
        notes: List[str] = []
        for p in self.providers:
            if not p.is_configured():
                continue
            h = health_map.get(p.provider_id) or {}
            st = h.get("status", "healthy")
            cd = float(h.get("cooldown_until") or 0.0)
            if st == "exhausted":
                notes.append(f"🛑 AI 节点 {p.display_name} 余额已耗尽自动熔断保护（充值或更新配置后自动恢复）")
            elif st == "auth_error" and cd > now_ts:
                notes.append(f"⚠️ AI 节点 {p.display_name} 登录态或密钥失效：{h.get('last_error', '')[:80]}")
        return notes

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
            elif st == "exhausted":
                badge = "🛑 余额耗尽已熔断保护(402)"
            elif cd > now_ts:
                rem_m = int((cd - now_ts) / 60) + 1
                badge = f"⏳ 冷却中({st}, 剩 {rem_m} 分钟)"
            else:
                badge = "✅ 在线健康"
            lines.append(
                f"- {p.display_name} (`{p.provider_id}`)：{badge}｜{tier_label}(权重 {p.marginal_cost:.2f})"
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
