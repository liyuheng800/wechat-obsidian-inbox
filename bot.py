#!/usr/bin/env python3
"""
企业微信「智能机器人」长连接 → Obsidian 知识库

在企业微信里给机器人发文字 / 语音 / 图片 / 文件，自动写入知识库：
  - 默认追加到  <收件箱>/YYYY-MM-DD.md
  - 带指定标签（如 #工作）或前缀（如 “踩坑：”）的消息按 config.toml 的 routes 归档
  - 语音由企业微信自动转成文字后推送，无需本地语音识别
  - 图片 / 文件解密后存入附件目录，并在笔记里插入链接

协议参考：https://developer.work.weixin.qq.com/document/path/101463
"""
import argparse
import asyncio
import base64
import ipaddress
import json
import logging
import os
import re
import ssl
import sys
import time
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib

import certifi
import websockets
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

DEFAULT_WS_URL = "wss://openws.work.weixin.qq.com"
HEARTBEAT_SECONDS = 30
HEARTBEAT_TIMEOUT = 90
_CODE_ROOT = Path(__file__).resolve().parent
BASE_DIR = _CODE_ROOT

log = logging.getLogger("kb-bot")


# ───────────────────────────── 配置 ─────────────────────────────

class Config:
    def __init__(self, path: Path):
        with open(path, "rb") as f:
            raw = tomllib.load(f)
        wecom = raw.get("wecom", {})
        weixin = raw.get("weixin", {})
        vault = raw.get("vault", {})
        # 消息通道：weixin = 普通微信（ClawBot 官方接口），wecom = 企业微信智能机器人
        self.channel = str(raw.get("channel", "weixin")).strip().lower()
        self.weixin_token_file = BASE_DIR / "weixin_token.json"
        self.weixin_allowed = [str(u) for u in weixin.get("allowed_users", [])]
        self.weixin_api_base = weixin.get("api_base_url")   # 仅测试用，正常不填
        self.weixin_cdn_base = weixin.get("cdn_base_url")   # 仅测试用，正常不填
        self.bot_id = str(wecom.get("bot_id", "")).strip()
        self.secret = str(wecom.get("secret", "")).strip()
        self.ws_url = wecom.get("ws_url", DEFAULT_WS_URL)
        self.allowed_users = [str(u) for u in wecom.get("allowed_users", [])]
        # 企业微信是国内服务，默认直连、不走系统代理（代理软件开着也不受影响）
        self.use_system_proxy = bool(raw.get("use_system_proxy", wecom.get("use_system_proxy", False)))
        # 告警邮件、备份、巡检
        self.alert = raw.get("alert", {})
        backup = raw.get("backup", {})
        self.backup_dir = Path(str(backup.get("dir", "~/kb-backups"))).expanduser()
        self.backup_keep_days = int(backup.get("keep_days", 30))
        self.backup_hour = int(backup.get("hour", 3))
        # 超过这个大小（MB）的文件不放进每天的压缩包，只在备份目录的「大文件」里存一份
        self.backup_big_file_mb = int(backup.get("big_file_mb", 50))
        monitor = raw.get("monitor", {})
        self.report_hour = int(monitor.get("daily_report_hour", 8))
        self.min_free_gb = float(monitor.get("min_free_gb", 10))
        self.dead_man_switch_url = str(monitor.get("dead_man_switch_url", "")).strip()
        self.watchdog_interval_seconds = int(monitor.get("watchdog_interval_seconds", 30))
        # userid → 显示名，写进笔记的 author 字段（家人共用时区分是谁记的）
        self.names = {str(k): str(v) for k, v in raw.get("names", {}).items()}
        self.vault = Path(str(vault.get("path", "~/知识库"))).expanduser()
        self.inbox_dir = vault.get("inbox_dir", "00-收件箱")
        self.attach_dir = vault.get("attachments_dir", "00-收件箱/附件")
        # LiveSync「最大文件大小」，超过的附件只在 Mac mini 上，回复里会提醒
        self.sync_limit_mb = int(vault.get("sync_limit_mb", 50))
        self.routes = []
        for r in raw.get("routes", []):
            self.routes.append({
                "name": r.get("name") or r.get("tag") or r.get("dir"),
                "tags": [t for t in ([r["tag"]] if r.get("tag") else []) + r.get("tags", [])],
                "prefixes": r.get("prefixes", []),
                "dir": r["dir"],
            })
        # ── v2 家庭管家配置（SQLite 状态目录、成员排班、自适应 AI 网关与适老化推送） ──
        storage_cfg = raw.get("storage", {})
        raw_data_dir = str(storage_cfg.get("data_dir", "~/.kb-data")).strip()
        if BASE_DIR != _CODE_ROOT and raw_data_dir == "~/.kb-data":
            # 离线自测将 BASE_DIR 指向临时沙箱目录时，自动隔离数据库与缓存，不污染宿主机
            self.data_dir = BASE_DIR / ".kb-data"
        else:
            self.data_dir = Path(raw_data_dir).expanduser()
        self.media_keep_days = int(storage_cfg.get("media_keep_days", 14))
        self.household = dict(raw.get("household") or {})
        self.members = list(raw.get("members") or [])
        self.ai = dict(raw.get("ai") or {})
        self.family_assistant = dict(raw.get("family_assistant") or {})
        if not isinstance(self.family_assistant.get("enabled", False), bool):
            raise ValueError("family_assistant.enabled 须为布尔值")
        self.menu_push = dict(raw.get("menu_push") or {})
        self.kitchen_enabled = bool(raw.get("kitchen_enabled", True))
        if BASE_DIR != _CODE_ROOT and "web_port" not in (raw.get("menu_push") or {}):
            self.menu_push["web_port"] = 0
        elif BASE_DIR != _CODE_ROOT and self.menu_push.get("web_port") == 8765:
            self.menu_push["web_port"] = 0

    def validate(self):
        errors = []
        if self.channel == "weixin":
            if not self.weixin_token_file.exists():
                errors.append("还没有绑定微信。请在终端运行：.venv/bin/python bot.py --login ，用微信扫码")
        elif self.channel == "wecom":
            if not self.allowed_users:
                errors.append("安全要求：企业微信模式必须在 [wecom] 中配置 allowed_users 白名单（空列表默认拒绝所有消息）")
            if not self.bot_id or "填" in self.bot_id:
                errors.append("config.toml 里的 wecom.bot_id 还没填")
            if not self.secret or "填" in self.secret:
                errors.append("config.toml 里的 wecom.secret 还没填")
        else:
            errors.append(f"config.toml 里的 channel 只能是 weixin 或 wecom，现在是 {self.channel!r}")
        return errors


