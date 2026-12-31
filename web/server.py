"""V3.1 多角色家庭 PWA 完整 Web 服务器（含强 RBAC、行级隔离、内网限定与向后兼容 /m/<token>）。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html as html_lib
import json
import logging
import mimetypes
import os
import re
import threading
import uuid
from datetime import date, datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set
from urllib.parse import parse_qs, unquote, urlparse

from core.identity import ROLE_EDITABLE_SCOPES, SessionManager, SessionPrincipal, parse_device_ua
from core.observability import GLOBAL_METRICS, build_healthz_payload, new_trace_id
from domains.ledger_parse import EVENTS as LEDGER_EVENTS, LEDGER_KINDS
from domains.recipe_visuals import recipe_slug
from elder_delivery.web_server import LOOPBACK_HOSTS, render_elder_menu_html
from web.pwa_assets import PWA_APP_HTML, PWA_SW_JS, build_pwa_manifest
from web.security import PooledHTTPServer, RateLimiter, SECURITY_HEADERS, is_internal_request

mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("image/webp", ".webp")
log = logging.getLogger("kb-bot")

SESSION_COOKIE_NAME = "fhub_session"
MAX_JSON_BODY_BYTES = 16 * 1024 * 1024  # 允许用户上传 12MB 实拍图（含 base64 开销）
_PWA_ICON_CACHE: Dict[int, bytes] = {}


def _render_pwa_icon_png(size: int) -> bytes:
    """纯本机离线生成 PWA 安装图标 PNG（192x192 / 512x512），零外链依赖。"""
    sz = 512 if int(size) >= 384 else 192
    cached = _PWA_ICON_CACHE.get(sz)
    if cached:
        return cached
    try:
        import io
        from PIL import Image, ImageDraw
        img = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        pad = int(sz * 0.04)
        rad = int(sz * 0.22)
        draw.rounded_rectangle([pad, pad, sz - pad, sz - pad], radius=rad, fill=(23, 107, 69, 255))
        # 白色极简小屋屋顶与机身
        cx = sz // 2
        roof = [
            (cx, int(sz * 0.20)),
            (int(sz * 0.18), int(sz * 0.49)),
            (int(sz * 0.82), int(sz * 0.49)),
        ]
        draw.polygon(roof, fill=(255, 255, 255, 255))
        body = [int(sz * 0.27), int(sz * 0.47), int(sz * 0.73), int(sz * 0.79)]
        draw.rounded_rectangle(body, radius=int(sz * 0.05), fill=(255, 255, 255, 255))
        door = [int(sz * 0.43), int(sz * 0.58), int(sz * 0.57), int(sz * 0.79)]
        draw.rounded_rectangle(door, radius=int(sz * 0.03), fill=(23, 107, 69, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        data = buf.getvalue()
    except Exception:
        # 极端缺少 Pillow 环境时退回极小合法 1x1 绿色 PNG
        data = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        )
    _PWA_ICON_CACHE[sz] = data
    return data


def _local_qr_data_url(content: str) -> str:
    """使用纯 Python qrcode 库本机离线生成 PNG Data URL，零第三方网络依赖。"""
    try:
        import io
        import qrcode
        from qrcode.image.pure import PyPNGImage
        buf = io.BytesIO()
        qrcode.make(content, image_factory=PyPNGImage, box_size=7, border=3).save(buf)
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""


def _render_ticket_confirm_html(
    household_name: str,
    member_name: str,
    role: str,
    device_hint: str,
    remaining_seconds: int,
    ticket: str,
    *,
    error_msg: str = "",
    is_wechat: bool = False,
) -> str:
    """防微信复制/预抓取误烧的二步登录确认页：GET 绝不消费一次性票据，点击按钮发起 POST 才完成登录。"""
    role_cn = {"admin": "家庭管理员", "co_admin": "共同管理", "elder": "长辈做饭端", "helper": "帮手端"}.get(role, role)
    hh = html_lib.escape(household_name or "家庭管家")
    mn = html_lib.escape(member_name or "")
    dh = html_lib.escape(device_hint or "")
    err = html_lib.escape(error_msg or "")
    tk = html_lib.escape(ticket or "")
    if err:
        body_html = f"""
        <div class="icon">⚠️</div>
        <h1>登录链接已失效</h1>
        <p class="desc">{err}</p>
        <p class="hint">请让家庭管理员在 Mac mini「设置 → 成员与开通管理」重新生成扫码入口，或自己在微信发送 <code>/打开app</code> 获取新链接。</p>
        """
    else:
        wechat_tip = ""
        if is_wechat:
            wechat_tip = """
        <div class="wx-warn">
          <strong>⚠️ 检测到正在微信内打开（重要防呆提醒）</strong><br>
          若想把它添加到手机桌面做成独立 App，<b>请勿现在点下方绿色登录按钮！</b><br>
          请先点右上角 <code>···</code> → 选择 <b>「在默认浏览器打开」</b>（Safari / Chrome），跳转到浏览器后再点登录。<br>
          跳转前本链接<b>不会被消耗</b>；若先在微信里点登录，后续再转浏览器会提示未登录。
        </div>"""
        body_html = f"""
        <div class="icon">🏡</div>
        <h1>{hh}</h1>
        <p class="desc">即将以 <strong>{mn}（{html_lib.escape(role_cn)}）</strong> 身份登录此设备</p>
        {wechat_tip}
        <div class="meta">当前识别设备：{dh}<br>此安全链接剩余有效时间：约 {max(1, int(remaining_seconds))} 秒</div>
        <form method="POST" action="/auth/ticket/{tk}">
          <button type="submit" class="btn">确认在此设备登录</button>
        </form>
        <p class="hint">{"若仅需在微信内临时查看可直接点击上方按钮；推荐先用默认浏览器打开再登录，登录后添加到手机主屏幕即可 30 天免登录秒开。" if is_wechat else "登录后建议将页面「添加到主屏幕」，以后直接点桌面图标即可秒开。若您只是复制链接转发给家人，请勿点击上方按钮，链接不会被消耗。"}</p>
        """
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1" />
<title>{hh} · 设备安全登录</title>
<style>
  body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#F4F6F5;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;color:#1F2937;padding:20px;box-sizing:border-box}}
  .card{{width:100%;max-width:410px;background:#fff;border-radius:20px;padding:26px 22px;box-shadow:0 10px 30px rgba(0,0,0,.08);text-align:center}}
  .icon{{font-size:44px;margin-bottom:8px}}
  h1{{margin:0 0 10px;font-size:22px;color:#176B45}}
  .desc{{margin:0 0 14px;font-size:16px;line-height:1.5}}
  .wx-warn{{background:#FFF4D6;border:1.5px solid #D9820B;color:#7A4400;border-radius:12px;padding:12px;font-size:13px;line-height:1.6;margin-bottom:14px;text-align:left}}
  .meta{{background:#ECFDF5;color:#065F46;border-radius:12px;padding:12px;font-size:13px;line-height:1.6;margin-bottom:18px}}
  .btn{{width:100%;padding:14px 18px;border:none;border-radius:12px;background:#176B45;color:#fff;font-size:17px;font-weight:700;cursor:pointer}}
  .btn:active{{opacity:.9}}
  .hint{{margin:14px 0 0;font-size:12px;color:#6B7280;line-height:1.55}}
  code{{background:#F3F4F6;padding:2px 6px;border-radius:6px}}
</style>
</head>
<body><div class="card">{body_html}</div></body>
</html>"""


