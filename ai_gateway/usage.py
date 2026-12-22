"""网关计量。用量只来自协议元数据，金额统一以整数微元计。"""
from __future__ import annotations

import json
import re
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from typing import Any, Callable, Dict, Optional

_request: ContextVar[Optional[str]] = ContextVar("ai_request", default=None)
_on_receipt: ContextVar[Optional[Callable]] = ContextVar("ai_receipt", default=None)


@contextmanager
def request_scope(request_id: str):
    """关联同一请求的多次推理。调用者传入无身份信息的追踪号。"""
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-zA-Z0-9_:.\-]{1,128}", request_id):
        raise ValueError("使用非敏感的请求编号")
    token = _request.set(request_id)
    try:
        yield request_id
    finally:
        _request.reset(token)


def current_request() -> str:
    return _request.get() or uuid.uuid4().hex


@contextmanager
def capture_usage(callback: Callable):
    token = _on_receipt.set(callback)
    try:
        yield
    finally:
        _on_receipt.reset(token)


def _identifier(value: Any) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:+/-]{1,96}", value) else ""


def _count(value: Any) -> Optional[int]:
    return value if type(value) is int and 0 <= value <= 10**12 else None


@dataclass(frozen=True)
class Tokens:
    input: Optional[int] = None
    output: Optional[int] = None
    total: Optional[int] = None
    cached: Optional[int] = None
    reasoning: Optional[int] = None
    model: str = ""

    @classmethod
    def parse(cls, inputs=None, outputs=None, total=None, cached=None, reasoning=None, model=""):
        i, o, n, c, r = map(_count, (inputs, outputs, total, cached, reasoning))
        if total is None and i is not None and o is not None:
            n = i + o
        return cls(i, o, n, c, r, _identifier(model))

    @property
    def state(self):
        if self.total is None:
            return "partial" if self.input is not None or self.output is not None else "unknown"
        if self.input is None or self.output is None:
            return "total_only"
        if (self.input + self.output != self.total or (self.cached or 0) > self.input
                or (self.reasoning or 0) > self.output):
            return "conflict"
        return "complete"


def _object(value):
    return value if isinstance(value, dict) else {}


def _combine(parts):
    if not parts:
        return Tokens()
    fields = {}
    for key in ("input", "output", "total", "cached", "reasoning"):
        numbers = [getattr(t, key) for t in parts]
        if all(n is not None for n in numbers):
            fields[key] = _count(sum(numbers))
    models = {t.model for t in parts}
    fields["model"] = models.pop() if len(models) == 1 else "multiple"
    return Tokens(**fields)


def codex_usage(events: str) -> Tokens:
    # 一个 turn.completed 对应一次结束事件，不从回答文本或 stderr 猜测用量。
    turns = {}
    for line in events.splitlines():
        try:
            item = _object(json.loads(line))
        except (ValueError, RecursionError):
            continue
        if item.get("type") != "turn.completed":
            continue
        usage = _object(item.get("usage"))
        ref = item.get("turn_id") or item.get("id")
        key = ("turn", ref) if isinstance(ref, str) else ("line", len(turns))
        turns[key] = Tokens.parse(
            usage.get("input_tokens"), usage.get("output_tokens"), usage.get("total_tokens"),
            usage.get("cached_input_tokens"), usage.get("reasoning_output_tokens"), item.get("model"))
    return _combine(list(turns.values()))


def gemini_usage(stats) -> Tokens:
    # JSON 输出的 stats.models 已是该次 CLI 的汇总，不能再加上 stats 层的合计。
    parts = []
    for model, details in _object(_object(stats).get("models")).items():
        tok = _object(_object(details).get("tokens"))
        output = _count(tok.get("candidates"))
        thoughts = _count(tok.get("thoughts"))
        if output is not None and thoughts is not None:
            output += thoughts
        parts.append(Tokens.parse(tok.get("prompt"), output, tok.get("total"),
                                  tok.get("cached"), thoughts, model))
    return _combine(parts)


def api_usage(envelope) -> Tokens:
    usage = _object(envelope.get("usage"))
    return Tokens.parse(usage.get("prompt_tokens"), usage.get("completion_tokens"),
                        usage.get("total_tokens"),
                        usage.get("prompt_cache_hit_tokens", _object(usage.get("prompt_tokens_details")).get("cached_tokens")),
                        _object(usage.get("completion_tokens_details")).get("reasoning_tokens"), envelope.get("model"))


def receipt(tokens: Tokens):
    callback = _on_receipt.get()
    if callback is not None:
        callback(tokens)


def _money(value) -> Decimal:
    try:
        n = Decimal(str(value))
        if n.is_finite() and Decimal("0.000001") <= n <= Decimal("1000000"):
            return n
    except (InvalidOperation, ValueError):
        pass
    return Decimal(0)


def _limit(value) -> int:
    return int(_money(value) * 1_000_000)


