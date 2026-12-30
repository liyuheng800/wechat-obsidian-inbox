"""企业级轻量运行可观测性底座：全链路 trace_id、脱敏 JSONL 轮转日志、Prometheus /metrics、/healthz 与外部死人开关。"""
from __future__ import annotations

import json
import logging
import os
import re
import ssl
import threading
import time
import urllib.request
import uuid
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

_TRACE_ID: ContextVar[str] = ContextVar("family_trace_id", default="")

_SECRET_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"sk-proj-[A-Za-z0-9_\-]{12,}"), "sk-***REDACTED***"),
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{12,}"), "sk-ant-***REDACTED***"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "sk-***REDACTED***"),
    (re.compile(r"\bAT_[A-Za-z0-9_\-]{12,}"), "AT_***REDACTED***"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{12,}", re.I), r"\1***REDACTED***"),
    (re.compile(r"(?i)(api[_-]?key|auth[_-]?code|bot[_-]?token|secret|password)\s*[=:]\s*[\"']?[^\s\"',;}]{4,}"), r"\1=***REDACTED***"),
)

_SENSITIVE_KEYS = {
    "api_key", "apikey", "secret", "password", "auth_code", "bot_token",
    "wxpusher_app_token", "pushplus_token", "token", "authorization", "cookie",
}


def new_trace_id() -> str:
    return "tr_" + uuid.uuid4().hex[:12]


def current_trace_id() -> str:
    return _TRACE_ID.get() or ""


@contextmanager
def trace_scope(trace_id: Optional[str] = None):
    """绑定当前上下文的全链路 trace_id，并自动同步至 AI 网关 request_scope。"""
    tid = (trace_id or "").strip() or new_trace_id()
    tok = _TRACE_ID.set(tid)
    try:
        from ai_gateway.usage import request_scope
        with request_scope(tid):
            yield tid
    finally:
        _TRACE_ID.reset(tok)


def sanitize_text(text: Any) -> str:
    """对日志、报错与指标输出执行强脱敏，严禁泄露任何 API Key、Token 或授权码。"""
    s = str(text if text is not None else "")
    for pat, repl in _SECRET_PATTERNS:
        s = pat.sub(repl, s)
    return s


def sanitize_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _SENSITIVE_KEYS or kl.endswith("_key") or kl.endswith("_token") or kl.endswith("_secret"):
                out[k] = "***REDACTED***" if v else ""
            else:
                out[k] = sanitize_obj(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [sanitize_obj(x) for x in obj]
    if isinstance(obj, str):
        return sanitize_text(obj)
    return obj


class JsonlObservabilityLogger:
    """带自动脱敏与文件轮转的 JSONL 运行日志器。"""

    def __init__(self, log_dir: Path, max_bytes: int = 5 * 1024 * 1024, backup_count: int = 5):
        self.log_dir = Path(log_dir).expanduser()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.log_dir, 0o700)
        except OSError:
            pass
        self.log_file = self.log_dir / "family_hub.jsonl"
        self._lock = threading.Lock()
        self._handler = RotatingFileHandler(
            str(self.log_file),
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        self._logger = logging.getLogger(f"family.jsonl.{self.log_file}")
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        self._logger.handlers.clear()
        self._logger.addHandler(self._handler)
        self._recent: Deque[Dict[str, Any]] = deque(maxlen=200)

    def emit(self, event: str, level: str = "INFO", **fields: Any) -> Dict[str, Any]:
        record: Dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": level.upper(),
            "trace_id": fields.pop("trace_id", "") or current_trace_id() or new_trace_id(),
            "event": sanitize_text(event),
        }
        record.update(sanitize_obj(fields))
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            self._logger.info(line)
            self._recent.appendleft(record)
        return record

    def recent_events(self, limit: int = 50, trace_id: str = "") -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._recent)
        if trace_id:
            items = [x for x in items if x.get("trace_id") == trace_id]
        return items[:limit]

    def close(self) -> None:
        with self._lock:
            for h in list(self._logger.handlers):
                try:
                    h.close()
                except Exception:
                    pass
                self._logger.removeHandler(h)