class FamilyPWAServer:
    """
    家庭数字生活管家 V3.1 统一 Web 服务器：
    - 使用有界线程池 PooledHTTPServer(max_workers=16, socket_timeout=15s)；
    - 全站强制 CSP / nosniff / DENY / no-referrer 安全响应头与滑动窗口 Rate Limit；
    - 完整支持 Magic Ticket -> HttpOnly + SameSite=Strict (+Secure) 会话 Cookie；
    - 全部 REST API 服务端强制 RBAC + 行级隔离，管理与监控端点严格限内网访问；
    - 100% 兼容原有 /m/<token>、/healthz、/metrics 与 ElderMenuWebServer 全部公开方法。
    """

    def __init__(
        self,
        host: str,
        port: int,
        media_cache_root: Path,
        token_getter: Callable[[], str],
        bundle_getter: Callable[[], Optional[Dict[str, Any]]],
        household_name_getter: Callable[[], str],
        allowed_media_getter: Optional[Callable[[], Set[str]]] = None,
        public_base_url: str = "",
        delivery_getter: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
        db: Any = None,
        status_file: Optional[Path] = None,
        *,
        sessions: Optional[SessionManager] = None,
        controller: Any = None,
        ledger: Any = None,
        study: Any = None,
        family_store: Any = None,
        draft_executor: Optional[Callable[[Dict[str, Any], str], str]] = None,
        rate_limit_per_min: int = 180,
        auth_rate_limit_per_min: int = 30,
        max_workers: int = 16,
        socket_timeout: float = 15.0,
    ):
        clean_host = (host or "127.0.0.1").strip().lower()
        if clean_host not in LOOPBACK_HOSTS:
            raise ValueError(
                f"安全限制：家庭 Web 服务只能绑定回环地址 {sorted(LOOPBACK_HOSTS)}，拒绝绑定 {host!r}"
            )
        self.host = clean_host
        self.port = int(port)
        self.media_cache_root = Path(media_cache_root).expanduser().resolve()
        self.token_getter = token_getter
        self.bundle_getter = bundle_getter
        self.household_name_getter = household_name_getter
        self.allowed_media_getter = allowed_media_getter
        self.public_base_url = public_base_url.rstrip("/")
        self.delivery_getter = delivery_getter
        self.db = db
        self.status_file = status_file
        self.sessions = sessions
        self.controller = controller
        self.ledger = ledger
        self.study = study
        self.family_store = family_store
        self.draft_executor = draft_executor
        self.weixin_bind_manager: Any = None
        self.weixin_data_dir: Optional[Path] = (db.data_dir if db is not None and hasattr(db, "data_dir") else None)
        self.rate_limiter = RateLimiter(default_limit=rate_limit_per_min, window_seconds=60.0)
        self.auth_rate_limit = int(auth_rate_limit_per_min)
        self.max_workers = max(4, int(max_workers))
        self.socket_timeout = float(socket_timeout)
        self._httpd: Optional[PooledHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def is_running(self) -> bool:
        return self._httpd is not None

    @property
    def bound_port(self) -> int:
        return self._httpd.server_port if self._httpd else self.port

    @property
    def has_public_url(self) -> bool:
        if not self.public_base_url:
            return False
        p = urlparse(self.public_base_url)
        return bool(p.scheme in ("http", "https") and p.hostname and p.hostname not in LOOPBACK_HOSTS)

    def local_base_url(self) -> str:
        return f"http://{self.host}:{self.bound_port}"

    def local_elder_menu_url(self) -> str:
        tok = self.token_getter()
        return f"http://{self.host}:{self.bound_port}/m/{tok}"

    def public_elder_menu_url(self) -> str:
        if not self.has_public_url:
            return ""
        tok = self.token_getter()
        return f"{self.public_base_url}/m/{tok}"

    def elder_menu_url(self) -> str:
        return self.public_elder_menu_url() or self.local_elder_menu_url()

    def public_or_local_video_url(self, video_rel: str) -> str:
        if not video_rel:
            return ""
        return f"{self.elder_menu_url()}/media/{video_rel}"

    def build_ticket_url(self, ticket: str) -> str:
        base = self.public_base_url if self.has_public_url else self.local_base_url()
        return f"{base}/auth/ticket/{ticket}"

    def _collect_allowed_rel_paths(self, scoped: Optional[Dict[str, Any]] = None) -> Set[str]:
        if scoped is None and self.allowed_media_getter is not None:
            return self.allowed_media_getter()
        b = scoped if scoped is not None else self.bundle_getter()
        allowed: Set[str] = set()
        if b:
            if b.get("video_path"):
                allowed.add(str(b["video_path"]))
            for it in b.get("items") or []:
                if it.get("image_path"):
                    allowed.add(str(it["image_path"]))
                if it.get("audio_path"):
                    allowed.add(str(it["audio_path"]))
        return allowed

    def _run_coro(self, coro: Any) -> Any:
        return asyncio.run(coro)

    def start(self) -> None:
        if self._httpd is not None:
            return
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _client_ip(self) -> str:
                return (self.client_address[0] if self.client_address else "").strip() or "127.0.0.1"

            def _is_internal(self) -> bool:
                return is_internal_request(
                    self._client_ip(),
                    self.headers.get("X-Forwarded-For", ""),
                    self.headers.get("X-Real-IP", ""),
                )

            def _is_https_request(self) -> bool:
                proto = (self.headers.get("X-Forwarded-Proto") or "").strip().lower()
                return proto == "https" or outer.public_base_url.startswith("https://")

            def _safe_write(self, payload: bytes) -> bool:
                try:
                    self.wfile.write(payload)
                    return True
                except (BrokenPipeError, ConnectionResetError):
                    return False

            def _send_sec_headers(self) -> None:
                for k, v in SECURITY_HEADERS.items():
                    self.send_header(k, v)

            def _send_json(self, status: int, data: Any, *, extra_headers: Optional[Dict[str, str]] = None) -> None:
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self._send_sec_headers()
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self._safe_write(body)

            def _send_bytes(self, status: int, content_type: str, data: bytes, *, cache_control: str = "no-store") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", cache_control)
                self._send_sec_headers()
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self._safe_write(data)

            def _read_json_body(self) -> Optional[Dict[str, Any]]:
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    return None
                if length <= 0:
                    return {}
                if length > MAX_JSON_BODY_BYTES:
                    return None
                raw = self.rfile.read(length)
                try:
                    obj = json.loads(raw.decode("utf-8"))
                    return obj if isinstance(obj, dict) else None
                except Exception:
                    return None

            def _get_session_cookie(self) -> str:
                raw_cookie = self.headers.get("Cookie") or ""
                if not raw_cookie:
                    return ""
                c = SimpleCookie()
                try:
                    c.load(raw_cookie)
                except Exception:
                    return ""
                morsel = c.get(SESSION_COOKIE_NAME)
                return morsel.value.strip() if morsel else ""

            def _require_auth(
                self,
                *,
                roles: Optional[Set[str]] = None,
                scope: Optional[str] = None,
                internal_only: bool = False,
                action_name: str = "",
            ) -> Optional[SessionPrincipal]:
                trace_id = new_trace_id()
                if not outer.sessions:
                    self._send_json(503, {"error": "会话服务未初始化", "trace_id": trace_id})
                    return None
                sid = self._get_session_cookie()
                principal = outer.sessions.authenticate_session(sid) if sid else None
                if not principal:
                    self._send_json(401, {"error": "设备会话未登录、已过期或已被管理员吊销", "trace_id": trace_id})
                    return None
                if internal_only and not self._is_internal():
                    outer.sessions.log_audit(
                        principal.member_id, principal.role, "pwa", action_name or self.path, 403,
                        trace_id=trace_id, detail="非内网来源访问管理/运维接口被拦截",
                    )
                    self._send_json(403, {"error": "安全策略限制：该管理/运维端点仅限本机或 Tailscale 内网访问", "trace_id": trace_id})
                    return None
                if roles is not None and principal.role not in roles:
                    outer.sessions.log_audit(
                        principal.member_id, principal.role, "pwa", action_name or self.path, 403,
                        trace_id=trace_id, detail=f"角色 {principal.role} 越权访问",
                    )
                    self._send_json(403, {"error": "权限不足：当前角色无权访问该资源", "trace_id": trace_id})
                    return None
                if scope and not principal.has_scope(scope):
                    outer.sessions.log_audit(
                        principal.member_id, principal.role, "pwa", action_name or self.path, 403,
                        trace_id=trace_id, detail=f"缺少模块权限 {scope}",
                    )
                    self._send_json(403, {"error": f"权限不足：管理员未开放 {scope} 模块权限", "trace_id": trace_id})
                    return None
                return principal

            def _draft_actions_allowed(self, principal: SessionPrincipal, actions: List[Dict[str, Any]]) -> tuple[bool, str]:
                """逐条核验草稿动作是否均符合审批人当前生效模块权限，防止关闭权限后经草稿入口越权落库。"""
                if principal.role == "admin":
                    return True, ""
                for a in actions:
                    k = str(a.get("kind") or "")
                    if k == "publish_menu":
                        return False, "仅主管理员可定稿发布菜单"
                    if k == "inventory":
                        if not (principal.has_scope("kitchen") or principal.has_scope("inventory")):
                            return False, "缺少菜与购/库存权限"
                    elif k == "shopping":
                        if not (principal.has_scope("kitchen") or principal.has_scope("shopping")):
                            return False, "缺少菜与购/采购权限"
                    elif k in ("attendance", "attendance_note"):
                        if not principal.has_scope("kitchen"):
                            return False, "缺少菜与购/排班权限"
                    elif k.startswith("study_"):
                        if not principal.has_scope("study"):
                            return False, "缺少学习清单权限"
                    elif k in LEDGER_KINDS:
                        vis = "shared" if (a.get("visibility") == "shared" or a.get("shared")) else "private"
                        req_sc = "ledger_shared" if vis == "shared" else "ledger_mine"
                        if not principal.has_scope(req_sc):
                            return False, f"缺少 {req_sc} 记录权限"
                return True, ""

            def _check_rate_limit(self, bucket: str = "default", limit: int = 0) -> bool:
                key = self._client_ip()
                if not outer.rate_limiter.allow(key, bucket=bucket, limit=limit):
                    self._send_json(429, {"error": "请求过于频繁，请稍后再试"})
                    return False
                return True

            # ────────────────── HEAD / GET / POST / DELETE ──────────────────

            def do_HEAD(self) -> None:
                path = unquote(urlparse(self.path).path)
                if path == "/healthz":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self._send_sec_headers()
                    self.end_headers()
                    return
                self.send_response(405)
                self._send_sec_headers()
                self.end_headers()

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                path = unquote(parsed.path)
                query = parse_qs(parsed.query)
                GLOBAL_METRICS.inc("http_requests_total", method="GET")

                if path == "/healthz":
                    payload = build_healthz_payload(db=outer.db, status_file=outer.status_file)
                    return self._send_json(200, payload)

                if path == "/metrics":
                    if not self._is_internal():
                        return self._send_bytes(403, "text/plain; charset=utf-8", b"Forbidden")
                    body = GLOBAL_METRICS.render_prometheus(db=outer.db).encode("utf-8")
                    return self._send_bytes(200, "text/plain; version=0.0.4; charset=utf-8", body)

                # ── 1. 一次性 Magic Ticket 防误烧确认页（GET 绝不消费票据，彻底防微信复制/预抓取误烧） ──
                m_ticket = re.fullmatch(r"/auth/ticket/([A-Za-z0-9_\-]+)", path)
                if m_ticket:
                    if not self._check_rate_limit("auth_ticket", limit=outer.auth_rate_limit):
                        return
                    if not outer.sessions:
                        return self._send_json(503, {"error": "会话服务未启用"})
                    raw_ticket = m_ticket.group(1)
                    peek = outer.sessions.peek_magic_ticket(raw_ticket)
                    raw_ua = self.headers.get("User-Agent") or ""
                    ua_hint = parse_device_ua(raw_ua, is_internal=self._is_internal())
                    is_wechat = "micromessenger" in raw_ua.lower()
                    hh_name = outer.household_name_getter()
                    if not peek:
                        html_err = _render_ticket_confirm_html(
                            hh_name, "", "", ua_hint, 0, raw_ticket,
                            error_msg="该一次性登录链接无效、已超过 60 秒有效期，或已在另一台设备完成登录。",
                            is_wechat=is_wechat,
                        )
                        return self._send_bytes(401, "text/html; charset=utf-8", html_err.encode("utf-8"), cache_control="no-store")
                    m_name = peek["member_id"]
                    if outer.controller:
                        m_obj = outer.controller.identity.members_map().get(peek["member_id"])
                        if m_obj:
                            m_name = m_obj.display_name
                    html_ok = _render_ticket_confirm_html(
                        hh_name, m_name, peek["role"], ua_hint, peek["remaining_seconds"], raw_ticket,
                        is_wechat=is_wechat,
                    )
                    return self._send_bytes(200, "text/html; charset=utf-8", html_ok.encode("utf-8"), cache_control="no-store")

                # ── 2. PWA 前端静态壳与离线应用图标 ──
                if path in ("/", "/app", "/app/"):
                    return self._send_bytes(200, "text/html; charset=utf-8", PWA_APP_HTML.encode("utf-8"), cache_control="no-cache")
                if path == "/app/manifest.json":
                    mf = build_pwa_manifest(outer.household_name_getter()).encode("utf-8")
                    return self._send_bytes(200, "application/manifest+json; charset=utf-8", mf, cache_control="public, max-age=300")
                if path == "/app/sw.js":
                    return self._send_bytes(200, "application/javascript; charset=utf-8", PWA_SW_JS.encode("utf-8"), cache_control="no-cache")
                if path == "/app/icon-192.png":
                    return self._send_bytes(200, "image/png", _render_pwa_icon_png(192), cache_control="public, max-age=86400")
                if path == "/app/icon-512.png":
                    return self._send_bytes(200, "image/png", _render_pwa_icon_png(512), cache_control="public, max-age=86400")

                # ── 3. 菜谱步骤图静态媒体读取（需已登录会话） ──
                m_rm = re.fullmatch(r"/recipe_media/([A-Za-z0-9_\-]+/[A-Za-z0-9_\-\.]+)", path)
                if m_rm:
                    principal = self._require_auth(action_name="get_recipe_media")
                    if not principal:
                        return
                    if not outer.controller or not hasattr(outer.controller, "recipe_visuals"):
                        return self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")
                    fp = outer.controller.recipe_visuals.resolve_media_file(m_rm.group(1))
                    if not fp:
                        return self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")
                    return self._serve_file_with_range(fp, cache_control="private, max-age=86400")

                # ── 4. 兼容旧版 /m/<token> 只读老人有声菜单 ──
                if path.startswith("/m/"):
                    return self._handle_legacy_elder_get(path)

                # ── 5. V3.1 REST API (GET) ──
                if path.startswith("/api/"):
                    if not self._check_rate_limit("api"):
                        return
                    return self._handle_api_get(path, query)

                return self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                path = unquote(parsed.path)
                GLOBAL_METRICS.inc("http_requests_total", method="POST")

                # ── 二步登录真正消费一次性 Magic Ticket（仅 POST 消费，自动识别设备 UA） ──
                m_ticket = re.fullmatch(r"/auth/ticket/([A-Za-z0-9_\-]+)", path)
                if m_ticket:
                    if not self._check_rate_limit("auth_ticket", limit=outer.auth_rate_limit):
                        return
                    if not outer.sessions:
                        return self._send_json(503, {"error": "会话服务未启用"})
                    # 读取并消费可能存在的表单体（保持连接整洁）
                    clen = int(self.headers.get("Content-Length") or 0)
                    if 0 < clen <= 4096:
                        try:
                            self.rfile.read(clen)
                        except Exception:
                            pass
                    ua_hint = parse_device_ua(self.headers.get("User-Agent") or "", is_internal=self._is_internal())
                    principal = outer.sessions.redeem_magic_ticket(m_ticket.group(1), user_agent_hint=ua_hint)
                    if not principal:
                        return self._send_json(401, {"error": "一次性登录票据无效、已过期或已被使用"})
                    outer.sessions.log_audit(
                        principal.member_id, principal.role, "pwa", "ticket_redeem", 302,
                        detail=f"签发设备会话 {principal.device_label}",
                    )
                    try:
                        exp_dt = datetime.fromisoformat(principal.expires_at)
                        max_age = max(3600, int((exp_dt - datetime.now()).total_seconds()))
                    except Exception:
                        max_age = 7 * 86400 if principal.role == "helper" else 30 * 86400
                    cookie_parts = [
                        f"{SESSION_COOKIE_NAME}={principal.session_id}",
                        "Path=/",
                        f"Max-Age={max_age}",
                        "HttpOnly",
                        "SameSite=Strict",
                    ]
                    if self._is_https_request():
                        cookie_parts.append("Secure")
                    self.send_response(302)
                    self.send_header("Set-Cookie", "; ".join(cookie_parts))
                    self.send_header("Location", "/app")
                    self.send_header("Cache-Control", "no-store")
                    self._send_sec_headers()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if not path.startswith("/api/"):
                    return self._send_json(404, {"error": "Not Found"})
                if not self._check_rate_limit("api_write"):
                    return
                body = self._read_json_body()
                if body is None:
                    return self._send_json(400, {"error": "请求体必须为合法 JSON 且不超过大小上限"})
                return self._handle_api_post(path, body)

            def do_DELETE(self) -> None:
                parsed = urlparse(self.path)
                path = unquote(parsed.path)
                GLOBAL_METRICS.inc("http_requests_total", method="DELETE")
                if not path.startswith("/api/"):
                    return self._send_json(404, {"error": "Not Found"})
                if not self._check_rate_limit("api_write"):
                    return
                m_study = re.fullmatch(r"/api/study/(\d+)", path)
                if m_study:
                    # 删除学习任务属于破坏性操作，仅限成年管理员/共同管理员，帮手仅允许勾选完成
                    p = self._require_auth(roles={"admin", "co_admin"}, scope="study", action_name="delete_study")
                    if not p:
                        return
                    if not outer.study:
                        return self._send_json(503, {"error": "学习模块未启用"})
                    deleted_day = outer.study.pwa_delete_task(int(m_study.group(1)))
                    if deleted_day and outer.controller and hasattr(outer.controller, "vault_root"):
                        try:
                            outer.study.project_day_to_obsidian(outer.controller.vault_root, deleted_day)
                        except Exception:
                            log.warning("PWA 删除学习任务后投影 Obsidian 失败")
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "delete_study", 200 if deleted_day else 404)
                    return self._send_json(200 if deleted_day else 404, {"ok": bool(deleted_day)})
                m_mem = re.fullmatch(r"/api/admin/members/([A-Za-z0-9_\-]+)", path)
                if m_mem:
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_delete_member")
                    if not p:
                        return
                    target_id = m_mem.group(1)
                    owner_id = getattr(outer.controller, "owner_member_id", "me") if outer.controller else "me"
                    if target_id == owner_id:
                        return self._send_json(400, {"ok": False, "message": "不能移除主管理员成员。"})
                    # remove_member(unbind_accounts=True) 在同一原子事务内清理 family_accounts/member_module_scopes 并删除成员，失败整笔回滚
                    ok, msg = outer.controller.identity.remove_member(target_id, unbind_accounts=True)
                    if ok:
                        outer.sessions.revoke_member_sessions(target_id)
                        if outer.weixin_data_dir:
                            try:
                                from weixin_channel import unbind_member_weixin
                                unbind_member_weixin(outer.weixin_data_dir, target_id)
                            except Exception:
                                pass
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "admin_delete_member", 200 if ok else 400, detail=target_id)
                    return self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                return self._send_json(404, {"error": "Not Found"})

            # ────────────────── REST API GET 分发 ──────────────────

            def _handle_api_get(self, path: str, query: Dict[str, List[str]]) -> None:
                if path == "/api/me":
                    p = self._require_auth(action_name="get_me")
                    if not p:
                        return
                    if p.device_id:
                        outer.sessions.touch_session(p.device_id)
                    display_name = p.member_id
                    if outer.controller:
                        m_obj = outer.controller.identity.members_map().get(p.member_id)
                        if m_obj:
                            display_name = m_obj.display_name
                    app_base = outer.public_base_url if outer.has_public_url else outer.local_base_url()
                    return self._send_json(200, {
                        "member_id": p.member_id,
                        "display_name": display_name,
                        "role": p.role,
                        "scopes": sorted(p.scopes),
                        "household_id": p.household_id,
                        "household_name": outer.household_name_getter(),
                        "device_label": p.device_label,
                        "device_id": p.device_id,
                        "is_internal": self._is_internal(),
                        "public_app_url": f"{app_base}/app",
                    })

                if path == "/api/drafts":
                    p = self._require_auth(roles={"admin", "co_admin"}, action_name="get_drafts")
                    if not p:
                        return
                    drafts = []
                    if outer.family_store and hasattr(outer.family_store, "pending_for_pwa"):
                        raw_list = outer.family_store.pending_for_pwa(p.member_id, p.role, datetime.now())
                        for r in raw_list:
                            raw_acts = r.get("actions") or "[]"
                            acts = json.loads(raw_acts)
                            allowed_ok, _ = self._draft_actions_allowed(p, acts)
                            if not allowed_ok:
                                continue
                            summary = "；".join(str(a.get("summary") or a.get("kind") or "") for a in acts) or r.get("source", "")
                            actions_digest = hashlib.sha256(raw_acts.encode("utf-8")).hexdigest()[:24]
                            drafts.append({
                                "id": r.get("request_id") or r.get("source"),
                                "source": r.get("source"),
                                "member_id": r.get("member"),
                                "member_name": r.get("member_name") or r.get("member"),
                                "summary": summary,
                                "actions": acts,
                                "actions_digest": actions_digest,
                                "expires": r.get("expires", ""),
                            })
                    return self._send_json(200, {"drafts": drafts})

                if path == "/api/kitchen/menu":
                    # 完整菜单草稿/内部数据仅对成年管理角色开放，帮手使用只读今日菜单端点
                    p = self._require_auth(roles={"admin", "co_admin"}, scope="kitchen", action_name="get_kitchen_menu")
                    if not p:
                        return
                    week_hint = (query.get("week") or [""])[0]
                    plan = outer.controller.kitchen.get_plan_bundle(week_hint=week_hint) if outer.controller else outer.bundle_getter()
                    plan_digest = ""
                    if plan and outer.controller:
                        sched_v = outer.controller.identity.get_schedule_version()
                        plan_digest = hashlib.sha256(
                            (json.dumps(plan, ensure_ascii=False, sort_keys=True) + f"|{sched_v}").encode("utf-8")
                        ).hexdigest()[:24]
                    return self._send_json(200, {"plan": plan, "plan_digest": plan_digest})

                if path == "/api/kitchen/shopping":
                    p = self._require_auth(scope="shopping", action_name="get_shopping")
                    if not p:
                        return
                    week_hint = (query.get("week") or [""])[0]
                    plan = outer.controller.kitchen.get_plan_bundle(week_hint=week_hint) if outer.controller else outer.bundle_getter()
                    warn = outer.controller.kitchen.get_unrecorded_past_meals_warning() if outer.controller else ""
                    return self._send_json(200, {
                        "week_key": plan.get("week_key", "") if plan else "",
                        "plan_id": plan.get("id", "") if plan else "",
                        "items": plan.get("shopping", []) if plan else [],
                        "unrecorded_warning": warn,
                    })

                if path == "/api/kitchen/inventory":
                    p = self._require_auth(scope="inventory", action_name="get_inventory")
                    if not p:
                        return
                    items = outer.controller.kitchen.list_inventory() if outer.controller else []
                    return self._send_json(200, {"items": items})

                if path == "/api/elder/menu":
                    p = self._require_auth(action_name="get_elder_menu")
                    if not p:
                        return
                    if p.role == "helper" and not p.has_scope("menu"):
                        return self._send_json(403, {"error": "管理员未开放帮手的今日菜单查看权限"})
                    bundle = outer.controller.kitchen.get_elder_web_bundle() if outer.controller else outer.bundle_getter()
                    meals_out = []
                    today_iso = date.today().isoformat()
                    if bundle:
                        rvis = getattr(outer.controller, "recipe_visuals", None)
                        for it in bundle.get("items") or []:
                            # 帮手仅允许查看今日已定稿菜单，不暴露整周家庭排班信息
                            if p.role == "helper" and it.get("meal_date") != today_iso:
                                continue
                            dishes_out = []
                            for d in it.get("dishes") or []:
                                d_name = str(d.get("name") or "")
                                steps_raw = d.get("steps") or []
                                ing_names = [str(i.get("name") or "") for i in (d.get("ingredients") or [])]
                                steps_media = (
                                    rvis.get_recipe_steps_media(d_name, steps_raw, ing_names)
                                    if rvis
                                    else [{"step_index": i + 1, "step_title": s, "url": "", "source": "text"} for i, s in enumerate(steps_raw)]
                                )
                                dishes_out.append({
                                    "name": d_name,
                                    "slug": recipe_slug(d_name),
                                    "ingredients": d.get("ingredients") or [],
                                    "steps": steps_raw,
                                    "steps_media": steps_media,
                                })
                            meals_out.append({
                                "meal_date": it["meal_date"],
                                "weekday_cn": it["weekday_cn"],
                                "meal_type": it["meal_type"],
                                "meal_cn": it["meal_cn"],
                                "diners": it.get("diners") or [],
                                "elder_kid_tip": it.get("elder_kid_tip") or "",
                                "dishes": dishes_out,
                            })
                    return self._send_json(200, {
                        "week_key": bundle.get("week_key", "") if bundle else "",
                        "revision": bundle.get("revision", 0) if bundle else 0,
                        "meals": meals_out,
                    })

                m_rs = re.fullmatch(r"/api/recipe_steps/([A-Za-z0-9_\-]+)", path)
                if m_rs:
                    p = self._require_auth(action_name="get_recipe_steps")
                    if not p:
                        return
                    slug = m_rs.group(1)
                    rows = []
                    if outer.db:
                        with outer.db.read() as conn:
                            for r in conn.execute(
                                "SELECT * FROM recipe_visual_steps WHERE recipe_slug = ? ORDER BY step_index ASC",
                                (slug,),
                            ).fetchall():
                                d = dict(r)
                                d["url"] = f"/recipe_media/{d['image_path']}"
                                rows.append(d)
                    return self._send_json(200, {"recipe_slug": slug, "steps": rows})

                if path == "/api/ledger":
                    view = (query.get("view") or ["mine"])[0]
                    owner_param = (query.get("owner") or [None])[0]
                    rec_type = (query.get("type") or ["all"])[0]
                    kw = (query.get("q") or [""])[0]
                    if view not in ("mine", "private", "shared"):
                        return self._send_json(400, {"error": "无效的记录视图参数"})
                    req_scope = "ledger_shared" if view == "shared" else "ledger_mine"
                    p = self._require_auth(roles={"admin", "co_admin", "member"}, scope=req_scope, action_name="get_ledger")
                    if not p:
                        return
                    if not outer.ledger:
                        return self._send_json(200, {"view": view, "type": rec_type, "entries": []})
                    try:
                        entries = outer.ledger.query_entries_for_actor(
                            p.member_id,
                            view=view,
                            owner_filter=owner_param,
                            record_type=rec_type,
                            keyword=kw,
                        )
                    except PermissionError as exc:
                        outer.sessions.log_audit(
                            p.member_id, p.role, "pwa", "get_ledger_cross_owner", 403,
                            detail=f"尝试查他人私密记录 owner={owner_param}",
                        )
                        return self._send_json(403, {"error": str(exc)})
                    return self._send_json(200, {"view": view, "type": rec_type, "entries": entries})

                if path == "/api/study":
                    p = self._require_auth(scope="study", action_name="get_study")
                    if not p:
                        return
                    status_filter = (query.get("status") or [None])[0]
                    day_filter = (query.get("date") or [None])[0]
                    tasks = outer.study.pwa_list_tasks(day_filter, status=status_filter) if outer.study else []
                    return self._send_json(200, {"tasks": tasks})

                if path == "/api/admin/members":
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_list_members")
                    if not p:
                        return
                    wx_map: Dict[str, Dict[str, Any]] = {}
                    if outer.weixin_data_dir:
                        try:
                            from weixin_channel import list_member_weixin_accounts
                            owner_id = getattr(outer.controller, "owner_member_id", "me") if outer.controller else "me"
                            for a in list_member_weixin_accounts(outer.weixin_data_dir, outer.status_file, owner_member_id=owner_id):
                                wx_map[a["member_id"]] = a
                        except Exception:
                            pass
                    all_sessions = outer.sessions.list_sessions(current_device_id=p.device_id)
                    sess_by_member: Dict[str, List[Dict[str, Any]]] = {}
                    for s in all_sessions:
                        sess_by_member.setdefault(s["member_id"], []).append(s)
                    known_ids: Set[str] = set()
                    members = []
                    if outer.controller:
                        for m in outer.controller.identity.list_members():
                            known_ids.add(m.id)
                            wx_info = wx_map.get(m.id) or {}
                            m_sessions = sess_by_member.get(m.id, [])
                            for s in m_sessions:
                                s["member_name"] = m.display_name
                            active_s = [s for s in m_sessions if s["active"]]
                            revoked_s = [s for s in m_sessions if not s["active"]]
                            members.append({
                                "id": m.id,
                                "display_name": m.display_name,
                                "age_group": m.age_group,
                                "role": m.role,
                                "child_age_years": m.child_age_years,
                                "dietary_notes": m.dietary_notes,
                                "allergies": list(m.allergies),
                                "avoid_spicy": m.avoid_spicy,
                                "weixin_bound": bool(wx_info.get("bound") or m.weixin_uid),
                                "weixin_state": str(wx_info.get("state") or ("bound" if m.weixin_uid else "unbound")),
                                "weixin_is_primary": bool(wx_info.get("is_primary", False)),
                                "in_default_schedule": outer.controller.identity.is_member_in_default_schedule(m.id),
                                "scopes": outer.sessions.get_member_scopes(m.id, m.role),
                                "editable_scopes": list(ROLE_EDITABLE_SCOPES.get(m.role, [])),
                                "active_sessions": active_s,
                                "revoked_sessions": revoked_s[:20],
                                "revoked_count": len(revoked_s),
                            })
                    orphan_sessions = [s for s in all_sessions if s["member_id"] not in known_ids and s["active"]]
                    app_base = outer.public_base_url if outer.has_public_url else outer.local_base_url()
                    return self._send_json(200, {
                        "members": members,
                        "orphan_sessions": orphan_sessions,
                        "helper_scopes": outer.sessions.get_helper_scopes(),
                        "weixin_qr_supported": outer.weixin_bind_manager is not None,
                        "public_app_url": f"{app_base}/app",
                    })

                if path == "/api/admin/weixin/accounts":
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_weixin_accounts")
                    if not p:
                        return
                    accounts = []
                    if outer.weixin_data_dir:
                        try:
                            from weixin_channel import list_member_weixin_accounts
                            owner_id = getattr(outer.controller, "owner_member_id", "me") if outer.controller else "me"
                            accounts = list_member_weixin_accounts(outer.weixin_data_dir, outer.status_file, owner_member_id=owner_id)
                        except Exception:
                            pass
                    return self._send_json(200, {"accounts": accounts, "qr_supported": outer.weixin_bind_manager is not None})

                m_wxb = re.fullmatch(r"/api/admin/weixin/bind/([A-Za-z0-9_\-]+)", path)
                if m_wxb:
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_weixin_bind_status")
                    if not p:
                        return
                    if not outer.weixin_bind_manager:
                        return self._send_json(503, {"error": "当前通道未启用微信网页扫码绑定"})
                    st = outer.weixin_bind_manager.get_status(m_wxb.group(1))
                    if not st:
                        return self._send_json(404, {"error": "绑定会话不存在或已超时"})
                    return self._send_json(200, st)

                if path == "/api/admin/schedule":
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_get_schedule")
                    if not p:
                        return
                    summary = outer.controller.identity.format_default_schedule() if outer.controller else ""
                    tpl = outer.controller.identity.get_default_schedule() if outer.controller else {}
                    return self._send_json(200, {"summary": summary, "template": tpl})

                if path == "/api/admin/devices":
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_list_devices")
                    if not p:
                        return
                    mem_names = {}
                    if outer.controller:
                        mem_names = {m.id: m.display_name for m in outer.controller.identity.list_members()}
                    sessions_list = outer.sessions.list_sessions(current_device_id=p.device_id)
                    for s in sessions_list:
                        s["member_name"] = mem_names.get(s["member_id"], s["member_id"])
                    return self._send_json(200, {
                        "current_device_id": p.device_id,
                        "sessions": sessions_list,
                        "helper_scopes": outer.sessions.get_helper_scopes(),
                    })

                if path == "/api/ops/overview":
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="ops_overview")
                    if not p:
                        return
                    health = build_healthz_payload(db=outer.db, status_file=outer.status_file)
                    jobs_stats = outer.controller.jobs.stats() if outer.controller and hasattr(outer.controller, "jobs") else {}
                    recent_jobs = outer.controller.jobs.list_jobs(limit=20) if outer.controller and hasattr(outer.controller, "jobs") else []
                    usd_spend = 0.0
                    usd_budget = 90.0
                    ai_runtime = {}
                    if outer.controller and hasattr(outer.controller, "ai"):
                        usd_spend = outer.controller.ai.usage.monthly_spend(currency="USD")
                        usd_budget = float(outer.controller.ai.policy.get("monthly_budget_usd", 90.0) or 90.0)
                        if hasattr(outer.controller.ai, "runtime_mode_summary"):
                            ai_runtime = outer.controller.ai.runtime_mode_summary()
                    wx_accounts = []
                    if outer.weixin_data_dir:
                        try:
                            from weixin_channel import list_member_weixin_accounts
                            owner_id = getattr(outer.controller, "owner_member_id", "me") if outer.controller else "me"
                            wx_accounts = list_member_weixin_accounts(outer.weixin_data_dir, outer.status_file, owner_member_id=owner_id)
                        except Exception:
                            pass
                    return self._send_json(200, {
                        "health": health,
                        "jobs": jobs_stats,
                        "recent_jobs": recent_jobs,
                        "usd_spend": round(usd_spend, 6),
                        "usd_budget": usd_budget,
                        "ai_runtime": ai_runtime,
                        "weixin_accounts": wx_accounts,
                    })

                if path == "/api/ops/traces":
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="ops_traces")
                    if not p:
                        return
                    audits = outer.sessions.list_audit_logs(limit=50)
                    return self._send_json(200, {"audit_logs": audits})

                return self._send_json(404, {"error": "API 端点不存在"})

            # ────────────────── REST API POST 分发 ──────────────────

            def _handle_api_post(self, path: str, body: Dict[str, Any]) -> None:
                # 草稿确认/取消（微信 + PWA 协同）
                m_draft = re.fullmatch(r"/api/drafts/([A-Za-z0-9_\-]+)/(approve|cancel)", path)
                if m_draft:
                    p = self._require_auth(roles={"admin", "co_admin"}, action_name="draft_action")
                    if not p:
                        return
                    draft_id, act = m_draft.group(1), m_draft.group(2)
                    if not outer.family_store:
                        return self._send_json(503, {"error": "草稿存储未启用"})
                    expected_digest = str(body.get("expected_digest") or "").strip()
                    draft = outer.family_store.get_pending_for_pwa(draft_id, p.member_id, p.role, datetime.now())
                    if not draft:
                        return self._send_json(404, {"error": "草稿不存在、已过期或无权操作"})
                    draft_acts = json.loads(draft.get("actions") or "[]")
                    allowed_ok, deny_reason = self._draft_actions_allowed(p, draft_acts)
                    if not allowed_ok:
                        outer.sessions.log_audit(
                            p.member_id, p.role, "pwa", f"draft_{act}_denied", 403,
                            detail=f"{draft_id}:{deny_reason}",
                        )
                        return self._send_json(403, {"error": f"权限不足：{deny_reason}"})
                    actual_digest = hashlib.sha256((draft.get("actions") or "[]").encode("utf-8")).hexdigest()[:24]
                    if expected_digest and expected_digest != actual_digest:
                        return self._send_json(409, {"error": "草稿内容已在微信端修订，请刷新核对最新内容后再操作"})
                    if act == "cancel":
                        ok = outer.family_store.cancel_pending_for_pwa(draft_id, p.member_id, p.role, datetime.now())
                        outer.sessions.log_audit(p.member_id, p.role, "pwa", "draft_cancel", 200 if ok else 404, detail=draft_id)
                        return self._send_json(200 if ok else 404, {"ok": ok, "message": "已作废草稿" if ok else "未找到草稿"})
                    msg = "已确认草稿"
                    if outer.draft_executor:
                        try:
                            msg = outer.draft_executor(draft, p.member_id)
                        except PermissionError as exc:
                            return self._send_json(403, {"error": str(exc)})
                        except Exception as exc:
                            return self._send_json(400, {"error": str(exc)})
                    else:
                        outer.family_store.cancel_pending_for_pwa(draft_id, p.member_id, p.role, datetime.now())
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "draft_approve", 200, detail=draft_id)
                    return self._send_json(200, {"ok": True, "message": msg})

                if path == "/api/kitchen/generate":
                    p = self._require_auth(roles={"admin", "co_admin"}, scope="kitchen", action_name="kitchen_generate")
                    if not p:
                        return
                    week_hint = str(body.get("week_hint") or "").strip()
                    extra_note = str(body.get("extra_note") or "").strip()
                    note_arg = " ".join(x for x in (week_hint, extra_note) if x).strip()
                    msg = outer._run_coro(
                        outer.controller.kitchen.generate_weekly_menu(extra_note=note_arg)
                    )
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "kitchen_generate", 200, detail=week_hint or "current")
                    return self._send_json(200, {"ok": True, "message": msg})

                if path == "/api/kitchen/swap":
                    p = self._require_auth(roles={"admin", "co_admin"}, scope="kitchen", action_name="kitchen_swap")
                    if not p:
                        return
                    slot = str(body.get("slot") or "").strip()
                    req = str(body.get("requirement") or "").strip()
                    if not slot or not req:
                        return self._send_json(400, {"error": "请提供餐次与换菜要求"})
                    msg = outer._run_coro(outer.controller.kitchen.swap_single_meal(slot, req))
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "kitchen_swap", 200, detail=slot)
                    return self._send_json(200, {"ok": True, "message": msg})

                if path == "/api/kitchen/publish":
                    p = self._require_auth(roles={"admin"}, action_name="kitchen_publish")
                    if not p:
                        return
                    week_hint = str(body.get("week_hint") or "").strip()
                    expected_plan_id = str(body.get("plan_id") or "").strip()
                    expected_digest = str(body.get("expected_digest") or "").strip()
                    if expected_plan_id or expected_digest:
                        cur_plan = outer.controller.kitchen.get_plan_bundle(
                            plan_uid=expected_plan_id or None, week_hint=week_hint
                        )
                        if not cur_plan or cur_plan.get("status") != "draft":
                            return self._send_json(409, {"error": "目标菜单草稿已不存在或已发布，请刷新页面后重试"})
                        if expected_plan_id and cur_plan.get("id") != expected_plan_id:
                            return self._send_json(409, {"error": "当前活跃草稿已变更，请刷新核对后再定稿"})
                        if expected_digest:
                            sched_v = outer.controller.identity.get_schedule_version()
                            cur_dig = hashlib.sha256(
                                (json.dumps(cur_plan, ensure_ascii=False, sort_keys=True) + f"|{sched_v}").encode("utf-8")
                            ).hexdigest()[:24]
                            if cur_dig != expected_digest:
                                return self._send_json(409, {"error": "菜单内容或家庭排班已在页面加载后变化，请刷新确认后再定稿"})
                        if not week_hint and cur_plan.get("week_start"):
                            week_hint = outer.controller.kitchen._week_label(cur_plan["week_start"])
                    # PWA 点击定稿强制异步秒回 (<200ms)
                    msg = outer._run_coro(outer.controller.publish_and_deliver_latest_plan(week_hint=week_hint, async_mode=True))
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "kitchen_publish", 200)
                    return self._send_json(200, {"ok": True, "message": msg})

                if path == "/api/kitchen/shopping/toggle":
                    p = self._require_auth(scope="shopping", action_name="shopping_toggle")
                    if not p:
                        return
                    std_name = str(body.get("std_name") or "").strip()
                    unit = str(body.get("unit") or "克").strip()
                    bought = bool(body.get("bought", True))
                    if not std_name or not outer.controller:
                        return self._send_json(400, {"error": "缺少食材名称"})
                    plan = outer.controller.kitchen.get_plan_bundle()
                    if not plan:
                        return self._send_json(404, {"error": "当前无活跃菜单"})
                    with outer.db.tx() as conn:
                        conn.execute(
                            """UPDATE shopping_list_items SET is_bought = ?
                               WHERE plan_id = ? AND std_name = ? AND unit = ?""",
                            (1 if bought else 0, plan["id"], std_name, unit),
                        )
                        if bought:
                            conn.execute(
                                """INSERT OR REPLACE INTO kitchen_purchase_marks
                                   (household_id, week_key, std_name, unit, recorded_at)
                                   VALUES (?, ?, ?, ?, ?)""",
                                (outer.controller.identity.household_id, plan["week_key"], std_name, unit, outer.db.now_iso()),
                            )
                        else:
                            conn.execute(
                                """DELETE FROM kitchen_purchase_marks
                                   WHERE household_id = ? AND week_key = ? AND std_name = ? AND unit = ?""",
                                (outer.controller.identity.household_id, plan["week_key"], std_name, unit),
                            )
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "shopping_toggle", 200, detail=f"{std_name}={bought}")
                    return self._send_json(200, {"ok": True})

                if path == "/api/kitchen/shopping/resolve_weight":
                    p = self._require_auth(scope="shopping", action_name="shopping_resolve_weight")
                    if not p:
                        return
                    try:
                        res = outer.controller.kitchen.set_unit_override(
                            str(body.get("std_name") or ""),
                            str(body.get("unit") or "袋"),
                            float(body.get("grams_per_unit") or 0),
                        )
                    except ValueError as exc:
                        return self._send_json(400, {"error": str(exc)})
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "resolve_weight", 200, detail=res["std_name"])
                    return self._send_json(200, {"ok": True, "override": res})

                if path == "/api/kitchen/inventory/adjust":
                    p = self._require_auth(scope="inventory", action_name="inventory_adjust")
                    if not p:
                        return
                    act = str(body.get("action") or "add")
                    if act == "clear":
                        msg = outer.controller.kitchen.clear_inventory(str(body.get("std_name") or ""))
                    else:
                        msg = outer._run_coro(outer.controller.kitchen.ingest_inventory(text=str(body.get("text") or "")))
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "inventory_adjust", 200, detail=act)
                    return self._send_json(200, {"ok": True, "message": msg})

                m_upload = re.fullmatch(r"/api/recipe_steps/([A-Za-z0-9_\-]+)/upload", path)
                if m_upload:
                    p = self._require_auth(roles={"admin", "co_admin"}, action_name="upload_recipe_step_photo")
                    if not p:
                        return
                    dish_name = str(body.get("dish_name") or "").strip()
                    step_idx = int(body.get("step_index") or 1)
                    step_title = str(body.get("step_title") or "").strip() or f"第{step_idx}步"
                    b64 = str(body.get("image_base64") or "").strip()
                    if not dish_name or not b64:
                        return self._send_json(400, {"error": "请提供菜名与图片内容"})
                    try:
                        raw_bytes = base64.b64decode(b64)
                        rec = outer.controller.recipe_visuals.upload_user_photo(dish_name, step_idx, step_title, raw_bytes)
                    except Exception as exc:
                        return self._send_json(400, {"error": str(exc)})
                    return self._send_json(200, {"ok": True, "step": rec})

                if path == "/api/ledger":
                    vis = str(body.get("visibility") or "private").strip()
                    if vis not in ("private", "shared"):
                        vis = "private"
                    req_scope = "ledger_shared" if vis == "shared" else "ledger_mine"
                    p = self._require_auth(roles={"admin", "co_admin", "member"}, scope=req_scope, action_name="create_ledger")
                    if not p:
                        return
                    if not outer.ledger:
                        return self._send_json(503, {"error": "记录模块未启用"})
                    try:
                        kind = str(body.get("kind") or "expense").strip().lower()
                        if kind not in ("expense", "event"):
                            raise ValueError("仅支持记账(expense)或记事(event)")
                        day_str = str(body.get("date") or date.today().isoformat()).strip()
                        if kind == "event":
                            cat = str(body.get("category") or "其他").strip()
                            if cat not in LEDGER_EVENTS and cat != "其他":
                                cat = "其他"
                            txt = str(body.get("text") or "").strip()
                            if not txt:
                                raise ValueError("事情记录内容不能为空")
                            action = {
                                "kind": "event",
                                "date": day_str,
                                "category": cat,
                                "text": txt,
                                "evidence": txt,
                                "visibility": vis,
                                "needs_confirmation": True,
                            }
                        else:
                            amt_yuan = float(body.get("amount") or 0)
                            cents = int(round(amt_yuan * 100))
                            if cents <= 0:
                                raise ValueError("金额必须大于 0")
                            cat = str(body.get("category") or "其他").strip()
                            txt = str(body.get("text") or cat).strip()
                            action = {
                                "kind": "expense",
                                "date": day_str,
                                "category": cat,
                                "amount_cents": cents,
                                "text": txt,
                                "evidence": txt,
                                "visibility": vis,
                                "shared": vis == "shared",
                                "needs_confirmation": True,
                            }
                        src_id = f"pwa_{p.member_id}_{uuid.uuid4().hex[:12]}"
                        with outer.db.tx() as conn:
                            receipt = outer.ledger.apply(conn, p.member_id, action, src_id, datetime.now())
                    except Exception as exc:
                        return self._send_json(400, {"error": str(exc)})
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", f"create_{kind}", 200, detail=vis)
                    return self._send_json(200, {"ok": True, "receipt": receipt})

                if path == "/api/study":
                    # 新增学习任务限成年管理员/共同管理员，帮手仅允许勾选完成
                    p = self._require_auth(roles={"admin", "co_admin"}, scope="study", action_name="create_study")
                    if not p:
                        return
                    if not outer.study:
                        return self._send_json(503, {"error": "学习模块未启用"})
                    title = str(body.get("title") or "").strip()
                    subj = str(body.get("subject") or "其他").strip()
                    due = str(body.get("due_date") or date.today().isoformat()).strip()
                    if not title:
                        return self._send_json(400, {"error": "作业标题不能为空"})
                    task = outer.study.pwa_add_task(title, subject=subj, due_date=due, created_by=p.member_id)
                    if outer.controller and hasattr(outer.controller, "vault_root"):
                        try:
                            outer.study.project_day_to_obsidian(outer.controller.vault_root, task["task_date"])
                        except Exception:
                            log.warning("PWA 新增学习任务后投影 Obsidian 失败")
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "create_study", 200, detail=title[:40])
                    return self._send_json(200, {"ok": True, "task": task})

                m_st = re.fullmatch(r"/api/study/(\d+)/toggle", path)
                if m_st:
                    p = self._require_auth(scope="study", action_name="toggle_study")
                    if not p:
                        return
                    if not outer.study:
                        return self._send_json(503, {"error": "学习模块未启用"})
                    t = outer.study.pwa_toggle_task(int(m_st.group(1)))
                    if not t:
                        return self._send_json(404, {"error": "任务不存在"})
                    if outer.controller and hasattr(outer.controller, "vault_root"):
                        try:
                            outer.study.project_day_to_obsidian(outer.controller.vault_root, str(t["task_date"]))
                        except Exception:
                            log.warning("PWA 勾选学习任务后投影 Obsidian 失败")
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "toggle_study", 200, detail=str(t["id"]))
                    return self._send_json(200, {"ok": True, "task": t})

                if path == "/api/admin/members":
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_upsert_member")
                    if not p:
                        return
                    try:
                        req_mid = str(body.get("id") or "").strip()
                        prev_prof = outer.controller.identity.members_map().get(req_mid) if req_mid else None
                        join_sched = body.get("join_default_schedule")
                        prof = outer.controller.identity.upsert_member(
                            member_id=req_mid,
                            display_name=str(body.get("display_name") or "").strip(),
                            age_group=str(body.get("age_group") or "adult").strip(),
                            dietary_notes=str(body.get("dietary_notes") or "").strip(),
                            child_age_years=body.get("child_age_years"),
                            allergies=body.get("allergies"),
                            role=body.get("role"),
                            join_default_schedule=(bool(join_sched) if join_sched is not None else None),
                        )
                        # 角色发生变化时立即吊销与新角色不匹配的旧会话并重置旧权限配置，严防跨角色提权
                        if prev_prof and prev_prof.role != prof.role:
                            outer.sessions.revoke_mismatched_role_sessions(prof.id, prof.role)
                    except ValueError as exc:
                        return self._send_json(400, {"error": str(exc)})
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "admin_upsert_member", 200, detail=prof.id)
                    return self._send_json(200, {"ok": True, "member_id": prof.id})

                m_mscope = re.fullmatch(r"/api/admin/members/([A-Za-z0-9_\-]+)/scopes", path)
                if m_mscope:
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_member_scopes")
                    if not p:
                        return
                    target_id = m_mscope.group(1)
                    m_obj = outer.controller.identity.members_map().get(target_id) if outer.controller else None
                    if not m_obj:
                        return self._send_json(404, {"error": "成员不存在"})
                    if m_obj.role == "admin":
                        return self._send_json(400, {"error": "主管理员始终保留全部权限，不可裁减"})
                    try:
                        updated_scopes = outer.sessions.set_member_scopes(target_id, m_obj.role, body.get("scopes") or [])
                    except ValueError as exc:
                        return self._send_json(400, {"error": str(exc)})
                    outer.sessions.log_audit(
                        p.member_id, p.role, "pwa", "admin_member_scopes", 200,
                        detail=f"{target_id}:{','.join(updated_scopes)}",
                    )
                    return self._send_json(200, {"ok": True, "member_id": target_id, "scopes": updated_scopes})

                if path == "/api/admin/schedule":
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_update_schedule")
                    if not p:
                        return
                    ok, msg = outer.controller.identity.update_default_schedule(
                        str(body.get("selector") or ""),
                        str(body.get("diners") or ""),
                        str(body.get("spec") or ""),
                    )
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "admin_update_schedule", 200 if ok else 400)
                    return self._send_json(200 if ok else 400, {"ok": ok, "message": msg})

                m_rev = re.fullmatch(r"/api/admin/devices/([A-Za-z0-9_\-]+)/revoke", path)
                if m_rev:
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_revoke_device")
                    if not p:
                        return
                    ok = outer.sessions.revoke_session(m_rev.group(1))
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "admin_revoke_device", 200 if ok else 404, detail=m_rev.group(1)[:8])
                    return self._send_json(200 if ok else 404, {"ok": ok})

                m_ren = re.fullmatch(r"/api/admin/devices/([A-Za-z0-9_\-]+)/rename", path)
                if m_ren:
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_rename_device")
                    if not p:
                        return
                    new_label = str(body.get("device_label") or "").strip()
                    if not new_label:
                        return self._send_json(400, {"error": "设备名称不能为空"})
                    ok = outer.sessions.rename_session(m_ren.group(1), new_label)
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "admin_rename_device", 200 if ok else 404, detail=new_label[:32])
                    return self._send_json(200 if ok else 404, {"ok": ok, "device_label": new_label[:64]})

                if path == "/api/admin/helper/scopes":
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_helper_scopes")
                    if not p:
                        return
                    scopes = outer.sessions.set_helper_scopes(body.get("scopes") or [])
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "admin_helper_scopes", 200, detail=",".join(scopes))
                    return self._send_json(200, {"ok": True, "scopes": scopes})

                if path == "/api/admin/tickets":
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_issue_ticket")
                    if not p:
                        return
                    member_id = str(body.get("member_id") or "helper").strip()
                    role = str(body.get("role") or "helper").strip()
                    # 安全边界：
                    # 1. admin 本人在本机内网可为自己（member_id == p.member_id）签发扫码入口，方便主管理员手机直接登录，无需新建分身成员；
                    # 2. elder / helper 非私密角色可直接由管理员在本机内网签发；
                    # 3. co_admin 仅当该成员尚无私密账目且未绑微信（全新首次面对面纯 PWA 激活）时允许本机签发一次；
                    #    已有私账或已绑微信的 co_admin 严禁管理员代签，必须由本人微信发 /打开app 登录；
                    # 4. 永远禁止代签其他 admin 账号。
                    if role == "admin":
                        if member_id != p.member_id:
                            outer.sessions.log_audit(
                                p.member_id, p.role, "pwa", "admin_issue_ticket_denied", 403,
                                detail=f"禁止代签他人管理员账号 {member_id}",
                            )
                            return self._send_json(403, {"error": "安全保护：仅允许本机主管理员为本人签发手机登录二维码"})
                    elif role == "co_admin":
                        has_private = False
                        has_wx = False
                        if outer.controller:
                            m_obj = outer.controller.identity.members_map().get(member_id)
                            if not m_obj or m_obj.role != "co_admin":
                                return self._send_json(400, {"error": "目标成员不存在或未设为共同管理员(co_admin)"})
                            has_wx = bool(m_obj.weixin_uid)
                        if outer.db:
                            with outer.db.read() as conn:
                                r_priv = conn.execute(
                                    "SELECT 1 FROM ledger_records_v3 WHERE household_id=? AND member_id=? AND visibility='private' AND shared=0 AND active=1 LIMIT 1",
                                    (p.household_id, member_id),
                                ).fetchone()
                                has_private = bool(r_priv)
                        if has_private or has_wx:
                            outer.sessions.log_audit(
                                p.member_id, p.role, "pwa", "admin_issue_ticket_denied", 403,
                                detail=f"禁止代签已激活成人私密账号 {member_id}:{role}",
                            )
                            return self._send_json(403, {
                                "error": "安全保护：该共同管理员已绑定微信或已有个人私账，请由对方本人在微信发送 /打开app 登录，管理员不可代签。"
                            })
                    elif role not in ("elder", "helper"):
                        outer.sessions.log_audit(
                            p.member_id, p.role, "pwa", "admin_issue_ticket_denied", 403,
                            detail=f"禁止代签角色 {member_id}:{role}",
                        )
                        return self._send_json(403, {"error": "安全限制：仅支持为老人(elder)、帮手(helper)或未激活的共同管理员(co_admin)签发首次扫码入口"})
                    m_display = member_id
                    if outer.controller:
                        m_obj = outer.controller.identity.members_map().get(member_id)
                        if m_obj:
                            m_display = m_obj.display_name
                    label = str(body.get("device_label") or m_display).strip()
                    ttl = int(body.get("ttl_seconds") or 60)
                    sess_days = int(body.get("session_ttl_days") or 0)
                    info = outer.sessions.issue_magic_ticket(
                        member_id, role, device_label=label, ticket_ttl_seconds=ttl, session_ttl_days=sess_days,
                    )
                    full_url = outer.build_ticket_url(info["ticket"])
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "admin_issue_ticket", 200, detail=f"{member_id}:{role}")
                    return self._send_json(200, {
                        "ok": True,
                        "ticket": info["ticket"],
                        "member_id": member_id,
                        "member_name": m_display,
                        "role": role,
                        "path": f"/auth/ticket/{info['ticket']}",
                        "url": full_url,
                        "qr_data_url": _local_qr_data_url(full_url),
                        "expires_at": info["expires_at"],
                    })

                if path == "/api/admin/weixin/bind/start":
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_weixin_bind_start")
                    if not p:
                        return
                    if not outer.weixin_bind_manager:
                        return self._send_json(503, {"error": "当前未运行普通微信通道，不支持网页扫码绑定"})
                    member_id = str(body.get("member_id") or "").strip()
                    if not member_id:
                        return self._send_json(400, {"error": "缺少 member_id"})
                    m_obj = outer.controller.identity.members_map().get(member_id) if outer.controller else None
                    owner_id = getattr(outer.controller, "owner_member_id", "me") if outer.controller else "me"
                    if not m_obj or m_obj.age_group == "child" or m_obj.role not in ("co_admin", "member"):
                        if m_obj and (m_obj.role == "admin" or m_obj.id == owner_id):
                            return self._send_json(400, {"error": "主管理员微信已由主机通道接管，请勿重复绑定；如需换绑请在 Mac mini 终端运行 --login"})
                        return self._send_json(400, {"error": "仅支持为成年共同管理员(co_admin)或成年成员绑定独立微信机器人"})
                    try:
                        res = outer.weixin_bind_manager.start_bind(member_id, m_obj.display_name)
                    except Exception as exc:
                        return self._send_json(502, {"error": f"获取微信绑定二维码失败：{exc}"})
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "admin_weixin_bind_start", 200, detail=member_id)
                    return self._send_json(200, res)

                m_wxv = re.fullmatch(r"/api/admin/weixin/bind/([A-Za-z0-9_\-]+)/verify", path)
                if m_wxv:
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_weixin_bind_verify")
                    if not p:
                        return
                    if not outer.weixin_bind_manager:
                        return self._send_json(503, {"error": "微信绑定服务未启用"})
                    ok = outer.weixin_bind_manager.submit_verify_code(m_wxv.group(1), str(body.get("code") or ""))
                    return self._send_json(200 if ok else 400, {"ok": ok, "message": "验证码已提交" if ok else "当前无需验证码或会话已失效"})

                m_wxu = re.fullmatch(r"/api/admin/weixin/([A-Za-z0-9_\-]+)/unbind", path)
                if m_wxu:
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="admin_weixin_unbind")
                    if not p:
                        return
                    target_id = m_wxu.group(1)
                    owner_id = getattr(outer.controller, "owner_member_id", "me") if outer.controller else "me"
                    if target_id == owner_id:
                        return self._send_json(400, {"error": "主管理员微信不可在此解绑，如需换绑请使用 --login 或 --rebind-owner"})
                    ok = False
                    if outer.weixin_data_dir:
                        from weixin_channel import unbind_member_weixin
                        ok = unbind_member_weixin(outer.weixin_data_dir, target_id)
                    if outer.controller:
                        outer.controller.identity.set_member_weixin_uid(target_id, "")
                    if outer.db:
                        try:
                            with outer.db.tx() as conn:
                                has_fa = conn.execute(
                                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='family_accounts'"
                                ).fetchone()
                                if has_fa:
                                    conn.execute(
                                        "DELETE FROM family_accounts WHERE household_id=? AND channel='weixin' AND member_id=? AND owner=0",
                                        (p.household_id, target_id),
                                    )
                        except Exception:
                            pass
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "admin_weixin_unbind", 200, detail=target_id)
                    return self._send_json(200, {"ok": True, "removed_file": ok})

                m_retry = re.fullmatch(r"/api/ops/jobs/(\d+)/retry", path)
                if m_retry:
                    p = self._require_auth(roles={"admin"}, internal_only=True, action_name="ops_retry_job")
                    if not p:
                        return
                    ok = bool(outer.controller and outer.controller.jobs.retry_dead_job(int(m_retry.group(1))))
                    outer.sessions.log_audit(p.member_id, p.role, "pwa", "ops_retry_job", 200 if ok else 404, detail=m_retry.group(1))
                    return self._send_json(200 if ok else 404, {"ok": ok})

                return self._send_json(404, {"error": "API 端点不存在"})

            # ────────────────── 兼容旧版 /m/<token> 路由 ──────────────────

            def _handle_legacy_elder_get(self, path: str) -> None:
                m = re.match(r"^/m/([A-Za-z0-9_\-]+)(/.*)?$", path)
                if not m:
                    return self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")
                req_token = m.group(1)
                expected_token = outer.token_getter()
                scoped = None
                if not expected_token or not hmac.compare_digest(req_token, expected_token):
                    scoped = outer.delivery_getter(req_token) if outer.delivery_getter else None
                    if not scoped:
                        return self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")
                title = "家庭菜单" if scoped else outer.household_name_getter()
                subpath = (m.group(2) or "/").lstrip("/")
                if subpath in ("", "today", "index.html"):
                    html_doc = render_elder_menu_html(
                        title, req_token, scoped if scoped is not None else outer.bundle_getter()
                    ).encode("utf-8")
                    return self._send_bytes(200, "text/html; charset=utf-8", html_doc)
                if subpath == "manifest.json":
                    manifest = json.dumps(
                        {
                            "name": f"{title} · 今日做饭",
                            "short_name": "今日做饭",
                            "start_url": f"/m/{req_token}",
                            "display": "standalone",
                            "background_color": "#FFFDF5",
                            "theme_color": "#176B45",
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    return self._send_bytes(200, "application/manifest+json; charset=utf-8", manifest)
                if subpath.startswith("media/"):
                    rel_media = subpath[len("media/"):].strip("/")
                    allowed = outer._collect_allowed_rel_paths(scoped)
                    if rel_media not in allowed:
                        return self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")
                    target = (outer.media_cache_root / rel_media).resolve()
                    if outer.media_cache_root not in target.parents:
                        return self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")
                    return self._serve_file_with_range(target)
                return self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")

            def _serve_file_with_range(self, file_path: Path, *, cache_control: str = "no-store") -> None:
                try:
                    f = open(file_path, "rb")
                except OSError:
                    return self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")
                with f:
                    size = os.fstat(f.fileno()).st_size
                    ctype, _ = mimetypes.guess_type(str(file_path))
                    ctype = ctype or "application/octet-stream"
                    range_hdr = (self.headers.get("Range") or "").strip()
                    start, end = 0, max(0, size - 1)
                    status = 200
                    if range_hdr:
                        if size == 0:
                            return self._send_416(0)
                        rm = re.fullmatch(r"bytes=(\d*)-(\d*)", range_hdr)
                        if not rm or (not rm.group(1) and not rm.group(2)):
                            return self._send_416(size)
                        s_str, e_str = rm.group(1), rm.group(2)
                        if not s_str:
                            suffix_len = int(e_str)
                            if suffix_len <= 0:
                                return self._send_416(size)
                            start = max(0, size - suffix_len)
                            end = size - 1
                        else:
                            start = int(s_str)
                            end = min(size - 1, int(e_str)) if e_str else (size - 1)
                            if start >= size or start > end:
                                return self._send_416(size)
                        status = 206
                    length = (end - start + 1) if size > 0 else 0
                    try:
                        self.send_response(status)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Cache-Control", cache_control)
                        self._send_sec_headers()
                        if status == 206:
                            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                        self.send_header("Content-Length", str(length))
                        self.end_headers()
                        if length > 0:
                            f.seek(start)
                            remaining = length
                            while remaining > 0:
                                chunk = f.read(min(65536, remaining))
                                if not chunk:
                                    break
                                if not self._safe_write(chunk):
                                    break
                                remaining -= len(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return

            def _send_416(self, total_size: int) -> None:
                try:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total_size}")
                    self._send_sec_headers()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self._httpd = PooledHTTPServer(
            (self.host, self.port),
            Handler,
            max_workers=self.max_workers,
            socket_timeout=self.socket_timeout,
        )
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="family-pwa-web", daemon=True)
        self._thread.start()
        log.info("✅ V3.1 多角色家庭 PWA 服务已启动：http://%s:%d/app", self.host, self.bound_port)

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