@dataclass(frozen=True)
class Price:
    version: str
    input_rate: Decimal
    output_rate: Decimal
    cached_rate: Decimal
    context_tokens: int
    max_tokens: int

    @classmethod
    def load(cls, cfg):
        version = _identifier(cfg.get("price_version"))
        i = _money(cfg.get("input_cny_per_million"))
        o = _money(cfg.get("output_cny_per_million"))
        c = _money(cfg.get("cached_cny_per_million", i))
        context = _count(cfg.get("context_tokens"))
        output = _count(cfg.get("max_tokens", 512))
        if version and i and o and c and context and output and output <= context <= 10**8:
            return cls(version, i, o, c, context, output)
        return None

    def cost(self, inputs: int, outputs: int, cached: Optional[int] = None) -> int:
        # 元/百万 Token 数值等于微元/Token。未知缓存比例时按较贵单价预留。
        if cached is None:
            amount = inputs * max(self.input_rate, self.cached_rate)
        else:
            amount = (inputs - cached) * self.input_rate + cached * self.cached_rate
        return int((amount + outputs * self.output_rate).to_integral_value(rounding=ROUND_CEILING))

    @property
    def reserve(self):
        return self.cost(self.context_tokens, self.max_tokens)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_attempts (
    attempt_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    task_name TEXT NOT NULL,
    seq INTEGER NOT NULL,
    provider TEXT NOT NULL,
    channel TEXT NOT NULL,
    requested_model TEXT NOT NULL,
    actual_model TEXT DEFAULT '',
    started_utc TEXT NOT NULL,
    usage_day TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    latency_ms INTEGER,
    usage_state TEXT NOT NULL DEFAULT 'unknown',
    input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER,
    cached_tokens INTEGER, reasoning_tokens INTEGER, received_utc TEXT,
    price_version TEXT NOT NULL DEFAULT '',
    reserved_micro INTEGER NOT NULL DEFAULT 0,
    estimate_micro INTEGER,
    UNIQUE(task_id,seq)
);
CREATE INDEX IF NOT EXISTS idx_ai_usage_day ON ai_attempts(usage_day);
CREATE INDEX IF NOT EXISTS idx_ai_usage_request ON ai_attempts(request_id);
CREATE TABLE IF NOT EXISTS ai_route_decisions (
    id INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL, task_name TEXT NOT NULL, provider TEXT NOT NULL,
    reason TEXT NOT NULL, created_utc TEXT NOT NULL
);
"""


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class UsageLedger:
    def __init__(self, db, policy: Dict[str, Any]):
        self.db = db
        self.monthly_limit = _limit(policy.get("monthly_budget_cny"))
        self.call_limit = _limit(policy.get("per_call_budget_cny"))
        with db.tx() as conn:
            conn.executescript(_SCHEMA)

    def decision(self, request_id, task, provider, reason):
        with self.db.tx() as conn:
            conn.execute("""INSERT INTO ai_route_decisions
                         (request_id,task_name,provider,reason,created_utc) VALUES (?,?,?,?,?)""",
                         (request_id, _identifier(task), _identifier(provider), reason, _utc()))

    @staticmethod
    def _monthly(conn, day):
        return conn.execute("""SELECT COALESCE(SUM(COALESCE(estimate_micro,reserved_micro)),0)
                            FROM ai_attempts WHERE usage_day LIKE ?""", (day[:7] + "%",)).fetchone()[0]

    def start(self, request_id, task_id, task_name, seq, provider, channel,
              model, price: Optional[Price]) -> Optional[str]:
        """先取得 SQLite 写锁，避免跨进程在同一份余额上并发通过检查。"""
        ref = uuid.uuid4().hex
        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            day = datetime.now().date().isoformat()
            reserve = price.reserve if price else 0
            if channel == "api" and (not reserve or reserve > self.call_limit
                                     or reserve + self._monthly(conn, day) > self.monthly_limit):
                return None
            conn.execute("""INSERT INTO ai_attempts
                        (attempt_id,request_id,task_id,task_name,seq,provider,channel,
                         requested_model,started_utc,usage_day,price_version,reserved_micro)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (ref, request_id, task_id, _identifier(task_name), seq,
                         _identifier(provider), channel, _identifier(model),
                         _utc(), day, price.version if price else "", reserve))
        return ref

    def save_receipt(self, ref: str, usage: Tokens, price: Optional[Price]):
        # 独立于业务 JSON 解析。响应损坏、校验未通过也可能产生计费。
        estimate = None
        if price and usage.state == "complete":
            estimate = price.cost(usage.input, usage.output, usage.cached)
        with self.db.tx() as conn:
            conn.execute("""UPDATE ai_attempts SET received_utc=?, actual_model=?, usage_state=?,
                         input_tokens=?, output_tokens=?, total_tokens=?, cached_tokens=?, reasoning_tokens=?,
                         estimate_micro=? WHERE attempt_id=? AND received_utc IS NULL""",
                         (_utc(), usage.model, usage.state, usage.input, usage.output,
                          usage.total, usage.cached, usage.reasoning, estimate, ref))

    @staticmethod
    def finish(conn, ref, status, latency_ms, unbilled=""):
        # 保留原预留作为审计依据，仅确认本次无费用。没有实际用量回报不能填 0 Token。
        if status == "error" and unbilled in {"not_sent", "http_401", "http_402"}:
            released = conn.execute("""UPDATE ai_attempts SET estimate_micro=0
                        WHERE attempt_id=? AND status='pending' AND channel='api'
                        AND received_utc IS NULL AND estimate_micro IS NULL""", (ref,))
            if released.rowcount:
                conn.execute("""INSERT INTO ai_route_decisions
                            (request_id,task_name,provider,reason,created_utc)
                            SELECT request_id,task_name,provider,?,? FROM ai_attempts WHERE attempt_id=?""",
                             ("unbilled_" + unbilled, _utc(), ref))
        conn.execute("""UPDATE ai_attempts SET status=?,latency_ms=?
                        WHERE attempt_id=? AND status='pending'""",
                     (status, round(latency_ms), ref))

    def budget_warning(self):
        if self.monthly_limit:
            with self.db.read() as conn:
                used = self._monthly(conn, datetime.now().date().isoformat())
            if used * 5 >= self.monthly_limit * 4:
                return "按量预算已用或预留达 " + ("100%" if used >= self.monthly_limit else "80%")
        return ""

    def report(self, days: int = 1) -> str:
        if type(days) is not int or not 1 <= days <= 366:
            raise ValueError("用量查询范围应为 1 至 366 天")
        today = datetime.now().date()
        start = today - timedelta(days=days - 1)
        with self.db.read() as conn:
            rows = conn.execute("""
                SELECT channel,provider,actual_model,requested_model,
                  COUNT(*) AS attempts, SUM(status='ok') AS passed, SUM(status='pending') AS pending,
                  SUM(seq>1) AS retries, SUM(usage_state IN ('complete','total_only')) AS known,
                  SUM(usage_state='complete') AS split,
                  SUM(CASE WHEN usage_state='complete' THEN input_tokens END) AS input,
                  SUM(CASE WHEN usage_state='complete' THEN output_tokens END) AS output,
                  SUM(CASE WHEN usage_state IN ('complete','total_only') THEN total_tokens END) AS total,
                  SUM(estimate_micro) AS estimate,
                  SUM(CASE WHEN estimate_micro IS NULL THEN reserved_micro ELSE 0 END) AS hold,
                  ROUND(AVG(latency_ms)) AS latency
                FROM ai_attempts WHERE usage_day BETWEEN ? AND ?
                GROUP BY channel,provider,actual_model,requested_model ORDER BY channel,provider,actual_model
            """, (start.isoformat(), today.isoformat())).fetchall()
            monthly = self._monthly(conn, today.isoformat())
        lines = [f"AI 用量（{start} 至 {today}，本机时区）"]
        if not rows:
            lines.append("暂无调用样本")
        total = known = pending = attempts = retries = 0
        for r in rows:
            attempts += r["attempts"]
            pending += r["pending"]
            known += r["known"]
            total += r["total"] or 0
            retries += r["retries"]
            name = r["actual_model"] or "未披露"
            label = {"local": "本地", "cli": "CLI", "api": "API"}.get(r["channel"], "其他")
            lines.append(f"{label} {r['provider']} · {name}（请求 {r['requested_model'] or '默认'}）"
                         f" 通过 {r['passed']}/{r['attempts']}，"
                         f"均耗 {int(r['latency']) if r['latency'] is not None else '未知'}ms")
            lines.append(f"  已知输入 {r['input'] if r['input'] is not None else '未知'}，"
                         f"输出 {r['output'] if r['output'] is not None else '未知'}，"
                         f"合计 {r['total'] if r['total'] is not None else '未知'} Token"
                         f"（总量覆盖 {r['known']}/{r['attempts']}，拆分 {r['split']}/{r['attempts']}）")
            if r["channel"] == "api":
                estimate = "未知" if r["estimate"] is None else f"{r['estimate']/1e6:.6f} 元"
                lines.append(f"  已估 {estimate}，另有待核预留 {r['hold']/1e6:.6f} 元")
        if attempts:
            lines.append(f"尝试 {attempts} 次（重试 {retries} 次，未结 {pending} 次），"
                         f"已知 {total if known else '未知'} Token，缺完整总量 {attempts-known} 次")
        if self.monthly_limit:
            lines.append(f"本月 API 预估及预留 {monthly/1e6:.6f}/{self.monthly_limit/1e6:.6f} 元")
        warning = self.budget_warning()
        if warning:
            lines.append(warning)
        return "\n".join(lines)
