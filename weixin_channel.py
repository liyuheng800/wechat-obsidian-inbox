"""
普通微信通道：微信 ClawBot 插件的官方个人号 Bot 接口（iLink）。

- 用你的微信扫码绑定一次（bot.py --login），之后在微信的“微信 ClawBot”对话里发消息即可
- Mac mini 通过 HTTPS 长轮询主动拉取消息，不需要公网 IP、域名或备案
- 语音由微信自动转成文字；图片 / 文件 / 视频从微信 CDN 下载并解密（AES-128-ECB）

协议字段参照腾讯官方插件 @tencent-weixin/openclaw-weixin 的源码（src/api/types.ts 等）。
"""
import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import bot as core

log = logging.getLogger("kb-bot")

DEFAULT_API_BASE = "https://ilinkai.weixin.qq.com"
DEFAULT_CDN_BASE = "https://novac2c.cdn.weixin.qq.com/c2c"
ILINK_APP_ID = "bot"
BOT_TYPE = "3"
CHANNEL_VERSION = "1.0.0"
BOT_AGENT = "KbInboxBot/1.0 (personal knowledge base)"
STALE_TOKEN_ERRCODE = -14

# 消息条目类型（proto: MessageItemType）
TEXT, IMAGE, VOICE, FILE, VIDEO = 1, 2, 3, 4, 5
MSG_FROM_USER = 1
MSG_FROM_BOT = 2
STATE_FINISH = 2


# ───────────────────────────── HTTP ─────────────────────────────

def _client_version(v: str) -> int:
    parts = [int(p) for p in (v.split(".") + ["0", "0"])[:3]]
    return ((parts[0] & 0xFF) << 16) | ((parts[1] & 0xFF) << 8) | (parts[2] & 0xFF)


def _opener():
    https = urllib.request.HTTPSHandler(context=core.SSL_CTX)
    if core.USE_SYSTEM_PROXY:
        return urllib.request.build_opener(https, core._NoRedirect())
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), https, core._NoRedirect())


def api(method: str, base: str, endpoint: str, body: dict = None, token: str = None,
        timeout: float = 15) -> dict:
    url = base.rstrip("/") + "/" + endpoint
    headers = {
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": str(_client_version(CHANNEL_VERSION)),
    }
    data = None
    if method == "POST":
        headers.update({
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            # 防重放：随机 uint32 → 十进制字符串 → base64
            "X-WECHAT-UIN": base64.b64encode(str(secrets.randbits(32)).encode()).decode(),
        })
        if token:
            headers["Authorization"] = f"Bearer {token}"
        payload = dict(body or {})
        payload["base_info"] = {"channel_version": CHANNEL_VERSION, "bot_agent": BOT_AGENT}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with _opener().open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw) if raw.strip() else {}


def _is_timeout(e: Exception) -> bool:
    if isinstance(e, (socket.timeout, TimeoutError)):
        return True
    return isinstance(e, urllib.error.URLError) and isinstance(e.reason, (socket.timeout, TimeoutError))


# ───────────────────────────── 媒体 ─────────────────────────────

def _parse_key(item_type: int, item: dict) -> bytes:
    """图片优先用 image_item.aeskey（16 字节的 hex）；其余用 media.aes_key（base64，
    解出来要么是 16 字节原始 key，要么是 32 位 hex 字符串）。"""
    if item_type == IMAGE and item.get("aeskey"):
        return bytes.fromhex(item["aeskey"])
    raw = (item.get("media") or {}).get("aes_key")
    if not raw:
        raise ValueError("消息里没有解密密钥")
    k = base64.b64decode(raw + "=" * (-len(raw) % 4))
    if len(k) == 16:
        return k
    if len(k) == 32 and re.fullmatch(rb"[0-9a-fA-F]{32}", k):
        return bytes.fromhex(k.decode())
    raise ValueError(f"无法识别的密钥格式（{len(k)} 字节）")


def _decrypt_ecb(data: bytes, key: bytes) -> bytes:
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    plain = dec.update(data) + dec.finalize()
    pad = plain[-1] if plain else 0
    if 1 <= pad <= 16 and plain[-pad:] == bytes([pad]) * pad:
        plain = plain[:-pad]
    return plain


def _media_url(item: dict, cdn_base: str) -> str:
    media = item.get("media") or {}
    url = media.get("full_url")
    if not url:
        eqp = media.get("encrypt_query_param")
        if not eqp:
            raise ValueError("消息里没有下载地址")
        url = f"{cdn_base}/download?encrypted_query_param={urllib.parse.quote(eqp, safe='')}"
    cdn_host = (urllib.parse.urlparse(cdn_base).hostname or "").lower()
    allow_loopback = cdn_host in ("127.0.0.1", "localhost", "::1")
    return core.validate_media_url(url, allow_loopback=allow_loopback)


def download_media(item_type: int, item: dict, cdn_base: str) -> bytes:
    """小文件（图片、语音）：整个读进内存。"""
    key = _parse_key(item_type, item)
    req = urllib.request.Request(_media_url(item, cdn_base), headers={"User-Agent": "kb-inbox-bot/1.0"})
    with _opener().open(req, timeout=60) as resp:
        limit = (4 if item_type == VOICE else 16) * (1 << 20) + 16
        encrypted = resp.read(limit + 1)
        if len(encrypted) > limit:
            raise ValueError("媒体超出处理上限")
        return _decrypt_ecb(encrypted, key)


CHUNK = 1 << 20          # 边下边解密，每次 1 MB，几百 MB 的视频也不会占满内存
READ_TIMEOUT = 120       # 单次读取超过 2 分钟没有数据才算超时（不是整个下载的总时长）
DOWNLOAD_TRIES = 3


def download_media_to_file(item_type: int, item: dict, cdn_base: str, part: Path,
                           size_hint: int = 0, *, max_bytes: int = 0) -> int:
    """大文件（视频、文件）：流式下载并解密到 part 文件，返回明文字节数。
    中途断开会整段重试（最多 3 次）；下载地址只有几分钟有效，所以不做断点续传。"""
    key = _parse_key(item_type, item)
    url = _media_url(item, cdn_base)
    last = None
    for attempt in range(1, DOWNLOAD_TRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "kb-inbox-bot/1.0"})
            dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
            total, tail, got = 0, b"", 0
            with _opener().open(req, timeout=READ_TIMEOUT) as resp, open(part, "wb") as f:
                expect = int(resp.headers.get("Content-Length") or 0)
                while True:
                    chunk = resp.read(CHUNK)
                    if not chunk:
                        break
                    got += len(chunk)
                    if max_bytes and got > max_bytes + 16:
                        raise OverflowError("视频超出处理上限")
                    plain = tail + dec.update(chunk)
                    # 留最后一个块不写：等确认是不是填充以后再处理
                    keep = len(plain) - 16 if len(plain) >= 16 else 0
                    f.write(plain[:keep])
                    total += keep
                    tail = plain[keep:]
                # 连接中途断开时 read() 可能只是提前结束、不报错，必须自己核对长度
                if (expect and got != expect) or got % 16:
                    raise IOError(f"下载不完整（收到 {got} / {expect or '?'} 字节）")
                tail += dec.finalize()
                pad = tail[-1] if tail else 0
                if 1 <= pad <= 16 and tail[-pad:] == bytes([pad]) * pad:
                    tail = tail[:-pad]
                f.write(tail)
                total += len(tail)
            if size_hint and abs(total - size_hint) > 16:
                raise IOError(f"文件大小不对（收到 {total} 字节，应为 {size_hint}）")
            return total
        except OverflowError:
            raise
        except Exception as e:
            last = e
            log.warning("下载第 %d 次失败 %s", attempt, type(e).__name__)
            if attempt < DOWNLOAD_TRIES:
                time.sleep(3)
    part.unlink(missing_ok=True)
    raise RuntimeError(f"下载失败（已重试 {DOWNLOAD_TRIES} 次）：{last}")


def _size_hint(t: int, item: dict) -> int:
    v = item.get("video_size") if t == VIDEO else item.get("len")
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _mb(n: int) -> str:
    return f"{n / 1048576:.0f} MB" if n >= 10 * 1048576 else f"{n / 1048576:.1f} MB"


# ───────────────────────────── 扫码登录 ─────────────────────────────