# ───────────────────────────── 状态（去重 / 撤销） ─────────────────────────────

class State:
    def __init__(self, path: Path):
        self.path = path
        self.seen = []          # 最近处理过的 msgid，防止重复回调
        self.last_write = None  # {"file":..., "text":...} 用于 /撤销
        if path.exists():
            try:
                d = json.loads(path.read_text("utf-8"))
                self.seen = d.get("seen", [])
                self.last_write = d.get("last_write")
            except Exception:
                log.warning("state.json 读取失败，已忽略")

    def save(self):
        self.seen = self.seen[-500:]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"seen": self.seen, "last_write": self.last_write},
                                  ensure_ascii=False), "utf-8")
        tmp.replace(self.path)


# ───────────────────────────── 知识库写入 ─────────────────────────────

class Vault:
    def __init__(self, cfg: Config, state: State):
        self.cfg = cfg
        self.state = state
        self.lock = asyncio.Lock()

    @staticmethod
    def _slug(text: str, n=20) -> str:
        t = re.sub(r"!\[\[.*?\]\]|\[\[.*?\]\]|#\S+|[\\/:*?\"<>|#^\[\]\n\r]", " ", text)
        t = re.sub(r"\s+", " ", t).strip()
        return t[:n].strip() or "记录"

    def route(self, text: str):
        """返回 (目录, 路由名, 处理后的文本)。第一条命中的规则生效。
        手机输入法常打出全角符号，这里统一转成半角：＃→#，开头的“工作:”与“工作：”同等对待；
        标签不区分大小写（#ai 等同 #AI），并把命中的标签统一写成配置里的写法，方便 Obsidian 按标签检索。"""
        text = text.replace("＃", "#")
        for r in self.cfg.routes:
            for p in r["prefixes"]:
                for variant in {p, p.replace("：", ":"), p.replace(":", "：")}:
                    if text.startswith(variant):
                        body = text[len(variant):].strip()
                        tag = r["tags"][0] if r["tags"] else ""
                        if tag and not re.search(re.escape(tag) + r"(?![A-Za-z0-9_])", body, re.I):
                            body = f"{body} {tag}".strip()
                        return r["dir"], r["name"], body
            for t in r["tags"]:
                # 标签后面紧跟英文字母/数字时不算（#AIx 不是 #AI）；紧跟中文时算，并补一个空格，
                # 让 Obsidian 把它识别成 #AI 而不是 #AI测试
                pat = re.compile(re.escape(t) + r"(?![A-Za-z0-9_])", re.I)
                if pat.search(text):
                    def fix(m, t=t):
                        nxt = m.string[m.end():m.end() + 1]
                        return t + (" " if nxt and not nxt.isspace() and nxt not in "，。！？,.!?;；" else "")
                    return r["dir"], r["name"], pat.sub(fix, text)
        return self.cfg.inbox_dir, "收件箱", text

    async def create_note(self, rel_dir: str, body: str, now: datetime, meta: dict,
                          slug: str = None) -> Path:
        """每条消息单独存成一个新笔记。机器人只创建、从不修改已有文件，
        所以你在任何设备上编辑、移动、合并这些笔记都不会和机器人冲突。"""
        async with self.lock:
            d = self.cfg.vault / rel_dir
            d.mkdir(parents=True, exist_ok=True)
            base = f"{now:%Y-%m-%d %H%M} {self._slug(slug or body)}"
            f = d / f"{base}.md"
            i = 2
            while f.exists():
                f = d / f"{base} ({i}).md"
                i += 1
            fm = ["---", f"created: {now:%Y-%m-%dT%H:%M:%S}"]
            fm += [f"{k}: {v}" for k, v in meta.items() if v]
            fm.append("---")
            content = "\n".join(fm) + "\n\n" + body.strip() + "\n"
            # 先写临时文件再改名，避免同步工具读到写了一半的文件
            tmp = d / f".{f.name}.tmp"
            tmp.write_text(content, "utf-8")
            tmp.replace(f)
            self.state.last_write = {"file": str(f), "text": content}
            self.state.save()
            return f

    async def undo(self) -> str:
        async with self.lock:
            lw = self.state.last_write
            if not lw:
                return "没有可撤销的记录。"
            f = Path(lw["file"])
            self.state.last_write = None
            self.state.save()
            if not f.exists():
                return "上一条记录已经被移动或删除了，未做改动。"
            if f.read_text("utf-8") != lw["text"]:
                return "上一条记录已经被编辑过，为了不丢你的改动，没有删除。"
            f.unlink()
            return f"↩️ 已撤销：{f.stem[16:] or f.stem}"

    def today_summary(self, now: datetime, limit=3000) -> str:
        prefix = f"{now:%Y-%m-%d} "
        dirs = [self.cfg.inbox_dir] + [r["dir"] for r in self.cfg.routes]
        parts = []
        for d in dict.fromkeys(dirs):
            p = self.cfg.vault / d
            if not p.is_dir():
                continue
            files = sorted((x for x in p.glob("*.md") if x.name.startswith(prefix)),
                           key=lambda x: x.stat().st_mtime)
            if not files:
                continue
            lines = []
            for x in files:
                body = x.read_text("utf-8")
                body = re.sub(r"^---\n.*?\n---\n", "", body, flags=re.S).strip()
                hhmm = x.name[11:13] + ":" + x.name[13:15]
                lines.append(f"- {hhmm} " + body.replace("\n", " ")[:120])
            parts.append(f"**{d}**\n" + "\n".join(lines))
        if not parts:
            return "今天还没有记录。"
        text = "\n\n".join(parts)
        return text if len(text) <= limit else text[:limit] + "\n…（内容较多，已截断）"

    def attachment_path(self, filename: str) -> Path:
        """附件文件夹里一个还没被占用的文件路径（重名时加 -1、-2）。"""
        d = self.cfg.vault / self.cfg.attach_dir
        d.mkdir(parents=True, exist_ok=True)
        filename = re.sub(r'[\\/:*?"<>|\n\r]', "_", filename).strip() or "附件"
        p = d / filename
        stem, suf = p.stem, p.suffix
        i = 1
        while p.exists():
            p = d / f"{stem}-{i}{suf}"
            i += 1
        return p

    def save_attachment(self, data: bytes, filename: str, now: datetime) -> str:
        p = self.attachment_path(filename)
        p.write_bytes(data)
        return str(p.relative_to(self.cfg.vault))


