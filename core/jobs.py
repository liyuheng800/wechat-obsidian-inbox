"""V3.1 SQLite 持久化后台任务队列（background_jobs + JobRunner）。

设计目标：
- 将 /定稿 后的媒体渲染、步骤图生成、Obsidian 投影、WxPusher 推送等重耗时 IO 彻底从交互主路径解耦；
- 支持按 idempotency_key 幂等入队、指数退避重试、超次进入 dead 死信队列（绝不阻塞其他任务）；
- 支持管理员通过 PWA/监控大盘查看任务队列与一键重试死信任务；
- 支持单测同步调用 drain_all() 确定性消费。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from core.observability import GLOBAL_METRICS
from storage.db import Database

log = logging.getLogger("kb-bot")


class JobRunner:
    """基于 SQLite background_jobs 表的轻量级持久化任务队列执行器。"""

    def __init__(self, db: Database, *, poll_interval: float = 0.5):
        self.db = db
        self.poll_interval = max(0.1, float(poll_interval))
        self._handlers: Dict[str, Callable[[Dict[str, Any]], Any]] = {}
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def register(self, job_type: str, handler: Callable[[Dict[str, Any]], Any]) -> None:
        self._handlers[str(job_type)] = handler

    def enqueue(
        self,
        job_type: str,
        idempotency_key: str,
        payload: Dict[str, Any],
        *,
        max_attempts: int = 3,
        delay_seconds: float = 0.0,
        reopen_done: bool = False,
        conn: Any = None,
    ) -> int:
        """幂等入队：同 idempotency_key 若已存在（pending/running）直接返回原 ID；reopen_done=True 时允许把已 done/dead 任务重新调度。"""
        now_dt = datetime.now()
        now_iso = now_dt.isoformat(timespec="seconds")
        run_after = (now_dt + timedelta(seconds=max(0.0, delay_seconds))).isoformat(timespec="seconds")
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)

        def _do(c: Any) -> int:
            existing = c.execute(
                "SELECT id, status FROM background_jobs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing:
                if reopen_done and existing["status"] in ("done", "dead"):
                    c.execute(
                        """UPDATE background_jobs
                           SET payload_json = ?, status = 'pending', attempts = 0,
                               last_error = '', run_after = ?, updated_at = ?
                           WHERE id = ?""",
                        (payload_json, run_after, now_iso, existing["id"]),
                    )
                return int(existing["id"])
            cur = c.execute(
                """INSERT INTO background_jobs(
                   job_type, idempotency_key, payload_json, status, attempts, max_attempts,
                   last_error, run_after, created_at, updated_at)
                   VALUES (?, ?, ?, 'pending', 0, ?, '', ?, ?, ?)""",
                (job_type, idempotency_key, payload_json, max(1, int(max_attempts)), run_after, now_iso, now_iso),
            )
            return int(cur.lastrowid)

        if conn is not None:
            job_id = _do(conn)
        else:
            with self.db.tx() as c:
                job_id = _do(c)
        self._wake_event.set()
        return job_id

    def record_dead_letter(
        self,
        job_type: str,
        idempotency_key: str,
        payload: Dict[str, Any],
        error_msg: str,
    ) -> int:
        """将同步路径中已经明确失败且不应阻塞后续记录的子任务写入 dead 死信表以便大盘告警与重试。"""
        now_iso = datetime.now().isoformat(timespec="seconds")
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self.db.tx() as conn:
            existing = conn.execute(
                "SELECT id FROM background_jobs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing:
                conn.execute(
                    """UPDATE background_jobs
                       SET payload_json = ?, status = 'dead', attempts = max_attempts,
                           last_error = ?, updated_at = ?
                       WHERE id = ?""",
                    (payload_json, str(error_msg)[:500], now_iso, existing["id"]),
                )
                return int(existing["id"])
            cur = conn.execute(
                """INSERT INTO background_jobs(
                   job_type, idempotency_key, payload_json, status, attempts, max_attempts,
                   last_error, run_after, created_at, updated_at)
                   VALUES (?, ?, ?, 'dead', 3, 3, ?, ?, ?, ?)""",
                (job_type, idempotency_key, payload_json, str(error_msg)[:500], now_iso, now_iso, now_iso),
            )
            return int(cur.lastrowid)

    def mark_done_record(
        self,
        job_type: str,
        idempotency_key: str,
        payload: Dict[str, Any],
    ) -> int:
        """记录一条同步已完成的任务审计条目（便于运维大盘统一观测）。"""
        now_iso = datetime.now().isoformat(timespec="seconds")
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self.db.tx() as conn:
            existing = conn.execute(
                "SELECT id FROM background_jobs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE background_jobs SET status = 'done', last_error = '', updated_at = ? WHERE id = ?",
                    (now_iso, existing["id"]),
                )
                return int(existing["id"])
            cur = conn.execute(
                """INSERT INTO background_jobs(
                   job_type, idempotency_key, payload_json, status, attempts, max_attempts,
                   last_error, run_after, created_at, updated_at)
                   VALUES (?, ?, ?, 'done', 1, 3, '', ?, ?, ?)""",
                (job_type, idempotency_key, payload_json, now_iso, now_iso, now_iso),
            )
            return int(cur.lastrowid)

    def recover_stale_running(self, *, lease_seconds: int = 300) -> int:
        """启动恢复或租约超时恢复：将意外中断遗留在 running 状态的任务安全回退为 pending（或超次进 dead）。"""
        now_dt = datetime.now()
        now_iso = now_dt.isoformat(timespec="seconds")
        cutoff = (now_dt - timedelta(seconds=max(0, int(lease_seconds)))).isoformat(timespec="seconds")
        recovered = 0
        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            stale = conn.execute(
                "SELECT id, attempts, max_attempts FROM background_jobs WHERE status = 'running' AND updated_at <= ?",
                (cutoff,),
            ).fetchall()
            for r in stale:
                new_status = "dead" if int(r["attempts"]) >= int(r["max_attempts"]) else "pending"
                conn.execute(
                    """UPDATE background_jobs
                       SET status = ?, last_error = ?, run_after = ?, updated_at = ?
                       WHERE id = ?""",
                    (new_status, "进程重启或执行租约超时，已自动恢复", now_iso, now_iso, r["id"]),
                )
                recovered += 1
        return recovered

    def _claim_one(self, *, now_iso: Optional[str] = None, job_types: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
        self.recover_stale_running(lease_seconds=300)
        now_str = now_iso or datetime.now().isoformat(timespec="seconds")
        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if job_types:
                placeholders = ",".join("?" for _ in job_types)
                row = conn.execute(
                    f"""SELECT * FROM background_jobs
                        WHERE status = 'pending' AND run_after <= ? AND job_type IN ({placeholders})
                        ORDER BY run_after ASC, id ASC LIMIT 1""",
                    [now_str, *job_types],
                ).fetchone()
            else:
                row = conn.execute(
                    """SELECT * FROM background_jobs
                       WHERE status = 'pending' AND run_after <= ?
                       ORDER BY run_after ASC, id ASC LIMIT 1""",
                    (now_str,),
                ).fetchone()
            if not row:
                return None
            conn.execute(
                """UPDATE background_jobs
                   SET status = 'running', attempts = attempts + 1, updated_at = ?
                   WHERE id = ?""",
                (now_str, row["id"]),
            )
            data = dict(row)
            data["attempts"] = int(row["attempts"]) + 1
            return data

    def _execute_handler(self, handler: Callable[[Dict[str, Any]], Any], payload: Dict[str, Any]) -> Any:
        result = handler(payload)
        if inspect.isawaitable(result):
            return asyncio.run(result)
        return result

    def run_once(self, *, force_due: bool = False) -> Optional[Dict[str, Any]]:
        """领取并执行一条到期任务；返回执行结果摘要，若无到期任务返回 None。"""
        now_iso = "9999-12-31T23:59:59" if force_due else datetime.now().isoformat(timespec="seconds")
        registered = list(self._handlers.keys())
        if not registered:
            return None
        job = self._claim_one(now_iso=now_iso, job_types=registered)
        if not job:
            return None

        job_id = int(job["id"])
        job_type = str(job["job_type"])
        handler = self._handlers[job_type]
        try:
            payload = json.loads(job["payload_json"] or "{}")
            self._execute_handler(handler, payload)
            done_iso = datetime.now().isoformat(timespec="seconds")
            with self.db.tx() as conn:
                conn.execute(
                    "UPDATE background_jobs SET status = 'done', last_error = '', updated_at = ? WHERE id = ?",
                    (done_iso, job_id),
                )
            GLOBAL_METRICS.inc("background_jobs_done_total", job_type=job_type)
            return {"id": job_id, "job_type": job_type, "status": "done"}
        except Exception as exc:
            err_text = f"{type(exc).__name__}: {exc}"[:500]
            attempts = int(job["attempts"])
            max_attempts = int(job["max_attempts"])
            now_dt = datetime.now()
            now_s = now_dt.isoformat(timespec="seconds")
            if attempts >= max_attempts:
                new_status = "dead"
                next_run = now_s
                GLOBAL_METRICS.inc("background_jobs_dead_total", job_type=job_type)
                log.warning("后台任务 #%d (%s) 已达最大重试次数并进入死信队列：%s", job_id, job_type, err_text)
            else:
                new_status = "pending"
                backoff = min(300, 2 ** attempts)
                next_run = (now_dt + timedelta(seconds=backoff)).isoformat(timespec="seconds")
                GLOBAL_METRICS.inc("background_jobs_retry_total", job_type=job_type)
                log.info("后台任务 #%d (%s) 第 %d 次失败，%ds 后重试：%s", job_id, job_type, attempts, backoff, err_text)
            with self.db.tx() as conn:
                conn.execute(
                    """UPDATE background_jobs
                       SET status = ?, last_error = ?, run_after = ?, updated_at = ?
                       WHERE id = ?""",
                    (new_status, err_text, next_run, now_s, job_id),
                )
            return {"id": job_id, "job_type": job_type, "status": new_status, "error": err_text}

    def drain_all(self, *, max_steps: int = 200, force_due: bool = False) -> List[Dict[str, Any]]:
        """同步消费所有到期任务直至队列清空（主要供单元测试与离线验证使用）。"""
        results: List[Dict[str, Any]] = []
        for _ in range(max_steps):
            res = self.run_once(force_due=force_due)
            if res is None:
                break
            results.append(res)
        return results

    def retry_dead_job(self, job_id: int) -> bool:
        """管理员手动重试死信或卡死任务。"""
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self.db.tx() as conn:
            cur = conn.execute(
                """UPDATE background_jobs
                   SET status = 'pending', attempts = 0, last_error = '', run_after = ?, updated_at = ?
                   WHERE id = ? AND status IN ('dead', 'pending', 'running')""",
                (now_iso, now_iso, int(job_id)),
            )
            ok = cur.rowcount > 0
        if ok:
            self._wake_event.set()
        return ok

    def list_jobs(self, *, status: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        with self.db.read() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM background_jobs WHERE status = ? ORDER BY updated_at DESC, id DESC LIMIT ?",
                    (status, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM background_jobs ORDER BY updated_at DESC, id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> Dict[str, int]:
        counts = {"pending": 0, "running": 0, "done": 0, "dead": 0}
        with self.db.read() as conn:
            for r in conn.execute("SELECT status, COUNT(*) AS cnt FROM background_jobs GROUP BY status").fetchall():
                counts[str(r["status"])] = int(r["cnt"])
        return counts

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            did_work = False
            try:
                res = self.run_once(force_due=False)
                did_work = res is not None
            except Exception as exc:
                log.warning("JobRunner 轮询异常：%s", type(exc).__name__)
            if not did_work:
                self._wake_event.wait(timeout=self.poll_interval)
                self._wake_event.clear()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="bg-job-runner", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
