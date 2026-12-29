from __future__ import annotations

import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional, Set

ALLOWED_MEDIA_CACHE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".mp3", ".m4a", ".mp4", ".wav", ".aiff", ".tmp"}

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
    inventory_ver INTEGER NOT NULL DEFAULT 0,
    schedule_ver INTEGER NOT NULL DEFAULT 0,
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
    unit TEXT NOT NULL DEFAULT '克',
    freshness_tier INTEGER NOT NULL DEFAULT 2,
    storage_zone TEXT NOT NULL DEFAULT '冷藏',
    status TEXT NOT NULL DEFAULT 'in_stock',
    updated_at TEXT NOT NULL,
    UNIQUE (household_id, std_name, unit, status),
    FOREIGN KEY (household_id) REFERENCES households(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS inventory_deductions (
    household_id TEXT NOT NULL,
    meal_date TEXT NOT NULL,
    meal_type TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    deducted_at TEXT NOT NULL,
    PRIMARY KEY (household_id, meal_date, meal_type),
    FOREIGN KEY (household_id) REFERENCES households(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS meal_plans (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    week_key TEXT NOT NULL,
    week_start TEXT NOT NULL,
    week_end TEXT NOT NULL,
    status TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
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
    display_buy_qty REAL NOT NULL DEFAULT 0.0,
    unit TEXT NOT NULL,
    display_unit TEXT NOT NULL DEFAULT '',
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
    config_hash TEXT NOT NULL DEFAULT '',
    state_epoch INTEGER NOT NULL DEFAULT 0,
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

CREATE TABLE IF NOT EXISTS background_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_type TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    last_error TEXT NOT NULL DEFAULT '',
    run_after TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recipe_visual_steps (
    recipe_slug TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    step_title TEXT NOT NULL,
    image_path TEXT NOT NULL,
    source TEXT NOT NULL,
    prompt_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (recipe_slug, step_index)
);

CREATE TABLE IF NOT EXISTS household_unit_overrides (
    household_id TEXT NOT NULL,
    std_name TEXT NOT NULL,
    unit TEXT NOT NULL,
    grams_per_unit REAL NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (household_id, std_name, unit)
);

CREATE INDEX IF NOT EXISTS idx_inv_household ON ingredients_inventory(household_id, status);
CREATE INDEX IF NOT EXISTS idx_plan_household_date ON meal_plans(household_id, status, week_start, week_end);
CREATE INDEX IF NOT EXISTS idx_plan_items_date ON meal_plan_items(plan_id, meal_date);
CREATE INDEX IF NOT EXISTS idx_shopping_plan_id ON shopping_list_items(plan_id);
CREATE INDEX IF NOT EXISTS idx_ai_logs_time ON ai_call_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_ledger_date ON ledger_entries(household_id, tx_date);
CREATE INDEX IF NOT EXISTS idx_bg_jobs_poll ON background_jobs(status, run_after);
"""


def _paths_overlap(p1: Path, p2: Path) -> bool:
    r1, r2 = p1.resolve(), p2.resolve()
    return r1 == r2 or r1 in r2.parents or r2 in r1.parents


class Database:
    """线程安全的本地 SQLite 状态库（严格隔离于 Obsidian Vault 同步目录之外）。"""

    def __init__(self, data_dir: Path, db_name: str = "family_hub.db", vault_dir: Optional[Path] = None):
        raw_dir = Path(data_dir).expanduser()
        if raw_dir.is_symlink():
            raise ValueError(f"安全限制：数据目录不能是符号链接：{raw_dir}")
        if vault_dir is not None:
            v_dir = Path(vault_dir).expanduser()
            if _paths_overlap(raw_dir, v_dir):
                raise ValueError(
                    f"安全限制：[storage] data_dir ({raw_dir}) 必须与 Obsidian 知识库 ({v_dir}) 完全分离，不能互为父子目录"
                )

        created_new = not raw_dir.exists()
        raw_dir.mkdir(parents=True, exist_ok=True)
        if created_new:
            try:
                os.chmod(raw_dir, 0o700)
            except OSError:
                pass
        self.data_dir = raw_dir.resolve()

        media_raw = raw_dir / "media_cache"
        if media_raw.is_symlink():
            raise ValueError(f"安全限制：媒体缓存目录不能是符号链接：{media_raw}")
        media_new = not media_raw.exists()
        media_raw.mkdir(parents=True, exist_ok=True)
        if media_new:
            try:
                os.chmod(media_raw, 0o700)
            except OSError:
                pass
        self.media_cache_dir = media_raw.resolve()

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

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, col: str, ddl_def: str) -> None:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl_def}")

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA_SQL)
                # 兼容已存在旧表结构的平滑列迁移
                self._ensure_column(conn, "households", "inventory_ver", "INTEGER NOT NULL DEFAULT 0")
                self._ensure_column(conn, "households", "schedule_ver", "INTEGER NOT NULL DEFAULT 0")
                self._ensure_column(conn, "meal_plans", "week_key", "TEXT NOT NULL DEFAULT ''")
                self._ensure_column(conn, "meal_plans", "week_end", "TEXT NOT NULL DEFAULT ''")
                self._ensure_column(conn, "meal_plans", "revision", "INTEGER NOT NULL DEFAULT 1")
                self._ensure_column(conn, "shopping_list_items", "display_buy_qty", "REAL NOT NULL DEFAULT 0.0")
                self._ensure_column(conn, "shopping_list_items", "display_unit", "TEXT NOT NULL DEFAULT ''")
                self._ensure_column(conn, "ai_provider_health", "config_hash", "TEXT NOT NULL DEFAULT ''")
                self._ensure_column(conn, "ai_provider_health", "state_epoch", "INTEGER NOT NULL DEFAULT 0")
                conn.execute(
                    "INSERT OR IGNORE INTO schema_meta(key, value) VALUES (?, ?)",
                    ("schema_version", "2.2"),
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

    @staticmethod
    def readonly_backup(db_file: Path, dest_path: Path) -> Optional[Path]:
        """只读打开现有 SQLite 数据库执行在线一致性热备（避免因迁移或写锁拖垮原有知识库备份）。"""
        db_file = Path(db_file).expanduser()
        if not db_file.is_file():
            return None
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest_path.with_suffix(".tmp")
        uri = f"file:{db_file.resolve().as_posix()}?mode=ro"
        src = sqlite3.connect(uri, uri=True, timeout=5.0)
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

    def backup_to(self, dest_path: Path) -> Optional[Path]:
        return self.readonly_backup(self.db_path, dest_path)

    def get_active_published_media_paths(self) -> Set[Path]:
        """收集当前所有已发布菜单仍在引用的媒体文件绝对路径，防止活跃跨周菜单媒体被 TTL 误清理。"""
        protected: Set[Path] = set()
        try:
            with self.read() as conn:
                p_rows = conn.execute(
                    "SELECT id, video_path FROM meal_plans WHERE status = 'published'"
                ).fetchall()
                for pr in p_rows:
                    if pr["video_path"]:
                        protected.add((self.media_cache_dir / pr["video_path"]).resolve())
                    i_rows = conn.execute(
                        "SELECT audio_path, image_path FROM meal_plan_items WHERE plan_id = ?",
                        (pr["id"],),
                    ).fetchall()
                    for ir in i_rows:
                        for key in ("audio_path", "image_path"):
                            if ir[key]:
                                protected.add((self.media_cache_dir / ir[key]).resolve())
        except Exception:
            pass
        return protected

    def cleanup_media_cache(self, keep_days: int = 14) -> int:
        """
        安全清理超过 keep_days 天的媒体缓存（保护 256GB 硬盘）：
        - 严格拒绝符号链接越界
        - 仅删除允许的音视频/图片缓存后缀，绝不触碰任何 Markdown 或外部文件
        - 自动跳过当前已发布菜单仍在引用的媒体文件
        """
        if not self.media_cache_dir.exists() or self.media_cache_dir.is_symlink():
            return 0
        protected = self.get_active_published_media_paths()
        cutoff = time.time() - max(1, keep_days) * 86400
        removed = 0

        for root, dirs, files in os.walk(self.media_cache_dir, topdown=True, followlinks=False):
            root_p = Path(root)
            # 过滤掉任何符号链接子目录，绝不跟随进入
            dirs[:] = [d for d in dirs if not (root_p / d).is_symlink()]
            for fname in files:
                fp = root_p / fname
                if fp.is_symlink():
                    continue
                if fp.suffix.lower() not in ALLOWED_MEDIA_CACHE_EXTS:
                    continue
                try:
                    resolved = fp.resolve()
                    if self.media_cache_dir not in resolved.parents:
                        continue
                    if resolved in protected:
                        continue
                    if fp.stat().st_mtime < cutoff:
                        fp.unlink()
                        removed += 1
                except OSError:
                    continue

        for root, dirs, _ in os.walk(self.media_cache_dir, topdown=False, followlinks=False):
            for d in dirs:
                dp = Path(root) / d
                if dp.is_symlink():
                    continue
                try:
                    next(dp.iterdir())
                except StopIteration:
                    try:
                        dp.rmdir()
                    except OSError:
                        pass
                except OSError:
                    pass
        return removed

    @staticmethod
    def now_iso() -> str:
        return datetime.now().isoformat(timespec="seconds")

    @staticmethod
    def new_share_token() -> str:
        return secrets.token_urlsafe(16)
