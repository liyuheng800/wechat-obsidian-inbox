#!/usr/bin/env python3
"""
巡检、告警、日报、备份。由 launchd 每 30 分钟运行一次（install.sh 会自动设置）。

每次运行：
  1. 检查机器人、数据库、Tailscale、Obsidian、硬盘、备份是否正常
     - 能自己修好的先尝试修复（重启数据库、重新打开 Obsidian、恢复 Tailscale 的 HTTPS 共享）
     - 修不好的发邮件告警；同一个问题 12 小时内不重复发；恢复后发一封“已恢复”
  2. 到了凌晨（默认 3 点后）且今天还没备份 → 备份知识库，保留 30 天
  3. 到了早上（默认 8 点后）且今天还没发日报 → 发日报

手动用法（在程序所在文件夹里运行）：
  .venv/bin/python monitor.py --test-email   发一封测试邮件
  .venv/bin/python monitor.py --check        立即巡检并打印结果（不发告警）
  .venv/bin/python monitor.py --backup       立即备份
  .venv/bin/python monitor.py --report       立即发一份日报
"""
import argparse
import base64
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import time
import urllib.request
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
import bot as core  # noqa: E402
sys.modules.setdefault("bot", core)
from notify import Notifier  # noqa: E402

log = logging.getLogger("kb-bot")

LABEL_BOT = "com.kb.wecom-bot"
CRED_FILE = Path.home() / ".kb-livesync" / "credentials.txt"
REALERT_HOURS = 12
BOT_STALE_MINUTES = 15
TAILSCALE_CANDIDATES = ["/Applications/Tailscale.app/Contents/MacOS/Tailscale",
                        "/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale"]
BREW_CANDIDATES = ["/opt/homebrew/bin/brew", "/usr/local/bin/brew"]


def _run(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return -1, str(e)


def _first(paths):
    return next((p for p in paths if Path(p).exists()), None)


def _http_ok(url, user=None, pw=None, timeout=10):
    req = urllib.request.Request(url)
    if user:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         urllib.request.HTTPSHandler(context=core.SSL_CTX))
    try:
        with opener.open(req, timeout=timeout) as r:
            return 200 <= r.status < 300, ""
    except Exception as e:
        return False, str(e)[:200]