class MetricsRegistry:
    """线程安全的轻量级指标收集器，支持 Prometheus /metrics 导出与内网大盘 JSON 快照。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started_at = time.time()
        self._counters: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], float] = {}
        self._latencies: Dict[str, Deque[float]] = {}
        self._gauges: Dict[str, float] = {}

    def inc(self, name: str, value: float = 1.0, **labels: Any) -> None:
        key = (name, tuple(sorted((k, str(v)) for k, v in labels.items())))
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + float(value)

    def observe_latency(self, bucket: str, ms: float) -> None:
        with self._lock:
            dq = self._latencies.setdefault(bucket, deque(maxlen=500))
            dq.append(max(0.0, float(ms)))

    def set_gauge(self, name: str, value: float) -> None:
        with self._lock:
            self._gauges[name] = float(value)

    def percentile(self, bucket: str, p: float) -> float:
        with self._lock:
            vals = sorted(self._latencies.get(bucket) or ())
        if not vals:
            return 0.0
        idx = min(len(vals) - 1, max(0, int(round((len(vals) - 1) * p))))
        return round(vals[idx], 1)

    def snapshot_dict(self, db: Any = None) -> Dict[str, Any]:
        with self._lock:
            counters = {
                f"{name}{{{','.join(f'{k}={v}' for k, v in labels)}}}" if labels else name: val
                for (name, labels), val in self._counters.items()
            }
            gauges = dict(self._gauges)
            lat_buckets = list(self._latencies.keys())

        lat_stats = {
            b: {"p50_ms": self.percentile(b, 0.50), "p95_ms": self.percentile(b, 0.95)}
            for b in lat_buckets
        }
        db_stats = _query_db_metrics(db) if db is not None else {}
        return {
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "counters": counters,
            "gauges": gauges,
            "latencies": lat_stats,
            "db": db_stats,
        }

    def render_prometheus(self, db: Any = None) -> str:
        lines: List[str] = [
            "# HELP family_hub_uptime_seconds Process uptime in seconds",
            "# TYPE family_hub_uptime_seconds gauge",
            f"family_hub_uptime_seconds {time.time() - self.started_at:.1f}",
        ]
        with self._lock:
            counters = list(self._counters.items())
            gauges = list(self._gauges.items())
            lat_keys = list(self._latencies.keys())

        for (name, labels), val in sorted(counters):
            safe_name = re.sub(r"[^a-zA-Z0-9_:]", "_", name)
            lbl = ""
            if labels:
                inner = ",".join(f'{k}="{sanitize_text(v).replace(chr(34), "")}"' for k, v in labels)
                lbl = "{" + inner + "}"
            lines.append(f"{safe_name}{lbl} {val}")

        for name, val in sorted(gauges):
            safe_name = re.sub(r"[^a-zA-Z0-9_:]", "_", name)
            lines.append(f"{safe_name} {val}")

        for b in sorted(lat_keys):
            safe_b = re.sub(r"[^a-zA-Z0-9_]", "_", b)
            lines.append(f'family_hub_latency_ms{{bucket="{safe_b}",quantile="0.5"}} {self.percentile(b, 0.50)}')
            lines.append(f'family_hub_latency_ms{{bucket="{safe_b}",quantile="0.95"}} {self.percentile(b, 0.95)}')

        if db is not None:
            dbm = _query_db_metrics(db)
            lines.append(f"family_hub_ai_monthly_usd {dbm.get('ai_monthly_usd', 0.0):.6f}")
            lines.append(f"family_hub_ai_monthly_cny {dbm.get('ai_monthly_cny', 0.0):.6f}")
            lines.append(f"family_hub_ai_p95_latency_ms {dbm.get('ai_p95_latency_ms', 0.0):.1f}")
            lines.append(f"family_hub_jobs_pending {dbm.get('jobs_pending', 0)}")
            lines.append(f"family_hub_jobs_dead {dbm.get('jobs_dead', 0)}")
            lines.append(f"family_hub_draft_first_pass_rate {dbm.get('draft_first_pass_rate', 1.0):.4f}")

        return "\n".join(lines) + "\n"


def _query_db_metrics(db: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "ai_monthly_usd": 0.0,
        "ai_monthly_cny": 0.0,
        "ai_p95_latency_ms": 0.0,
        "jobs_pending": 0,
        "jobs_dead": 0,
        "jobs_done_today": 0,
        "draft_first_pass_rate": 1.0,
    }
    try:
        month_prefix = datetime.now().strftime("%Y-%m") + "%"
        today_prefix = datetime.now().strftime("%Y-%m-%d") + "%"
        with db.read() as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "ai_attempts" in tables:
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_attempts)").fetchall()}
                if "currency" in cols:
                    for cur, key in (("USD", "ai_monthly_usd"), ("CNY", "ai_monthly_cny")):
                        val = conn.execute(
                            """SELECT COALESCE(SUM(COALESCE(estimate_micro, reserved_micro)), 0)
                               FROM ai_attempts WHERE usage_day LIKE ? AND currency = ?""",
                            (month_prefix, cur),
                        ).fetchone()[0]
                        out[key] = round(float(val or 0) / 1_000_000.0, 6)
                else:
                    val = conn.execute(
                        """SELECT COALESCE(SUM(COALESCE(estimate_micro, reserved_micro)), 0)
                           FROM ai_attempts WHERE usage_day LIKE ?""",
                        (month_prefix,),
                    ).fetchone()[0]
                    out["ai_monthly_cny"] = round(float(val or 0) / 1_000_000.0, 6)

                lats = [
                    float(r[0]) for r in conn.execute(
                        """SELECT latency_ms FROM ai_attempts
                           WHERE status = 'ok' AND latency_ms IS NOT NULL
                           ORDER BY rowid DESC LIMIT 200"""
                    ).fetchall()
                ]
                if lats:
                    lats.sort()
                    out["ai_p95_latency_ms"] = round(lats[min(len(lats) - 1, int(round((len(lats) - 1) * 0.95)))], 1)

            if "background_jobs" in tables:
                out["jobs_pending"] = int(conn.execute(
                    "SELECT COUNT(*) FROM background_jobs WHERE status IN ('pending', 'running')"
                ).fetchone()[0])
                out["jobs_dead"] = int(conn.execute(
                    "SELECT COUNT(*) FROM background_jobs WHERE status = 'dead'"
                ).fetchone()[0])
                out["jobs_done_today"] = int(conn.execute(
                    "SELECT COUNT(*) FROM background_jobs WHERE status = 'done' AND updated_at LIKE ?",
                    (today_prefix,),
                ).fetchone()[0])

            if "family_receipts" in tables:
                done_cnt = int(conn.execute(
                    "SELECT COUNT(*) FROM family_receipts WHERE status = 'done' AND received LIKE ?",
                    (month_prefix,),
                ).fetchone()[0])
                rev_cnt = int(conn.execute(
                    "SELECT COUNT(*) FROM family_receipts WHERE status = 'followup' AND received LIKE ?",
                    (month_prefix,),
                ).fetchone()[0])
                if done_cnt > 0:
                    out["draft_first_pass_rate"] = round(max(0.0, min(1.0, done_cnt / float(done_cnt + max(0, rev_cnt - done_cnt)))), 4)
    except Exception:
        pass
    return out


def build_healthz_payload(
    db: Any = None,
    status_file: Optional[Path] = None,
    ollama_endpoint: str = "",
) -> Dict[str, Any]:
    """构建 /healthz 探针响应：检查 SQLite 读写、通道心跳与后台任务队列深度（不触发外部模型推理）。"""
    checks: Dict[str, Any] = {}
    overall_ok = True

    # 1. SQLite 探针
    if db is not None:
        t0 = time.monotonic()
        try:
            with db.read() as conn:
                conn.execute("SELECT 1").fetchone()
            checks["sqlite"] = {"ok": True, "latency_ms": round((time.monotonic() - t0) * 1000, 2)}
        except Exception as exc:
            overall_ok = False
            checks["sqlite"] = {"ok": False, "error": type(exc).__name__}

    # 2. 微信 / 企微通道心跳
    if status_file is not None and status_file.is_file():
        try:
            st = json.loads(status_file.read_text("utf-8"))
            state = str(st.get("state") or "unknown")
            last_ok = float(st.get("last_ok") or 0.0)
            age_s = round(max(0.0, time.time() - last_ok), 1) if last_ok else -1.0
            ch_ok = state == "ok" and (age_s < 900 if age_s >= 0 else True)
            if state in ("relogin", "error"):
                ch_ok = False
            checks["channel"] = {"ok": ch_ok, "state": state, "heartbeat_age_sec": age_s}
            if not ch_ok:
                overall_ok = False
        except Exception as exc:
            checks["channel"] = {"ok": False, "error": type(exc).__name__}
            overall_ok = False
    else:
        checks["channel"] = {"ok": True, "state": "standalone"}

    # 3. 队列与 DB 指标
    if db is not None:
        dbm = _query_db_metrics(db)
        checks["queue"] = {
            "ok": dbm["jobs_dead"] == 0,
            "pending": dbm["jobs_pending"],
            "dead": dbm["jobs_dead"],
            "done_today": dbm["jobs_done_today"],
        }
        checks["ai_budget"] = {
            "monthly_usd": dbm["ai_monthly_usd"],
            "monthly_cny": dbm["ai_monthly_cny"],
            "p95_latency_ms": dbm["ai_p95_latency_ms"],
        }

    return {
        "ok": overall_ok,
        "status": "ok" if overall_ok else "degraded",
        "db_ok": checks.get("sqlite", {}).get("ok", False),
        "channel": checks["channel"].get("state", "unknown"),
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "pid": os.getpid(),
        "checks": checks,
    }


def ping_dead_man_switch(
    url: str,
    ssl_ctx: Optional[ssl.SSLContext] = None,
    use_proxy: bool = False,
    timeout: float = 8.0,
) -> bool:
    """外部死人开关（Dead Man's Switch）反向心跳，如 Healthchecks.io / Uptime Kuma。"""
    u = (url or "").strip()
    if not u or not (u.startswith("https://") or u.startswith("http://127.0.0.1") or u.startswith("http://localhost")):
        return False
    ctx = ssl_ctx or ssl.create_default_context()
    req = urllib.request.Request(u, headers={"User-Agent": "family-hub-watchdog/3.1"}, method="GET")
    https = urllib.request.HTTPSHandler(context=ctx)
    opener = (
        urllib.request.build_opener(https)
        if use_proxy
        else urllib.request.build_opener(urllib.request.ProxyHandler({}), https)
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


# 全局默认指标注册表与脱敏 JSONL 运行日志器（单进程共享）
GLOBAL_METRICS = MetricsRegistry()
_OBS_LOCK = threading.Lock()
_GLOBAL_OBS_LOGGER: Optional[JsonlObservabilityLogger] = None


def init_obs_logger(log_dir: Path) -> JsonlObservabilityLogger:
    """初始化（或切换）进程级脱敏 JSONL 日志器，输出到 data_dir/logs/family_hub.jsonl。"""
    global _GLOBAL_OBS_LOGGER
    target = Path(log_dir).expanduser().resolve()
    with _OBS_LOCK:
        if _GLOBAL_OBS_LOGGER is not None:
            try:
                if _GLOBAL_OBS_LOGGER.log_dir.resolve() == target:
                    return _GLOBAL_OBS_LOGGER
            except Exception:
                pass
        logger = JsonlObservabilityLogger(target)
        _GLOBAL_OBS_LOGGER = logger
        return logger


def get_obs_logger() -> Optional[JsonlObservabilityLogger]:
    with _OBS_LOCK:
        return _GLOBAL_OBS_LOGGER


def emit_obs_event(event: str, level: str = "INFO", **fields: Any) -> Optional[Dict[str, Any]]:
    """向进程级 JSONL 日志写入一条自动脱敏的结构化观测事件；未初始化时静默返回 None。"""
    logger = get_obs_logger()
    if logger is None:
        return None
    try:
        return logger.emit(event, level=level, **fields)
    except Exception:
        return None
