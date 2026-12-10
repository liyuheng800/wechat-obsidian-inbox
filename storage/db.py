from __future__ import annotations

import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS households (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    meal_schedule_tpl TEXT NOT NULL,
    share_token TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
    id TEXT NOT NULL,
    household_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    age_group TEXT NOT NULL,
    role TEXT NOT NULL,
    child_age_years INTEGER,
    weixin_uid TEXT DEFAULT '',
    wxpusher_uid TEXT DEFAULT '',
    dietary_prefs TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (household_id, id),
    FOREIGN KEY (household_id) REFERENCES households(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS meal_attendance_overrides (
    household_id TEXT NOT NULL,
    meal_date TEXT NOT NULL,
    meal_type TEXT NOT NULL,
    diners_json TEXT NOT NULL,
    spec TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (household_id, meal_date, meal_type),
    FOREIGN KEY (household_id) REFERENCES households(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ingredients_inventory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT NOT NULL,
    std_name TEXT NOT NULL,
    raw_name TEXT NOT NULL,
    category TEXT NOT NULL,
    quantity REAL NOT NULL DEFAULT 1.0,
    unit TEXT NOT NULL DEFAULT '份',
    freshness_tier INTEGER NOT NULL DEFAULT 2,
    storage_zone TEXT NOT NULL DEFAULT '冷藏',
    status TEXT NOT NULL DEFAULT 'in_stock',
    updated_at TEXT NOT NULL,
    UNIQUE (household_id, std_name, status),
    FOREIGN KEY (household_id) REFERENCES households(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS meal_plans (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    week_start TEXT NOT NULL,
    status TEXT NOT NULL,
    low_stock_alert INTEGER NOT NULL DEFAULT 0,
    low_stock_reason TEXT NOT NULL DEFAULT '',
    plan_json TEXT NOT NULL,
    obsidian_path TEXT NOT NULL DEFAULT '',
    video_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    published_at TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (household_id) REFERENCES households(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS meal_plan_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT NOT NULL,
    meal_date TEXT NOT NULL,
    weekday_key TEXT NOT NULL,
    meal_type TEXT NOT NULL,
    diners_json TEXT NOT NULL,
    spec TEXT NOT NULL,
    dishes_json TEXT NOT NULL,
    elder_kid_tip TEXT NOT NULL DEFAULT '',
    audio_path TEXT NOT NULL DEFAULT '',
    image_path TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (plan_id) REFERENCES meal_plans(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS shopping_list_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT NOT NULL,
    std_name TEXT NOT NULL,
    aisle_category TEXT NOT NULL,
    needed_qty REAL NOT NULL,
    in_stock_qty REAL NOT NULL,
    to_buy_qty REAL NOT NULL,
    unit TEXT NOT NULL,
    buy_timing TEXT NOT NULL,
    is_staple_check INTEGER NOT NULL DEFAULT 0,
    is_bought INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (plan_id) REFERENCES meal_plans(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ai_provider_health (
    provider_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'healthy',
    fail_count INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    total_calls INTEGER NOT NULL DEFAULT 0,
    avg_latency_ms REAL NOT NULL DEFAULT 800.0,
    cooldown_until REAL NOT NULL DEFAULT 0.0,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_call_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    task_name TEXT NOT NULL,
    modality TEXT NOT NULL,
    complexity TEXT NOT NULL,
    chosen_provider TEXT NOT NULL,
    escalated_from TEXT NOT NULL DEFAULT '',
    latency_ms REAL NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

-- 愿望 2 预置表结构：日常事件点滴与财务收支流水
CREATE TABLE IF NOT EXISTS life_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    event_category TEXT NOT NULL,
    summary TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'family',
    obsidian_note_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (household_id) REFERENCES households(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    event_id INTEGER,
    tx_date TEXT NOT NULL,
    tx_type TEXT NOT NULL DEFAULT 'expense',
    amount REAL NOT NULL,
    category_l1 TEXT NOT NULL,
    category_l2 TEXT NOT NULL DEFAULT '',
    beneficiary_member_id TEXT NOT NULL DEFAULT '',
    visibility TEXT NOT NULL DEFAULT 'family',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (household_id) REFERENCES households(id) ON DELETE CASCADE,
    FOREIGN KEY (event_id) REFERENCES life_events(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_inv_household ON ingredients_inventory(household_id, status);
CREATE INDEX IF NOT EXISTS idx_plan_household ON meal_plans(household_id, week_start);
CREATE INDEX IF NOT EXISTS idx_plan_items_date ON meal_plan_items(plan_id, meal_date);
CREATE INDEX IF NOT EXISTS idx_ai_logs_time ON ai_call_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_ledger_date ON ledger_entries(household_id, tx_date);
"""


class Database:
    """线程安全的本地 SQLite 状态库（存放于 Obsidian Vault 同步目录之外）。"""

    def __init__(self, data_dir: Path, db_name: str = "family_hub.db"):
        self.data_dir = Path(data_dir).expanduser()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)
        except OSError:
            pass
        self.media_cache_dir = self.data_dir / "media_cache"
        self.media_cache_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / db_name
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA_SQL)
                conn.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                    ("schema_version", "2.1"),
                )
                conn.commit()
            finally:
                conn.close()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """事务上下文管理器：自动提交或回滚，并在同一进程内互斥写锁防 SQLITE_BUSY。"""
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def backup_to(self, dest_path: Path) -> Optional[Path]:
        """使用 SQLite 官方在线热备 API 生成一致性快照（供 monitor.py 每日归档打包）。"""
        if not self.db_path.exists():
            return None
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest_path.with_suffix(".tmp")
        with self._lock:
            src = self._connect()
            dst = sqlite3.connect(str(tmp))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(dest_path)
        return dest_path

    def cleanup_media_cache(self, keep_days: int = 14) -> int:
        """自动清理超过 keep_days 天的 TTS 音频与 MP4 视频缓存，保护 Mac mini 256GB 硬盘。"""
        if not self.media_cache_dir.exists():
            return 0
        cutoff = time.time() - max(1, keep_days) * 86400
        removed = 0
        for p in list(self.media_cache_dir.rglob("*")):
            if p.is_file():
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink()
                        removed += 1
                except OSError:
                    continue
        # 清理空子目录
        for p in sorted(self.media_cache_dir.rglob("*"), reverse=True):
            if p.is_dir():
                try:
                    next(p.iterdir())
                except StopIteration:
                    p.rmdir()
                except OSError:
                    pass
        return removed

    @staticmethod
    def now_iso() -> str:
        return datetime.now().isoformat(timespec="seconds")

    @staticmethod
    def new_share_token() -> str:
        """生成 128-bit URL 安全高熵令牌，用于适老化只读菜单页面的 Capability URL 鉴权。"""
        return secrets.token_urlsafe(16)
