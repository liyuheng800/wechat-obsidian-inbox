"""Web 安全加固底座：有界线程池 HTTP 服务器、滑动窗口 Rate Limit、内网校验与安全响应头。"""
from __future__ import annotations

import ipaddress
import socketserver
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import HTTPServer
from typing import Deque, Dict, Tuple

SECURITY_HEADERS: Dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), camera=(), microphone=()",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'"
    ),
}

_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_internal_ip(ip_str: str) -> bool:
    s = (ip_str or "").strip()
    if not s:
        return False
    # 剥离 IPv4 端口或 IPv6 方括号
    if s.startswith("[") and "]" in s:
        s = s[1 : s.index("]")]
    elif s.count(":") == 1 and "." in s:
        s = s.split(":", 1)[0]
    try:
        addr = ipaddress.ip_address(s)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr in _TAILSCALE_NET:
        return True
    return False


def is_internal_request(client_ip: str, x_forwarded_for: str = "", x_real_ip: str = "") -> bool:
    """
    判断请求是否来自可信本机回环或 Tailscale 内网：
    - 若携带 X-Forwarded-For / X-Real-IP（例如通过 Tailscale Funnel 公网转发），其中任意来源非本机/Tailscale 即判为外网 (False)；
    - 否则校验直连 peer IP 是否为 127.0.0.1 / ::1 / 100.64.0.0/10。
    """
    if not _is_internal_ip(client_ip):
        return False
    if x_forwarded_for:
        hops = [h.strip() for h in x_forwarded_for.split(",") if h.strip()]
        if not hops or not all(_is_internal_ip(h) for h in hops):
            return False
    if x_real_ip and not _is_internal_ip(x_real_ip):
        return False
    return True


class RateLimiter:
    """线程安全的滑动窗口限流器，防暴力枚举票据或接口刷爆。"""

    def __init__(self, *, default_limit: int = 120, window_seconds: float = 60.0):
        self.default_limit = max(1, int(default_limit))
        self.window_seconds = max(1.0, float(window_seconds))
        self._lock = threading.Lock()
        self._buckets: Dict[Tuple[str, str], Deque[float]] = {}

    def allow(self, key: str, bucket: str = "default", *, limit: int = 0) -> bool:
        cap = int(limit) if limit > 0 else self.default_limit
        now = time.monotonic()
        cutoff = now - self.window_seconds
        bk = (str(key), str(bucket))
        with self._lock:
            q = self._buckets.get(bk)
            if q is None:
                q = deque()
                self._buckets[bk] = q
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= cap:
                return False
            q.append(now)
            # 防止恶意随机 IP 导致内存无限增长
            if len(self._buckets) > 4096:
                stale = [k for k, v in self._buckets.items() if not v or v[-1] < cutoff]
                for k in stale[:1024]:
                    self._buckets.pop(k, None)
            return True


class PooledHTTPServer(HTTPServer):
    """
    有界线程池 HTTPServer（替代无上限 ThreadingHTTPServer）：
    - 最大并发工作线程固定为 max_workers（默认 16），杜绝并发洪峰 OOM/线程耗尽；
    - 每个连接强制 request.settimeout(socket_timeout)（默认 15s），防止 Slowloris 慢连接攻击。
    """

    allow_reuse_address = True

    def __init__(
        self,
        server_address,
        RequestHandlerClass,
        *,
        max_workers: int = 16,
        socket_timeout: float = 15.0,
    ):
        self._socket_timeout = float(socket_timeout)
        self._pool = ThreadPoolExecutor(max_workers=max(4, int(max_workers)), thread_name_prefix="pwa-http")
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request, client_address) -> None:
        try:
            request.settimeout(self._socket_timeout)
        except OSError:
            pass
        self._pool.submit(self._process_request_worker, request, client_address)

    def _process_request_worker(self, request, client_address) -> None:
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self._pool.shutdown(wait=False)