def _couch_cred():
    d = {}
    if CRED_FILE.exists():
        for line in CRED_FILE.read_text("utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip()
    return d.get("COUCH_USER"), d.get("COUCH_PASS")


# ───────────────────────────── 备份 ─────────────────────────────

def do_backup(cfg) -> Path:
    """把知识库和机器人配置打包成 tar.gz，校验后保留最近 keep_days 天。"""
    dest = cfg.backup_dir
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    final = dest / f"知识库-{stamp}.tar.gz"
    tmp = dest / f".{final.name}.part"
    vault = cfg.vault

    big = cfg.backup_big_file_mb * 1048576
    big_dir = dest / "大文件"
    copied = []

    def skip(ti):
        name = Path(ti.name).name
        if name.endswith((".tmp", ".part")) or name == ".DS_Store":
            return None
        # 大文件（长视频等）不放进每天的压缩包，否则 30 份备份会占掉几十 GB；
        # 改为在「大文件」文件夹里只存一份，已经存过的不再复制
        if ti.isfile() and big and ti.size >= big:
            src = vault.parent / ti.name
            dst = big_dir / ti.name
            if not (dst.exists() and dst.stat().st_size == ti.size):
                dst.parent.mkdir(parents=True, exist_ok=True)
                part = dst.with_name(f".{dst.name}.part")
                shutil.copy2(src, part)
                part.replace(dst)
                copied.append(ti.name)
            return None
        return ti

    try:
        with tarfile.open(tmp, "w:gz") as tar:
            tar.add(vault, arcname=vault.name, filter=skip)
            conf = BASE_DIR / "config.toml"
            if conf.exists():
                tar.add(conf, arcname="机器人配置/config.toml")
            # 隔离只读热备家庭数据库：即使家庭数据库损坏或繁忙，也绝不中断原有知识库 Markdown 备份
            db_file = cfg.data_dir / "family_hub.db"
            if db_file.is_file():
                snap = dest / ".family_hub_snapshot.db"
                try:
                    from storage.db import Database
                    if Database.readonly_backup(db_file, snap):
                        tar.add(snap, arcname="机器人数据/family_hub.db")
                except Exception:
                    log.error("家庭数据库快照备份失败，保留知识库笔记备份")
                finally:
                    snap.unlink(missing_ok=True)
        # 校验：能完整读一遍、且包含笔记
        with tarfile.open(tmp, "r:gz") as tar:
            names = tar.getnames()
        if not any(n.endswith(".md") for n in names):
            tmp.unlink(missing_ok=True)
            raise RuntimeError("备份里没有任何笔记，可能知识库路径不对")
        tmp.replace(final)
        os.chmod(final, 0o600)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

    cutoff = time.time() - cfg.backup_keep_days * 86400
    for old in dest.glob("知识库-*.tar.gz"):
        if old.stat().st_mtime < cutoff:
            old.unlink()
    log.info("备份完成，%.1f MB，新增大文件 %d 个", final.stat().st_size / 1e6, len(copied))
    return final


def latest_backup(cfg):
    files = sorted(cfg.backup_dir.glob("知识库-*.tar.gz"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


# ───────────────────────────── 巡检 ─────────────────────────────

class Check:
    def __init__(self, key, name, ok, detail="", fixed=""):
        self.key, self.name, self.ok, self.detail, self.fixed = key, name, ok, detail, fixed


# 各探针返回的名称、原始异常、命令输出、路径和 URL 都不进入邮件、日志或持久化告警状态。
_CHECKS = {
    "bot": ("机器人", "收件可能延迟，请在本机检查登录和后台服务。"),
    "bot_relogin": ("微信会话登录", "P0 紧急：微信会话已失效，机器人暂停收消息，请立即扫描邮箱二维码或运行 bot.py --login 重新登录。"),
    "couchdb": ("同步数据库", "跨设备同步可能暂停，请检查本机数据库服务。"),
    "tailscale": ("Tailscale", "远程同步可能暂停，请检查设备连接和共享状态。"),
    "tailscale_key": ("Tailscale 密钥", "密钥即将过期，请检查设备授权。"),
    "obsidian": ("Obsidian", "笔记同步可能暂停，请检查本机应用。"),
    "disk": ("硬盘", "剩余空间不足，请尽快释放空间。"),
    "backup": ("备份", "近期缺少有效备份，请检查备份和剩余空间。"),
    "backup_failed": ("备份任务", "备份失败，下次巡检会重试，请检查本机磁盘和写入权限。"),
    "monitor": ("巡检程序", "部分检查未能完成，请在本机核对服务状态。"),
    "family_monitor": ("家庭监控", "监控不完整，请检查家庭助手和状态库。"),
    "family_cleanup": ("家庭数据清理", "过期数据未能全部清理，将重试，请核对保留设置与权限。"),
    "family_queue": ("家庭收件", "有收件超过十五分钟未处理完，请核对积压，避免重复提交。"),
    "family_budget": ("按量预算", "本月已使用或预留达到预警线或上限，请检查用量和未决费用。"),
    "family_pending": ("用量核对", "有付费调用尚无完整回报，已保留预留额，请核对账单。"),
    "family_ai": ("模型服务", "部分节点暂停使用或连续失败，请检查授权、余额与本地服务。"),
    "family_denied": ("访问控制", "短时间内多次拒绝访问，请核查家庭账号授权。"),
}


def _public(check):
    key = check.key if check.key in _CHECKS else "monitor"
    name, issue = _CHECKS[key]
    status = "已自动恢复" if check.fixed else "未发现异常"
    return Check(key, name, check.ok, status if check.ok else issue, status if check.fixed else "")


def _launchctl_bot_pid(out: str):
    """解析 `launchctl list` 输出，核对 LABEL_BOT 是否存在且具备真实运行中的数字 PID（而非 '-'）。"""
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] == LABEL_BOT:
            return int(parts[0]) if parts[0].isdigit() else None
        if len(parts) == 1 and parts[0] == LABEL_BOT:
            return 1
    return False  # 表示完全未加载


def check_bot(cfg):
    code, out = _run(["/bin/launchctl", "list"])
    if code == 0:
        pid_state = _launchctl_bot_pid(out)
        if pid_state is False:
            return Check("bot", "机器人", False, f"后台服务没有加载。在 Mac mini 上运行 {BASE_DIR}/install.sh 重新安装")
        if pid_state is None:
            return Check("bot", "机器人", False, "后台服务已加载但无运行中 PID（进程可能已崩溃退出）")

    st_file = BASE_DIR / "status.json"
    if not st_file.exists():
        return Check("bot", "机器人", False, "没有状态心跳文件，机器人可能没在运行。查看日志：~/Library/Logs/kb-wecom-bot.log")
    st = json.loads(st_file.read_text("utf-8"))
    state = st.get("state")
    if cfg.channel == "weixin" and state == "relogin":
        # 修复盲区：relogin 状态下已停收所有消息，必须产生明确 P0 异常告警，绝不洗白为正常！
        return Check("bot_relogin", "微信会话登录", False, "微信会话失效，等待重新扫码（二维码已发到邮箱）")
    if state == "paused":
        return Check("bot", "机器人", True, "微信会话暂时失效，按官方做法暂停中，会自动重试")
    if state == "error":
        return Check("bot", "机器人", False, f"通道处于异常状态：{st.get('detail') or '无'}")
    age = (time.time() - st.get("last_ok", 0)) / 60
    if age > BOT_STALE_MINUTES:
        return Check("bot", "机器人", False,
                     f"已经 {age:.0f} 分钟没有成功心跳（通道：{cfg.channel}）。最近的错误：{st.get('detail') or '无'}")
    return Check("bot", "机器人", True, f"在线（{cfg.channel}）")


def check_couchdb(fix=True):
    user, pw = _couch_cred()
    if not user:
        return Check("couchdb", "同步数据库", True, "未安装 LiveSync 数据库，跳过")
    ok, err = _http_ok("http://127.0.0.1:5984/_up", user, pw)
    if ok:
        return Check("couchdb", "同步数据库", True, "正常")
    fixed = ""
    brew = _first(BREW_CANDIDATES)
    if fix and brew:
        _run([brew, "services", "restart", "couchdb"], timeout=60)
        for _ in range(15):
            time.sleep(2)
            if _http_ok("http://127.0.0.1:5984/_up", user, pw)[0]:
                return Check("couchdb", "同步数据库", True, "曾无响应，已自动重启恢复", fixed="已自动重启数据库")
        fixed = "尝试自动重启，但没有恢复"
    return Check("couchdb", "同步数据库", False, f"数据库无响应（{err}）。{fixed}")


def tailscale_status(retries=3):
    """返回 (tailscale 程序路径, status 字典或 None, 出错信息)。
    只解析 stdout：tailscale 偶尔往 stderr 打警告（比如版本不一致），混进来会导致 JSON 解析失败。
    命令行偶尔会超时或返回非 0（例如刚从睡眠唤醒），所以失败时隔几秒重试。"""
    ts = _first(TAILSCALE_CANDIDATES)
    if not ts:
        return None, None, ""
    err = ""
    for i in range(retries):
        if i:
            time.sleep(5)
        try:
            r = subprocess.run([ts, "status", "--json"], capture_output=True, text=True, timeout=30)
        except Exception as e:
            err = str(e)
            continue
        if r.returncode != 0:
            err = (r.stderr or r.stdout or f"退出码 {r.returncode}").strip()
            continue
        try:
            return ts, json.loads(r.stdout), ""
        except ValueError:
            err = "输出不是 JSON：" + (r.stdout or r.stderr or "").strip()[:120]
    return ts, None, err[:200]


def _ts_host(st=None):
    """上次成功时记下 Mac mini 的域名；tailscale 命令失灵时用它直接测 HTTPS。"""
    f = BASE_DIR / "tailscale_host.txt"
    host = (((st or {}).get("Self") or {}).get("DNSName") or "").rstrip(".")
    if host:
        try:
            if not f.exists() or f.read_text().strip() != host:
                f.write_text(host)
        except OSError:
            pass
        return host
    try:
        return f.read_text().strip()
    except OSError:
        return ""


def check_tailscale(fix=True):
    ts, st, err = tailscale_status()
    if not ts:
        return Check("tailscale", "Tailscale", True, "未安装，跳过")
    user, pw = _couch_cred()
    host = _ts_host(st)
    if not st or st.get("BackendState") != "Running":
        state = st.get("BackendState") if st else "未知"
        # 命令行查不到状态，但其他设备实际能连上数据库，就不算故障（最终目的是同步可用）
        if st is None and user and host:
            ok, _ = _http_ok(f"https://{host}/_up", user, pw, timeout=20)
            if ok:
                return Check("tailscale", "Tailscale", True,
                             "在线（tailscale 命令暂时没有响应，但 HTTPS 访问数据库正常）")
        why = f"；命令输出：{err}" if err else ""
        return Check("tailscale", "Tailscale", False,
                     f"Tailscale 没有连接（状态：{state}{why}）。请通过屏幕共享检查 Tailscale 是否已登录")
    detail = "在线"
    if user and host:
        url = f"https://{host}/_up"
        ok, err = _http_ok(url, user, pw, timeout=20)
        if not ok and fix:
            _run([ts, "serve", "--bg", "5984"])
            time.sleep(3)
            ok, err2 = _http_ok(url, user, pw, timeout=20)
            if ok:
                return Check("tailscale", "Tailscale", True, detail + "；HTTPS 共享曾中断，已自动恢复",
                             fixed="已恢复 Tailscale HTTPS 共享")
        if not ok:
            return Check("tailscale", "Tailscale", False,
                         f"其他设备无法通过 {url} 访问数据库（{err}），MacBook 和手机将无法同步")
    return Check("tailscale", "Tailscale", True, detail)


def check_tailscale_key():
    _, st, _ = tailscale_status(retries=1)
    exp = ((st or {}).get("Self") or {}).get("KeyExpiry")
    if not exp:
        return Check("tailscale_key", "Tailscale 密钥", True, "不会过期" if st else "未知")
    try:
        days = (datetime.fromisoformat(exp.replace("Z", "+00:00")) - datetime.now().astimezone()).days
    except ValueError:
        return Check("tailscale_key", "Tailscale 密钥", True, f"过期时间 {exp}")
    if days < 14:
        return Check("tailscale_key", "Tailscale 密钥", False,
                     f"Mac mini 的 Tailscale 密钥 {days} 天后过期，过期后同步会中断。"
                     "请到 login.tailscale.com → Machines → Mac mini → … → Disable key expiry")
    return Check("tailscale_key", "Tailscale 密钥", True, f"{days} 天后过期（建议在后台关闭密钥过期）")


def check_obsidian(fix=True):
    if sys.platform != "darwin":
        return Check("obsidian", "Obsidian", True, "非 macOS，跳过")
    code, _ = _run(["/usr/bin/pgrep", "-x", "Obsidian"])
    if code == 0:
        return Check("obsidian", "Obsidian", True, "运行中")
    if fix:
        _run(["/usr/bin/open", "-ga", "Obsidian"])
        time.sleep(15)
        if _run(["/usr/bin/pgrep", "-x", "Obsidian"])[0] == 0:
            return Check("obsidian", "Obsidian", True, "曾被关闭，已自动重新打开", fixed="已自动重新打开 Obsidian")
    return Check("obsidian", "Obsidian", False,
                 "Obsidian 没有运行，机器人新存的笔记暂时不会同步到其他设备")


def check_disk(cfg):
    free = shutil.disk_usage(Path.home()).free / 1e9
    if free < cfg.min_free_gb:
        return Check("disk", "硬盘", False, f"剩余空间只有 {free:.1f} GB")
    return Check("disk", "硬盘", True, f"剩余 {free:.0f} GB")


def check_backup(cfg):
    b = latest_backup(cfg)
    if not b:
        return Check("backup", "备份", True, "还没有备份（今天凌晨会自动执行）")
    hours = (time.time() - b.stat().st_mtime) / 3600
    if hours > 30:
        return Check("backup", "备份", False, f"最近一次备份是 {hours:.0f} 小时前，备份可能出问题了")
    return Check("backup", "备份", True, f"{datetime.fromtimestamp(b.stat().st_mtime):%m-%d %H:%M}（{b.stat().st_size / 1e6:.1f} MB）")


def run_checks(cfg, fix=True):
    checks = []
    for fn in (lambda: check_bot(cfg), lambda: check_couchdb(fix), lambda: check_tailscale(fix),
               check_tailscale_key, lambda: check_obsidian(fix), lambda: check_disk(cfg), lambda: check_backup(cfg)):
        try:
            checks.append(fn())
        except Exception:
            log.warning("巡检项出错")
            checks.append(Check("monitor", "巡检程序", False))
    return checks


# ───────────────────────────── 家庭助手 ─────────────────────────────

def _family_enabled(cfg):
    return (getattr(cfg, "family_assistant", None) or {}).get("enabled") is True


def _household(cfg):
    return str((getattr(cfg, "household", None) or {}).get("id", "")).strip() or "home_default"


@contextmanager
def _family_db(cfg, write=False):
    # 巡检绝不建库、迁移、重置模型健康状态或触发网络探测。
    from storage.db import _paths_overlap
    data = Path(cfg.data_dir)
    path = data / "family_hub.db"
    if data.is_symlink() or path.is_symlink() or _paths_overlap(data, cfg.vault):
        raise ValueError("家庭状态库路径不安全")
    uri = path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


def _ai_unhealthy(db, now):
    return db.execute("""SELECT count(*) FROM ai_provider_health
        WHERE status='exhausted' OR cooldown_until>? OR fail_count>=3""", (now.timestamp(),)).fetchone()[0]


def family_checks(cfg, now):
    if not _family_enabled(cfg):
        return []
    try:
        # 与网关共享预算精度和预留算法，避免初始化会写库的路由器。
        from ai_gateway.usage import _limit, UsageLedger
        policy = (getattr(cfg, "ai", None) or {}).get("policy") or {}
        limit = _limit(policy.get("monthly_budget_cny"))
        limit_usd = _limit(policy.get("monthly_budget_usd"))
        warn_usd = _limit(policy.get("warn_budget_usd", 75.0 if limit_usd else 0))
        hid = _household(cfg)
        delay = now - timedelta(minutes=15)
        with _family_db(cfg) as db:
            used = UsageLedger._monthly(db, now.date().isoformat(), "CNY")
            used_usd = UsageLedger._monthly(db, now.date().isoformat(), "USD") if limit_usd else 0
            budget_bad = bool(
                (limit and used * 5 >= limit * 4)
                or (limit_usd and used_usd >= (warn_usd or int(limit_usd * 0.8)))
            )
            stale = db.execute("""SELECT count(*) FROM family_receipts WHERE household=?
                  AND status IN ('received','legacy_started') AND received<?""",
                  (hid, delay.isoformat())).fetchone()[0]
            unsettled = db.execute("""SELECT count(*) FROM ai_attempts WHERE channel='api'
                  AND estimate_micro IS NULL AND reserved_micro>0 AND started_utc<?""",
                  (delay.astimezone(timezone.utc).isoformat(),)).fetchone()[0]
            denied = db.execute("""SELECT count(*) FROM family_audit WHERE household=?
                  AND decision IN ('denied','unbound','legacy_denied','chat_denied') AND created>=?""",
                  (hid, (now - timedelta(minutes=30)).isoformat())).fetchone()[0]
            alarms = {"family_ai": _ai_unhealthy(db, now), "family_queue": stale,
                      "family_budget": budget_bad,
                      "family_pending": unsettled, "family_denied": denied >= 3}
            return [Check(key, "", False) for key, bad in alarms.items() if bad]
    except Exception:
        return [Check("family_monitor", "", False)]


def cleanup_family(cfg, now):
    """保留幂等凭据、业务数据、审计、未决调用与当月预算。仅清理专用目录中的隔离件。"""
    if not _family_enabled(cfg):
        return 0, 0
    keep = cfg.family_assistant.get("telemetry_keep_days", 30)
    files_keep = cfg.family_assistant.get("unprocessed_keep_days", 7)
    if any(type(n) is not int or n < 1 for n in (keep, files_keep)):
        raise ValueError("无效的保留期")
    cutoff = now - timedelta(days=keep)
    files_cutoff = (now - timedelta(days=files_keep)).timestamp()
    with _family_db(cfg, write=True) as db:
        db.execute("DELETE FROM ai_call_logs WHERE created_at<?", (cutoff.isoformat(),))
        db.execute("DELETE FROM ai_route_decisions WHERE created_utc<?",
                   (cutoff.astimezone(timezone.utc).isoformat(),))
        db.execute("""DELETE FROM ai_attempts WHERE usage_day<? AND status!='pending'
                  AND (channel!='api' OR estimate_micro IS NOT NULL)""",
                  (min(cutoff.date(), now.date().replace(day=1)).isoformat(),))
        removed = db.total_changes
    folder = cfg.data_dir / "unprocessed"
    files = 0
    if folder.is_symlink():
        raise ValueError("隔离目录无效")
    if folder.is_dir():
        # 锁定目录句柄，拒绝符号链接。只碰 FamilyAssistant._retain 生成的名称。
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in os.listdir(fd):
                if not re.fullmatch(r"[0-9a-f]{64}-[0-9]+(?:\.[^./]+)?", name):
                    continue
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_mtime < files_cutoff:
                    os.unlink(name, dir_fd=fd)
                    files += 1
        finally:
            os.close(fd)
    return removed, files


def _daily_family(db, cfg, day):
    start, end = day.date().isoformat(), (day.date() + timedelta(days=1)).isoformat()
    requests, actions, failed, unknown, wx, local, missing = db.execute("""
        SELECT count(DISTINCT request_id), total(action_count),
               total(status IN ('failed','legacy_started')), total(reply_status='unknown'),
               total(transcription='weixin'), total(transcription='local'), total(transcription='failed')
        FROM family_receipts WHERE household=? AND received>=? AND received<?
        AND status NOT IN ('stats','followup')""", (_household(cfg), start, end)).fetchone()
    lines = ["", "昨日家庭助手",
             f"请求 {requests} 次，生效动作 {int(actions)} 项，待核对 {int(failed)} 次，回复未知 {int(unknown)} 次",
             f"语音转写 微信 {int(wx)} 次，本地 {int(local)} 次，未识别 {int(missing)} 次"]
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='menu_push_attempts'").fetchone():
        count, accepted, unsure = db.execute("""SELECT count(*),total(status='accepted'),total(status='unknown')
              FROM menu_push_attempts WHERE household_id=? AND created_at>=? AND created_at<?""",
              (_household(cfg), start, end)).fetchone()
        lines.append(f"菜单推送 {count} 次，已受理 {int(accepted)} 次，状态未知 {int(unsure)} 次")
    lines.append("昨日本机模型调用")
    rows = db.execute("""SELECT channel,count(*),sum(status='ok'),sum(seq>1),round(avg(latency_ms)),
        sum(usage_state IN ('complete','total_only')),
        sum(CASE WHEN usage_state IN ('complete','total_only') THEN total_tokens END),
        sum(CASE WHEN usage_state='complete' THEN input_tokens END),
        sum(CASE WHEN usage_state='complete' THEN output_tokens END)
        FROM ai_attempts WHERE usage_day=? GROUP BY channel ORDER BY channel""", (start,)).fetchall()
    if not rows:
        lines.append("暂无调用样本")
    for channel, n, passed, retries, elapsed, known, tokens, inputs, outputs in rows:
        label = {"local": "本地", "cli": "CLI", "api": "API"}.get(channel, "其他")
        latency = f"{int(elapsed)}ms" if elapsed is not None else "未知"
        total = f"{int(tokens)}" if tokens is not None else "未知"
        split = f"已知输入 {int(inputs)}，输出 {int(outputs)}" if inputs is not None else "输入输出未披露"
        lines.append(f"{label} 通过 {passed}/{n}，重试 {retries}，平均耗时 {latency}")
        lines.append(f"  已知 Token {total}（{split}），用量覆盖 {known}/{n}")
    return lines


# ───────────────────────────── 日报 ─────────────────────────────

def note_stats(cfg, day):
    """统计某一天新建的笔记（按文件名开头的日期）和笔记总数。"""
    prefix = f"{day:%Y-%m-%d} "
    total, by_dir = 0, {}
    for dirpath, dirnames, files in os.walk(cfg.vault):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for f in files:
            if f.endswith(".md") and not f.startswith("."):
                total += 1
                if f.startswith(prefix):
                    rel = Path(dirpath).relative_to(cfg.vault).as_posix()
                    by_dir[rel] = by_dir.get(rel, 0) + 1
    return total, by_dir


def build_report(cfg, checks, now=None):
    now = now or datetime.now()
    y = now - timedelta(days=1)
    total, by_dir = note_stats(cfg, y)
    n = sum(by_dir.values())
    checks = [_public(c) for c in checks]
    lines = [f"昨天（{y:%m-%d}）新增 {n} 篇笔记", f"知识库共 {total} 篇笔记"]
    if _family_enabled(cfg) or (cfg.data_dir / "family_hub.db").is_file():
        try:
            with _family_db(cfg) as db:
                if _family_enabled(cfg):
                    lines += _daily_family(db, cfg, y)
                if _ai_unhealthy(db, now) and not any(c.key == "family_ai" for c in checks):
                    checks.append(_public(Check("family_ai", "", False)))
        except Exception:
            if not any(c.key == "family_monitor" for c in checks):
                checks.append(_public(Check("family_monitor", "", False)))
    lines += ["", "系统状态"]
    lines += [f"{'✅' if c.ok else '❌'} {c.name}：{c.detail}" for c in checks]
    bad = sum(not c.ok for c in checks)
    subject = f"📒 知识库日报 {now:%m-%d} " + ("✅ 一切正常" if not bad else f"⚠️ {bad} 项异常")
    lines += ["", "没收到某天的日报，说明 Mac mini 可能整机宕机或断网了。"]
    return subject, "\n".join(lines)


# ───────────────────────────── 主流程 ─────────────────────────────

def load_state():
    p = BASE_DIR / "monitor_state.json"
    try:
        return json.loads(p.read_text("utf-8"))
    except Exception:
        return {"issues": {}}


def save_state(st):
    p = BASE_DIR / "monitor_state.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(p)


def _push_meals(cfg, now, st):
    """
    严格遵守 monitor.py 只读边界：绝不实例化 KitchenHubController（杜绝建库迁移、重置 ai_provider_health 与子进程副作用）。
    仅先纯配置检查推送通道是否已启用，再只读查询当日已定稿菜单并按需通过轻量广播/任务表调度。
    """
    menu = getattr(cfg, "menu_push", None) or {}
    if not (cfg.data_dir / "family_hub.db").is_file():
        return
    # 1. 纯内存检查是否配置了任何推送渠道，未配置直接零副作用返回
    from elder_delivery.wx_broadcaster import FamilyBroadcaster
    broadcaster = FamilyBroadcaster(menu, ssl_ctx=core.SSL_CTX, use_proxy=getattr(cfg, "use_system_proxy", False))
    if not (broadcaster.wxpusher_configured or broadcaster.pushplus_configured):
        return
    try:
        morning = now.hour >= int(menu.get("morning_push_hour", 7))
    except (TypeError, ValueError):
        log.warning("晨间菜单时间设置无效")
        morning = False
    shopping = False
    if menu.get("shopping_member_ids"):
        try:
            reminder = datetime.strptime(str(menu.get("shopping_reminder_time", "08:00")), "%H:%M")
            shopping = now.time() >= reminder.time()
        except ValueError:
            log.warning("采购提醒时间设置无效")
    if not (morning or shopping):
        return

    day_str = now.date().isoformat()
    hid = _household(cfg)
    try:
        with _family_db(cfg) as db:
            plan = db.execute(
                """SELECT id, week_key, revision FROM meal_plans
                   WHERE household_id=? AND status='published' AND week_start<=? AND week_end>=?
                   ORDER BY published_at DESC LIMIT 1""",
                (hid, day_str, day_str),
            ).fetchone()
            has_any_future_plan = bool(plan) or bool(db.execute(
                """SELECT 1 FROM meal_plans
                   WHERE household_id=? AND status='published' AND week_end>=? LIMIT 1""",
                (hid, day_str),
            ).fetchone())
            has_jobs_tbl = bool(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='background_jobs'"
            ).fetchone())
    except Exception:
        log.warning("只读查询当日菜单失败")
        return

    if not plan and not (shopping and has_any_future_plan):
        return

    # 2. 若已开启异步任务队列（async_publish=True）且存在 background_jobs 表，则独立投递菜单推送与采购提醒幂等任务
    if has_jobs_tbl and menu.get("async_publish") is True:
        try:
            with _family_db(cfg, write=True) as db:
                if morning and plan and st.get("last_menu_push") != day_str:
                    idem = f"menu_push:{hid}:{plan[0]}:{plan[2]}:{day_str}"
                    db.execute(
                        """INSERT OR IGNORE INTO background_jobs
                           (job_type, idempotency_key, payload_json, status, attempts, max_attempts, run_after, created_at, updated_at)
                           VALUES ('menu_push', ?, ?, 'pending', 0, 3, ?, ?, ?)""",
                        (idem, json.dumps({"household_id": hid, "day": day_str}, ensure_ascii=False),
                         now.isoformat(timespec="seconds"), now.isoformat(timespec="seconds"), now.isoformat(timespec="seconds")),
                    )
                    st["last_menu_push"] = day_str
                if shopping and has_any_future_plan and st.get("last_shopping_push") != day_str:
                    idem = f"shopping_remind:{hid}:{day_str}"
                    db.execute(
                        """INSERT OR IGNORE INTO background_jobs
                           (job_type, idempotency_key, payload_json, status, attempts, max_attempts, run_after, created_at, updated_at)
                           VALUES ('shopping_remind', ?, ?, 'pending', 0, 3, ?, ?, ?)""",
                        (idem, json.dumps({"household_id": hid, "day": day_str}, ensure_ascii=False),
                         now.isoformat(timespec="seconds"), now.isoformat(timespec="seconds"), now.isoformat(timespec="seconds")),
                    )
                    st["last_shopping_push"] = day_str
            return
        except Exception:
            log.warning("投递菜单推送后台任务失败")
            return

    # 3. 同步模式：不实例化 KitchenHubController / AdaptiveAIRouter（零 AI 健康表副作用），
    #    但完整复用食安/排班重校验、MenuDelivery 逐收件人状态追踪与独立采购提醒。
    try:
        from domains.identity import IdentityService
        from domains.kitchen import KitchenService
        from domains.shopping import ShoppingService
        from elder_delivery.delivery import MenuDelivery
        from storage.db import Database

        db_obj = Database(cfg.data_dir, vault_dir=cfg.vault)
        ident = IdentityService(db_obj, getattr(cfg, "household", None) or {"id": hid}, getattr(cfg, "members", None) or [])
        kitchen = KitchenService(db_obj, ident, None, cfg.vault)
        deliveries = MenuDelivery(kitchen, broadcaster)

        pub_url = str(menu.get("public_base_url", "")).strip().rstrip("/")
        if "填" in pub_url or "你的macmini" in pub_url:
            pub_url = ""
        mobile_url = f"{pub_url}/m/{ident.get_share_token()}" if (pub_url and menu.get("web_enabled")) else ""

        if morning and plan and st.get("last_menu_push") != day_str:
            bundle = kitchen.get_published_bundle_for_date(now.date())
            if bundle and not kitchen.validate_bundle(bundle):
                deliveries.dispatch(bundle, now.date(), mobile_url)
                rows = deliveries.results(bundle, now.date())
                if rows and all(status == "accepted" for _, status, _ in rows):
                    st["last_menu_push"] = day_str

        if shopping and has_any_future_plan and st.get("last_shopping_push") != day_str:
            shop_svc = ShoppingService(kitchen, deliveries, menu)
            if shop_svc.remind(now.date()):
                st["last_shopping_push"] = day_str
    except Exception:
        log.warning("同步推送每日菜单或采购提醒失败")


def _send_p0_dual_alert(cfg, notifier, subject: str, body: str) -> bool:
    """P0 级告警双推（QQ 邮箱 + WxPusher），任一送达即记为已通知。"""
    mail_ok = notifier.send(subject, body)
    wx_ok = False
    menu = getattr(cfg, "menu_push", None) or {}
    try:
        from elder_delivery.wx_broadcaster import FamilyBroadcaster
        bc = FamilyBroadcaster(menu, ssl_ctx=core.SSL_CTX, use_proxy=getattr(cfg, "use_system_proxy", False))
        if bc.wxpusher_configured:
            res = bc.broadcast_menu_card(subject, [line for line in body.splitlines() if line.strip()][:6])
            wx_ok = bool(res.get("sent"))
    except Exception:
        pass
    return bool(mail_ok or wx_ok)


def run_watchdog_once(cfg, notifier, now=None):
    """30 秒级独立轻量只读 Watchdog 单次探针（检查机器人 PID/心跳、relogin、死人开关）。"""
    now = now or datetime.now()
    st = load_state()
    issues = st.setdefault("issues", {})
    c = _public(check_bot(cfg))
    if not c.ok:
        it = issues.get(c.key)
        # P0 告警防风暴：首次立即推，后续按 2 小时收敛重推
        if not it or time.time() - it.get("last_sent", 0) > 2 * 3600:
            sent = _send_p0_dual_alert(
                cfg, notifier,
                f"🚨 P0 告警：{c.name}异常",
                f"{c.detail}\n检测时间：{now:%Y-%m-%d %H:%M:%S}",
            )
            issues[c.key] = {
                "since": (it or {}).get("since", time.time()),
                "last_sent": time.time() if sent else (it or {}).get("last_sent", 0),
                "name": c.name,
            }
    else:
        for k in ("bot", "bot_relogin"):
            if k in issues:
                it = issues.pop(k)
                if it.get("last_sent"):
                    mins = (time.time() - it.get("since", time.time())) / 60
                    _send_p0_dual_alert(
                        cfg, notifier,
                        f"✅ 已恢复：{_CHECKS[k][0]}",
                        f"{_CHECKS[k][0]} 已恢复正常（持续约 {mins:.0f} 分钟）。",
                    )
        # 仅在核心机器人健康时向外部死人开关发送反向心跳（每 10 分钟一次）
        dms_url = getattr(cfg, "dead_man_switch_url", "")
        if dms_url and (time.time() - float(st.get("last_dms_ping") or 0.0) >= 600):
            from core.observability import ping_dead_man_switch
            if ping_dead_man_switch(dms_url, ssl_ctx=core.SSL_CTX, use_proxy=getattr(cfg, "use_system_proxy", False)):
                st["last_dms_ping"] = time.time()
    save_state(st)
    return c


def run(cfg, notifier, now=None):
    now = now or datetime.now()
    st = load_state()
    issues = st.setdefault("issues", {})

    today = now.strftime("%Y-%m-%d")
    jobs = []

    # 1. 独立执行过期音视频缓存清理（即使磁盘紧张导致后续备份失败，也优先释放 256GB 硬盘空间）
    if now.hour >= cfg.backup_hour and st.get("last_media_cleanup") != today:
        try:
            if (cfg.data_dir / "media_cache").exists():
                from storage.db import Database
                cleaned = Database(cfg.data_dir, vault_dir=cfg.vault).cleanup_media_cache(keep_days=cfg.media_keep_days)
                if cleaned:
                    log.info("已自动清理超过 %d 天的过期菜单音视频缓存：%d 个文件", cfg.media_keep_days, cleaned)
            st["last_media_cleanup"] = today
        except Exception:
            log.warning("清理过期菜单音视频缓存出错")

    if _family_enabled(cfg) and now.hour >= cfg.backup_hour and st.get("last_family_cleanup") != today:
        try:
            rows, files = cleanup_family(cfg, now)
            st["last_family_cleanup"] = today
            log.info("已清理过期遥测 %d 条，隔离件 %d 个", rows, files)
        except Exception:
            jobs.append(Check("family_cleanup", "", False))

    # 2. 每日知识库与状态库备份（独立状态标记）
    if now.hour >= cfg.backup_hour and st.get("last_backup") != today:
        try:
            do_backup(cfg)
            st["last_backup"] = today
        except Exception:
            jobs.append(Check("backup_failed", "", False))

    _push_meals(cfg, now, st)

    checks = [_public(c) for c in run_checks(cfg, fix=True) + family_checks(cfg, now) + jobs]

    # 告警与恢复通知
    current = {c.key: c for c in checks if not c.ok}
    last_ok = st.setdefault("last_ok", {})
    for c in checks:
        if c.ok:
            last_ok[c.key] = int(now.timestamp())
    if _family_enabled(cfg) and "family_monitor" not in current:
        for key in _CHECKS:
            if key.startswith("family_") and key not in current and key != "family_cleanup":
                last_ok[key] = int(now.timestamp())
    for key, c in current.items():
        it = issues.get(key)
        if not it or time.time() - it.get("last_sent", 0) > REALERT_HOURS * 3600:
            again = "（仍未恢复）" if it else ""
            last = datetime.fromtimestamp(last_ok[key]).strftime("%m-%d %H:%M") if key in last_ok else "未知"
            sent = notifier.send(f"⚠️ 知识库告警：{c.name}异常{again}",
                                 f"{c.detail}\n上次正常 {last}\n检查时间 {now:%Y-%m-%d %H:%M}\n恢复后会再通知你。")
            issues[key] = {"since": (it or {}).get("since", time.time()),
                           "last_sent": time.time() if sent else (it or {}).get("last_sent", 0), "name": c.name}
    for key in [k for k in issues if k not in current]:
        if key.startswith("family_") and (not _family_enabled(cfg) or "family_monitor" in current):
            continue
        if key in ("backup_failed", "family_cleanup") and now.hour < cfg.backup_hour:
            continue
        it = issues.pop(key)
        if it.get("last_sent"):
            mins = (time.time() - it.get("since", time.time())) / 60
            name = _CHECKS.get(key, _CHECKS["monitor"])[0]
            notifier.send(f"✅ 知识库已恢复：{name}",
                          f"{name} 已恢复正常（持续约 {mins:.0f} 分钟）。")
    for c in checks:
        if c.ok and c.fixed:
            log.info("自动修复：%s", c.fixed)

    # 日报
    if now.hour >= cfg.report_hour and st.get("last_report") != today:
        subject, body = build_report(cfg, checks, now)
        if notifier.send(subject, body):
            st["last_report"] = today

    # 外部死人开关（Dead Man's Switch）：主机器人正常时反向心跳
    dms_url = getattr(cfg, "dead_man_switch_url", "")
    if dms_url and "bot" not in current and "bot_relogin" not in current:
        if time.time() - float(st.get("last_dms_ping") or 0.0) >= 600:
            from core.observability import ping_dead_man_switch
            if ping_dead_man_switch(dms_url, ssl_ctx=core.SSL_CTX, use_proxy=getattr(cfg, "use_system_proxy", False)):
                st["last_dms_ping"] = time.time()

    save_state(st)
    for c in checks:
        log.info("%s %s：%s", "✓" if c.ok else "✗", c.name, c.detail)
    return checks


def main():
    ap = argparse.ArgumentParser(description="知识库巡检、告警、日报、备份、30s Watchdog")
    ap.add_argument("-c", "--config", default=str(BASE_DIR / "config.toml"))
    ap.add_argument("--test-email", action="store_true", help="发一封测试邮件")
    ap.add_argument("--check", action="store_true", help="立即巡检并打印（不发告警、不自动修复）")
    ap.add_argument("--backup", action="store_true", help="立即备份")
    ap.add_argument("--report", action="store_true", help="立即发日报")
    ap.add_argument("--watchdog", action="store_true", help="启动 30 秒级独立只读 Watchdog 常驻监控")
    ap.add_argument("--watchdog-once", action="store_true", help="执行单次 Watchdog 探针并退出")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)

    cfg = core.Config(Path(args.config))
    core.USE_SYSTEM_PROXY = cfg.use_system_proxy
    notifier = Notifier(cfg.alert, core.SSL_CTX)

    if args.watchdog_once:
        c = run_watchdog_once(cfg, notifier)
        print(f"{'✓' if c.ok else '✗'} {c.name}：{c.detail}")
        sys.exit(0 if c.ok else 1)
    if args.watchdog:
        interval = max(10, int(getattr(cfg, "watchdog_interval_seconds", 30)))
        log.info("✅ 启动独立只读 Watchdog，检测间隔 %d 秒", interval)
        while True:
            try:
                run_watchdog_once(cfg, notifier)
            except Exception:
                log.warning("Watchdog 本轮检测异常")
            time.sleep(interval)

    if args.test_email:
        if not notifier.configured:
            print("✗ 还没有配置告警邮箱：在 config.toml 的 [alert] 里填写 email 和 auth_code")
            sys.exit(1)
        ok = notifier.send("✅ 知识库机器人测试邮件",
                           "收到这封邮件，说明告警和日报能正常发到你的邮箱。\n"
                           "建议在微信里开启 QQ 邮箱提醒，这样告警会直接弹在微信里。")
        print("✓ 测试邮件已发送，请查收" if ok else "✗ 发送失败，请看上面的错误信息")
        sys.exit(0 if ok else 1)
    if args.check:
        for item in run_checks(cfg, fix=False) + family_checks(cfg, datetime.now()):
            c = _public(item)
            print(f"{'✓' if c.ok else '✗'} {c.name}：{c.detail}")
        return
    if args.backup:
        p = do_backup(cfg)
        print(f"✓ 备份成功（{p.stat().st_size / 1e6:.1f} MB）")
        return
    if args.report:
        subject, body = build_report(cfg, run_checks(cfg, fix=False) + family_checks(cfg, datetime.now()))
        print(subject + "\n" + body)
        notifier.send(subject, body)
        return
    run(cfg, notifier)


if __name__ == "__main__":
    main()