# ───────────────────────────── 媒体下载与解密 ─────────────────────────────

def _b64key(aeskey: str) -> bytes:
    s = aeskey.strip()
    try:
        key = base64.b64decode(s + "=" * (-len(s) % 4))
        if len(key) == 32:
            return key
    except Exception:
        pass
    if len(s) == 32:
        return s.encode()
    raise ValueError("无法解析 aeskey")


def decrypt_media(data: bytes, aeskey: str) -> bytes:
    """AES-256-CBC，IV 取 key 前 16 字节，PKCS#7 填充到 32 字节倍数。"""
    key = _b64key(aeskey)
    dec = Cipher(algorithms.AES(key), modes.CBC(key[:16])).decryptor()
    plain = dec.update(data) + dec.finalize()
    pad = plain[-1] if plain else 0
    if 1 <= pad <= 32 and plain[-pad:] == bytes([pad]) * pad:
        plain = plain[:-pad]
    return plain


def guess_ext(data: bytes) -> str:
    sigs = [(b"\xff\xd8\xff", ".jpg"), (b"\x89PNG", ".png"), (b"GIF8", ".gif"),
            (b"%PDF", ".pdf"), (b"RIFF", ".webp"), (b"PK\x03\x04", ".zip"),
            (b"#!AMR", ".amr")]
    for sig, ext in sigs:
        if data.startswith(sig):
            return ext
    if data[4:8] == b"ftyp":
        return ".mp4"
    return ".bin"


USE_SYSTEM_PROXY = False  # 启动时由配置覆盖

# 使用 certifi 自带的标准根证书列表验证服务器证书。
# macOS 上部分 Python（如 python.org 安装包）不带系统根证书，会报 CERTIFICATE_VERIFY_FAILED；
# 这里只是指定根证书来源，证书验证仍然完整开启。
SSL_CTX = ssl.create_default_context(cafile=certifi.where())


DEFAULT_MAX_MEDIA_BYTES = 64 * 1024 * 1024  # 64 MB 默认体积上限，防内存 OOM


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_media_url(url: str, *, allow_loopback: bool = False) -> str:
    """
    强制校验媒体下载 URL 安全边界（防 file:// 本地文件读取与内网 SSRF）：
    - 严禁 file://、data://、ftp:// 等非 HTTP(S) 协议；
    - 生产默认强制 https://，并拦截回环/私网/链路本地/保留 IP 字面量；
    - 仅当本地离线测试显式配置回环服务时允许 127.0.0.1 / localhost。
    """
    u = (url or "").strip()
    parsed = urlparse(u)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if not host or parsed.username or parsed.password:
        raise ValueError("拒绝不安全的媒体下载地址")

    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    if is_loopback:
        if allow_loopback and scheme in ("http", "https"):
            return u
        raise ValueError("安全拦截：禁止访问本地回环媒体地址")

    if scheme != "https":
        raise ValueError(f"安全拦截：媒体下载仅允许 https:// 协议（拒绝 {scheme or 'unknown'}://）")

    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError("安全拦截：禁止向内网或保留 IP 下载媒体")
    except ValueError as exc:
        if "安全拦截" in str(exc):
            raise
    return u


def download(url: str, timeout=60, *, max_bytes=DEFAULT_MAX_MEDIA_BYTES, allow_loopback=False):
    safe_url = validate_media_url(url, allow_loopback=allow_loopback)
    eff_limit = max_bytes if (max_bytes and max_bytes > 0) else DEFAULT_MAX_MEDIA_BYTES
    req = urllib.request.Request(safe_url, headers={"User-Agent": "wechat-obsidian-inbox/1.0"})
    https = urllib.request.HTTPSHandler(context=SSL_CTX)
    opener = urllib.request.build_opener(https, _NoRedirect()) if USE_SYSTEM_PROXY \
        else urllib.request.build_opener(urllib.request.ProxyHandler({}), https, _NoRedirect())
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read(eff_limit + 1)
        if len(data) > eff_limit:
            raise ValueError("媒体超出处理上限")
        return data, resp.headers.get_filename()


async def fetch_media(item: dict, kind: str, *, max_bytes=DEFAULT_MAX_MEDIA_BYTES, allow_loopback=False):
    """返回 (明文 bytes, 建议文件名)。"""
    url, aeskey = item.get("url"), item.get("aeskey")
    if not url:
        raise ValueError("消息里没有下载地址")
    raw, name = await asyncio.to_thread(
        download, url, max_bytes=max_bytes, allow_loopback=allow_loopback
    )
    data = decrypt_media(raw, aeskey) if aeskey else raw
    return data, name


# ───────────────────────────── 机器人主体 ─────────────────────────────

HELP = """📒 知识库机器人 使用说明

【随手记】
直接发文字或语音 → 存进「收件箱」，每条单独一篇笔记
语音会自动转成文字，回复里附上识别结果，方便核对

【自动归档】在消息任意位置加标签：
{routes}
例：今天学了注意力机制 #AI
例：踩坑：pip 安装要加参数

【图片 / 文件】
直接发照片、截图、PDF 等 → 存进附件，并记一篇笔记

【引用补充】
长按之前的消息 → 引用 → 写下想法，原文会一起保存

【查看和修改】
/目录  浏览知识库，回复数字打开
/搜 关键词  /最近
打开笔记后可以追加、改写、替换、移动、删除
发「/帮助 浏览」看详细用法

【其他指令】
/今天  看今天记了什么
/撤销  删掉刚存的那条（已改过的不会删）
/厨房  家庭一周菜单、备货提醒、三餐排班与老人语音播报
/帮助  显示本说明

小技巧：一条消息只记一件事，以后整理更方便"""