def _show_qr(content: str):
    print("\n请用【手机微信】扫描下面的二维码，并在手机上确认：\n")
    try:
        import qrcode
        qr = qrcode.QRCode(border=1)
        qr.add_data(content)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
        # 同时生成一张图片并自动打开，终端里的二维码扫不出来时用它
        import qrcode.image.svg
        svg = core.BASE_DIR / "weixin-login-qr.svg"
        qrcode.make(content, image_factory=qrcode.image.svg.SvgPathFillImage).save(str(svg))
        if sys.platform == "darwin":
            subprocess.run(["open", str(svg)], check=False)
            print(f"\n（已同时用浏览器/预览打开二维码图片：{svg}）")
    except Exception as e:  # 没装 qrcode 库也能用
        log.debug("生成二维码失败：%s", e)
    print(f"\n如果二维码显示不出来，把这个链接复制到微信里打开也可以：\n{content}\n")


def request_qr(base: str, old_tokens: list) -> dict:
    r = api("POST", base, f"ilink/bot/get_bot_qrcode?bot_type={BOT_TYPE}",
            {"local_token_list": old_tokens})
    if not r.get("qrcode") or not r.get("qrcode_img_content"):
        raise RuntimeError(f"获取二维码失败：{r}")
    return r


def poll_qr(base: str, key: str, verify: str = None) -> dict:
    ep = f"ilink/bot/get_qrcode_status?qrcode={urllib.parse.quote(key, safe='')}"
    if verify:
        ep += f"&verify_code={urllib.parse.quote(verify, safe='')}"
    try:
        return api("GET", base, ep, timeout=40)
    except Exception as e:
        if not _is_timeout(e):
            log.debug("查询扫码状态出错，继续等待：%s", e)
        return {"status": "wait"}


