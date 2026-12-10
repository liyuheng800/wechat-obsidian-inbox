from __future__ import annotations

import hmac
import html
import json
import logging
import mimetypes
import re
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import unquote, urlparse

from elder_delivery.media_pipeline import build_meal_spoken_script

mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("video/mp4", ".mp4")
log = logging.getLogger("kb-bot")


def render_elder_menu_html(
    household_name: str,
    share_token: str,
    bundle: Optional[Dict[str, Any]],
) -> str:
    """
    渲染零外部 CDN 依赖的适老化有声大字轮播单页应用（支持一键添加到老人手机桌面 PWA）：
    - 字号 >= 30px~44px，对比度 > 7:1 暖色护眼高对比度
    - 打开自动根据当前时间定位到「今天下一顿要做的饭」
    - 置顶巨型绿色按钮：服务端 MP3 慢速女声 + 手机离线 speechSynthesis 双保险朗读
    - 支持单餐大卡片左右轮播、查看海报大图、以及直接全屏播放内嵌有声 MP4 短视频
    """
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
<p>本周菜单正在准备中，定稿后这里会自动显示超大字菜谱和语音播报。</p>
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
    data_json = json.dumps(
        {
            "plan_id": bundle["id"],
            "today": datetime.now().strftime("%Y-%m-%d"),
            "hour": datetime.now().hour,
            "video_url": video_url,
            "meals": meals_payload,
        },
        ensure_ascii=False,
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
  .speak-btn {{
    width: 100%; min-height: 92px; border: none; border-radius: 22px;
    background: #198754; color: #FFF; font-size: 34px; font-weight: 800;
    box-shadow: 0 6px 0 #0F5132; margin-bottom: 18px; cursor: pointer;
    display: flex; align-items: center; justify-content: center; gap: 10px;
  }}
  .speak-btn:active {{ transform: translateY(3px); box-shadow: 0 3px 0 #0F5132; }}
  .speak-btn.playing {{ background: #D9480F; box-shadow: 0 6px 0 #9C360B; }}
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
    background: #000; border-radius: 20px; overflow: hidden; margin-bottom: 18px;
  }}
  .video-box video {{ width: 100%; max-height: 76vh; display: block; }}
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
  <div id="videoSection" style="display:none;">
    <div class="video-box">
      <video id="planVideo" controls playsinline preload="metadata"></video>
    </div>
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
let curIdx = 0;
let isPlaying = false;
let videoMode = false;

function pickInitialMealIndex() {{
  const meals = DATA.meals || [];
  if (!meals.length) return 0;
  const h = DATA.hour;
  const targetType = h < 10 ? "breakfast" : (h < 15 ? "lunch" : "dinner");
  let idx = meals.findIndex(m => m.meal_date === DATA.today && m.meal_type === targetType);
  if (idx >= 0) return idx;
  idx = meals.findIndex(m => m.meal_date === DATA.today);
  return idx >= 0 ? idx : 0;
}}

function stopAudio() {{
  const aud = document.getElementById("ttsAudio");
  aud.pause();
  aud.currentTime = 0;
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
  const btn = document.getElementById("speakBtn");
  btn.classList.add("playing");
  btn.innerText = "⏹ 正在播报（再点一下停止）";
  isPlaying = true;

  const aud = document.getElementById("ttsAudio");
  if (m.audio_url) {{
    aud.src = m.audio_url;
    aud.onended = stopAudio;
    aud.onerror = () => fallbackBrowserSpeak(m.spoken_text);
    aud.play().catch(() => fallbackBrowserSpeak(m.spoken_text));
  }} else {{
    fallbackBrowserSpeak(m.spoken_text);
  }}
}}

function fallbackBrowserSpeak(text) {{
  if (!window.speechSynthesis) {{
    stopAudio();
    alert(text);
    return;
  }}
  window.speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(text);
  u.lang = "zh-CN";
  u.rate = 0.88;
  u.onend = stopAudio;
  u.onerror = stopAudio;
  window.speechSynthesis.speak(u);
}}

function escapeHtml(s) {{
  return String(s || "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
}}

function renderCurrentMeal() {{
  stopAudio();
  const m = DATA.meals[curIdx];
  if (!m) return;
  const isToday = m.meal_date === DATA.today ? "（今天）" : `（${{m.meal_date.slice(5)}}）`;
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
    alert("当前菜单未开启短视频，可直接点击绿色大按钮收听语音播报。");
    return;
  }}
  stopAudio();
  videoMode = !videoMode;
  const vSec = document.getElementById("videoSection");
  const cSec = document.getElementById("cardSection");
  const nav = document.getElementById("navBar");
  const btn = document.getElementById("modeBtn");
  const vid = document.getElementById("planVideo");
  if (videoMode) {{
    vSec.style.display = "block";
    cSec.style.display = "none";
    nav.style.display = "none";
    btn.innerText = "📖 返回大字卡片";
    vid.src = DATA.video_url;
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
curIdx = pickInitialMealIndex();
renderCurrentMeal();
</script>
</body>
</html>"""


class ElderMenuWebServer:
    """
    轻量只读适老化菜单 HTTP 服务（仅监听 127.0.0.1，通过 Tailscale Funnel 安全对外暴露）：
    - 强制校验 128-bit 随机 share_token，无有效 Token 一律返回 404
    - 完整支持 HTTP 206 Partial Content (Range)，确保 iPhone/安卓微信内流畅播放 MP3 语音与 MP4 视频
    """

    def __init__(
        self,
        host: str,
        port: int,
        media_cache_root: Path,
        token_getter: Callable[[], str],
        bundle_getter: Callable[[], Optional[Dict[str, Any]]],
        household_name_getter: Callable[[], str],
        public_base_url: str = "",
    ):
        self.host = host
        self.port = port
        self.media_cache_root = Path(media_cache_root).expanduser().resolve()
        self.token_getter = token_getter
        self.bundle_getter = bundle_getter
        self.household_name_getter = household_name_getter
        self.public_base_url = public_base_url.rstrip("/")
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def bound_port(self) -> int:
        return self._httpd.server_port if self._httpd else self.port

    def elder_menu_url(self) -> str:
        tok = self.token_getter()
        base = self.public_base_url or f"http://{self.host}:{self.bound_port}"
        return f"{base}/m/{tok}"

    def start(self) -> None:
        if self._httpd is not None:
            return
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _send_404(self) -> None:
                self.send_response(404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Not Found")

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                path = unquote(parsed.path)
                if path == "/healthz":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ok":true}')
                    return

                m = re.match(r"^/m/([A-Za-z0-9_\-]+)(/.*)?$", path)
                if not m:
                    return self._send_404()

                req_token = m.group(1)
                expected_token = outer.token_getter()
                if not expected_token or not hmac.compare_digest(req_token, expected_token):
                    return self._send_404()

                subpath = (m.group(2) or "/").lstrip("/")
                if subpath in ("", "today", "index.html"):
                    html_doc = render_elder_menu_html(
                        outer.household_name_getter(),
                        expected_token,
                        outer.bundle_getter(),
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", str(len(html_doc)))
                    self.end_headers()
                    self.wfile.write(html_doc)
                    return

                if subpath == "manifest.json":
                    manifest = json.dumps(
                        {
                            "name": f"{outer.household_name_getter()} · 今日做饭",
                            "short_name": "今日做饭",
                            "start_url": f"/m/{expected_token}",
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
                    self.wfile.write(manifest)
                    return

                if subpath.startswith("media/"):
                    rel_media = subpath[len("media/"):]
                    target = (outer.media_cache_root / rel_media).resolve()
                    if outer.media_cache_root not in target.parents or not target.is_file():
                        return self._send_404()
                    return self._serve_file_with_range(target)

                return self._send_404()

            def _serve_file_with_range(self, file_path: Path) -> None:
                size = file_path.stat().st_size
                ctype, _ = mimetypes.guess_type(str(file_path))
                ctype = ctype or "application/octet-stream"
                range_hdr = self.headers.get("Range")

                start, end = 0, size - 1
                status = 200
                if range_hdr and range_hdr.startswith("bytes="):
                    rm = re.match(r"bytes=(\d*)-(\d*)", range_hdr)
                    if rm:
                        s_str, e_str = rm.group(1), rm.group(2)
                        if s_str:
                            start = int(s_str)
                        if e_str:
                            end = min(size - 1, int(e_str))
                        if 0 <= start <= end < size:
                            status = 206

                length = max(0, end - start + 1)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.end_headers()

                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="elder-menu-web", daemon=True)
        self._thread.start()
        log.info("✅ 适老化有声菜单只读服务已启动：http://%s:%d", self.host, self.bound_port)

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