class Bot:
    def __init__(self, cfg: Config):
        global USE_SYSTEM_PROXY
        USE_SYSTEM_PROXY = cfg.use_system_proxy
        self.cfg = cfg
        self.state = State(BASE_DIR / "state.json")
        self.vault = Vault(cfg, self.state)
        from browse import Browser
        self.browser = Browser(cfg.vault)
        from notify import Notifier
        _notifier = Notifier(cfg.alert, SSL_CTX)
        self.kitchen_hub = None
        self.kitchen_init_error = ""
        if cfg.kitchen_enabled:
            try:
                from domains.kitchen_controller import KitchenHubController
                self.kitchen_hub = KitchenHubController(
                    data_dir=cfg.data_dir,
                    vault_root=cfg.vault,
                    household_cfg=cfg.household,
                    members_cfg=cfg.members,
                    ai_cfg=cfg.ai,
                    menu_push_cfg=cfg.menu_push,
                    ssl_ctx=SSL_CTX,
                    use_proxy=cfg.use_system_proxy,
                    alert_callback=_notifier.send if _notifier.configured else None,
                    status_file=BASE_DIR / "status.json",
                )
            except Exception as e:
                self.kitchen_init_error = str(e)
                log.error("智能厨房扩展模块初始化失败，已降级保持 v1 核心收件箱运行：%s", e)
        self.family = None
        if getattr(cfg, "family_assistant", {}).get("enabled") is True:
            from domains.family_assistant import FamilyAssistant
            self.family = FamilyAssistant(cfg, self.kitchen_hub)
        self.ws = None
        self.last_pong = time.monotonic()
        self._status_file = BASE_DIR / "status.json"
        self._status_written = 0.0
        ws_host = (urlparse(cfg.ws_url).hostname or "").lower()
        self._allow_loopback_media = ws_host in ("127.0.0.1", "localhost", "::1")

    def _write_wecom_status(self, state: str, detail: str = "", ok: bool = False, force: bool = False) -> None:
        now = time.time()
        if not force and ok and (now - self._status_written) < 30:
            return
        payload = {
            "channel": "wecom",
            "state": state,
            "detail": detail[:200],
            "last_ok": now if ok else 0.0,
            "updated": now,
            "pid": os.getpid(),
        }
        try:
            tmp = self._status_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), "utf-8")
            tmp.replace(self._status_file)
            self._status_written = now
        except OSError:
            pass

    # ---------- 发送 ----------
    async def send(self, payload: dict):
        if self.ws is None:
            return
        await self.ws.send(json.dumps(payload, ensure_ascii=False))

    async def reply(self, req_id: str, content: str):
        await self.send({
            "cmd": "aibot_respond_msg",
            "headers": {"req_id": req_id},
            "body": {"msgtype": "stream",
                     "stream": {"id": uuid.uuid4().hex, "finish": True, "content": content}},
        })

    def help_text(self, *, notes=False):
        if self.family and not notes:
            label = str(self.cfg.family_assistant.get("help_label") or "").strip()
            tag = f" · {label}" if label else ""
            kitchen = ("厨房  “库存”“帮我排下周菜单”\n/厨房  /采购单 下周\n"
                       if self.kitchen_hub else "")
            return (f"【家庭助手 V3{tag}】\n"
                    "文字或语音都可以。\n"
                    "记账  “打车花了28元”“今天花了多少钱”\n"
                    "学习  “孩子明天口算十分钟”\n"
                    f"{kitchen}"
                    "收到待确认单，请核对后说“确认”或“取消”。\n"
                    "/待确认  /流水  /学习\n\n"
                    "普通随手记进收件箱，带归档标签的笔记进对应目录。\n"
                    "/帮助 笔记  /帮助 浏览\n"
                    "/使用统计  /AI用量  /运行告警  /外发记录")
        lines = []
        for r in self.cfg.routes:
            keys = r["tags"][:1] + r["prefixes"][:1]
            if keys:
                lines.append(f"{' 或 '.join(keys)} → {r['dir']}")
        routes = "\n".join(lines) if lines else "（还没有配置归档规则）"
        if self.family:
            return ("📒 知识库笔记\n"
                    "记账、学习和厨房请求由家庭助手处理。普通随手记会单独存成笔记。\n"
                    "按标签或开头的前缀归档\n" + routes + "\n"
                    "引用之前的消息可把原文一起保存。\n"
                    "/今天  /最近  /目录  /搜 关键词\n"
                    "/撤销 删除刚保存且尚未修改的笔记\n"
                    "/帮助 浏览 查看修改方法")
        return HELP.format(routes=routes)

    # ---------- 连接 ----------
    async def run_forever(self):
        if self.kitchen_hub:
            self.kitchen_hub.start_background_services()
        backoff = 1
        while True:
            try:
                await self.run_once()
                log.warning("服务器关闭了连接，准备重连")
                backoff = 1
            except AuthError as e:
                log.error("订阅失败：%s。请检查 Bot ID / Secret，5 分钟后重试", e)
                await asyncio.sleep(300)
                continue
            except KickedError:
                log.warning("连接被新的连接顶掉（是不是另一台机器也在运行本程序？），60 秒后重连")
                await asyncio.sleep(60)
                continue
            except ssl.SSLCertVerificationError as e:
                log.warning("证书验证失败：%s。如果仍出现，可能是网络里有软件在拦截 HTTPS"
                            "（例如开启了 MITM 的代理），%d 秒后重连", e, backoff)
            except (OSError, websockets.exceptions.WebSocketException, asyncio.TimeoutError) as e:
                log.warning("连接断开：%r，%d 秒后重连", e, backoff)
            except Exception:
                log.exception("未预期的错误，%d 秒后重连", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def run_once(self):
        log.info("正在连接 %s", self.cfg.ws_url)
        # proxy=None：不读取系统代理，直接连接企业微信
        proxy = True if self.cfg.use_system_proxy else None
        extra = {"ssl": SSL_CTX} if self.cfg.ws_url.startswith("wss://") else {}
        async with websockets.connect(self.cfg.ws_url, ping_interval=None, proxy=proxy,
                                      max_size=None, open_timeout=20, **extra) as ws:
            self.ws = ws
            req_id = uuid.uuid4().hex
            await self.send({"cmd": "aibot_subscribe", "headers": {"req_id": req_id},
                             "body": {"bot_id": self.cfg.bot_id, "secret": self.cfg.secret}})
            resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            if resp.get("errcode", 0) != 0:
                raise AuthError(f"{resp.get('errcode')} {resp.get('errmsg')}")
            log.info("✅ 已连接企业微信，开始接收消息")
            self.last_pong = time.monotonic()
            self._write_wecom_status("ok", "已连接企业微信", ok=True, force=True)
            hb = asyncio.create_task(self.heartbeat())
            try:
                async for raw in ws:
                    await self.dispatch(raw)
            finally:
                hb.cancel()
                self.ws = None

    async def heartbeat(self):
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            if time.monotonic() - self.last_pong > HEARTBEAT_TIMEOUT:
                log.warning("心跳超时，主动断开重连")
                self._write_wecom_status("error", "企业微信心跳超时", ok=False, force=True)
                await self.ws.close()
                return
            await self.send({"cmd": "ping", "headers": {"req_id": uuid.uuid4().hex}})
            self._write_wecom_status("ok", "企业微信在线", ok=True)

    async def dispatch(self, raw):
        try:
            msg = json.loads(raw)
        except ValueError:
            log.warning("收到无法解析的数据，长度 %s", len(raw))
            return
        cmd = msg.get("cmd")
        if cmd is None:  # 对我们请求的响应（含心跳）
            self.last_pong = time.monotonic()
            if msg.get("errcode", 0) != 0:
                log.warning("机器人请求错误码 %s", msg.get("errcode"))
            return
        if cmd == "aibot_msg_callback":
            asyncio.create_task(self.safe(self.on_message(msg)))
        elif cmd == "aibot_event_callback":
            await self.on_event(msg)
        else:
            log.debug("忽略命令 %s", cmd)

    async def safe(self, coro):
        try:
            await coro
        except Exception:
            log.exception("处理消息出错")

    async def on_event(self, msg):
        body = msg.get("body", {})
        etype = body.get("event", {}).get("eventtype")
        if etype == "disconnected_event":
            raise KickedError()
        if etype == "enter_chat":
            welcome = ("你好！发 /帮助 查看家庭助手和笔记用法。" if self.family else
                       "你好！直接发文字或语音给我，就会存进知识库。发 /帮助 查看用法。")
            await self.send({"cmd": "aibot_respond_welcome_msg",
                             "headers": {"req_id": msg["headers"]["req_id"]},
                             "body": {"msgtype": "text", "text": {"content": welcome}}})

    # ---------- 消息处理 ----------
    def family_legacy_input(self, user, text):
        # 沿用明确的归档标签、编辑会话和手动厨房输入。
        return bool(self.vault.route(text)[1] != "收件箱"
                    or (self.browser.sessions.get(user) or {}).get("pending")
                    or (self.kitchen_hub and self.kitchen_hub.has_pending(user))
                    or re.match(r"^(?:食材|库存|加菜)[：:]", text))

    async def family_attachment_note(self, msg, user, now, modality):
        rel, name, content = self.vault.route(msg.text)
        for path in msg.files:
            saved = self.vault.save_attachment(path.read_bytes(), f"{now:%Y%m%d-%H%M%S}{path.suffix}", now)
            content += f"\n![[{saved}]]"
        meta = {"type": modality, "source": self.cfg.channel, "author": self.cfg.names.get(user, user)}
        await self.vault.create_note(rel, content, now, meta, slug=msg.text or "附件")
        return f"已存入 {name}。"

    async def family_wecom(self, req_id, body):
        from domains.family_assistant import Incoming
        from domains.local_media import LocalMedia
        user = body.get("from", {}).get("userid", "")
        if body.get("chattype") != "single" or user not in self.cfg.allowed_users:
            self.family.store.audit("chat_denied")
            return
        kind = body.get("msgtype", "")
        now = datetime.now()

        async def load(work):
            item = body.get(kind) or {}
            if kind in ("voice", "text"):
                text = (item.get("content") or "").strip()
                origin = ("weixin" if text else "failed") if kind == "voice" else ""
                return Incoming(text, origin, legacy=self.family_legacy_input(user, text))
            if kind in ("image", "video"):
                limit = 64 if kind == "video" else 16
                data, _ = await fetch_media(
                    item, kind, max_bytes=(limit << 20) + 32, allow_loopback=self._allow_loopback_media
                )
                path = work / ("input.mp4" if kind == "video" else "input" + guess_ext(data))
                path.write_bytes(data)
                ocr, frames = await LocalMedia(self.cfg.family_assistant, work).extract([path], work)
                return Incoming(media=True, files=[path], ocr=ocr, frames=frames)
            return Incoming(legacy=True)

        async def original(incoming, command):
            if command:
                return await self.handle("text", {"text": {"content": command}}, user, now)
            if incoming.files:
                return await self.family_attachment_note(incoming, user, now, kind)
            return await self.handle(kind, body, user, now)

        await self.family.dispatch(user, self.cfg.allowed_users[0], self.cfg.bot_id, body.get("msgid"),
                                   kind, now, load, original, lambda answer: self.reply(req_id, answer))

    async def on_message(self, msg):
        req_id = msg["headers"]["req_id"]
        body = msg.get("body", {})
        if self.family:
            return await self.family_wecom(req_id, body)
        msgid = body.get("msgid")
        if msgid and msgid in self.state.seen:
            return
        if msgid:
            self.state.seen.append(msgid)
        userid = body.get("from", {}).get("userid", "")
        # 企业微信安全边界 fail-closed：未配置 allowed_users 时默认拒绝所有用户，绝不开放全部知识库
        if not self.cfg.allowed_users or userid not in self.cfg.allowed_users:
            log.info("拒绝未授权用户 %s（allowed_users=%d）", userid, len(self.cfg.allowed_users))
            await self.reply(req_id, "抱歉，你没有使用这个知识库机器人的权限。")
            return

        now = datetime.now()
        mtype = body.get("msgtype")
        try:
            result = await self.handle(mtype, body, userid, now)
        except Exception as e:
            log.exception("保存失败")
            result = f"⚠️ 保存失败：{e}"
        self.state.save()
        if result:
            await self.reply(req_id, result)

    async def handle(self, mtype, body, userid, now):
        quote = self.quote_text(body.get("quote"))
        meta = {"source": "企业微信", "type": mtype, "author": self.cfg.names.get(userid, userid)}

        async def save(rel, content, slug=None):
            slug = slug or content  # 文件名取自正文，不含引用
            if quote:
                content += f"\n\n> 引用：{quote}"
            return await self.vault.create_note(rel, content, now, meta, slug=slug)

        if mtype in ("text", "voice"):
            text = body.get(mtype, {}).get("content", "")
            text = re.sub(r"^@\S+\s*", "", text.strip()).strip()  # 群聊里去掉 @机器人
            if not text:
                return "（空消息，未保存）"
            cmd = self.command(text, userid, now, voice=(mtype == "voice"))
            if cmd is not None:
                return await cmd if asyncio.iscoroutine(cmd) else cmd
            rel, name, text = self.vault.route(text)
            f = await save(rel, text)
            extra = f"\n> {text}" if mtype == "voice" else ""
            return f"✓ 已存入 {name}{extra}"

        if mtype == "image":
            claimed = self.kitchen_hub.claim_pending(userid) if self.kitchen_hub else None
            try:
                data, _ = await fetch_media(
                    body.get("image", {}), "image",
                    max_bytes=16 * 1024 * 1024, allow_loopback=self._allow_loopback_media,
                )
            except Exception:
                if self.kitchen_hub and claimed:
                    self.kitchen_hub.restore_pending(userid, claimed)
                raise
            path = self.vault.save_attachment(data, f"{now:%Y%m%d-%H%M%S}{guess_ext(data)}", now)
            if self.kitchen_hub and claimed is not None:
                k_res = await self.kitchen_hub.handle_pending_or_media(
                    userid,
                    image_paths=[self.cfg.vault / path],
                    claimed_pending=claimed,
                    bot_owner_uid=self.cfg.allowed_users[0] if self.cfg.allowed_users else "",
                )
                if k_res is not None:
                    return k_res
            await save(self.cfg.inbox_dir, f"![[{path}]]", slug="图片")
            return "🖼 图片已存入 收件箱"

        if mtype in ("file", "video"):
            data, fname = await fetch_media(
                body.get(mtype, {}), mtype,
                max_bytes=64 * 1024 * 1024, allow_loopback=self._allow_loopback_media,
            )
            filename = fname or f"{now:%Y%m%d-%H%M%S}{guess_ext(data)}"
            path = self.vault.save_attachment(data, filename, now)
            label = Path(path).name
            await save(self.cfg.inbox_dir, f"📎 [[{path}|{label}]]", slug=Path(label).stem)
            return f"📎 {label} 已存入 收件箱"

        if mtype == "mixed":
            texts, embeds = [], []
            for item in body.get("mixed", {}).get("msg_item", []):
                if item.get("msgtype") == "text":
                    texts.append(item.get("text", {}).get("content", ""))
                elif item.get("msgtype") == "image":
                    try:
                        data, _ = await fetch_media(
                            item.get("image", {}), "image",
                            max_bytes=16 * 1024 * 1024, allow_loopback=self._allow_loopback_media,
                        )
                        p = self.vault.save_attachment(
                            data, f"{now:%Y%m%d-%H%M%S}{guess_ext(data)}", now)
                        embeds.append(f"![[{p}]]")
                    except Exception as e:
                        embeds.append(f"（图片保存失败：{e}）")
            text = re.sub(r"^@\S+\s*", "", " ".join(texts).strip()).strip()
            rel, name, text = self.vault.route(text) if text else (self.cfg.inbox_dir, "收件箱", "")
            content = "\n".join([text] + embeds).strip()
            await save(rel, content, slug=None if text else "图文")
            return f"✓ 图文已存入 {name}"

        return f"暂不支持这种消息类型（{mtype}）"

    def command(self, text, userid, now, voice=False, bot_owner_uid=""):
        # 禁止将未配置白名单时的 bot_owner_uid 回退为字面量 "me"
        owner_id = bot_owner_uid or (self.cfg.allowed_users[0] if self.cfg.allowed_users else "")
        # 若厨房模块存在食材录入等待态，且浏览模块无活跃 pending，优先让厨房处理（支持 /取消 与输入消费，其他斜杠命令自动逃逸）
        b_sess = self.browser.sessions.get(userid)
        browser_has_pending = bool(b_sess and b_sess.get("pending") and (time.time() - b_sess["pending"]["ts"] <= 600))
        if self.kitchen_hub and self.kitchen_hub.has_pending(userid) and not browser_has_pending:
            norm = text.replace("／", "/").strip()
            if norm in ("/取消", "/cancel") or not norm.startswith("/"):
                return self.kitchen_hub.handle_text_command(userid, text, voice=voice, bot_owner_uid=owner_id)
            # 发送了其他明确斜杠指令：清除厨房过期等待态，继续向下正常分派
            self.kitchen_hub.claim_pending(userid)

        # 交给浏览/编辑模块：处理 /目录、回复数字、等待中的追加内容等
        reply = self.browser.handle(userid, text, voice=voice)
        if reply is not None:
            return reply

        if self.kitchen_hub and re.match(r"^(食材|库存|加菜)[：:]", text.strip()):
            return self.kitchen_hub.handle_text_command(userid, text, voice=voice, bot_owner_uid=owner_id)
        if voice:
            return None
        t = text.replace("／", "/").strip()
        if not t.startswith("/"):
            return None
        c = t[1:].strip()
        if not c:
            return None  # 单个 "/" 或 "/   " 安全交还普通笔记归档，绝不抛 IndexError
        if c in ("帮助", "help", "h", "?"):
            return self.help_text()
        if self.family and c in ("帮助 笔记", "帮助 知识库", "help notes"):
            return self.help_text(notes=True)
        if c in ("今天", "today"):
            return self.vault.today_summary(now)
        if c in ("撤销", "undo"):
            return self.vault.undo()
        if c in ("我是谁", "whoami"):
            return f"你的 userid：`{userid}`"
        parts = c.split(None, 1)
        head_cmd = parts[0].lower() if parts else ""
        if self.kitchen_hub and self.kitchen_hub.is_kitchen_command(head_cmd):
            return self.kitchen_hub.handle_text_command(userid, text, voice=False, bot_owner_uid=owner_id)
        if not self.kitchen_hub and self.kitchen_init_error and head_cmd in ("厨房", "菜单", "生成菜单", "库存", "排班"):
            return f"⚠️ 智能厨房模块未能启动（{self.kitchen_init_error}），普通笔记收发不受影响。"
        return None  # 不认识的 “/xxx” 当作普通笔记保存

    @staticmethod
    def quote_text(q):
        if not q:
            return ""
        t = q.get("msgtype")
        if t in ("text", "voice"):
            return q.get(t, {}).get("content", "").replace("\n", " ")[:200]
        if t == "mixed":
            return " ".join(i.get("text", {}).get("content", "")
                            for i in q.get("mixed", {}).get("msg_item", [])
                            if i.get("msgtype") == "text")[:200]
        return f"[{t}]"


class AuthError(Exception):
    pass


class KickedError(Exception):
    pass


# ───────────────────────────── 入口 ─────────────────────────────

def check(cfg: Config) -> int:
    ok = True
    print(f"  消息通道：{'普通微信（ClawBot）' if cfg.channel == 'weixin' else '企业微信' if cfg.channel == 'wecom' else cfg.channel}")
    for e in cfg.validate():
        print("✗", e)
        ok = False
    try:
        cfg.vault.mkdir(parents=True, exist_ok=True)
        probe = cfg.vault / ".kb-bot-write-test"
        probe.write_text("ok", "utf-8")
        probe.unlink()
        print(f"✓ 知识库可写：{cfg.vault}")
    except Exception as e:
        print(f"✗ 知识库无法写入：{cfg.vault}（{e}）")
        print("  提示：后台程序访问“文稿/桌面/下载/iCloud”会被 macOS 拦截，建议把知识库放在 ~/知识库")
        ok = False
    print(f"  收件箱：{cfg.inbox_dir}    附件：{cfg.attach_dir}")
    for r in cfg.routes:
        print(f"  路由：{' '.join(r['tags'] + r['prefixes'])} → {r['dir']}")
    if cfg.kitchen_enabled:
        try:
            from storage.db import Database
            from elder_delivery.web_server import LOOPBACK_HOSTS
            _ = Database(cfg.data_dir, vault_dir=cfg.vault)
            wh = str((cfg.menu_push or {}).get("web_host", "127.0.0.1")).strip().lower()
            if wh not in LOOPBACK_HOSTS:
                raise ValueError(f"menu_push.web_host 只能设为回环地址，当前为 {wh!r}")
            print(f"✓ 家庭管家数据库就绪（与知识库安全隔离）：{cfg.data_dir}")
        except Exception as e:
            print(f"✗ 家庭管家数据目录或配置异常：{e}")
            ok = False
    if cfg.family_assistant.get("enabled"):
        import importlib.util
        from domains.local_media import LocalMedia
        from ai_gateway.providers import LocalOllamaProvider
        media = LocalMedia(cfg.family_assistant, cfg.data_dir)
        local = LocalOllamaProvider(cfg.ai.get("local_ollama") or {})
        print("  家庭助手已开启。仅核对本地依赖和配置，未调用模型及推送服务。")
        print("  本地意图端点配置", "有效" if local.is_configured() else "未就绪，将使用规则")
        print("  图像模型配置", "支持" if local.is_configured() and "vision" in local.capabilities else "未启用")
        print("  微信原音补转", "依赖齐备" if media.can_transcribe and importlib.util.find_spec("pilk")
              else "未就绪，可继续使用微信已有转写")
        print("  视频抽帧", "有 FFmpeg" if media.ffmpeg else "未找到 FFmpeg")
    return 0 if ok else 1


def _has_toml_path(parsed: dict, dotted_key: str) -> bool:
    cur = parsed
    for part in dotted_key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


def merge_config(cfg_path: Path, example: Path) -> int:
    """
    基于 tomllib 真实解析的增量配置合并：
    - 支持带行尾注释的合法表头（如 `[storage] # comment`）与仅配置了部分 v2 段的文件；
    - 逐段补齐缺失表，并在落盘前通过 tomllib 语法校验后再原子替换，绝不产生重复表报错。
    """
    if not cfg_path.exists() or not example.exists():
        return 0
    cur_text = cfg_path.read_text("utf-8")
    try:
        cur_parsed = tomllib.loads(cur_text)
    except Exception as e:
        log.warning("现有 config.toml 无法解析，跳过自动合并：%s", e)
        return 1

    ex_text = example.read_text("utf-8")
    header_pat = re.compile(r"^\s*(\[\[[A-Za-z0-9_.]+\]\]|\[[A-Za-z0-9_.]+\])\s*(?:#.*)?$")

    # 将模板切分为 (key_name, is_array_table, lines_with_leading_comments)
    sections = []
    pending_comments = []
    cur_key = None
    cur_is_arr = False
    cur_lines = []

    for line in ex_text.splitlines(keepends=True):
        hm = header_pat.match(line)
        if hm:
            if cur_key is not None:
                sections.append((cur_key, cur_is_arr, cur_lines))
            raw_hdr = hm.group(1)
            cur_is_arr = raw_hdr.startswith("[[")
            cur_key = raw_hdr.strip("[]")
            cur_lines = pending_comments + [line]
            pending_comments = []
        else:
            if cur_key is None:
                continue
            if line.lstrip().startswith("#") or not line.strip():
                pending_comments.append(line)
            else:
                if pending_comments:
                    cur_lines.extend(pending_comments)
                    pending_comments = []
                cur_lines.append(line)
    if cur_key is not None:
        sections.append((cur_key, cur_is_arr, cur_lines))

    mergeable_keys = {
        "alert", "backup", "monitor", "weixin",
        "storage", "household", "household.schedule_defaults",
        "members", "family_assistant", "family_assistant.bindings", "ai.policy",
        "ai", "ai.local_ollama", "ai.gemini_cli", "ai.codex_cli", "ai.deepseek_api",
        "menu_push",
    }

    append_chunks = []
    added_labels = []
    seen_arr_keys = set()

    for key, is_arr, lines in sections:
        if key not in mergeable_keys:
            continue
        if _has_toml_path(cur_parsed, key):
            continue
        # 若模板中有多个 [[members]]，在用户完全未配置 members 时全部一并补齐
        chunk = "".join(lines).strip()
        append_chunks.append(chunk)
        label = f"[[{key}]]" if is_arr else f"[{key}]"
        if label not in seen_arr_keys:
            added_labels.append(label)
            seen_arr_keys.add(label)

    if not append_chunks:
        return 0

    merged_text = cur_text.rstrip() + "\n\n# ── 以下由安装脚本从模板补充 ──\n\n" + "\n\n".join(append_chunks) + "\n"
    # 写盘前强制校验合并后的 TOML 语法 100% 合法
    tomllib.loads(merged_text)
    tmp = cfg_path.with_name(f".{cfg_path.name}.tmp")
    tmp.write_text(merged_text, "utf-8")
    try:
        import os as _os
        _os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(cfg_path)
    print("已在 config.toml 末尾补充新的配置段：" + "、".join(added_labels))
    return 0


def _cli_resolve_instance_and_owner(cfg: Config, explicit_uid: str = "", explicit_instance: str = ""):
    if cfg.channel == "weixin":
        tok = json.loads(cfg.weixin_token_file.read_text("utf-8")) if cfg.weixin_token_file.exists() else {}
        uid = (explicit_uid or tok.get("ilink_user_id") or "").strip()
        inst = (explicit_instance or tok.get("ilink_bot_id") or "").strip()
        return uid, inst
    uid = (explicit_uid or (cfg.allowed_users[0] if cfg.allowed_users else "")).strip()
    inst = (explicit_instance or cfg.bot_id or "").strip()
    return uid, inst


def cli_rebind_owner(cfg: Config, new_owner_uid: str = "", new_instance: str = "") -> int:
    from domains.family_identity import FamilyIdentity
    from domains.identity import IdentityService
    from storage.db import Database
    uid, inst = _cli_resolve_instance_and_owner(cfg, new_owner_uid, new_instance)
    db = Database(cfg.data_dir, vault_dir=cfg.vault)
    profiles = IdentityService(db, cfg.household, cfg.members)
    fid = FamilyIdentity(db, profiles.household_id, cfg.channel, cfg.family_assistant)
    actor = fid.rebind_owner(uid, inst)
    print(f"✓ 已完成主人换绑：channel={actor.channel}, member={actor.member}, household={actor.household}")
    return 0


def cli_migrate_instance(cfg: Config, new_owner_uid: str = "", new_instance: str = "") -> int:
    from domains.family_identity import FamilyIdentity
    from domains.identity import IdentityService
    from storage.db import Database
    uid, inst = _cli_resolve_instance_and_owner(cfg, new_owner_uid, new_instance)
    db = Database(cfg.data_dir, vault_dir=cfg.vault)
    profiles = IdentityService(db, cfg.household, cfg.members)
    fid = FamilyIdentity(db, profiles.household_id, cfg.channel, cfg.family_assistant)
    count = fid.migrate_instance(uid, inst)
    print(f"✓ 已完成机器人实例迁移（共重建 {count} 个成员绑定）：channel={cfg.channel}, household={profiles.household_id}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="微信 / 企业微信机器人 → Obsidian 知识库")
    ap.add_argument("-c", "--config", default=str(BASE_DIR / "config.toml"))
    ap.add_argument("--check", action="store_true", help="只检查配置和知识库路径")
    ap.add_argument("--login", action="store_true", help="用微信扫码绑定（普通微信通道）")
    ap.add_argument("--login-member", default="", metavar="MEMBER_ID",
                    help="为指定家庭成员（如 co_admin）扫码绑定独立微信机器人凭证")
    ap.add_argument("--rebind-owner", nargs="?", const="", default=None, metavar="UID",
                    help="换绑家庭主人渠道账号（留空时自动读取当前微信扫码凭证或企微白名单首人）")
    ap.add_argument("--migrate-instance", action="store_true",
                    help="迁移机器人实例（微信重登 ilink_bot_id 变化或企微重建机器人后重建全家绑定）")
    ap.add_argument("--instance-id", default="", help="配合 --rebind-owner / --migrate-instance 指定实例 ID")
    ap.add_argument("--needs-login", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--merge-config", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    # 让 weixin_channel 里的 `import bot` 拿到当前这个模块，而不是再加载一份
    sys.modules.setdefault("bot", sys.modules[__name__])

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    cfg_path = Path(args.config)
    if args.merge_config:
        sys.exit(merge_config(cfg_path, BASE_DIR / "config.example.toml"))
    if not cfg_path.exists():
        print(f"找不到配置文件 {cfg_path}，请先复制 config.example.toml 为 config.toml 并填写")
        sys.exit(1)
    cfg = Config(cfg_path)
    if args.needs_login:  # 供 install.sh 判断：需要扫码时退出码为 10
        sys.exit(10 if cfg.channel == "weixin" and not cfg.weixin_token_file.exists() else 0)
    if args.login:
        import weixin_channel
        sys.exit(weixin_channel.login(cfg))
    if args.login_member:
        import weixin_channel
        sys.exit(weixin_channel.login_member(cfg, args.login_member))
    if args.rebind_owner is not None:
        sys.exit(cli_rebind_owner(cfg, new_owner_uid=args.rebind_owner, new_instance=args.instance_id))
    if args.migrate_instance:
        sys.exit(cli_migrate_instance(cfg, new_instance=args.instance_id))
    if args.check:
        sys.exit(check(cfg))
    errs = cfg.validate()
    if errs:
        for e in errs:
            log.error(e)
        sys.exit(1)
    cfg.vault.mkdir(parents=True, exist_ok=True)
    try:
        if cfg.channel == "weixin":
            import weixin_channel
            asyncio.run(weixin_channel.WeixinBot(cfg).run_forever())
        else:
            asyncio.run(Bot(cfg).run_forever())
    except KeyboardInterrupt:
        log.info("已退出")


if __name__ == "__main__":
    main()