def save_token(token_file: Path, st: dict, base: str):
    tmp = token_file.with_suffix(".tmp")
    tmp.write_text(json.dumps({
        "bot_token": st["bot_token"],
        "baseurl": st.get("baseurl") or base,
        "ilink_bot_id": st["ilink_bot_id"],
        "ilink_user_id": st.get("ilink_user_id", ""),
        "bound_at": datetime.now().isoformat(timespec="seconds"),
    }, ensure_ascii=False, indent=2), "utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(token_file)


def qr_png(content: str):
    """生成二维码 PNG（用于邮件与 PWA 离线扫码）；缺少依赖时返回 None。"""
    try:
        import io
        import qrcode
        from qrcode.image.pure import PyPNGImage
        buf = io.BytesIO()
        qrcode.make(content, image_factory=PyPNGImage, box_size=8, border=3).save(buf)
        return buf.getvalue()
    except Exception as e:
        log.debug("生成二维码图片失败：%s", e)
        return None


def qr_data_url(content: str) -> str:
    """将二维码编码为本机离线 data:image/png;base64 URL，零第三方外发依赖。"""
    raw = qr_png(content)
    if not raw:
        return ""
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def member_weixin_accounts_root(data_dir: Path) -> Path:
    root = Path(data_dir).expanduser() / "weixin_accounts"
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def member_weixin_dir(data_dir: Path, member_id: str) -> Path:
    mid = (member_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,32}", mid):
        raise ValueError(f"非法的成员 ID：{member_id!r}")
    acc_dir = member_weixin_accounts_root(data_dir) / mid
    acc_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(acc_dir, 0o700)
    except OSError:
        pass
    return acc_dir


def list_member_weixin_accounts(data_dir: Path, primary_status_file: Optional[Path] = None, owner_member_id: str = "me") -> list:
    """汇总主账号与所有已绑定扩展成员微信账号的脱敏在线状态（绝不返回 bot_token）。"""
    accounts = []
    # 主管理员账号（根目录 weixin_token.json + status.json）
    p_tok = core.BASE_DIR / "weixin_token.json"
    p_st_file = primary_status_file or (core.BASE_DIR / "status.json")
    if p_tok.is_file():
        bound_at = ""
        try:
            td = json.loads(p_tok.read_text("utf-8"))
            bound_at = str(td.get("bound_at") or "")
        except Exception:
            pass
        st = {}
        if p_st_file.is_file():
            try:
                st = json.loads(p_st_file.read_text("utf-8"))
            except Exception:
                pass
        accounts.append({
            "member_id": owner_member_id,
            "is_primary": True,
            "bound": True,
            "bound_at": bound_at,
            "state": str(st.get("state") or "unknown"),
            "last_ok": float(st.get("last_ok") or 0.0),
            "detail": str(st.get("detail") or ""),
        })

    root = Path(data_dir).expanduser() / "weixin_accounts"
    if root.is_dir():
        for sub in sorted(root.iterdir()):
            if not sub.is_dir():
                continue
            tf = sub / "token.json"
            if not tf.is_file():
                continue
            mid = sub.name
            bound_at = ""
            try:
                td = json.loads(tf.read_text("utf-8"))
                bound_at = str(td.get("bound_at") or "")
            except Exception:
                pass
            st = {}
            sf = sub / "status.json"
            if sf.is_file():
                try:
                    st = json.loads(sf.read_text("utf-8"))
                except Exception:
                    pass
            accounts.append({
                "member_id": mid,
                "is_primary": False,
                "bound": True,
                "bound_at": bound_at,
                "state": str(st.get("state") or "starting"),
                "last_ok": float(st.get("last_ok") or 0.0),
                "detail": str(st.get("detail") or ""),
            })
    return accounts


_WEIXIN_BIND_COMMIT_LOCK = threading.Lock()


def _load_members_for_conflict(cfg) -> list:
    """尽力从本地 SQLite 读取当前家庭成员列表（供 CLI/relogin 冲突防呆统一查重，失败时安全降级为空列表）。"""
    data_dir = getattr(cfg, "data_dir", None)
    if not data_dir:
        return []
    try:
        from domains.identity import IdentityService
        from storage.db import Database
        db = Database(Path(data_dir), vault_dir=getattr(cfg, "vault", None))
        ident = IdentityService(db, getattr(cfg, "household", None) or {}, getattr(cfg, "members", None) or [])
        return ident.list_members()
    except Exception:
        return []


def find_weixin_uid_conflict(
    data_dir: Path,
    target_member_id: str,
    ilink_user_id: str,
    *,
    owner_member_id: str = "me",
    primary_owner_uid: str = "",
    primary_token_file: Optional[Path] = None,
    members_list: Optional[list] = None,
    bindings: Optional[dict] = None,
) -> Optional[dict]:
    """
    同微信号重复绑定防呆检查：
    统一检查主凭证、扩展成员凭证池、SQLite members.weixin_uid 以及配置项 family_assistant.bindings；
    若扫码确认返回的 ilink_user_id 已归属主管理员或其他家庭成员，返回冲突成员信息，严禁覆盖绑定造成账号分裂。
    """
    uid = (ilink_user_id or "").strip()
    target = (target_member_id or "").strip()
    if not uid:
        return None
    name_map = {}
    for m in (members_list or []):
        mid_m = getattr(m, "id", None) or (m.get("id") if isinstance(m, dict) else "")
        disp_m = getattr(m, "display_name", None) or (m.get("display_name") if isinstance(m, dict) else "")
        if mid_m:
            name_map[str(mid_m)] = str(disp_m or mid_m)

    # 1. 检查主管理员微信 UID（运行态内存 + 主凭证文件）
    if target != owner_member_id:
        p_uid = (primary_owner_uid or "").strip()
        if not p_uid:
            ptf = primary_token_file or (core.BASE_DIR / "weixin_token.json")
            if ptf.is_file():
                try:
                    p_uid = str(json.loads(ptf.read_text("utf-8")).get("ilink_user_id") or "").strip()
                except Exception:
                    p_uid = ""
        if p_uid and p_uid == uid:
            return {
                "member_id": owner_member_id,
                "display_name": name_map.get(owner_member_id, "主管理员"),
                "is_primary": True,
            }

    # 2. 检查所有其他扩展成员独立凭证文件
    root = Path(data_dir).expanduser() / "weixin_accounts"
    if root.is_dir():
        for sub in sorted(root.iterdir()):
            if not sub.is_dir() or sub.name == target:
                continue
            tf = sub / "token.json"
            if not tf.is_file():
                continue
            try:
                other_uid = str(json.loads(tf.read_text("utf-8")).get("ilink_user_id") or "").strip()
            except Exception:
                continue
            if other_uid and other_uid == uid:
                return {
                    "member_id": sub.name,
                    "display_name": name_map.get(sub.name, sub.name),
                    "is_primary": False,
                }

    # 3. 检查成员表中的 weixin_uid 绑定
    for m in (members_list or []):
        mid_m = str(getattr(m, "id", None) or (m.get("id") if isinstance(m, dict) else "")).strip()
        wx_m = str(getattr(m, "weixin_uid", None) or (m.get("weixin_uid") if isinstance(m, dict) else "")).strip()
        disp_m = str(getattr(m, "display_name", None) or (m.get("display_name") if isinstance(m, dict) else mid_m)).strip()
        if mid_m and mid_m != target and wx_m and wx_m == uid:
            return {
                "member_id": mid_m,
                "display_name": disp_m or mid_m,
                "is_primary": mid_m == owner_member_id,
            }

    # 4. 检查 config.toml 中静态配置的 family_assistant.bindings（uid -> member_id）
    for b_uid, b_mid in (bindings or {}).items():
        bu = str(b_uid or "").strip()
        bm = str(b_mid or "").strip()
        if bu and bu == uid and bm and bm != target:
            return {
                "member_id": bm,
                "display_name": name_map.get(bm, bm),
                "is_primary": bm == owner_member_id,
            }
    return None


def unbind_member_weixin(data_dir: Path, member_id: str) -> bool:
    """移除指定非主管理员成员的独立微信凭证、游标与心跳目录。"""
    mid = (member_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,32}", mid):
        return False
    acc_dir = Path(data_dir).expanduser() / "weixin_accounts" / mid
    if not acc_dir.exists():
        return False
    shutil.rmtree(acc_dir, ignore_errors=True)
    return True


class WeixinQRBindManager:
    """供 PWA 管理端内网网页扫码绑定任意家庭成员微信机器人的会话状态机（支持验证码回填与自动热加载）。"""

    def __init__(
        self,
        data_dir: Path,
        api_base: str = DEFAULT_API_BASE,
        *,
        on_bound_callback=None,
        use_system_proxy: bool = False,
        owner_member_id: str = "me",
        conflict_checker=None,
    ):
        self.data_dir = Path(data_dir).expanduser()
        self.api_base = (api_base or DEFAULT_API_BASE).strip()
        self.on_bound_callback = on_bound_callback
        self.use_system_proxy = bool(use_system_proxy)
        self.owner_member_id = owner_member_id
        self.conflict_checker = conflict_checker
        self._lock = threading.Lock()
        self._sessions: dict = {}

    def start_bind(self, member_id: str, member_name: str = "") -> dict:
        mid = (member_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_\-]{1,32}", mid):
            raise ValueError("非法的成员 ID")
        core.USE_SYSTEM_PROXY = self.use_system_proxy
        acc_dir = member_weixin_dir(self.data_dir, mid)
        token_file = acc_dir / "token.json"
        qr = request_qr(self.api_base, _old_tokens(token_file))
        link = qr["qrcode_img_content"]
        bind_id = "wxbind_" + secrets.token_hex(8)
        sess = {
            "bind_id": bind_id,
            "member_id": mid,
            "member_name": member_name or mid,
            "qrcode_key": qr["qrcode"],
            "qr_link": link,
            "qr_data_url": qr_data_url(link),
            "status": "waiting",
            "message": "请让该成员用本人手机微信扫描二维码并在手机上点击确认",
            "verify_code": None,
            "created_at": time.time(),
            "expires_at": time.time() + 300,
        }
        with self._lock:
            # 清理过期旧会话，防止内存堆积
            now = time.time()
            stale = [k for k, v in self._sessions.items() if now - v["created_at"] > 600]
            for k in stale:
                self._sessions.pop(k, None)
            self._sessions[bind_id] = sess

        t = threading.Thread(target=self._poll_worker, args=(bind_id, token_file), daemon=True, name=f"wx-bind-{mid}")
        t.start()
        return self._public_view(sess)

    def _public_view(self, sess: dict) -> dict:
        return {
            "bind_id": sess["bind_id"],
            "member_id": sess["member_id"],
            "member_name": sess["member_name"],
            "status": sess["status"],
            "message": sess["message"],
            "qr_data_url": sess["qr_data_url"] if sess["status"] in ("waiting", "scanned", "need_verifycode") else "",
            "remaining_seconds": max(0, int(sess["expires_at"] - time.time())),
        }

    def get_status(self, bind_id: str):
        with self._lock:
            sess = self._sessions.get(bind_id)
            return self._public_view(sess) if sess else None

    def submit_verify_code(self, bind_id: str, code: str) -> bool:
        c = (code or "").strip()
        if not c:
            return False
        with self._lock:
            sess = self._sessions.get(bind_id)
            if not sess or sess["status"] != "need_verifycode":
                return False
            sess["verify_code"] = c
            sess["message"] = "已提交验证码，等待微信确认…"
            return True

    def _poll_worker(self, bind_id: str, token_file: Path) -> None:
        poll_base = self.api_base
        deadline = time.time() + 300
        while time.time() < deadline:
            with self._lock:
                sess = self._sessions.get(bind_id)
                if not sess or sess["status"] in ("confirmed", "expired", "error"):
                    return
                qkey = sess["qrcode_key"]
                vcode = sess.get("verify_code")
                if vcode is not None:
                    sess["verify_code"] = None
            try:
                st = poll_qr(poll_base, qkey, vcode)
            except Exception as exc:
                with self._lock:
                    if bind_id in self._sessions:
                        self._sessions[bind_id]["status"] = "error"
                        self._sessions[bind_id]["message"] = f"轮询微信扫码状态失败：{type(exc).__name__}"
                return

            status = st.get("status")
            if status == "scaned":
                with self._lock:
                    if bind_id in self._sessions:
                        self._sessions[bind_id]["status"] = "scanned"
                        self._sessions[bind_id]["message"] = "已扫码，请在手机微信上点击“确认登录”…"
            elif status == "need_verifycode":
                with self._lock:
                    if bind_id in self._sessions:
                        self._sessions[bind_id]["status"] = "need_verifycode"
                        self._sessions[bind_id]["message"] = "微信要求安全验证：请在下方输入手机微信上显示的数字验证码"
                # 等待用户输入验证码
                wait_end = time.time() + 120
                while time.time() < wait_end:
                    with self._lock:
                        cur = self._sessions.get(bind_id)
                        if not cur or cur.get("verify_code"):
                            break
                    time.sleep(0.5)
                continue
            elif status == "verify_code_blocked":
                with self._lock:
                    if bind_id in self._sessions:
                        self._sessions[bind_id]["status"] = "error"
                        self._sessions[bind_id]["message"] = "验证码输错次数过多，请稍后重新点击绑定"
                return
            elif status == "scaned_but_redirect" and st.get("redirect_host"):
                poll_base = f"https://{st['redirect_host']}"
            elif status == "expired":
                with self._lock:
                    if bind_id in self._sessions:
                        self._sessions[bind_id]["status"] = "expired"
                        self._sessions[bind_id]["message"] = "二维码已过期，请点击重新生成"
                return
            elif status == "binded_redirect":
                with self._lock:
                    if bind_id in self._sessions:
                        self._sessions[bind_id]["status"] = "error"
                        self._sessions[bind_id]["message"] = "该微信已绑定其他机器人，请先在微信“我→设置→插件→微信 ClawBot”解除旧绑定后重试"
                return
            elif status == "confirmed":
                if not st.get("bot_token") or not st.get("ilink_bot_id"):
                    with self._lock:
                        if bind_id in self._sessions:
                            self._sessions[bind_id]["status"] = "error"
                            self._sessions[bind_id]["message"] = "微信已确认但未返回有效凭证，请重试"
                    return
                uid = str(st.get("ilink_user_id") or "").strip()
                inst = str(st.get("ilink_bot_id") or "").strip()
                member_id = ""
                with self._lock:
                    if bind_id in self._sessions:
                        member_id = self._sessions[bind_id]["member_id"]
                # 串行化冲突校验 + 落盘凭证 + 回调同步，彻底杜绝并发扫码 TOCTOU 竞态写入重复 UID
                with _WEIXIN_BIND_COMMIT_LOCK:
                    conflict = None
                    if self.conflict_checker and member_id and uid:
                        try:
                            conflict = self.conflict_checker(member_id, uid)
                        except Exception:
                            conflict = None
                    if conflict is None and member_id and uid:
                        conflict = find_weixin_uid_conflict(
                            self.data_dir, member_id, uid, owner_member_id=self.owner_member_id,
                        )
                    if conflict:
                        c_name = conflict.get("display_name") or conflict.get("member_id")
                        c_id = conflict.get("member_id")
                        if not token_file.exists():
                            shutil.rmtree(token_file.parent, ignore_errors=True)
                        with self._lock:
                            if bind_id in self._sessions:
                                self._sessions[bind_id]["status"] = "error"
                                self._sessions[bind_id]["message"] = (
                                    f"⛔ 防呆拦截：该微信号已绑定给「{c_name}（{c_id}）」，同一微信号不可重复绑定到不同家庭成员！"
                                    "如需登录您自己的手机端，请直接在该微信号发 /打开app，或在「主管理员」卡片扫码，无需新建成员。"
                                )
                        return
                    save_token(token_file, st, poll_base)
                    if self.on_bound_callback and member_id:
                        try:
                            self.on_bound_callback(member_id, uid, inst)
                        except Exception as exc:
                            log.warning("同步成员 %s 微信绑定记录失败：%s", member_id, exc)
                with self._lock:
                    if bind_id in self._sessions:
                        self._sessions[bind_id]["status"] = "confirmed"
                        self._sessions[bind_id]["message"] = "✅ 微信绑定成功！机器人已自动热接入，无需重启服务，对方现在就可以直接给微信 ClawBot 发消息或发 /打开app。"
                return
            time.sleep(1)

        with self._lock:
            if bind_id in self._sessions and self._sessions[bind_id]["status"] not in ("confirmed", "error"):
                self._sessions[bind_id]["status"] = "expired"
                self._sessions[bind_id]["message"] = "等待扫码超时，请重新点击绑定"


def login_member(cfg, member_id: str) -> int:
    """终端里交互式为指定家庭成员扫码绑定独立微信机器人凭证（bot.py --login-member <member_id>）。"""
    mid = (member_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,32}", mid):
        print(f"❌ 非法成员 ID：{member_id!r}")
        return 1
    core.USE_SYSTEM_PROXY = cfg.use_system_proxy
    base = cfg.weixin_api_base or DEFAULT_API_BASE
    acc_dir = member_weixin_dir(cfg.data_dir, mid)
    token_file = acc_dir / "token.json"
    old_tokens = _old_tokens(token_file)

    def new_qr():
        r = request_qr(base, old_tokens)
        _show_qr(r["qrcode_img_content"])
        return r["qrcode"]

    try:
        qrcode_key = new_qr()
    except Exception as e:
        print(f"❌ 连接微信服务器失败：{e}")
        return 1

    poll_base, verify, refresh, scanned = base, None, 1, False
    deadline = time.time() + 480
    while time.time() < deadline:
        st = poll_qr(poll_base, qrcode_key, verify)
        status = st.get("status")
        if status == "scaned":
            verify = None
            if not scanned:
                print(f"成员 {mid} 已扫码，请在手机上确认…")
                scanned = True
        elif status == "need_verifycode":
            verify = input("请输入手机微信上显示的数字，然后回车：").strip()
            continue
        elif status == "verify_code_blocked":
            print("⛔ 数字输错次数太多，请稍后重试")
            return 1
        elif status == "scaned_but_redirect" and st.get("redirect_host"):
            poll_base = f"https://{st['redirect_host']}"
        elif status == "expired":
            refresh += 1
            if refresh > 3:
                print("二维码多次过期，请重新运行")
                return 1
            qrcode_key, scanned = new_qr(), False
        elif status == "confirmed":
            if not st.get("bot_token") or not st.get("ilink_bot_id"):
                print(f"❌ 登录确认了，但服务器没有返回凭证：{st}")
                return 1
            uid = str(st.get("ilink_user_id") or "").strip()
            fa_cfg = getattr(cfg, "family_assistant", None) or {}
            owner_id = str(fa_cfg.get("owner_member_id", "me")).strip() or "me"
            with _WEIXIN_BIND_COMMIT_LOCK:
                conflict = find_weixin_uid_conflict(
                    cfg.data_dir, mid, uid,
                    owner_member_id=owner_id,
                    primary_token_file=cfg.weixin_token_file,
                    members_list=_load_members_for_conflict(cfg),
                    bindings=fa_cfg.get("bindings") or {},
                )
                if conflict:
                    print(
                        f"⛔ 防呆拦截：该微信号已绑定给「{conflict['display_name']}（{conflict['member_id']}）」，"
                        "同一微信号不可重复绑定到不同家庭成员。"
                    )
                    return 1
                save_token(token_file, st, poll_base)
            # 同步写入数据库成员 weixin_uid 与 family_accounts 动态绑定表
            try:
                from domains.family_identity import FamilyIdentity
                from domains.identity import IdentityService
                from storage.db import Database
                db = Database(cfg.data_dir, vault_dir=cfg.vault)
                ident = IdentityService(db, cfg.household, cfg.members)
                fid = FamilyIdentity(db, ident.household_id, cfg.channel, cfg.family_assistant)
                uid = str(st.get("ilink_user_id") or "")
                inst = str(st.get("ilink_bot_id") or "")
                ident.set_member_weixin_uid(mid, uid)
                fid.bind_member_account(mid, uid, inst)
            except Exception as exc:
                print(f"⚠️ 凭证已保存，但同步数据库成员绑定提示：{exc}")
            print(f"\n✅ 已为成员 {mid} 绑定独立微信。凭证保存在 {token_file}（请勿外传）")
            print("后台运行中的机器人将在 3 秒内自动热接入该成员账号，无需重启。")
            return 0
        time.sleep(1)

    print("等待扫码超时，请重新运行")
    return 1


def _old_tokens(token_file: Path):
    try:
        return [json.loads(token_file.read_text("utf-8"))["bot_token"]]
    except Exception:
        return []


def login(cfg) -> int:
    """终端里交互式扫码绑定（bot.py --login）。"""
    core.USE_SYSTEM_PROXY = cfg.use_system_proxy
    base = cfg.weixin_api_base or DEFAULT_API_BASE
    token_file = cfg.weixin_token_file
    old_tokens = _old_tokens(token_file)

    def new_qr():
        r = request_qr(base, old_tokens)
        _show_qr(r["qrcode_img_content"])
        return r["qrcode"]

    try:
        qrcode_key = new_qr()
    except Exception as e:
        print(f"❌ 连接微信服务器失败：{e}")
        return 1

    poll_base, verify, refresh, scanned = base, None, 1, False
    deadline = time.time() + 480
    while time.time() < deadline:
        st = poll_qr(poll_base, qrcode_key, verify)
        status = st.get("status")

        if status == "scaned":
            verify = None
            if not scanned:
                print("已扫码，请在手机上确认…")
                scanned = True
        elif status == "need_verifycode":
            verify = input("请输入手机微信上显示的数字，然后回车：").strip()
            continue
        elif status == "verify_code_blocked":
            print("⛔ 数字输错次数太多，请稍后重新运行 --login")
            return 1
        elif status == "scaned_but_redirect" and st.get("redirect_host"):
            poll_base = f"https://{st['redirect_host']}"
        elif status == "expired":
            refresh += 1
            if refresh > 3:
                print("二维码多次过期，请重新运行 --login")
                return 1
            print("二维码已过期，正在刷新…")
            qrcode_key, scanned = new_qr(), False
        elif status == "binded_redirect":
            if token_file.exists():
                print("✅ 这个微信已经绑定过，原来的凭证仍然有效，无需重复绑定。")
                return 0
            print("这个微信之前已绑定过另一处。请在微信“我 → 设置 → 插件 → 微信 ClawBot”里解除旧绑定后重试。")
            return 1
        elif status == "confirmed":
            if not st.get("bot_token") or not st.get("ilink_bot_id"):
                print(f"❌ 登录确认了，但服务器没有返回凭证：{st}")
                return 1
            uid = str(st.get("ilink_user_id") or "").strip()
            data_dir = getattr(cfg, "data_dir", None)
            with _WEIXIN_BIND_COMMIT_LOCK:
                if data_dir and uid:
                    fa_cfg = getattr(cfg, "family_assistant", None) or {}
                    owner_id = str(fa_cfg.get("owner_member_id", "me")).strip() or "me"
                    conflict = find_weixin_uid_conflict(
                        data_dir, owner_id, uid,
                        owner_member_id=owner_id,
                        primary_token_file=cfg.weixin_token_file,
                        members_list=_load_members_for_conflict(cfg),
                        bindings=fa_cfg.get("bindings") or {},
                    )
                    if conflict:
                        print(
                            f"⛔ 防呆拦截：该微信号已绑定给「{conflict['display_name']}（{conflict['member_id']}）」，"
                            "同一微信号不可重复绑定到不同家庭成员。"
                        )
                        return 1
                save_token(token_file, st, poll_base)
            print(f"\n✅ 已绑定微信。凭证保存在 {token_file}（请勿外传）")
            print("如果机器人正在后台运行，它会在半分钟内自动换用新凭证，不需要重启。")
            return 0
        time.sleep(1)

    print("等待扫码超时，请重新运行 --login")
    return 1


# ───────────────────────────── 机器人 ─────────────────────────────

def _plain(text: str) -> str:
    """微信聊天不渲染 Markdown，去掉粗体、行内代码标记。"""
    return text.replace("**", "").replace("`", "")


# 会话失效（-14）时的处理节奏。官方插件的做法是暂停 60 分钟再试；
# 连续两次失效才认定需要重新扫码，然后把二维码发到邮箱。
PAUSE_SECONDS = 3600
RELOGIN_RETRY = [1800, 3600, 7200, 14400, 21600]   # 每次发二维码后，没扫码则隔多久再发一次（最后一档重复）
QR_WAIT_SECONDS = 480                               # 每个二维码最多等多久
TICK = 30                                           # 等待期间多久检查一次凭证文件是否被手动更新


class WeixinBot(core.Bot):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.cdn = cfg.weixin_cdn_base or DEFAULT_CDN_BASE
        self.cursor_file = core.BASE_DIR / "weixin_cursor.txt"
        self.cursor = self.cursor_file.read_text("utf-8").strip() if self.cursor_file.exists() else ""
        self.poll_timeout = 35.0
        self.status_file = core.BASE_DIR / "status.json"
        self.status = {"state": "starting", "last_ok": 0, "detail": ""}
        self._status_written = 0
        from notify import Notifier
        self.notifier = Notifier(cfg.alert, core.SSL_CTX)
        self._token_mtime = None
        self._load_token()
        self._member_tasks: dict = {}
        owner_id = getattr(self.kitchen_hub, "owner_member_id", "me") if self.kitchen_hub else "me"

        def _check_wx_conflict(target_mid: str, wx_uid: str):
            members_l = self.kitchen_hub.identity.list_members() if self.kitchen_hub else []
            fa_bindings = (getattr(cfg, "family_assistant", None) or {}).get("bindings") or {}
            return find_weixin_uid_conflict(
                cfg.data_dir,
                target_mid,
                wx_uid,
                owner_member_id=owner_id,
                primary_owner_uid=self.owner,
                primary_token_file=cfg.weixin_token_file,
                members_list=members_l,
                bindings=fa_bindings,
            )

        self._check_wx_conflict = _check_wx_conflict

        self.qr_bind_manager = WeixinQRBindManager(
            cfg.data_dir,
            api_base=self.base,
            on_bound_callback=self._on_member_weixin_bound,
            use_system_proxy=cfg.use_system_proxy,
            owner_member_id=owner_id,
            conflict_checker=_check_wx_conflict,
        )
        if self.kitchen_hub and hasattr(self.kitchen_hub, "web_server"):
            self.kitchen_hub.web_server.weixin_bind_manager = self.qr_bind_manager
            self.kitchen_hub.web_server.weixin_data_dir = cfg.data_dir

    def _on_member_weixin_bound(self, member_id: str, uid: str, instance: str) -> None:
        """PWA 网页扫码绑定成员微信成功后，自动同步数据库成员 weixin_uid 与 family_accounts 动态绑定。"""
        if self.kitchen_hub and hasattr(self.kitchen_hub, "identity"):
            self.kitchen_hub.identity.set_member_weixin_uid(member_id, uid)
        if self.family and hasattr(self.family, "identity"):
            self.family.identity.bind_member_account(member_id, uid, instance)

    async def _supervise_member_accounts(self) -> None:
        """每 3 秒热扫描 data_dir/weixin_accounts/*/token.json：新绑定成员自动启动并行轮询，解绑自动停用。"""
        root = Path(self.cfg.data_dir).expanduser() / "weixin_accounts"
        while True:
            try:
                active_ids = set()
                if root.is_dir():
                    for sub in sorted(root.iterdir()):
                        if sub.is_dir() and (sub / "token.json").is_file() and re.fullmatch(r"[A-Za-z0-9_\-]{1,32}", sub.name):
                            active_ids.add(sub.name)
                # 停止已解绑成员的协程
                for mid in list(self._member_tasks.keys()):
                    task = self._member_tasks[mid]
                    if mid not in active_ids or task.done():
                        if not task.done():
                            task.cancel()
                        self._member_tasks.pop(mid, None)
                # 启动新绑定成员的独立并行轮询协程
                for mid in sorted(active_ids):
                    if mid not in self._member_tasks:
                        acc_dir = root / mid
                        self._member_tasks[mid] = asyncio.create_task(
                            self._run_member_account_loop(mid, acc_dir),
                            name=f"weixin-member-{mid}",
                        )
                        log.info("✅ 已热接入成员 %s 的独立微信机器人轮询通道", mid)
            except Exception as exc:
                log.debug("扫描多成员微信账号池异常：%s", exc)
            await asyncio.sleep(3)

    async def _run_member_account_loop(self, member_id: str, acc_dir: Path) -> None:
        """单个家庭成员独立微信账号的长轮询消费协程（凭证、游标、心跳完全隔离）。"""
        token_file = acc_dir / "token.json"
        cursor_file = acc_dir / "cursor.txt"
        status_file = acc_dir / "status.json"
        cursor = cursor_file.read_text("utf-8").strip() if cursor_file.exists() else ""
        poll_timeout = 35.0
        failures = 0

        def _write_st(state: str, detail: str = "", ok: bool = False):
            st = {"member_id": member_id, "state": state, "detail": detail[:240], "updated": time.time()}
            if ok:
                st["last_ok"] = time.time()
            try:
                tmp = status_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(st, ensure_ascii=False), "utf-8")
                tmp.replace(status_file)
            except OSError:
                pass

        async def _call_member(base_url: str, token_val: str, endpoint: str, body: dict, timeout: float = 15):
            return await asyncio.to_thread(api, "POST", base_url, endpoint, body, token_val, timeout)

        while True:
            if not token_file.is_file():
                _write_st("unbound", "凭证已移除")
                return
            try:
                tok = json.loads(token_file.read_text("utf-8"))
                m_token = tok["bot_token"]
                m_base = self.cfg.weixin_api_base or tok.get("baseurl") or DEFAULT_API_BASE
                m_uid = tok.get("ilink_user_id", "")
                m_inst = tok.get("ilink_bot_id", "")
            except Exception as exc:
                _write_st("error", f"读取凭证失败：{type(exc).__name__}")
                await asyncio.sleep(10)
                continue

            try:
                resp = await _call_member(m_base, m_token, "ilink/bot/getupdates", {"get_updates_buf": cursor},
                                          timeout=poll_timeout + 5)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                if _is_timeout(exc):
                    _write_st("ok", ok=True)
                    continue
                failures += 1
                _write_st("error", f"拉取异常：{type(exc).__name__}")
                await asyncio.sleep(min(2 ** failures, 60))
                continue

            code = resp.get("errcode") or resp.get("ret") or 0
            if code == STALE_TOKEN_ERRCODE:
                _write_st("relogin", "成员微信会话失效，请在管理端重新扫码绑定")
                await asyncio.sleep(60)
                continue
            if code != 0:
                failures += 1
                _write_st("error", f"拉取错误码 {code}")
                await asyncio.sleep(min(2 ** failures, 60))
                continue

            failures = 0
            _write_st("ok", ok=True)
            if resp.get("longpolling_timeout_ms"):
                poll_timeout = max(5.0, resp["longpolling_timeout_ms"] / 1000)

            for m in resp.get("msgs") or []:
                if m.get("message_type") != MSG_FROM_USER or m.get("group_id"):
                    continue
                mid_str = str(m.get("message_id") or m.get("client_id") or "")
                from_uid = m.get("from_user_id", "")
                if not self.family or (m_uid and from_uid != m_uid):
                    continue
                await self._dispatch_member_message(member_id, m, mid_str, m_uid, m_inst, m_base, m_token)

            new_cursor = resp.get("get_updates_buf")
            if new_cursor is not None and new_cursor != cursor:
                try:
                    tmp = cursor_file.with_suffix(".tmp")
                    tmp.write_text(new_cursor, "utf-8")
                    tmp.replace(cursor_file)
                    cursor = new_cursor
                except OSError:
                    pass

    async def _dispatch_member_message(self, member_id: str, m: dict, mid: str, owner_uid: str, instance: str, base_url: str, bot_token: str) -> None:
        """将扩展成员独立微信账号收到的消息路由进同一 FamilyAssistant（严格绑定该 member_id 与私账隔离）。"""
        from domains.family_assistant import Incoming
        from domains.local_media import LocalMedia

        user = m.get("from_user_id", "")
        now = datetime.now()
        items = m.get("item_list") or []
        types = {i.get("type") for i in items}
        modality = next((name for t, name in [(VIDEO, "video"), (IMAGE, "image"), (VOICE, "voice"),
                                             (FILE, "file"), (TEXT, "text")] if t in types), "other")

        async def load(work):
            msg = Incoming()
            if FILE in types or not types or types - {IMAGE, VIDEO, VOICE, TEXT}:
                msg.legacy = True
                return msg
            media = LocalMedia(self.cfg.family_assistant, work)
            texts = []
            if len(items) > 8:
                raise ValueError("单条消息最多处理八份材料")
            for index, it in enumerate(items):
                t = it.get("type")
                if t == TEXT:
                    texts.append((it.get("text_item") or {}).get("text") or "")
                elif t == VOICE:
                    voice = it.get("voice_item") or {}
                    transcript = (voice.get("text") or "").strip()
                    is_bad_asr = (
                        not re.search(r"[一-鿿A-Za-z0-9]", transcript)
                        or "\ufffd" in transcript
                        or bool(re.fullmatch(r"(?:\[?(?:语音|噪音|听不清|无法识别|未能识别)\]?[。！!？?]*)", transcript))
                    )
                    if not is_bad_asr:
                        texts.append(transcript)
                        msg.origin = msg.origin or "weixin"
                        continue
                    msg.uncertain = bool(transcript)
                    data = b""
                    try:
                        data = await asyncio.to_thread(download_media, VOICE, voice, self.cdn)
                        local = await media.transcribe(data)
                    except Exception:
                        local = ""
                    if not local:
                        if data:
                            path = work / f"{index}.silk"
                            path.write_bytes(data)
                            msg.files.append(path)
                        msg.origin = "failed"
                        return msg
                    texts.append(local)
                    msg.uncertain = False
                    msg.origin = "local"
                elif t == IMAGE:
                    data = await asyncio.to_thread(download_media, t, it.get("image_item") or {}, self.cdn)
                    path = work / (str(index) + core.guess_ext(data))
                    path.write_bytes(data)
                    msg.files.append(path)
                elif t == VIDEO:
                    video = it.get("video_item") or {}
                    path = work / f"{index}.mp4"
                    limit = 64 << 20
                    if _size_hint(VIDEO, video) > limit:
                        raise ValueError("视频超出处理上限")
                    await asyncio.to_thread(download_media_to_file, t, video, self.cdn, path,
                                            _size_hint(t, video), max_bytes=limit)
                    msg.files.append(path)
            msg.text = "\n".join(texts).strip()
            msg.legacy = self.family_legacy_input(user, msg.text)
            if msg.files:
                msg.media = True
                msg.ocr, msg.frames = await media.extract(msg.files, work)
                if self.kitchen_hub and self.kitchen_hub.has_pending(user):
                    pending_state = self.kitchen_hub.claim_pending(user) or {}
                    if pending_state.get("mode") == "ingest_inv":
                        msg.pending_intent = "pantry_snapshot" if pending_state.get("replace") else "pantry"
            return msg

        async def original(msg, command):
            return "该账号为家庭协作成员，仅支持家庭协作（记账/厨房/学习/打开App），不写入主人个人收件箱。"

        async def answer(text):
            if not m.get("context_token"):
                return False
            resp = await asyncio.to_thread(api, "POST", base_url, "ilink/bot/sendmessage", {"msg": {
                "from_user_id": "",
                "to_user_id": user,
                "client_id": f"kb-{uuid.uuid4().hex}",
                "message_type": MSG_FROM_BOT,
                "message_state": STATE_FINISH,
                "context_token": m["context_token"],
                "item_list": [{"type": TEXT, "text_item": {"text": _plain(text)[:4000]}}],
            }}, bot_token, 15)
            return bool(isinstance(resp, dict) and not (resp.get("ret") or resp.get("errcode")))

        await self.family.dispatch(
            user, owner_uid, instance, mid, modality, now, load, original, answer,
            bound_member_id=member_id,
        )

    # ---------- 凭证与状态 ----------
    def _load_token(self):
        f = self.cfg.weixin_token_file
        tok = json.loads(f.read_text("utf-8"))
        self.token = tok["bot_token"]
        self.base = self.cfg.weixin_api_base or tok.get("baseurl") or DEFAULT_API_BASE
        self.owner = tok.get("ilink_user_id", "")
        self.instance = tok.get("ilink_bot_id", "")
        self._token_mtime = f.stat().st_mtime_ns

    def _token_changed(self) -> bool:
        """凭证文件被更新（例如在终端手动运行了 --login）时，自动换用新凭证。"""
        try:
            m = self.cfg.weixin_token_file.stat().st_mtime_ns
        except FileNotFoundError:
            return False
        if m != self._token_mtime:
            self._load_token()
            log.info("检测到新的微信凭证，已自动换用")
            return True
        return False

    def set_status(self, state, detail="", ok=False, force=False):
        self.status["state"] = state
        self.status["detail"] = detail
        if ok:
            self.status["last_ok"] = time.time()
        now = time.time()
        if force or not ok or now - self._status_written > 60:   # 正常情况下每分钟最多写一次
            self.status["updated"] = now
            tmp = self.status_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.status, ensure_ascii=False), "utf-8")
            tmp.replace(self.status_file)
            self._status_written = now

    async def _wait(self, seconds) -> bool:
        """等待一段时间；期间凭证被手动更新则提前返回 True。"""
        end = time.time() + seconds
        while time.time() < end:
            await asyncio.sleep(min(TICK, max(0.05, end - time.time())))
            if self._token_changed():
                return True
        return False

    async def call(self, endpoint, body, timeout=15):
        return await asyncio.to_thread(api, "POST", self.base, endpoint, body, self.token, timeout)

    # ---------- 收消息 ----------
    async def run_forever(self):
        if self.kitchen_hub:
            self.kitchen_hub.start_background_services()
        # 启动多成员微信账号热监控监督协程（任意新扫码绑定的成员 3 秒内自动上线）
        asyncio.create_task(self._supervise_member_accounts(), name="weixin-member-supervisor")
        log.info("正在连接微信（ClawBot）%s", self.base)
        try:
            await self.call("ilink/bot/msg/notifystart", {}, timeout=10)
        except Exception as e:
            log.debug("notifystart 失败（可忽略）：%s", e)
        connected, failures, stale = False, 0, 0
        while True:
            self._token_changed()
            try:
                resp = await self.call("ilink/bot/getupdates", {"get_updates_buf": self.cursor},
                                       timeout=self.poll_timeout + 5)
            except Exception as e:
                if _is_timeout(e):
                    self.set_status("ok", ok=True)
                    continue  # 长轮询超时属于正常情况
                failures += 1
                wait = min(2 ** failures, 60)
                if isinstance(e, core.ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(e):
                    log.warning("证书验证失败：%s。可能有代理软件在拦截 HTTPS，%d 秒后重试", e, wait)
                else:
                    log.warning("连接微信失败：%r，%d 秒后重试", e, wait)
                self.set_status("error", f"连接微信失败：{e!r}"[:300])
                connected = False
                await asyncio.sleep(wait)
                continue

            code = resp.get("errcode") or resp.get("ret") or 0
            if code == STALE_TOKEN_ERRCODE:
                connected = False
                stale += 1
                if stale == 1:
                    log.warning("微信会话失效（errcode -14），按官方插件的做法暂停 %d 分钟后重试", PAUSE_SECONDS // 60)
                    self.set_status("paused", "微信会话失效，暂停后自动重试")
                    await self._wait(PAUSE_SECONDS)
                else:
                    log.error("微信会话持续失效，需要重新扫码，正在把二维码发到邮箱")
                    await self.relogin()
                    stale = 0
                continue
            if code != 0:
                failures += 1
                wait = min(2 ** failures, 60)
                log.warning("拉取错误码 %s，%d 秒后重试", code, wait)
                self.set_status("error", f"拉取错误码 {code}")
                await asyncio.sleep(wait)
                continue

            failures, stale = 0, 0
            if not connected:
                log.info("✅ 已连接微信，开始接收消息")
                connected = True
                self.set_status("ok", ok=True, force=True)
            else:
                self.set_status("ok", ok=True)
            if resp.get("longpolling_timeout_ms"):
                self.poll_timeout = max(5.0, resp["longpolling_timeout_ms"] / 1000)
            try:
                await self.accept_batch(resp)
            except Exception as exc:
                # 收件或落盘故障，保留旧游标。重放由持久化收件日志去重。
                log.warning("微信批次尚未提交，稍后重试 %s", type(exc).__name__)
                self.set_status("error", "批次尚未提交")
                await asyncio.sleep(3)

    async def accept_batch(self, resp):
        for m in resp.get("msgs") or []:
            if self.family:
                await self.on_weixin_message(m)
            else:
                asyncio.create_task(self.safe(self.on_weixin_message(m)))
        cursor = resp.get("get_updates_buf")
        if cursor is not None and cursor != self.cursor:
            tmp = self.cursor_file.with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8") as out:
                out.write(cursor)
                out.flush()
                os.fsync(out.fileno())
            tmp.replace(self.cursor_file)
            self.cursor = cursor

    # ---------- 会话失效后重新登录 ----------
    async def _session_ok(self) -> bool:
        try:
            r = await self.call("ilink/bot/getupdates", {"get_updates_buf": self.cursor}, timeout=8)
        except Exception as e:
            return _is_timeout(e)   # 服务器在长轮询中挂起 = 会话正常
        return (r.get("errcode") or r.get("ret") or 0) != STALE_TOKEN_ERRCODE

    async def relogin(self):
        """把登录二维码发到邮箱，等你扫码；没扫就隔一段时间再发一张新的。
        期间如果你在终端手动 --login 了，或者会话自己恢复了，就直接继续工作。"""
        token_file = self.cfg.weixin_token_file
        attempt = 0
        while True:
            if attempt:
                delay = RELOGIN_RETRY[min(attempt - 1, len(RELOGIN_RETRY) - 1)]
                if await self._wait(delay):
                    return
            attempt += 1
            if await self._session_ok():
                log.info("微信会话已自行恢复")
                return
            if not self.notifier.configured:
                self.set_status("relogin", "需要重新扫码，但没有配置告警邮箱，请在 Mac mini 上运行 bot.py --login")
                log.error("没有配置告警邮箱，无法把二维码发给你。请在 Mac mini 终端运行：.venv/bin/python bot.py --login")
                if await self._wait(RELOGIN_RETRY[-1]):
                    return
                continue
            try:
                qr = await asyncio.to_thread(request_qr, self.base, _old_tokens(token_file))
            except Exception as e:
                log.warning("获取登录二维码失败：%r", e)
                self.set_status("relogin", f"获取登录二维码失败：{e!r}"[:300])
                continue
            link = qr["qrcode_img_content"]
            next_in = RELOGIN_RETRY[min(attempt - 1, len(RELOGIN_RETRY) - 1)] // 60
            body = (
                "知识库机器人的微信会话失效了，需要你重新扫码确认。\n\n"
                "方法一：在电脑上打开这封邮件，用手机微信“扫一扫”扫描下方二维码，然后在手机上确认。\n"
                "方法二：在手机上打开这封邮件，长按下方二维码图片 →“识别图中二维码”。\n"
                f"方法三：在手机微信里打开这个链接：{link}\n\n"
                f"二维码几分钟内有效。如果过期了，{next_in} 分钟后会自动再发一张新的。\n"
                f"也可以通过屏幕共享在 Mac mini 终端运行：cd {core.BASE_DIR} && .venv/bin/python bot.py --login\n"
                "（重新绑定后机器人会自动恢复，不需要重启。）"
            )
            self.notifier.send("⚠️ 知识库：微信需要重新扫码", body, image_png=qr_png(link))
            self.set_status("relogin", "等待重新扫码，二维码已发到邮箱")

            poll_base, deadline = self.base, time.time() + QR_WAIT_SECONDS
            while time.time() < deadline:
                if self._token_changed():
                    self.set_status("ok", "已手动重新绑定", ok=True, force=True)
                    return
                st = await asyncio.to_thread(poll_qr, poll_base, qr["qrcode"])
                status = st.get("status")
                if status == "confirmed" and st.get("bot_token") and st.get("ilink_bot_id"):
                    uid = str(st.get("ilink_user_id") or "").strip()
                    owner_id = getattr(self.kitchen_hub, "owner_member_id", "me") if self.kitchen_hub else "me"
                    with _WEIXIN_BIND_COMMIT_LOCK:
                        conflict = self._check_wx_conflict(owner_id, uid) if uid else None
                        if conflict:
                            c_name = conflict.get("display_name") or conflict.get("member_id")
                            log.error("⛔ 邮件重登防呆拦截：扫码微信号已归属其他成员 %s，已拒绝覆盖主凭证", c_name)
                            self.notifier.send(
                                "⛔ 知识库：微信扫码账号冲突",
                                f"刚才扫码的微信号已绑定给家庭成员「{c_name}」，请务必使用【主管理员本人微信】重新扫码。",
                            )
                            break
                        save_token(token_file, st, poll_base)
                        self._load_token()
                    log.info("✅ 已通过邮件二维码重新绑定微信")
                    self.notifier.send("✅ 知识库：微信已重新绑定", "扫码成功，机器人已恢复工作。")
                    self.set_status("ok", "已重新绑定", ok=True, force=True)
                    return
                if status == "binded_redirect":
                    log.info("服务器表示原来的绑定仍然有效，继续使用原凭证")
                    self.set_status("ok", "原绑定仍有效", ok=True, force=True)
                    return
                if status == "scaned_but_redirect" and st.get("redirect_host"):
                    poll_base = f"https://{st['redirect_host']}"
                elif status in ("need_verifycode", "verify_code_blocked"):
                    self.notifier.send(
                        "⚠️ 知识库：扫码需要输入验证码",
                        "微信要求在 Mac mini 上输入手机显示的数字，邮件扫码这条路走不通了。\n"
                        "请通过屏幕共享连上 Mac mini，在终端运行：\n"
                        f"cd {core.BASE_DIR} && .venv/bin/python bot.py --login\n"
                        "按提示扫码并输入数字，完成后机器人会自动恢复。")
                    break
                elif status == "expired":
                    break
                await asyncio.sleep(1)

    # ---------- 发消息 ----------
    async def reply_to(self, to_user: str, context_token: str, text: str):
        response = await self.call("ilink/bot/sendmessage", {"msg": {
            "from_user_id": "",
            "to_user_id": to_user,
            "client_id": f"kb-{uuid.uuid4().hex}",
            "message_type": MSG_FROM_BOT,
            "message_state": STATE_FINISH,
            "context_token": context_token,
            "item_list": [{"type": TEXT, "text_item": {"text": _plain(text)[:4000]}}],
        }})
        return bool(isinstance(response, dict) and not (response.get("ret") or response.get("errcode")))

    # ---------- 处理 ----------
    async def family_weixin(self, m, mid):
        from domains.family_assistant import Incoming
        from domains.local_media import LocalMedia

        user = m.get("from_user_id", "")
        if not self.owner or user not in {self.owner, *self.cfg.weixin_allowed}:
            self.family.store.audit("chat_denied")
            return
        now = datetime.now()
        items = m.get("item_list") or []
        types = {i.get("type") for i in items}
        modality = next((name for t, name in [(VIDEO, "video"), (IMAGE, "image"), (VOICE, "voice"),
                                             (FILE, "file"), (TEXT, "text")] if t in types), "other")

        async def load(work):
            msg = Incoming()
            if FILE in types or not types or types - {IMAGE, VIDEO, VOICE, TEXT}:
                msg.legacy = True
                return msg
            media = LocalMedia(self.cfg.family_assistant, work)
            texts = []
            if len(items) > 8:
                raise ValueError("单条消息最多处理八份材料")
            for index, it in enumerate(items):
                t = it.get("type")
                if t == TEXT:
                    texts.append((it.get("text_item") or {}).get("text") or "")
                elif t == VOICE:
                    voice = it.get("voice_item") or {}
                    transcript = (voice.get("text") or "").strip()
                    is_bad_asr = (
                        not re.search(r"[一-鿿A-Za-z0-9]", transcript)
                        or "\ufffd" in transcript
                        or bool(re.fullmatch(r"(?:\[?(?:语音|噪音|听不清|无法识别|未能识别)\]?[。！!？?]*)", transcript))
                    )
                    if not is_bad_asr:
                        texts.append(transcript)
                        msg.origin = msg.origin or "weixin"
                        continue
                    msg.uncertain = bool(transcript)
                    data = b""
                    try:
                        data = await asyncio.to_thread(download_media, VOICE, voice, self.cdn)
                        local = await media.transcribe(data)
                    except Exception:
                        local = ""
                    if not local:
                        if data:
                            path = work / f"{index}.silk"
                            path.write_bytes(data)
                            msg.files.append(path)
                        msg.origin = "failed"
                        return msg
                    texts.append(local)
                    msg.uncertain = False
                    msg.origin = "local"
                elif t == IMAGE:
                    data = await asyncio.to_thread(download_media, t, it.get("image_item") or {}, self.cdn)
                    path = work / (str(index) + core.guess_ext(data))
                    path.write_bytes(data)
                    msg.files.append(path)
                elif t == VIDEO:
                    video = it.get("video_item") or {}
                    path = work / f"{index}.mp4"
                    limit = 64 << 20
                    if _size_hint(VIDEO, video) > limit:
                        raise ValueError("视频超出处理上限")
                    await asyncio.to_thread(download_media_to_file, t, video, self.cdn, path,
                                            _size_hint(t, video), max_bytes=limit)
                    msg.files.append(path)
            msg.text = "\n".join(texts).strip()
            msg.legacy = self.family_legacy_input(user, msg.text)
            if msg.files:
                msg.media = True
                msg.ocr, msg.frames = await media.extract(msg.files, work)
                if self.kitchen_hub and self.kitchen_hub.has_pending(user):
                    pending_state = self.kitchen_hub.claim_pending(user) or {}
                    if pending_state.get("mode") == "ingest_inv":
                        msg.pending_intent = "pantry_snapshot" if pending_state.get("replace") else "pantry"
            return msg

        async def original(msg, command):
            if command:
                return await self.handle_items([{"type": TEXT, "text_item": {"text": command}}], user, now)
            if msg.files:
                return await self.family_attachment_note(msg, user, now, modality)
            if msg.origin == "local":
                return await self.handle_items([{"type": VOICE, "voice_item": {"text": msg.text}}], user, now)
            return await self.handle_items(items, user, now)

        async def answer(text):
            if not m.get("context_token"):
                return False
            return await self.reply_to(user, m["context_token"], text)

        await self.family.dispatch(user, self.owner, self.instance, mid, modality, now, load, original, answer)

    async def on_weixin_message(self, m: dict):
        if m.get("message_type") != MSG_FROM_USER:
            return
        if m.get("group_id"):
            return  # 只处理和机器人的单聊
        mid = str(m.get("message_id") or m.get("client_id") or "")
        if self.family:
            return await self.family_weixin(m, mid)
        if mid and mid in self.state.seen:
            return
        if mid:
            self.state.seen.append(mid)
        user = m.get("from_user_id", "")
        allowed = {self.owner, *self.cfg.weixin_allowed} - {""}
        if allowed and user not in allowed:
            log.info("忽略未授权用户 %s 的消息", user)
            return

        now = datetime.now()
        try:
            result = await self.handle_items(m.get("item_list") or [], user, now)
        except Exception as e:
            log.exception("保存失败")
            result = f"⚠️ 保存失败：{e}"
        self.state.save()
        if result and m.get("context_token"):
            try:
                await self.reply_to(user, m["context_token"], result)
            except Exception as e:
                log.warning("回复失败（笔记已保存）：%s", e)

    async def save_big(self, t: int, item: dict, now: datetime) -> str:
        """视频、文件：先查硬盘空间，再流式下载到临时文件，最后改成正式文件名。
        返回（写进笔记的那一行, 回复里附带的说明）。"""
        hint = _size_hint(t, item)
        d = self.cfg.vault / self.cfg.attach_dir
        d.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(d).free
        if hint and free - hint < self.cfg.min_free_gb * 1024 ** 3:
            raise RuntimeError(f"硬盘空间不够（文件 {_mb(hint)}，剩余 {free / 1024 ** 3:.1f} GB）")
        part = d / f".{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}.part"
        t0 = time.monotonic()
        size = await asyncio.to_thread(download_media_to_file, t, item, self.cdn, part, hint)
        try:
            if t == FILE and item.get("file_name"):
                name = item["file_name"]
            else:
                with open(part, "rb") as f:
                    name = f"{now:%Y%m%d-%H%M%S}{core.guess_ext(f.read(16))}"
            final = self.vault.attachment_path(name)
            os.replace(part, final)
        finally:
            part.unlink(missing_ok=True)
        rel = str(final.relative_to(self.cfg.vault))
        log.info("已保存 %s（%s，用时 %.0f 秒）", rel, _mb(size), time.monotonic() - t0)
        info = f"大小 {_mb(size)}"
        if size > self.cfg.sync_limit_mb * 1048576:
            info += (f"\n⚠️ 超过 {self.cfg.sync_limit_mb} MB，LiveSync 不会把它同步到其他设备，"
                     "需要在各设备 LiveSync 的「最大文件大小」里调大")
        return f"📎 [[{rel}|{final.name}]]（{_mb(size)}）", info

    @staticmethod
    def _ref_text(items):
        for it in items:
            ref = it.get("ref_msg") or {}
            mi = ref.get("message_item") or {}
            t = (mi.get("text_item") or {}).get("text") or (mi.get("voice_item") or {}).get("text") \
                or ref.get("title")
            if t:
                return t.replace("\n", " ")[:200]
        return ""

    async def handle_items(self, items, user, now):
        quote = self._ref_text(items)
        texts, embeds, kinds, notes, image_files = [], [], [], [], []
        has_image_item = any(it.get("type") == IMAGE for it in items)
        # 在异步从微信 CDN 下载图片前原子认领当时的食材录入等待态，杜绝并发消息抢占状态
        claimed_pending = (
            self.kitchen_hub.claim_pending(user)
            if (has_image_item and self.kitchen_hub)
            else None
        )
        for it in items:
            t = it.get("type")
            if t == TEXT:
                texts.append((it.get("text_item") or {}).get("text", ""))
                kinds.append("text")
            elif t == VOICE:
                v = it.get("voice_item") or {}
                if v.get("text"):
                    texts.append(v["text"])
                else:
                    try:
                        data = await asyncio.to_thread(download_media, VOICE, v, self.cdn)
                        p = self.vault.save_attachment(data, f"{now:%Y%m%d-%H%M%S}.silk", now)
                        embeds.append(f"🎙 语音（未能自动转文字）[[{p}]]")
                    except Exception as e:
                        embeds.append(f"🎙 语音（未能转文字，也未能保存：{e}）")
                kinds.append("voice")
            elif t == IMAGE:
                item = it.get("image_item") or {}
                try:
                    data = await asyncio.to_thread(download_media, t, item, self.cdn)
                    p = self.vault.save_attachment(data, f"{now:%Y%m%d-%H%M%S}{core.guess_ext(data)}", now)
                    embeds.append(f"![[{p}]]")
                    image_files.append(self.cfg.vault / p)
                except Exception as e:
                    embeds.append(f"（图片保存失败：{e}）")
                kinds.append("image")
            elif t in (FILE, VIDEO):
                item = it.get("file_item" if t == FILE else "video_item") or {}
                what = "文件" if t == FILE else "视频"
                try:
                    line, info = await self.save_big(t, item, now)
                    embeds.append(line)
                    notes.append(info)
                except Exception as e:
                    log.exception("%s保存失败", what)
                    embeds.append(f"（{what}保存失败：{e}）")
                    notes.append(f"⚠️ {what}保存失败：{e}")
                kinds.append("file" if t == FILE else "video")

        text = "\n".join(x for x in texts if x).strip()
        if has_image_item and not image_files and claimed_pending and self.kitchen_hub:
            self.kitchen_hub.restore_pending(user, claimed_pending)

        if not text and not embeds:
            return "（空消息或暂不支持的消息类型，未保存）"

        # 拍冰箱或买菜截图识食材（当处于 /录入食材 等待态或配文以 食材/#食材 开头时触发）
        if image_files and self.kitchen_hub:
            k_img_reply = await self.kitchen_hub.handle_pending_or_media(
                user,
                text=text,
                image_paths=image_files,
                claimed_pending=claimed_pending,
                bot_owner_uid=self.owner,
            )
            if k_img_reply is not None:
                return k_img_reply

        # 纯文字时先看是不是指令；纯语音时看是不是在等待追加/改写或食材录入内容
        if text and not embeds and kinds in (["text"], ["voice"]):
            cmd = self.command(text, user, now, voice=(kinds == ["voice"]), bot_owner_uid=self.owner)
            if cmd is not None:
                return await cmd if asyncio.iscoroutine(cmd) else cmd

        if text:
            rel, name, text = self.vault.route(text)
        else:
            rel, name = self.cfg.inbox_dir, "收件箱"
        body = "\n".join([text] + embeds).strip()
        if quote:
            body += f"\n\n> 引用：{quote}"
        mtype = kinds[0] if len(set(kinds)) == 1 else "mixed"
        slug = text or {"image": "图片", "file": "文件", "video": "视频", "voice": "语音"}.get(mtype, "记录")
        meta = {"source": "微信", "type": mtype, "author": self.cfg.names.get(user, user)}
        await self.vault.create_note(rel, body, now, meta, slug=slug)

        if mtype == "voice" and text:
            return f"✓ 已存入 {name}\n「{text}」"
        label = {"image": "🖼 图片", "file": "📎 文件", "video": "🎬 视频"}.get(mtype)
        msg = f"{label}已存入 {name}" if label else f"✓ 已存入 {name}"
        if mtype in ("file", "video") and notes and all(n.startswith("⚠️") and "保存失败" in n for n in notes):
            msg = f"⚠️ {label[2:]}没有存上，只在 {name} 记了一条笔记"
        return "\n".join([msg] + notes)
