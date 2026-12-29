from __future__ import annotations

import hmac
import html
import json
import logging
import mimetypes
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set
from urllib.parse import unquote, urlparse

from elder_delivery.media_pipeline import build_meal_spoken_script

mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("video/mp4", ".mp4")
log = logging.getLogger("kb-bot")

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def safe_json_for_html_script(obj: Any) -> str:
    """将 JSON 安全转义用于内联 <script>，彻底防御 </script> 闭合与存储型 XSS。"""
    raw = json.dumps(obj, ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_elder_menu_html(
    household_name: str,
    share_token: str,
    bundle: Optional[Dict[str, Any]],
) -> str:
    title = f"{household_name} · 今日做饭"
    if not bundle or not bundle.get("items"):
        return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=2">
<title>{html.escape(title)}</title>
<style>
body{{margin:0;padding:32px 20px;background:#FFFDF5;color:#111;font-family:-apple-system,"PingFang SC","Heiti SC",sans-serif;text-align:center;}}
h1{{font-size:40px;color:#176B45;}} p{{font-size:30px;line-height:1.6;}}
</style></head><body>
<h1>🍲 {html.escape(title)}</h1>
<p>本周菜单尚未定稿发布，管理员定稿后这里会自动显示超大字菜谱和语音播报。</p>
</body></html>"""

    meals_payload = []
    for it in bundle["items"]:
        img_url = f"/m/{share_token}/media/{it['image_path']}" if it.get("image_path") else ""
        aud_url = f"/m/{share_token}/media/{it['audio_path']}" if it.get("audio_path") else ""
        meals_payload.append(
            {
                "meal_date": it["meal_date"],
                "weekday_cn": it["weekday_cn"],
                "meal_type": it["meal_type"],
                "meal_cn": it["meal_cn"],
                "diners": it["diners"],
                "spec": it["spec"],
                "dishes": it["dishes"],
                "elder_kid_tip": it.get("elder_kid_tip") or "",
                "spoken_text": build_meal_spoken_script(it),
                "image_url": img_url,
                "audio_url": aud_url,
            }
        )

    video_url = f"/m/{share_token}/media/{bundle['video_path']}" if bundle.get("video_path") else ""
    data_json = safe_json_for_html_script(
        {
            "plan_id": bundle.get("display_id") or bundle["id"],
            "video_url": video_url,
            "meals": meals_payload,
        }
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=2">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="今日做饭">
<meta name="theme-color" content="#176B45">
<link rel="manifest" href="/m/{html.escape(share_token)}/manifest.json">
<title>{html.escape(title)}</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 0 0 120px 0;
    background: #FFFDF5; color: #141414;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "STHeiti", "Microsoft YaHei", sans-serif;
  }}
  .topbar {{
    background: #176B45; color: #FFF; padding: 18px 20px;
    display: flex; justify-content: space-between; align-items: center;
  }}
  .topbar-title {{ font-size: 32px; font-weight: 800; }}
  .tab-btn {{
    background: #FFF; color: #176B45; border: none; border-radius: 14px;
    padding: 10px 16px; font-size: 24px; font-weight: 700; cursor: pointer;
  }}
  .wrap {{ max-width: 720px; margin: 0 auto; padding: 16px; }}
  .notice-banner {{
    background: #FFF3CD; border: 3px solid #CC7A00; border-radius: 18px;
    padding: 14px 18px; font-size: 28px; font-weight: 800; color: #783E00;
    margin-bottom: 16px; display: none;
  }}
  .speak-btn {{
    width: 100%; min-height: 92px; border: none; border-radius: 22px;
    background: #198754; color: #FFF; font-size: 34px; font-weight: 800;
    box-shadow: 0 6px 0 #0F5132; margin-bottom: 18px; cursor: pointer;
    display: flex; align-items: center; justify-content: center; gap: 10px;
  }}
  .speak-btn:active {{ transform: translateY(3px); box-shadow: 0 3px 0 #0F5132; }}
  .speak-btn.playing {{ background: #D9480F; box-shadow: 0 6px 0 #9C360B; }}
  .dl-btn {{
    display: block; width: 100%; text-align: center; text-decoration: none;
    background: #176B45; color: #FFF; padding: 18px 16px; border-radius: 18px;
    font-size: 28px; font-weight: 800; margin-top: 14px;
  }}
  .meal-header {{
    background: #EBF7EF; border: 3px solid #176B45; border-radius: 20px;
    padding: 16px 20px; margin-bottom: 16px;
  }}
  .meal-time {{ font-size: 40px; font-weight: 900; color: #0F5132; margin: 0 0 8px 0; }}
  .meal-who {{ font-size: 28px; font-weight: 700; color: #222; margin: 0; }}
  .dish-card {{
    background: #FFFFFF; border: 3px solid #D5CFC0; border-radius: 22px;
    padding: 18px 20px; margin-bottom: 16px;
  }}
  .dish-name {{ font-size: 36px; font-weight: 900; color: #111; margin: 0 0 10px 0; }}
  .dish-ing {{ font-size: 28px; color: #5C5346; margin: 0 0 10px 0; line-height: 1.45; }}
  .dish-steps {{ margin: 0; padding-left: 34px; font-size: 30px; line-height: 1.55; color: #1F1F1F; font-weight: 600; }}
  .tip-box {{
    background: #FFF1CC; border: 4px solid #CC7A00; border-radius: 20px;
    padding: 16px 20px; font-size: 30px; font-weight: 800; color: #783E00;
    line-height: 1.5; margin-bottom: 18px;
  }}
  .poster-img {{ width: 100%; border-radius: 18px; border: 2px solid #DDD; margin-top: 8px; }}
  .video-box {{
    background: #000; border-radius: 20px; overflow: hidden; margin-bottom: 12px;
  }}
  .video-box video {{ width: 100%; max-height: 74vh; display: block; }}
  .nav-bar {{
    position: fixed; left: 0; right: 0; bottom: 0;
    background: #FFFDF5; border-top: 3px solid #D5CFC0;
    padding: 12px 16px; display: flex; gap: 12px; justify-content: center;
  }}
  .nav-btn {{
    flex: 1; max-width: 340px; min-height: 74px; border: 3px solid #176B45;
    border-radius: 18px; background: #FFF; color: #176B45;
    font-size: 30px; font-weight: 800; cursor: pointer;
  }}
  .nav-btn.primary {{ background: #176B45; color: #FFF; }}
</style>
</head>
<body>
<div class="topbar">
  <div class="topbar-title">🍲 {html.escape(household_name)}菜单</div>
  <button class="tab-btn" id="modeBtn" onclick="toggleVideoMode()">🎬 看视频版</button>
</div>

<div class="wrap">
  <div id="noticeBanner" class="notice-banner"></div>

  <div id="videoSection" style="display:none;">
    <div class="video-box">
      <video id="planVideo" controls playsinline preload="metadata"></video>
    </div>
    <a id="downloadVideoLink" class="dl-btn" download>⬇️ 保存视频到手机（方便转发家庭群）</a>
  </div>

  <div id="cardSection">
    <button class="speak-btn" id="speakBtn" onclick="toggleSpeak()">
      🔊 点我听这顿做什么菜
    </button>
    <div id="mealContainer"></div>
  </div>
</div>

<div class="nav-bar" id="navBar">
  <button class="nav-btn" onclick="stepMeal(-1)">⬅️ 上一顿</button>
  <button class="nav-btn primary" onclick="stepMeal(1)">下一顿 ➡️</button>
</div>

<audio id="ttsAudio" preload="none"></audio>

<script>
const DATA = {data_json};
const MEAL_RANK = {{ breakfast: 0, lunch: 1, dinner: 2 }};
let curIdx = 0;
let isPlaying = false;
let videoMode = false;
let playSessionId = 0;

function localTodayStr() {{
  const now = new Date();
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, "0");
  const d = String(now.getDate()).padStart(2, "0");
  return `${{y}}-${{m}}-${{d}}`;
}}

function pickInitialMealIndex() {{
  const meals = DATA.meals || [];
  const banner = document.getElementById("noticeBanner");
  banner.style.display = "none";
  if (!meals.length) return 0;

  const today = localTodayStr();
  const h = new Date().getHours();
  const wantRank = h < 10 ? 0 : (h < 15 ? 1 : 2);

  // 1. 优先找今天当前或下一顿实际开启的餐次（如午餐设为不做，11点打开自动定位今日晚餐而非倒退回早餐）
  const todayUpcomingIdx = meals.findIndex(
    m => m.meal_date === today && (MEAL_RANK[m.meal_type] ?? 0) >= wantRank
  );
  if (todayUpcomingIdx >= 0) return todayUpcomingIdx;

  // 2. 今天更晚的餐次已结束或关闭：若今天有早先餐次可回看今日最后一餐，若今天全天无餐则明确横幅提示并定位下一未来餐次
  const todayAny = meals.map((m, i) => [m, i]).filter(([m]) => m.meal_date === today);
  if (todayAny.length > 0) {{
    return todayAny[todayAny.length - 1][1];
  }}

  banner.innerText = "ℹ️ 今天未安排在家做饭，以下为您展示下一顿有效菜单：";
  banner.style.display = "block";
  const futureIdx = meals.findIndex(m => m.meal_date > today);
  return futureIdx >= 0 ? futureIdx : 0;
}}

function stopAudio() {{
  playSessionId += 1;
  const aud = document.getElementById("ttsAudio");
  aud.onended = null;
  aud.onerror = null;
  aud.pause();
  try {{ aud.currentTime = 0; }} catch (e) {{}}
  if (window.speechSynthesis) window.speechSynthesis.cancel();
  isPlaying = false;
  const btn = document.getElementById("speakBtn");
  btn.classList.remove("playing");
  btn.innerText = "🔊 点我听这顿做什么菜";
}}

function toggleSpeak() {{
  if (isPlaying) {{
    stopAudio();
    return;
  }}
  const m = DATA.meals[curIdx];
  if (!m) return;
  const mySession = ++playSessionId;
  const btn = document.getElementById("speakBtn");
  btn.classList.add("playing");
  btn.innerText = "⏹ 正在播报（再点一下停止）";
  isPlaying = true;

  const aud = document.getElementById("ttsAudio");
  let fallbackTriggered = false;
  const safeFallback = (err) => {{
    if (mySession !== playSessionId || fallbackTriggered) return;
    if (err && err.name === "AbortError") return;
    fallbackTriggered = true;
    fallbackBrowserSpeak(m.spoken_text, mySession);
  }};

  if (m.audio_url) {{
    aud.onended = () => {{ if (mySession === playSessionId) stopAudio(); }};
    aud.onerror = () => safeFallback(null);
    aud.src = m.audio_url;
    const p = aud.play();
    if (p && typeof p.catch === "function") {{
      p.catch(err => safeFallback(err));
    }}
  }} else {{
    fallbackBrowserSpeak(m.spoken_text, mySession);
  }}
}}

function fallbackBrowserSpeak(text, sessionTok) {{
  if (sessionTok !== playSessionId) return;
  if (!window.speechSynthesis) {{
    stopAudio();
    alert(text);
    return;
  }}
  window.speechSynthesis.cancel();
  const voice = window.speechSynthesis.getVoices().find(v => v.localService && /^zh/i.test(v.lang));
  if (!voice) {{
    stopAudio();
    alert(text);
    return;
  }}
  const u = new SpeechSynthesisUtterance(text);
  u.voice = voice;
  u.lang = "zh-CN";
  u.rate = 0.88;
  u.onend = () => {{ if (sessionTok === playSessionId) stopAudio(); }};
  u.onerror = () => {{ if (sessionTok === playSessionId) stopAudio(); }};
  window.speechSynthesis.speak(u);
}}

function escapeHtml(s) {{
  return String(s || "")
    .replace(/&/g,"&amp;")
    .replace(/</g,"&lt;")
    .replace(/>/g,"&gt;")
    .replace(/"/g,"&quot;")
    .replace(/'/g,"&#39;");
}}

function renderCurrentMeal() {{
  stopAudio();
  const m = DATA.meals[curIdx];
  if (!m) return;
  const today = localTodayStr();
  const isToday = m.meal_date === today ? "（今天）" : `（${{m.meal_date.slice(5)}}）`;
  let htmlStr = `
    <div class="meal-header">
      <p class="meal-time">${{escapeHtml(m.weekday_cn)}} · ${{escapeHtml(m.meal_cn)}}${{escapeHtml(isToday)}}</p>
      <p class="meal-who">👨‍👩‍👧 吃饭人员（${{m.diners.length}}人）：${{escapeHtml(m.diners.join("、"))}}</p>
    </div>
  `;
  (m.dishes || []).forEach((d, i) => {{
    const ings = (d.ingredients || []).map(x => `${{x.name}}${{x.quantity}}${{x.unit}}`).join("、");
    const steps = (d.steps || []).map(s => `<li>${{escapeHtml(s)}}</li>`).join("");
    htmlStr += `
      <div class="dish-card">
        <p class="dish-name">${{i + 1}}. ${{escapeHtml(d.name)}}</p>
        ${{ings ? `<p class="dish-ing">配料：${{escapeHtml(ings)}}</p>` : ""}}
        <ol class="dish-steps">${{steps}}</ol>
      </div>
    `;
  }});
  if (m.elder_kid_tip) {{
    htmlStr += `<div class="tip-box">👵👶 贴心提醒：${{escapeHtml(m.elder_kid_tip)}}</div>`;
  }}
  if (m.image_url) {{
    htmlStr += `<details style="font-size:26px;margin-top:8px;"><summary style="padding:10px 0;font-weight:700;color:#176B45;">🖼 点此查看/长按保存大字菜谱海报图</summary><img class="poster-img" src="${{escapeHtml(m.image_url)}}" alt="大字菜谱图"></details>`;
  }}
  document.getElementById("mealContainer").innerHTML = htmlStr;
  if (!m.diners.length) document.querySelector(".meal-who").hidden = true;
  window.scrollTo(0, 0);
}}

function stepMeal(delta) {{
  const n = DATA.meals.length;
  if (!n) return;
  curIdx = (curIdx + delta + n) % n;
  renderCurrentMeal();
}}

function toggleVideoMode() {{
  if (!DATA.video_url) {{
    alert("当前菜单暂无短视频，可直接点击绿色大按钮收听语音播报。");
    return;
  }}
  stopAudio();
  videoMode = !videoMode;
  const vSec = document.getElementById("videoSection");
  const cSec = document.getElementById("cardSection");
  const nav = document.getElementById("navBar");
  const btn = document.getElementById("modeBtn");
  const vid = document.getElementById("planVideo");
  const dl = document.getElementById("downloadVideoLink");
  if (videoMode) {{
    vSec.style.display = "block";
    cSec.style.display = "none";
    nav.style.display = "none";
    btn.innerText = "📖 返回大字卡片";
    vid.src = DATA.video_url;
    dl.href = DATA.video_url;
    vid.play().catch(() => {{}});
  }} else {{
    vid.pause();
    vSec.style.display = "none";
    cSec.style.display = "block";
    nav.style.display = "flex";
    btn.innerText = "🎬 看视频版";
  }}
}}

if (!DATA.video_url) {{
  document.getElementById("modeBtn").style.display = "none";
}}
let lastOpenedDay = localTodayStr();
document.addEventListener("visibilitychange", () => {{
  if (!document.hidden && localTodayStr() !== lastOpenedDay) {{
    lastOpenedDay = localTodayStr();
    curIdx = pickInitialMealIndex();
    renderCurrentMeal();
  }}
}});

curIdx = pickInitialMealIndex();
renderCurrentMeal();
</script>
</body>
</html>"""


class ElderMenuWebServer:
    """
    轻量只读适老化菜单 HTTP 服务：
    - 强制仅允许绑定本地回环地址（127.0.0.1 / localhost / ::1），防止局域网明文暴露家庭令牌；
    - 强制校验 128-bit 随机 share_token，且 /media/ 严格限制在当前家庭已发布菜单登记资产白名单内；
    - 完整符合 RFC 7233 单区间 HTTP Range（含后缀 bytes=-N 与越界 416 响应），静默处理客户端断连。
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
    ):
        clean_host = (host or "127.0.0.1").strip().lower()
        if clean_host not in LOOPBACK_HOSTS:
            raise ValueError(
                f"安全限制：适老化菜单本地服务只能绑定回环地址 {sorted(LOOPBACK_HOSTS)}，拒绝绑定 {host!r}（公网访问请通过 Tailscale Funnel 转发）"
            )
        self.host = clean_host
        self.port = port
        self.media_cache_root = Path(media_cache_root).expanduser().resolve()
        self.token_getter = token_getter
        self.bundle_getter = bundle_getter
        self.delivery_getter = delivery_getter
        self.household_name_getter = household_name_getter
        self.allowed_media_getter = allowed_media_getter
        self.public_base_url = public_base_url.rstrip("/")
        self.db = db
        self.status_file = status_file
        self._httpd: Optional[ThreadingHTTPServer] = None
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

    def local_elder_menu_url(self) -> str:
        tok = self.token_getter()
        return f"http://{self.host}:{self.bound_port}/m/{tok}"

    def public_elder_menu_url(self) -> str:
        """仅当配置了真实非本机回环的公网/Tailscale 地址时返回手机可打开的 URL，否则返回空串防止向家人推送 127.0.0.1 死链。"""
        if not self.has_public_url:
            return ""
        tok = self.token_getter()
        return f"{self.public_base_url}/m/{tok}"

    def elder_menu_url(self) -> str:
        return self.public_elder_menu_url() or self.local_elder_menu_url()

    def public_or_local_video_url(self, video_rel: str) -> str:
        if not video_rel:
            return ""
        base_m = self.elder_menu_url()
        return f"{base_m}/media/{video_rel}"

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

    def start(self) -> None:
        if self._httpd is not None:
            return
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _safe_write(self, payload: bytes) -> bool:
                try:
                    self.wfile.write(payload)
                    return True
                except (BrokenPipeError, ConnectionResetError):
                    return False

            def _send_404(self) -> None:
                try:
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", "9")
                    self.end_headers()
                    self._safe_write(b"Not Found")
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _send_security_headers(self) -> None:
                from web.security import SECURITY_HEADERS
                for k, v in SECURITY_HEADERS.items():
                    self.send_header(k, v)

            def _is_intranet_client(self) -> bool:
                ip = (self.client_address[0] if self.client_address else "").strip()
                if ip in ("127.0.0.1", "::1", "localhost") or ip.startswith("100."):
                    # 若经公网反代/Funnel 转发带了外部 X-Forwarded-For，则拒绝访问内网运维端点
                    xff = (self.headers.get("X-Forwarded-For") or "").strip()
                    if xff and not any(xff.startswith(p) for p in ("127.0.0.1", "::1", "100.")):
                        return False
                    return True
                return False

            def do_HEAD(self) -> None:
                parsed = urlparse(self.path)
                path = unquote(parsed.path)
                if path == "/healthz":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self._send_security_headers()
                    self.end_headers()
                    return
                self.send_response(405)
                self._send_security_headers()
                self.end_headers()

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                path = unquote(parsed.path)
                if path == "/healthz":
                    from core.observability import build_healthz_payload
                    payload = json.dumps(
                        build_healthz_payload(db=outer.db, status_file=outer.status_file),
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self._send_security_headers()
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self._safe_write(payload)
                    return

                if path == "/metrics":
                    if not self._is_intranet_client():
                        self.send_response(403)
                        self.send_header("Content-Type", "text/plain; charset=utf-8")
                        self._send_security_headers()
                        self.send_header("Content-Length", "9")
                        self.end_headers()
                        self._safe_write(b"Forbidden")
                        return
                    from core.observability import GLOBAL_METRICS
                    body = GLOBAL_METRICS.render_prometheus(db=outer.db).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                    self._send_security_headers()
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self._safe_write(body)
                    return

                m = re.match(r"^/m/([A-Za-z0-9_\-]+)(/.*)?$", path)
                if not m:
                    return self._send_404()

                req_token = m.group(1)
                expected_token = outer.token_getter()
                scoped = None
                if not expected_token or not hmac.compare_digest(req_token, expected_token):
                    scoped = outer.delivery_getter(req_token) if outer.delivery_getter else None
                    if not scoped:
                        return self._send_404()
                title = "家庭菜单" if scoped else outer.household_name_getter()

                subpath = (m.group(2) or "/").lstrip("/")
                if subpath in ("", "today", "index.html"):
                    html_doc = render_elder_menu_html(
                        title,
                        req_token,
                        scoped if scoped is not None else outer.bundle_getter(),
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Length", str(len(html_doc)))
                    self.end_headers()
                    self._safe_write(html_doc)
                    return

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
                    self.send_response(200)
                    self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
                    self.send_header("Content-Length", str(len(manifest)))
                    self.end_headers()
                    self._safe_write(manifest)
                    return

                if subpath.startswith("media/"):
                    rel_media = subpath[len("media/"):].strip("/")
                    allowed = outer._collect_allowed_rel_paths(scoped)
                    if rel_media not in allowed:
                        return self._send_404()
                    target = (outer.media_cache_root / rel_media).resolve()
                    if outer.media_cache_root not in target.parents:
                        return self._send_404()
                    return self._serve_file_with_range(target)

                return self._send_404()

            def _serve_file_with_range(self, file_path: Path) -> None:
                try:
                    f = open(file_path, "rb")
                except OSError:
                    return self._send_404()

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
                            # 后缀区间 bytes=-N：取末尾 N 字节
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
                        self.send_header("Cache-Control", "no-store")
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
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        from web.security import PooledHTTPServer
        self._httpd = PooledHTTPServer((self.host, self.port), Handler, max_workers=16, socket_timeout=15.0)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="elder-menu-web", daemon=True)
        self._thread.start()
        log.info("✅ 适老化有声菜单只读服务已启动：http://%s:%d", self.host, self.bound_port)

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
