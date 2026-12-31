"""V3.1 纯离线自包含 4 角色家庭 PWA 前端资产（零外部 CDN 依赖）。

完整对齐 V3.1 架构与真人实测优化体验：
- admin：总览(含微信草稿协同)/菜与购(超市左侧居中 CSS 复选框+按天分组周菜单+一键生成+换菜+定稿+库存)/记录(账本记录+事情记录双轨·私密与公共·检索追溯)/学习/设置(成员与开通管理合并设备凭证与逐成员实时权限开关+内网监控大盘)
- co_admin：总览/菜与购/记录/学习（按实时权限动态裁剪，无管理监控，私密记录行级隔离）
- elder：做法步骤图片轮播优先 C 位（分菜切换 + 手动翻步 + 自动轮播 + 图文声同步播报 + 备料与食安分盛贴士）
- helper：严格隔离的限时受限视图（纯买菜打勾页 / 今日菜单只读 / 学习清单勾选，绝不暴露无权子 Tab）
"""
from __future__ import annotations

import json


def build_pwa_manifest(household_name: str = "幸福小家") -> str:
    return json.dumps(
        {
            "name": f"{household_name} · 家庭生活管家",
            "short_name": household_name[:8] or "幸福小家",
            "start_url": "/app",
            "scope": "/app",
            "display": "standalone",
            "background_color": "#FAF8F5",
            "theme_color": "#176B45",
            "icons": [
                {"src": "/app/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                {"src": "/app/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
            ],
        },
        ensure_ascii=False,
    )


PWA_SW_JS = """const CACHE_NAME = 'fhub-pwa-v31-r3';
const SHELL_URLS = ['/app', '/app/manifest.json', '/app/icon-192.png'];
self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE_NAME).then((c) => c.addAll(SHELL_URLS)).catch(() => {}));
  self.skipWaiting();
});
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
  );
  self.clients.claim();
});
self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.pathname.startsWith('/api/') || url.pathname.startsWith('/auth/')) {
    return;
  }
  event.respondWith(
    fetch(event.request).then((resp) => {
      if (resp && resp.status === 200 && (url.pathname.startsWith('/app') || url.pathname.startsWith('/recipe_media/'))) {
        const clone = resp.clone();
        caches.open(CACHE_NAME).then((c) => c.put(event.request, clone)).catch(() => {});
      }
      return resp;
    }).catch(() => caches.match(event.request))
  );
});
"""


PWA_APP_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=2,viewport-fit=cover" />
<meta name="apple-mobile-web-app-capable" content="yes" />
<meta name="apple-mobile-web-app-title" content="幸福小家" />
<meta name="theme-color" content="#176B45" />
<link rel="manifest" href="/app/manifest.json" />
<link rel="icon" type="image/png" href="/app/icon-192.png" />
<link rel="apple-touch-icon" href="/app/icon-192.png" />
<title>幸福小家 · 家庭数字生活管家</title>
<style>
  :root {
    --bg: #FAF8F5; --card: #FFFFFF; --sidebar: #F2F6F3; --fg: #1A1D1B;
    --muted: #646E68; --border: #DCE3DE; --primary: #176B45; --primary-fg: #FFFFFF;
    --secondary: #E9F4EE; --warn-bg: #FFF4D6; --warn-border: #D9820B; --warn-fg: #7A4400;
    --danger: #C92A2A; --danger-bg: #FFF0F0; --today-bg: #ECFDF5;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--fg);
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    padding-bottom: 84px;
  }
  .app-wrap { max-width: 820px; margin: 0 auto; }
  .topbar {
    position: sticky; top: 0; z-index: 20;
    background: var(--sidebar); border-bottom: 1px solid var(--border);
    padding: 12px 16px; display: flex; align-items: center; justify-content: space-between; gap: 10px;
  }
  .topbar-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .avatar {
    width: 36px; height: 36px; border-radius: 50%; background: var(--primary); color: var(--primary-fg);
    display: flex; align-items: center; justify-content: center; font-weight: 800; font-size: 15px; flex-shrink: 0;
  }
  .title { font-weight: 800; font-size: 15px; }
  .sub { font-size: 12px; color: var(--muted); line-height: 1.45; }
  .badge {
    font-size: 11px; padding: 3px 9px; border-radius: 999px;
    background: var(--secondary); color: var(--primary); border: 1px solid var(--border); font-weight: 700; white-space: nowrap;
  }
  .badge.warn { background: var(--warn-bg); color: var(--warn-fg); border-color: #F0C475; }
  .badge.danger { background: var(--danger-bg); color: var(--danger); border-color: #F5B5B5; }
  .badge.solid { background: var(--primary); color: #fff; border-color: var(--primary); }
  .main { padding: 14px; display: flex; flex-direction: column; gap: 12px; }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 16px;
    padding: 14px; display: flex; flex-direction: column; gap: 10px;
  }
  .card-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .card-title { font-size: 15px; font-weight: 800; margin: 0; }
  .row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .pill-bar { display: flex; gap: 6px; overflow-x: auto; padding-bottom: 2px; -webkit-overflow-scrolling: touch; }
  .pill {
    padding: 6px 12px; border-radius: 999px; border: 1px solid var(--border);
    background: var(--card); color: var(--fg); font-size: 13px; font-weight: 600; cursor: pointer; white-space: nowrap;
  }
  .pill.active { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
  .btn {
    border: 1px solid var(--border); background: var(--card); color: var(--fg);
    border-radius: 10px; padding: 8px 12px; font-size: 13px; font-weight: 700; cursor: pointer;
  }
  .btn:disabled { opacity: 0.55; cursor: not-allowed; }
  .btn.primary { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
  .btn.danger { background: var(--danger-bg); color: var(--danger); border-color: #F5B5B5; }
  .btn.sm { padding: 5px 10px; font-size: 12px; }
  .input, select, textarea {
    border: 1px solid var(--border); border-radius: 10px; padding: 8px 10px;
    font-size: 14px; background: var(--card); color: var(--fg); width: 100%; font-family: inherit;
  }
  .list-item {
    border: 1px solid var(--border); border-radius: 12px; padding: 10px 12px;
    display: flex; align-items: center; justify-content: space-between; gap: 10px; background: #FCFCFA;
  }
  .list-item.done { opacity: 0.62; }
  .list-item.done .item-title { text-decoration: line-through; }
  /* 纯 CSS 左侧垂直居中复选框（彻底告别裂图样式 Emoji 方块） */
  .check-row {
    border: 1px solid var(--border); border-radius: 12px; padding: 12px;
    display: flex; align-items: center; gap: 12px; background: #FCFCFA; cursor: pointer;
    transition: background .15s ease;
  }
  .check-row:active { background: var(--secondary); }
  .check-row.done { opacity: 0.62; background: #F5F7F6; }
  .check-row.done .item-title { text-decoration: line-through; color: var(--muted); }
  .chk-box {
    width: 22px; height: 22px; border-radius: 6px; border: 2px solid #94A39B;
    background: #FFFFFF; flex-shrink: 0; display: flex; align-items: center; justify-content: center;
    transition: all .15s ease;
  }
  .check-row.done .chk-box {
    background: var(--primary); border-color: var(--primary); color: #FFFFFF;
  }
  .chk-box::after {
    content: ""; display: none; width: 6px; height: 11px;
    border: solid #FFFFFF; border-width: 0 2.5px 2.5px 0; transform: rotate(45deg) translate(-1px, -1px);
  }
  .check-row.done .chk-box::after { display: block; }
  .check-body { flex: 1; min-width: 0; }
  .item-title { font-weight: 800; font-size: 14px; line-height: 1.35; }
  /* 一周菜单按天分组日历卡片 */
  .day-card {
    border: 1px solid var(--border); border-radius: 14px; background: #FFFFFF;
    overflow: hidden;
  }
  .day-card.is-today { border: 2px solid var(--primary); box-shadow: 0 4px 14px rgba(23,107,69,0.08); }
  .day-head {
    background: var(--sidebar); padding: 10px 14px; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between;
  }
  .day-card.is-today .day-head { background: var(--today-bg); }
  .day-meals { display: flex; flex-direction: column; }
  .meal-row {
    padding: 11px 14px; display: flex; align-items: center; justify-content: space-between; gap: 10px;
    border-bottom: 1px dashed #E5EBE7;
  }
  .meal-row:last-child { border-bottom: none; }
  .meal-tag {
    display: inline-block; min-width: 44px; text-align: center; padding: 3px 8px;
    border-radius: 8px; font-size: 12px; font-weight: 800; background: var(--secondary); color: var(--primary);
    flex-shrink: 0;
  }
  .warn-box {
    background: var(--warn-bg); border: 1px solid var(--warn-border); color: var(--warn-fg);
    border-radius: 12px; padding: 10px 12px; font-size: 13px; font-weight: 600; line-height: 1.5;
  }
  .info-box {
    background: var(--today-bg); border: 1px solid #A7F3D0; color: #065F46;
    border-radius: 12px; padding: 10px 12px; font-size: 13px; line-height: 1.5;
  }
  .progress-wrap { height: 10px; border-radius: 999px; background: #E5ECE8; overflow: hidden; margin-top: 6px; }
  .progress-bar { height: 100%; background: var(--primary); border-radius: 999px; transition: width .3s ease; }
  .progress-bar.warn { background: #D9820B; }
  .progress-bar.danger { background: var(--danger); }
  .toast {
    position: fixed; top: 64px; left: 50%; transform: translateX(-50%); z-index: 80;
    background: #143D29; color: #FFF; padding: 10px 16px; border-radius: 12px;
    font-size: 13px; font-weight: 700; box-shadow: 0 6px 20px rgba(0,0,0,0.2); display: none; max-width: 90vw;
  }
  /* 内置模态弹窗（彻底替代原生 prompt） */
  .modal-mask {
    position: fixed; inset: 0; z-index: 60; background: rgba(15, 23, 20, 0.55);
    display: none; align-items: center; justify-content: center; padding: 16px;
  }
  .modal-mask.open { display: flex; }
  .modal-card {
    width: 100%; max-width: 440px; max-height: 90vh; overflow-y: auto;
    background: #FFFFFF; border-radius: 18px; padding: 18px;
    box-shadow: 0 18px 40px rgba(0,0,0,0.22); display: flex; flex-direction: column; gap: 12px;
  }
  .qr-img {
    width: 220px; height: 220px; margin: 4px auto; display: block;
    border: 2px solid var(--border); border-radius: 14px; padding: 6px; background: #FFF;
  }
  .field-label { font-size: 12px; font-weight: 700; color: var(--muted); margin-bottom: 4px; display: block; }
  .bottom-nav {
    position: fixed; left: 0; right: 0; bottom: 0; z-index: 30;
    background: var(--sidebar); border-top: 1px solid var(--border);
    display: grid; gap: 4px; padding: 6px 8px env(safe-area-inset-bottom, 6px);
  }
  .nav-btn {
    background: none; border: none; padding: 6px 4px; font-size: 12px; font-weight: 600;
    color: var(--muted); cursor: pointer; display: flex; flex-direction: column; align-items: center; gap: 2px;
  }
  .nav-btn.active { color: var(--primary); font-weight: 800; }
  /* 老人大字步骤图轮播优先样式 */
  .elder-mode .title { font-size: 22px; }
  .elder-step-img {
    width: 100%; aspect-ratio: 16 / 9; object-fit: cover; border-radius: 18px;
    border: 3px solid var(--primary); background: #FFFDF5; display: block;
  }
  .elder-step-title { font-size: 26px; font-weight: 900; line-height: 1.35; margin: 6px 0; }
  .elder-big-btn {
    min-height: 64px; font-size: 22px; font-weight: 800; border-radius: 16px;
    border: 3px solid var(--primary); background: var(--card); color: var(--primary); cursor: pointer; flex: 1;
  }
  .elder-big-btn.primary { background: var(--primary); color: #FFF; }
  .elder-big-btn.playing { background: #D9480F; border-color: #D9480F; color: #FFF; }
  .revoked-box {
    margin: 48px 16px; padding: 28px 20px; border-radius: 20px; text-align: center;
    background: var(--danger-bg); border: 2px solid var(--danger); color: var(--danger);
  }
  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
  .member-card {
    border: 1px solid var(--border); border-radius: 14px; padding: 12px;
    display: flex; flex-direction: column; gap: 10px; background: #FCFCFA;
  }
  .sub-panel {
    background: #F4F7F5; border: 1px solid #E1E8E4; border-radius: 10px;
    padding: 9px 10px; display: flex; flex-direction: column; gap: 6px;
  }
  .dev-mini {
    background: #FFFFFF; border: 1px solid #E5ECE8; border-radius: 9px;
    padding: 7px 9px; display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }
  .scope-checks { display: flex; flex-wrap: wrap; gap: 10px 14px; font-size: 13px; }
  .scope-checks label { display: inline-flex; align-items: center; gap: 5px; cursor: pointer; }
  details.revoked-fold summary { cursor: pointer; font-size: 12px; color: var(--muted); user-select: none; }
</style>
</head>
<body>
<div id="toast" class="toast"></div>
<div id="modalMask" class="modal-mask" onclick="if(event.target===this)closeModal()">
  <div class="modal-card" id="modalCard"></div>
</div>

<div class="app-wrap" id="appRoot">
  <header class="topbar" id="topbar">
    <div class="topbar-left">
      <div class="avatar" id="avatar">家</div>
      <div>
        <div class="title" id="topTitle">幸福小家</div>
        <div class="sub" id="topSub">正在验证设备会话…</div>
      </div>
    </div>
    <div style="display:flex;align-items:center;gap:6px;flex-shrink:0;">
      <button id="pwaGuideBtn" class="btn sm" style="display:none;" onclick="openPwaInstallGuide()">📲 桌面App</button>
      <span class="badge" id="roleBadge">加载中</span>
    </div>
  </header>
  <main class="main" id="mainView">
    <div class="card">正在加载您的家庭数据…</div>
  </main>
</div>
<nav class="bottom-nav" id="bottomNav" style="display:none;"></nav>

<script>
if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/app/sw.js').catch(() => {});
}

const APP = {
  me: null,
  tab: 'home',
  kitchenSub: 'shopping',
  ledgerSub: 'mine',
  ledgerType: 'all',
  ledgerFormMode: 'expense',
  ledgerQuery: '',
  adminSub: 'family',
  elderMealIdx: 0,
  elderDishIdx: 0,
  elderStepIdx: 0,
  elderAutoTimer: null,
  elderMeals: [],
  modalTimers: [],
  scopeSyncState: {},
  cache: { members: [], sessionsById: {}, scheduleTemplate: {} }
};

const ROLE_LABELS = {
  admin: '主管理员',
  co_admin: '共同管理',
  elder: '长辈做饭端',
  helper: '帮手(限时)',
  member: '家庭成员',
  profile_only: '仅排班档案'
};

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function todayISO() {
  const d = new Date();
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(APP._toastTimer);
  APP._toastTimer = setTimeout(() => { el.style.display = 'none'; }, 3000);
}

function openModal(html) {
  closeModal();
  document.getElementById('modalCard').innerHTML = html;
  document.getElementById('modalMask').classList.add('open');
}

function closeModal() {
  APP.modalTimers.forEach(t => clearInterval(t));
  APP.modalTimers = [];
  document.getElementById('modalMask').classList.remove('open');
  document.getElementById('modalCard').innerHTML = '';
}

async function copyText(txt, okMsg = '已复制到剪贴板') {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(txt);
      toast(okMsg);
      return;
    }
  } catch (e) {}
  const ta = document.createElement('textarea');
  ta.value = txt;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand('copy'); toast(okMsg); } catch (e) { toast('请手动长按复制链接'); }
  document.body.removeChild(ta);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
    ...opts
  });
  let data = {};
  try { data = await res.json(); } catch (e) {}
  if (res.status === 401) {
    renderRevoked(data.error || '当前设备会话已失效或已被管理员吊销。');
    throw new Error('UNAUTHORIZED');
  }
  if (!res.ok) {
    throw new Error(data.error || ('请求失败 HTTP ' + res.status));
  }
  return data;
}

function renderRevoked(msg) {
  stopElderAuto();
  closeModal();
  document.getElementById('bottomNav').style.display = 'none';
  const gBtn = document.getElementById('pwaGuideBtn');
  if (gBtn) gBtn.style.display = 'none';
  document.getElementById('roleBadge').textContent = '未登录 401';
  document.getElementById('mainView').innerHTML = `
    <div class="revoked-box">
      <div style="font-size:44px;margin-bottom:10px;">🔒</div>
      <h2 style="margin:0 0 8px;">当前浏览器未登录或会话已失效</h2>
      <p style="margin:0;font-size:14px;line-height:1.6;">${esc(msg)}</p>
      <div style="margin:14px 0 0;padding:12px;border-radius:12px;background:#FFFFFF;color:#374151;font-size:13px;line-height:1.65;text-align:left;">
        <b>常见原因与恢复方法：</b><br>
        1. 若您刚在微信里点过「确认登录」，又点「在浏览器打开」：登录状态留在了微信内，当前浏览器尚未登录。请重新获取链接，<b>先在微信右上角选择「在默认浏览器打开」</b>，再到浏览器里点登录；<br>
        2. 成人成员可直接在自己微信给机器人发 <code>/打开app</code> 获取新链接；<br>
        3. 老人/帮手或设备被吊销时，请让管理员在 Mac mini「设置 → 成员与开通管理」重新扫码开通。
      </div>
    </div>`;
}

function isStandaloneMode() {
  return Boolean(
    (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches)
    || window.navigator.standalone
  );
}

function openPwaInstallGuide() {
  const appUrl = (APP.me && APP.me.public_app_url) ? APP.me.public_app_url : (location.origin + '/app');
  openModal(`
    <h3 class="card-title">📲 添加到手机桌面（做成独立 App）</h3>
    <div class="info-box">
      添加到桌面后，直接点手机桌面图标即可全屏秒开（30 天免重登），关掉微信也不会找不到页面！
    </div>
    <div style="font-size:13px;line-height:1.65;">
      <b>🍎 iPhone（必须用自带 Safari）：</b><br>
      1. 在 Safari 打开本页面（不要在微信内）；<br>
      2. 点击底部中间 <b>分享按钮（方框向上箭头）</b> → 选择 <b>「添加到主屏幕」</b> → 点右上角「添加」。<br><br>
      <b>🤖 安卓手机（推荐 Chrome / 系统浏览器）：</b><br>
      1. 在 Chrome 打开本页面 → 点击右上角 <b>「⋮」</b> 菜单；<br>
      2. 点击 <b>「安装应用」</b> 或 <b>「添加到主屏幕」</b> → 确认添加。<br>
      <span class="sub">（若桌面未出现图标，请在系统设置中给浏览器开启「桌面快捷方式」权限）</span>
    </div>
    <div>
      <label class="field-label">永久首页地址（已登录浏览器直接打开即可，无需重扫）</label>
      <input class="input mono" readonly value="${esc(appUrl)}" onclick="this.select()" />
    </div>
    <div class="row">
      <button class="btn primary" style="flex:1;" onclick="copyText('${esc(appUrl)}','已复制永久首页地址')">📋 复制永久首页地址</button>
      <button class="btn" onclick="closeModal()">知道了</button>
    </div>`);
}

function setupNav() {
  const me = APP.me;
  const nav = document.getElementById('bottomNav');
  if (!me || me.role === 'elder') {
    nav.style.display = 'none';
    return;
  }
  const sc = new Set(me.scopes || []);
  let tabs = [];
  if (me.role === 'admin') {
    tabs = [
      ['home', '🏠', '总览'],
      ['kitchen', '🛒', '菜与购'],
      ['ledger', '📝', '记录'],
      ['study', '📚', '学习'],
      ['admin', '⚙️', '设置']
    ];
  } else if (me.role === 'co_admin') {
    tabs.push(['home', '🏠', '总览']);
    if (sc.has('kitchen') || sc.has('shopping') || sc.has('inventory')) tabs.push(['kitchen', '🛒', '菜与购']);
    if (sc.has('ledger_mine') || sc.has('ledger_shared')) tabs.push(['ledger', '📝', '记录']);
    if (sc.has('study')) tabs.push(['study', '📚', '学习']);
  } else if (me.role === 'member') {
    if (sc.has('ledger_mine') || sc.has('ledger_shared')) tabs.push(['ledger', '📝', '记录']);
    if (!tabs.length) tabs.push(['helper_empty', 'ℹ️', '权限说明']);
  } else {
    if (sc.has('shopping')) tabs.push(['helper_shopping', '🛒', '买菜打勾']);
    if (sc.has('menu')) tabs.push(['helper_menu', '🍲', '今日菜单']);
    if (sc.has('study')) tabs.push(['study', '📚', '学习清单']);
    if (!tabs.length) tabs.push(['helper_empty', 'ℹ️', '权限说明']);
  }
  if (!tabs.some(t => t[0] === APP.tab)) APP.tab = tabs[0][0];
  nav.style.gridTemplateColumns = `repeat(${tabs.length}, 1fr)`;
  nav.style.display = 'grid';
  nav.innerHTML = tabs.map(([id, icon, label]) => `
    <button class="nav-btn ${APP.tab === id ? 'active' : ''}" onclick="switchTab('${id}')">
      <span style="font-size:18px;">${icon}</span><span>${label}</span>
    </button>`).join('');
}

async function switchTab(tab) {
  stopElderAuto();
  APP.tab = tab;
  setupNav();
  await renderView();
}

async function renderView() {
  const me = APP.me;
  if (!me) return;
  if (me.role === 'elder') {
    document.body.classList.add('elder-mode');
    return renderElderView();
  }
  document.body.classList.remove('elder-mode');
  try {
    if (APP.tab === 'home') await renderHome();
    else if (APP.tab === 'kitchen') await renderKitchen();
    else if (APP.tab === 'ledger') await renderLedger();
    else if (APP.tab === 'study') await renderStudy();
    else if (APP.tab === 'admin') await renderAdmin();
    else if (APP.tab === 'helper_shopping') await renderHelperShopping();
    else if (APP.tab === 'helper_menu') await renderHelperMenu();
    else document.getElementById('mainView').innerHTML = '<div class="card">管理员暂未开放任何帮手模块，请联系管理员勾选权限。</div>';
  } catch (e) {
    if (e.message !== 'UNAUTHORIZED') {
      document.getElementById('mainView').innerHTML = `<div class="warn-box">⚠️ ${esc(e.message)}</div>`;
    }
  }
}

/* ==================== 总览 ==================== */
async function renderHome() {
  const sc = new Set((APP.me && APP.me.scopes) || []);
  const isAdmin = APP.me && APP.me.role === 'admin';
  const canShop = isAdmin || sc.has('shopping');
  const canStudy = isAdmin || sc.has('study');
  const [draftsData, shopData, studyData] = await Promise.all([
    api('/api/drafts'),
    canShop ? api('/api/kitchen/shopping').catch(() => ({ items: [] })) : Promise.resolve({ items: [] }),
    canStudy ? api('/api/study').catch(() => ({ tasks: [] })) : Promise.resolve({ tasks: [] })
  ]);
  const drafts = draftsData.drafts || [];
  const pendingBuy = (shopData.items || []).filter(i => !i.is_staple_check && !i.is_bought).length;
  const todoStudy = (studyData.tasks || []).filter(t => t.status !== 'done').length;

  let html = `
    <div class="grid2">
      <div class="card" onclick="switchTab('kitchen')" style="cursor:pointer;">
        <div class="sub">🛒 待采购食材</div>
        <div style="font-size:24px;font-weight:900;color:var(--primary);">${pendingBuy} 项</div>
      </div>
      <div class="card" onclick="switchTab('study')" style="cursor:pointer;">
        <div class="sub">📚 今日待完成作业</div>
        <div style="font-size:24px;font-weight:900;color:var(--primary);">${todoStudy} 项</div>
      </div>
    </div>`;

  if (drafts.length) {
    html += `<div class="card"><div class="card-head"><h3 class="card-title">⏳ 微信待确认草稿（实时协同）</h3><span class="badge">${drafts.length} 条</span></div>`;
    drafts.forEach(d => {
      html += `
        <div class="list-item" style="flex-direction:column;align-items:stretch;">
          <div style="font-size:13px;font-weight:700;">${esc(d.summary || d.id)}</div>
          <div class="sub">草稿号 ${esc(d.id)} · 创建于 ${esc((d.created_at || '').slice(11, 16))}</div>
          <div class="row">
            <button class="btn primary sm" onclick="actDraft('${esc(d.id)}','approve','${esc(d.actions_digest || '')}')">✅ 确认写入</button>
            <button class="btn danger sm" onclick="actDraft('${esc(d.id)}','cancel','${esc(d.actions_digest || '')}')">✕ 取消作废</button>
          </div>
        </div>`;
    });
    html += `</div>`;
  } else {
    html += `<div class="card"><div class="sub">✅ 当前没有待确认的微信语音/文字草稿。</div></div>`;
  }
  document.getElementById('mainView').innerHTML = html;
}

async function actDraft(id, action, expectedDigest = '') {
  try {
    const r = await api(`/api/drafts/${encodeURIComponent(id)}/${action}`, {
      method: 'POST',
      body: JSON.stringify({ expected_digest: expectedDigest })
    });
    toast(r.message || '操作成功');
    await renderHome();
  } catch (e) { toast(e.message); }
}

/* ==================== 菜与购（超市打勾 + 按天分组周菜单 + 库存） ==================== */
function renderShoppingCardHtml(data, reloadFnName) {
  const items = data.items || [];
  let html = `<div class="card"><div class="card-head"><h3 class="card-title">🛒 差额备货采购清单</h3><span class="badge">${esc(data.week_key || '本周')}</span></div>`;
  if (data.unrecorded_warning) html += `<div class="warn-box">${esc(data.unrecorded_warning)}</div>`;
  const checks = items.filter(i => i.stock_check);
  if (checks.length) {
    html += `<div class="warn-box">⚖️ 待核重食材（录入单包装克重后自动抵扣）：</div>`;
    checks.forEach(c => {
      const u0 = (c.unresolved_units && c.unresolved_units[0] && c.unresolved_units[0].unit) ? c.unresolved_units[0].unit : '袋';
      html += `<div class="list-item"><div><div style="font-weight:700;">${esc(c.std_name)}</div><div class="sub">${esc(c.stock_check)}</div></div>
        <button class="btn sm primary" onclick="openWeightModal('${esc(c.std_name)}','${esc(u0)}','${reloadFnName}')">核重(${esc(u0)})</button></div>`;
    });
  }
  const buys = items.filter(i => !i.stock_check && !i.is_staple_check);
  if (!buys.length) html += `<div class="sub">🎉 当前冰箱主食材充足，暂无采购缺口。</div>`;
  buys.forEach(it => {
    const doneCls = it.is_bought ? 'done' : '';
    html += `
      <div class="check-row ${doneCls}" onclick="toggleShop('${esc(it.std_name)}','${esc(it.unit)}',${it.is_bought ? 'false' : 'true'},'${reloadFnName}')">
        <span class="chk-box" aria-hidden="true"></span>
        <div class="check-body">
          <div class="item-title">${esc(it.std_name)} · 建议买 ${it.display_buy_qty || it.to_buy_qty}${esc(it.display_unit || it.unit)}</div>
          <div class="sub">${esc(it.aisle_category)} · ${esc(it.buy_timing)}</div>
        </div>
      </div>`;
  });
  html += `</div>`;
  return html;
}

async function renderKitchen() {
  let html = `
    <div class="pill-bar">
      <button class="pill ${APP.kitchenSub === 'shopping' ? 'active' : ''}" onclick="APP.kitchenSub='shopping';renderKitchen()">🛒 超市打勾核销</button>
      <button class="pill ${APP.kitchenSub === 'menu' ? 'active' : ''}" onclick="APP.kitchenSub='menu';renderKitchen()">🍲 一周菜单与换菜</button>
      <button class="pill ${APP.kitchenSub === 'stock' ? 'active' : ''}" onclick="APP.kitchenSub='stock';renderKitchen()">🧊 冰箱库存</button>
    </div>`;

  if (APP.kitchenSub === 'shopping') {
    const data = await api('/api/kitchen/shopping');
    html += renderShoppingCardHtml(data, 'renderKitchen');
  } else if (APP.kitchenSub === 'menu') {
    const data = await api('/api/kitchen/menu');
    const plan = data.plan;
    APP.cache.planId = plan ? (plan.id || '') : '';
    APP.cache.planDigest = data.plan_digest || '';
    html += `<div class="card"><div class="card-head"><h3 class="card-title">🍲 一周家庭菜单</h3>
      <div class="row">
        <button class="btn sm" id="btnGenMenu" onclick="generateMenuFromPWA()">✨ 重新生成</button>
        ${plan && plan.status === 'draft' && APP.me.role === 'admin' ? '<button class="btn primary sm" onclick="publishMenu()">🚀 一键定稿（秒回）</button>' : ''}
        <span class="badge">${plan ? (plan.status === 'published' ? '✅ 已定稿 v' + plan.revision : '📝 草稿') : '暂无'}</span>
      </div></div>`;
    if (!plan || !(plan.items || []).length) {
      html += `<div class="info-box">当前暂无菜单。点击上方或下方按钮即可根据冰箱库存与排班立即生成本周菜单：</div>
        <div><button class="btn primary" id="btnGenEmpty" onclick="generateMenuFromPWA()">✨ 立即生成本周菜单</button></div>`;
    } else {
      // 按日期（周一～周日）分组展示，顶部附星期快捷定位栏，自动高亮今天
      const today = todayISO();
      const dayGroups = [];
      const dayMap = {};
      (plan.items || []).forEach(m => {
        const key = m.meal_date || m.weekday_cn;
        if (!dayMap[key]) {
          dayMap[key] = { date: m.meal_date || '', weekday_cn: m.weekday_cn || '', meals: [] };
          dayGroups.push(dayMap[key]);
        }
        dayMap[key].meals.push(m);
      });
      html += `<div class="pill-bar">` + dayGroups.map(g => {
        const isToday = g.date === today;
        return `<button class="pill ${isToday ? 'active' : ''}" onclick="scrollToDayCard('day_${esc(g.date)}')">${esc(g.weekday_cn)}${isToday ? '·今天' : ''}</button>`;
      }).join('') + `</div>`;

      dayGroups.forEach(g => {
        const isToday = g.date === today;
        html += `<div class="day-card ${isToday ? 'is-today' : ''}" id="day_${esc(g.date)}">
          <div class="day-head">
            <div style="font-weight:800;font-size:15px;">${esc(g.weekday_cn)} <span class="sub" style="font-weight:600;">${esc((g.date || '').slice(5))}</span></div>
            ${isToday ? '<span class="badge solid">今天</span>' : `<span class="sub">${g.meals.length} 餐</span>`}
          </div>
          <div class="day-meals">`;
        g.meals.forEach(m => {
          const dNames = (m.dishes || []).map(d => d.name).join(' + ');
          html += `
            <div class="meal-row">
              <div style="display:flex;align-items:flex-start;gap:10px;flex:1;min-width:0;">
                <span class="meal-tag">${esc(m.meal_cn)}</span>
                <div style="flex:1;min-width:0;">
                  <div style="font-size:14px;font-weight:700;line-height:1.4;">${esc(dNames)}</div>
                  <div class="sub">用餐：${esc((m.diners || []).join('、'))}</div>
                </div>
              </div>
              <button class="btn sm" onclick="openSwapModal('${esc(m.weekday_cn + m.meal_cn)}')">换菜</button>
            </div>`;
        });
        html += `</div></div>`;
      });
    }
    html += `</div>`;
  } else {
    const data = await api('/api/kitchen/inventory');
    html += `<div class="card"><div class="card-head"><h3 class="card-title">🧊 冰箱当前库存</h3></div>
      <div class="row"><input id="invInput" class="input" placeholder="补充库存，如：鲜虾10只，豆腐2盒，酸奶2瓶" style="flex:1;" />
      <button class="btn primary" onclick="addInv()">入库</button></div>`;
    if (!(data.items || []).length) html += `<div class="sub">冰箱库存为空，可在上方直接输入或微信发照片/语音录入。</div>`;
    (data.items || []).forEach(it => {
      html += `<div class="list-item"><div><b>${esc(it.std_name)}</b> ${it.quantity}${esc(it.unit)} <span class="sub">(${esc(it.storage_zone)} · Tier${it.freshness_tier})</span></div>
        <button class="btn danger sm" onclick="delInv('${esc(it.std_name)}')">清空</button></div>`;
    });
    html += `</div>`;
  }
  document.getElementById('mainView').innerHTML = html;
}

function scrollToDayCard(id) {
  const el = document.getElementById(id);
  if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

async function generateMenuFromPWA() {
  const b1 = document.getElementById('btnGenMenu');
  const b2 = document.getElementById('btnGenEmpty');
  [b1, b2].forEach(b => { if (b) { b.disabled = true; b.textContent = '⏳ 正在生成菜单…'; } });
  toast('⏳ 正在结合冰箱库存和排班生成菜单，请稍候…');
  try {
    const r = await api('/api/kitchen/generate', { method: 'POST', body: JSON.stringify({ week_hint: '本周' }) });
    toast(r.message ? String(r.message).split('\\n')[0].slice(0, 60) : '已生成本周菜单草稿');
    APP.kitchenSub = 'menu';
    await renderKitchen();
  } catch (e) {
    toast(e.message);
    [b1, b2].forEach(b => { if (b) { b.disabled = false; b.textContent = '✨ 重新生成'; } });
  }
}

async function toggleShop(stdName, unit, bought, reloadFnName = 'renderKitchen') {
  try {
    await api('/api/kitchen/shopping/toggle', { method: 'POST', body: JSON.stringify({ std_name: stdName, unit, bought }) });
    toast(bought ? `已勾选：${stdName}` : `已取消勾选：${stdName}`);
    if (reloadFnName === 'renderHelperShopping') await renderHelperShopping();
    else await renderKitchen();
  } catch (e) { toast(e.message); }
}

function openWeightModal(stdName, unit = '袋', reloadFnName = 'renderKitchen') {
  openModal(`
    <h3 class="card-title">⚖️ 录入单包装克重</h3>
    <div class="sub">请输入 1 ${esc(unit)}【${esc(stdName)}】大约多少克，后续采购单会自动抵扣。</div>
    <input id="mWeightVal" class="input" type="number" min="1" value="500" />
    <div class="row">
      <button class="btn" onclick="closeModal()">取消</button>
      <button class="btn primary" onclick="submitWeight('${esc(stdName)}','${esc(unit)}','${reloadFnName}')">保存并重算</button>
    </div>`);
}

async function submitWeight(stdName, unit, reloadFnName) {
  const val = Number(document.getElementById('mWeightVal').value);
  if (!val || val <= 0) return toast('请输入大于 0 的克重数字');
  try {
    await api('/api/kitchen/shopping/resolve_weight', { method: 'POST', body: JSON.stringify({ std_name: stdName, unit, grams_per_unit: val }) });
    closeModal();
    toast(`已保存 ${stdName}(1${unit}=${val}g)，采购单已重算`);
    if (reloadFnName === 'renderHelperShopping') await renderHelperShopping();
    else await renderKitchen();
  } catch (e) { toast(e.message); }
}

function openSwapModal(slotLabel) {
  openModal(`
    <h3 class="card-title">🔄 替换【${esc(slotLabel)}】菜品</h3>
    <div class="sub">输入想换的菜名或口味要求，例如：换成清蒸鲈鱼 / 换个清淡点的。</div>
    <input id="mSwapReq" class="input" value="换成清蒸鲈鱼" />
    <div class="row">
      <button class="btn" onclick="closeModal()">取消</button>
      <button class="btn primary" id="mSwapBtn" onclick="submitSwap('${esc(slotLabel)}')">确认换菜</button>
    </div>`);
}

async function submitSwap(slotLabel) {
  const req = document.getElementById('mSwapReq').value.trim();
  if (!req) return toast('请输入换菜要求');
  const btn = document.getElementById('mSwapBtn');
  if (btn) { btn.disabled = true; btn.textContent = '⏳ 换菜中…'; }
  try {
    const r = await api('/api/kitchen/swap', { method: 'POST', body: JSON.stringify({ slot: slotLabel, requirement: req }) });
    closeModal();
    toast(r.message ? String(r.message).split('\\n')[0].slice(0, 60) : '已换菜');
    await renderKitchen();
  } catch (e) {
    toast(e.message);
    if (btn) { btn.disabled = false; btn.textContent = '确认换菜'; }
  }
}

async function publishMenu() {
  try {
    const r = await api('/api/kitchen/publish', {
      method: 'POST',
      body: JSON.stringify({
        plan_id: APP.cache.planId || '',
        expected_digest: APP.cache.planDigest || ''
      })
    });
    toast(r.message || '已定稿发布');
    await renderKitchen();
  } catch (e) { toast(e.message); }
}

async function addInv() {
  const txt = document.getElementById('invInput').value.trim();
  if (!txt) return;
  try {
    await api('/api/kitchen/inventory/adjust', { method: 'POST', body: JSON.stringify({ action: 'add', text: txt }) });
    toast('已补充入库');
    await renderKitchen();
  } catch (e) { toast(e.message); }
}

async function delInv(stdName) {
  try {
    await api('/api/kitchen/inventory/adjust', { method: 'POST', body: JSON.stringify({ action: 'clear', std_name: stdName }) });
    toast('已移除：' + stdName);
    await renderKitchen();
  } catch (e) { toast(e.message); }
}

/* ==================== 记录（区分账本记录与事情记录，均支持私密与公共追溯） ==================== */
async function renderLedger() {
  const sc = new Set((APP.me && APP.me.scopes) || []);
  const isAdmin = APP.me && APP.me.role === 'admin';
  const canMine = isAdmin || sc.has('ledger_mine');
  const canShared = isAdmin || sc.has('ledger_shared');
  if (APP.ledgerSub === 'mine' && !canMine && canShared) APP.ledgerSub = 'shared';
  if (APP.ledgerSub === 'shared' && !canShared && canMine) APP.ledgerSub = 'mine';

  const qs = `view=${encodeURIComponent(APP.ledgerSub)}&type=${encodeURIComponent(APP.ledgerType)}&q=${encodeURIComponent(APP.ledgerQuery || '')}`;
  const data = await api('/api/ledger?' + qs);
  const isEventMode = APP.ledgerFormMode === 'event';
  const todayStr = todayISO();
  const visOptions = [];
  if (canMine) visOptions.push(`<option value="private">🔒 仅自己可见（私密）</option>`);
  if (canShared) visOptions.push(`<option value="shared">🏠 家庭公共可见</option>`);

  let html = `
    <div class="pill-bar">
      ${canMine ? `<button class="pill ${APP.ledgerSub === 'mine' ? 'active' : ''}" onclick="APP.ledgerSub='mine';renderLedger()">🔒 我的记录（含私密）</button>` : ''}
      ${canShared ? `<button class="pill ${APP.ledgerSub === 'shared' ? 'active' : ''}" onclick="APP.ledgerSub='shared';renderLedger()">🏠 家庭公共记录</button>` : ''}
    </div>
    <div class="card">
      <div class="card-head">
        <h3 class="card-title">➕ 快速新增记录</h3>
        <div class="pill-bar" style="padding:0;">
          <button class="pill ${!isEventMode ? 'active' : ''}" onclick="APP.ledgerFormMode='expense';renderLedger()">💰 账本记录</button>
          <button class="pill ${isEventMode ? 'active' : ''}" onclick="APP.ledgerFormMode='event';renderLedger()">📝 事情记录</button>
        </div>
      </div>
      ${!isEventMode ? `
      <div class="grid2">
        <input id="lAmt" class="input" type="number" step="0.01" placeholder="金额（元）" />
        <select id="lCat">
          <option value="买菜">买菜</option><option value="外食">外食</option>
          <option value="交通">交通</option><option value="购物">购物</option>
          <option value="教育">教育</option><option value="居家">居家</option>
          <option value="医疗">医疗</option><option value="娱乐">娱乐</option><option value="其他">其他</option>
        </select>
      </div>
      <div class="grid2">
        <input id="lNote" class="input" placeholder="消费备注说明" />
        <select id="lVis">${visOptions.join('')}</select>
      </div>
      <button class="btn primary" onclick="addLedger()">💰 保存账本记录</button>
      ` : `
      <textarea id="lEventText" class="input" rows="2" placeholder="记录今天做了什么、重要事件或节点，便于日后追溯（如：宝宝独立骑完一圈 / 物业通知周六停水）"></textarea>
      <div class="grid2">
        <select id="lEventCat">
          <option value="亲子">亲子</option><option value="家务">家务</option>
          <option value="出行">出行</option><option value="工作">工作</option>
          <option value="学习">学习</option><option value="运动">运动</option>
          <option value="休闲">休闲</option><option value="社交">社交</option>
          <option value="心情">心情</option><option value="其他">其他</option>
        </select>
        <input id="lDate" class="input" type="date" value="${esc(todayStr)}" max="${esc(todayStr)}" />
      </div>
      <div class="grid2">
        <select id="lVis">${visOptions.join('')}</select>
        <button class="btn primary" onclick="addEventRecord()">📝 保存事情记录</button>
      </div>
      `}
    </div>
    <div class="card">
      <div class="card-head">
        <h3 class="card-title">${APP.ledgerSub === 'shared' ? '🏠 家庭公共记录' : '🔒 我的记录明细'}</h3>
        <span class="badge">${(data.entries || []).length} 条</span>
      </div>
      <div class="pill-bar">
        <button class="pill ${APP.ledgerType === 'all' ? 'active' : ''}" onclick="APP.ledgerType='all';renderLedger()">全部</button>
        <button class="pill ${APP.ledgerType === 'finance' ? 'active' : ''}" onclick="APP.ledgerType='finance';renderLedger()">💰 账本记录</button>
        <button class="pill ${APP.ledgerType === 'event' ? 'active' : ''}" onclick="APP.ledgerType='event';renderLedger()">📝 事情记录</button>
      </div>
      <div class="row">
        <input id="lSearch" class="input" style="flex:1;" value="${esc(APP.ledgerQuery || '')}" placeholder="按关键词/分类/日期检索追溯…" onkeydown="if(event.key==='Enter')searchLedger()" />
        <button class="btn sm primary" onclick="searchLedger()">检索</button>
        ${APP.ledgerQuery ? `<button class="btn sm" onclick="APP.ledgerQuery='';renderLedger()">清除</button>` : ''}
      </div>`;
  const entries = data.entries || [];
  if (!entries.length) {
    html += `<div class="sub">暂无符合条件的记录，可在上方新增账本或事情记录。</div>`;
  }
  entries.forEach(e => {
    const isEv = e.kind === 'event' || e.record_type === 'event';
    const rightTxt = isEv ? '📝 事情' : ((e.amount_cents != null ? (e.amount_cents / 100).toFixed(2) + ' 元' : '—'));
    html += `<div class="list-item">
      <div style="min-width:0;flex:1;">
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          <span class="badge">${isEv ? '📝 事情' : '💰 账本'}</span>
          <b>${esc(e.category)}</b>
          <span>${esc(e.evidence || '')}</span>
        </div>
        <div class="sub" style="margin-top:3px;">${esc(e.day)} · ${esc(e.actor_name || e.member_id)} · ${e.visibility === 'shared' ? '🏠 公共' : '🔒 私密'}</div>
      </div>
      <div style="font-weight:800;color:var(--primary);white-space:nowrap;">${esc(rightTxt)}</div>
    </div>`;
  });
  html += `</div>`;
  document.getElementById('mainView').innerHTML = html;
}

function searchLedger() {
  const el = document.getElementById('lSearch');
  APP.ledgerQuery = el ? el.value.trim() : '';
  renderLedger();
}

async function addLedger() {
  const amount = Number(document.getElementById('lAmt').value);
  const category = document.getElementById('lCat').value;
  const text = document.getElementById('lNote').value.trim() || category;
  const visibility = document.getElementById('lVis').value;
  if (!amount || amount <= 0) return toast('请输入有效金额');
  try {
    await api('/api/ledger', { method: 'POST', body: JSON.stringify({ kind: 'expense', amount, category, text, visibility }) });
    toast('已保存账本记录');
    await renderLedger();
  } catch (e) { toast(e.message); }
}

async function addEventRecord() {
  const text = (document.getElementById('lEventText')?.value || '').trim();
  const category = document.getElementById('lEventCat')?.value || '其他';
  const day = document.getElementById('lDate')?.value || todayISO();
  const visibility = document.getElementById('lVis')?.value || 'private';
  if (!text) return toast('请输入要记录的事情内容');
  try {
    await api('/api/ledger', { method: 'POST', body: JSON.stringify({ kind: 'event', category, text, date: day, visibility }) });
    toast('已保存事情记录');
    await renderLedger();
  } catch (e) { toast(e.message); }
}

/* ==================== 学习清单 ==================== */
async function renderStudy() {
  const data = await api('/api/study');
  const tasks = data.tasks || [];
  const canManage = APP.me && (APP.me.role === 'admin' || APP.me.role === 'co_admin');
  let html = `
    <div class="card">
      <div class="card-head"><h3 class="card-title">📚 极简学习任务清单</h3><span class="badge">${tasks.filter(t => t.status === 'done').length}/${tasks.length} 已完成</span></div>
      ${canManage ? `<div class="row">
        <select id="sSubj" style="width:92px;"><option>语文</option><option>数学</option><option>英语</option><option>其他</option></select>
        <input id="sTitle" class="input" placeholder="添加今日作业，如：识字14页" style="flex:1;" />
        <button class="btn primary" onclick="addStudy()">添加</button>
      </div>` : ''}`;
  if (!tasks.length) html += `<div class="sub">🎉 今日暂无作业任务。</div>`;
  tasks.forEach(t => {
    const isDone = t.status === 'done';
    html += `<div class="check-row ${isDone ? 'done' : ''}" onclick="toggleStudy(${t.id})">
      <span class="chk-box" aria-hidden="true"></span>
      <div class="check-body">
        <div class="item-title">[${esc(t.subject)}] ${esc(t.title)}</div>
        <div class="sub">日期：${esc(t.due_date || '今日')}</div>
      </div>
      ${canManage ? `<button class="btn danger sm" onclick="event.stopPropagation();delStudy(${t.id})">删</button>` : ''}
    </div>`;
  });
  html += `</div>`;
  document.getElementById('mainView').innerHTML = html;
}

async function addStudy() {
  const subject = document.getElementById('sSubj').value;
  const title = document.getElementById('sTitle').value.trim();
  if (!title) return;
  try {
    await api('/api/study', { method: 'POST', body: JSON.stringify({ subject, title }) });
    toast('已添加作业');
    await renderStudy();
  } catch (e) { toast(e.message); }
}

async function toggleStudy(id) {
  try {
    await api(`/api/study/${id}/toggle`, { method: 'POST', body: '{}' });
    await renderStudy();
  } catch (e) { toast(e.message); }
}

async function delStudy(id) {
  try {
    await api(`/api/study/${id}`, { method: 'DELETE' });
    await renderStudy();
  } catch (e) { toast(e.message); }
}

/* ==================== 设置端：成员与开通管理（合并设备凭证与权限） + 内网监控大盘 ==================== */
function renderDeviceMiniHtml(s) {
  const loginTime = (s.created_at || '').replace('T', ' ').slice(5, 16);
  const isCur = Boolean(s.is_current);
  const active = Boolean(s.active);
  return `
    <div class="dev-mini">
      <div style="min-width:0;flex:1;">
        <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;font-size:13px;">
          <b>${esc(s.device_label || s.member_name || s.member_id)}</b>
          ${isCur ? '<span class="badge solid">🟢 当前设备</span>' : ''}
        </div>
        <div class="sub" style="font-size:11px;margin-top:2px;">
          登录于 ${esc(loginTime)} · ${active ? '✅ 有效至 ' + esc((s.expires_at || '').slice(0, 10)) : '🚫 已吊销'}
        </div>
      </div>
      <div class="row" style="flex-shrink:0;gap:5px;">
        ${active ? `<button class="btn sm" onclick="openRenameModalById('${esc(s.device_id)}')">改名</button>` : ''}
        ${active && !isCur ? `<button class="btn danger sm" onclick="revokeDev('${esc(s.device_id)}')">吊销</button>` : ''}
        ${active && isCur ? `<span class="sub" style="font-size:11px;">本机保护中</span>` : ''}
      </div>
    </div>`;
}

async function renderAdmin() {
  if (APP.adminSub !== 'ops') APP.adminSub = 'family';
  let html = `
    <div class="pill-bar">
      <button class="pill ${APP.adminSub === 'family' ? 'active' : ''}" onclick="APP.adminSub='family';renderAdmin()">👨‍👩‍👧‍👦 成员与开通管理</button>
      <button class="pill ${APP.adminSub === 'ops' ? 'active' : ''}" onclick="APP.adminSub='ops';renderAdmin()">📊 内网监控大盘</button>
    </div>`;

  if (APP.adminSub === 'family') {
    const [mData, sData] = await Promise.all([api('/api/admin/members'), api('/api/admin/schedule')]);
    const members = mData.members || [];
    const orphanSessions = mData.orphan_sessions || [];
    const wxSupported = Boolean(mData.weixin_qr_supported);
    APP.cache.members = members;
    APP.cache.scheduleTemplate = sData.template || {};
    APP.cache.helperScopes = mData.helper_scopes || [];
    APP.cache.publicAppUrl = mData.public_app_url || (location.origin + '/app');
    APP.cache.sessionsById = {};
    members.forEach(m => {
      (m.active_sessions || []).concat(m.revoked_sessions || []).forEach(s => { APP.cache.sessionsById[s.device_id] = s; });
    });
    orphanSessions.forEach(s => { APP.cache.sessionsById[s.device_id] = s; });

    html += `
      <div class="card">
        <div class="card-head">
          <div>
            <h3 class="card-title">👨‍👩‍👧‍👦 成员与开通管理</h3>
            <div class="sub">每个成员卡片集成扫码开通、微信绑定、实时权限开关与最近在用设备凭证。主管理员登录自己手机无需新建成员。</div>
          </div>
          <button class="btn primary sm" onclick="openMemberForm()">➕ 添加成员</button>
        </div>`;

    members.forEach(m => {
      const roleTag = ROLE_LABELS[m.role] || m.role;
      const isAdmin = m.role === 'admin';
      const canInvitePWA = (m.role === 'elder' || m.role === 'helper' || (m.role === 'co_admin' && !m.weixin_bound));
      const canBindWX = (m.role === 'co_admin' || m.role === 'member') && m.age_group !== 'child';
      const wxBadge = m.weixin_bound
        ? `<span class="badge">${m.weixin_state === 'ok' ? '💬 微信在线' : '💬 已绑微信'}</span>`
        : (canBindWX ? `<span class="badge warn">💬 未绑微信</span>` : '');
      const schedBadge = m.in_default_schedule
        ? `<span class="badge">🍽️ 已入排班</span>`
        : `<span class="sub" style="font-size:11px;">未入默认排班</span>`;
      const activeSess = m.active_sessions || [];
      const revokedSess = m.revoked_sessions || [];
      const editableScopes = m.editable_scopes || [];
      const curScopeSet = new Set(m.scopes || []);

      html += `
        <div class="member-card">
          <div class="row">
            <div style="min-width:0;flex:1;">
              <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
                <b>${esc(m.display_name)}</b>
                <span class="badge">${esc(roleTag)}</span>
                ${wxBadge}
                ${schedBadge}
              </div>
              <div class="sub" style="margin-top:3px;">ID: ${esc(m.id)} · 忌口：${esc(m.dietary_notes || '无')} ｜ 过敏：${esc((m.allergies || []).join('、') || '无')}</div>
            </div>
            <div class="row" style="flex-shrink:0;">
              <button class="btn sm" onclick="openMemberForm('${esc(m.id)}')">✏️ 编辑</button>
              ${!isAdmin ? `<button class="btn danger sm" onclick="deleteMemberById('${esc(m.id)}')">移除</button>` : ''}
            </div>
          </div>

          <div class="row" style="justify-content:flex-start;">
            ${isAdmin ? `<button class="btn primary sm" onclick="openInviteModalById('${esc(m.id)}')">📱 扫码登录我的手机</button><span class="sub">或直接用主微信发 <code>/打开app</code>（无需新建成员）</span>` : ''}
            ${canInvitePWA ? `<button class="btn primary sm" onclick="openInviteModalById('${esc(m.id)}')">📱 邀请上手机(扫码/链接)</button>` : ''}
            ${m.role === 'co_admin' && m.weixin_bound ? `<button class="btn sm" onclick="openCoAdminLoginGuide('${esc(m.id)}')">📋 复制手机登录指引</button>` : ''}
            ${canBindWX && wxSupported && !m.weixin_bound ? `<button class="btn sm" onclick="startWeixinBindById('${esc(m.id)}')">💬 扫码绑定微信</button>` : ''}
            ${canBindWX && m.weixin_bound && !m.weixin_is_primary ? `<button class="btn sm danger" onclick="unbindWeixinById('${esc(m.id)}')">解绑微信</button>` : ''}
          </div>

          ${editableScopes.length ? `
          <div class="sub-panel">
            <div style="font-size:12px;font-weight:700;color:var(--fg);">🔑 权限管理（勾选后立即生效）</div>
            <div class="scope-checks" id="mscopes_${esc(m.id)}">
              ${editableScopes.map(sc => `
                <label>
                  <input type="checkbox" value="${esc(sc.key)}" ${curScopeSet.has(sc.key) ? 'checked' : ''} onchange="saveMemberScopes('${esc(m.id)}')" />
                  ${esc(sc.label)}
                </label>`).join('')}
            </div>
          </div>` : ''}

          ${(m.role !== 'profile_only' || activeSess.length > 0 || revokedSess.length > 0) ? `
          <div class="sub-panel">
            <div class="row">
              <span style="font-size:12px;font-weight:700;color:var(--fg);">📱 在用设备凭证（${activeSess.length} 台）</span>
              ${activeSess.length === 0 ? `<span class="sub" style="font-size:11px;">暂无活跃设备</span>` : ''}
            </div>
            ${activeSess.map(renderDeviceMiniHtml).join('')}
            ${revokedSess.length ? `
              <details class="revoked-fold">
                <summary>查看最近 ${revokedSess.length} 条已吊销历史凭证</summary>
                <div style="display:flex;flex-direction:column;gap:6px;margin-top:6px;">
                  ${revokedSess.map(renderDeviceMiniHtml).join('')}
                </div>
              </details>` : ''}
          </div>` : ''}
        </div>`;
    });

    if (orphanSessions.length) {
      const hasOrphanHelper = orphanSessions.some(s => s.role === 'helper');
      const hScopes = new Set(APP.cache.helperScopes || []);
      html += `
        <div class="sub-panel" style="margin-top:6px;">
          <div style="font-size:12px;font-weight:700;color:var(--warn-fg);">🧩 通用/历史在用凭证（如通过微信 /打开app 帮手 签发的临时会话）</div>
          ${hasOrphanHelper ? `
          <div style="margin:4px 0 6px;">
            <div class="sub" style="margin-bottom:4px;">🔑 临时帮手实时模块权限（勾选立即生效）：</div>
            <div class="scope-checks" id="legacyHelperScopes">
              <label><input type="checkbox" value="shopping" ${hScopes.has('shopping') ? 'checked' : ''} onchange="saveLegacyHelperScopes()" /> 超市买菜打勾</label>
              <label><input type="checkbox" value="menu" ${hScopes.has('menu') ? 'checked' : ''} onchange="saveLegacyHelperScopes()" /> 今日菜单只读</label>
              <label><input type="checkbox" value="study" ${hScopes.has('study') ? 'checked' : ''} onchange="saveLegacyHelperScopes()" /> 学习清单勾选</label>
            </div>
          </div>` : ''}
          ${orphanSessions.map(renderDeviceMiniHtml).join('')}
        </div>`;
    }

    html += `</div>
      <div class="card">
        <div class="card-head">
          <h3 class="card-title">📅 三餐排班默认模板</h3>
          <button class="btn sm" onclick="openScheduleModal()">✏️ 调整排班</button>
        </div>
        <pre class="mono" style="white-space:pre-wrap;margin:0;">${esc(sData.summary || '')}</pre>
      </div>`;
  } else {
    const oData = await api('/api/ops/overview');
    const rt = oData.ai_runtime || {};
    const isCloud = rt.mode === 'cloud_enhanced';
    const spend = Number(rt.monthly_usd != null ? rt.monthly_usd : (oData.usd_spend || 0));
    const budget = Number(rt.monthly_budget_usd || oData.usd_budget || 90);
    const pct = budget > 0 ? Math.min(100, (spend / budget) * 100) : 0;
    const barCls = pct >= 85 ? 'danger' : pct >= 65 ? 'warn' : '';

    html += `
      <div class="card">
        <div class="card-head">
          <h3 class="card-title">🤖 AI 引擎运行模式与月度预算</h3>
          <span class="badge ${isCloud ? 'solid' : 'warn'}">${esc(rt.mode_label || (isCloud ? '云端增强' : '纯本地离线'))}</span>
        </div>
        <div class="sub">
          开关状态：<code>allow_api=${rt.allow_api ? 'true' : 'false'}</code> ·
          <code>allow_remote_intent=${rt.allow_remote_intent ? 'true' : 'false'}</code> ·
          <code>template_weekly_menu=${rt.template_weekly_menu ? 'true' : 'false'}</code>
        </div>
        <div>
          <div class="row">
            <span class="sub">本月美元消耗（#私密 永不外发）</span>
            <b>$${spend.toFixed(4)} / $${budget.toFixed(2)}</b>
          </div>
          <div class="progress-wrap"><div class="progress-bar ${barCls}" style="width:${pct.toFixed(1)}%;"></div></div>
        </div>
        ${rt.budget_warning ? `<div class="warn-box">${esc(rt.budget_warning)}</div>` : ''}
      </div>

      <div class="card">
        <div class="card-head"><h3 class="card-title">📊 系统健康与后台任务</h3><span class="badge">${esc(oData.health && oData.health.status || 'ok')}</span></div>
        <div class="grid2">
          <div class="list-item"><div><div class="sub">数据库 SQLite</div><b>${oData.health && oData.health.db_ok ? '✅ 正常' : '⚠️ 异常'}</b></div></div>
          <div class="list-item"><div><div class="sub">后台任务队列</div><b>待办 ${oData.jobs?.pending || 0} · 死信 ${oData.jobs?.dead || 0}</b></div></div>
        </div>
      </div>`;

    const providers = rt.providers || [];
    if (providers.length) {
      html += `<div class="card"><div class="card-head"><h3 class="card-title">⚡ AI 路由节点状态</h3></div>`;
      providers.forEach(p => {
        const stLabel = !p.configured ? '⚪ 未启用' : (p.cooldown_remaining_s > 0 ? `⏳ 冷却 ${p.cooldown_remaining_s}s` : (p.status === 'healthy' ? '✅ 正常' : `⚠️ ${p.status}`));
        html += `<div class="list-item">
          <div><b>${esc(p.display_name)}</b> <span class="sub">(${esc(p.provider_id)})</span>
            <div class="sub">成功 ${p.success_count}/${p.total_calls} · 平均 ${p.avg_latency_ms}ms ${p.last_error ? '· 最近错误: ' + esc(p.last_error) : ''}</div>
          </div>
          <span class="badge">${stLabel}</span>
        </div>`;
      });
      html += `</div>`;
    }

    const wxAccs = oData.weixin_accounts || [];
    if (wxAccs.length) {
      html += `<div class="card"><div class="card-head"><h3 class="card-title">💬 微信多账号通道状态</h3><span class="badge">${wxAccs.length} 个账号</span></div>`;
      wxAccs.forEach(a => {
        html += `<div class="list-item">
          <div><b>${esc(a.member_id)}</b> ${a.is_primary ? '<span class="badge">主账号</span>' : '<span class="badge">成员扩展</span>'}
            <div class="sub">${esc(a.detail || ('绑定于 ' + (a.bound_at || '未知')))}</div>
          </div>
          <span class="badge ${a.state === 'ok' ? 'solid' : 'warn'}">${esc(a.state)}</span>
        </div>`;
      });
      html += `</div>`;
    }

    const dead = (oData.recent_jobs || []).filter(j => j.status === 'dead');
    if (dead.length) {
      html += `<div class="card"><div class="card-head"><h3 class="card-title">🚨 死信队列（支持一键重试）</h3></div>`;
      dead.forEach(j => {
        html += `<div class="list-item"><div><b>#${j.id} ${esc(j.job_type)}</b><div class="sub">${esc(j.last_error)}</div></div>
          <button class="btn primary sm" onclick="retryJob(${j.id})">重试</button></div>`;
      });
      html += `</div>`;
    }
  }
  document.getElementById('mainView').innerHTML = html;
}

function findCachedMember(memberId) {
  return (APP.cache.members || []).find(m => m.id === memberId) || null;
}

async function saveMemberScopes(memberId) {
  const st = APP.scopeSyncState[memberId] || (APP.scopeSyncState[memberId] = { busy: false, dirty: false });
  if (st.busy) {
    st.dirty = true;
    return;
  }
  st.busy = true;
  try {
    while (true) {
      st.dirty = false;
      const box = document.getElementById('mscopes_' + memberId);
      if (!box) break;
      const scopes = Array.from(box.querySelectorAll('input[type="checkbox"]:checked')).map(el => el.value);
      const res = await api(`/api/admin/members/${encodeURIComponent(memberId)}/scopes`, {
        method: 'POST',
        body: JSON.stringify({ scopes })
      });
      if (!st.dirty) {
        const confirmed = new Set(res.scopes || []);
        const curBox = document.getElementById('mscopes_' + memberId);
        if (curBox) {
          curBox.querySelectorAll('input[type="checkbox"]').forEach(el => {
            el.checked = confirmed.has(el.value);
          });
        }
        toast('已实时生效该成员权限');
        break;
      }
    }
  } catch (e) {
    toast(e.message);
    await renderAdmin();
  } finally {
    st.busy = false;
  }
}

async function saveLegacyHelperScopes() {
  const key = '__legacy_helper__';
  const st = APP.scopeSyncState[key] || (APP.scopeSyncState[key] = { busy: false, dirty: false });
  if (st.busy) {
    st.dirty = true;
    return;
  }
  st.busy = true;
  try {
    while (true) {
      st.dirty = false;
      const box = document.getElementById('legacyHelperScopes');
      if (!box) break;
      const scopes = Array.from(box.querySelectorAll('input[type="checkbox"]:checked')).map(el => el.value);
      const res = await api('/api/admin/helper/scopes', {
        method: 'POST',
        body: JSON.stringify({ scopes })
      });
      if (!st.dirty) {
        APP.cache.helperScopes = res.scopes || [];
        const confirmed = new Set(APP.cache.helperScopes);
        const curBox = document.getElementById('legacyHelperScopes');
        if (curBox) {
          curBox.querySelectorAll('input[type="checkbox"]').forEach(el => {
            el.checked = confirmed.has(el.value);
          });
        }
        toast('已实时更新临时帮手权限');
        break;
      }
    }
  } catch (e) {
    toast(e.message);
    await renderAdmin();
  } finally {
    st.busy = false;
  }
}

function openCoAdminLoginGuide(memberId) {
  const m = findCachedMember(memberId);
  const name = m ? m.display_name : memberId;
  const appUrl = APP.cache.publicAppUrl || (location.origin + '/app');
  const guideText = `【家庭助手手机端登录步骤】\n1. 用你自己绑定的微信给机器人发送：/打开app\n2. 复制收到的链接，粘贴到手机浏览器（苹果用 Safari / 安卓用 Chrome）打开，再点击「确认在此设备登录」（不要先在微信内点登录再跳转）\n3. 登录后点浏览器菜单「添加到主屏幕」，以后直接点桌面图标即可秒开（常驻首页：${appUrl}）。`;
  openModal(`
    <h3 class="card-title">📋 【${esc(name)}】手机端登录指引</h3>
    <div class="info-box">
      因该成员已绑定独立微信并拥有私密记录隔离保护，系统禁止管理员代签二维码，请由对方本人按以下 3 步登录：
    </div>
    <textarea class="input" rows="6" readonly onclick="this.select()">${esc(guideText)}</textarea>
    <div class="row">
      <button class="btn primary" style="flex:1;" onclick="copyText(document.querySelector('#modalCard textarea').value,'已复制指引话术，可发给家人')">📋 一键复制发给家人</button>
      <button class="btn" onclick="closeModal()">关闭</button>
    </div>`);
}

const SCHEDULE_SLOT_MAP = {
  '工作日早餐': { days: ['mon', 'tue', 'wed', 'thu', 'fri'], meal: 'breakfast' },
  '工作日午餐': { days: ['mon', 'tue', 'wed', 'thu', 'fri'], meal: 'lunch' },
  '工作日晚餐': { days: ['mon', 'tue', 'wed', 'thu', 'fri'], meal: 'dinner' },
  '周末早餐': { days: ['sat', 'sun'], meal: 'breakfast' },
  '周末午餐': { days: ['sat', 'sun'], meal: 'lunch' },
  '周末晚餐': { days: ['sat', 'sun'], meal: 'dinner' },
  '每天晚餐': { days: ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'], meal: 'dinner' }
};

function openScheduleModal() {
  const members = APP.cache.members || [];
  openModal(`
    <h3 class="card-title">📅 快速调整默认排班</h3>
    <div class="sub">选择餐次时段并勾选默认在家用餐的成员，保存后立即更新排班模板。</div>
    <div>
      <label class="field-label">调整时段</label>
      <select id="scSlot" onchange="syncScheduleCheckboxes()">
        <option value="工作日早餐">工作日早餐（周一至周五）</option>
        <option value="工作日午餐">工作日午餐（周一至周五）</option>
        <option value="工作日晚餐" selected>工作日晚餐（周一至周五）</option>
        <option value="周末早餐">周末早餐（周六日）</option>
        <option value="周末午餐">周末午餐（周六日）</option>
        <option value="周末晚餐">周末晚餐（周六日）</option>
        <option value="每天晚餐">每天晚餐（全周）</option>
      </select>
    </div>
    <div id="scDiffWarn" class="warn-box" style="display:none;font-size:12px;"></div>
    <div>
      <label class="field-label">默认用餐成员（都不选表示该时段不做饭）</label>
      <div class="scope-checks" id="scDiners">
        ${members.map(m => `<label><input type="checkbox" value="${esc(m.id)}" /> ${esc(m.display_name)}</label>`).join('')}
      </div>
    </div>
    <div class="row">
      <button class="btn" onclick="closeModal()">取消</button>
      <button class="btn primary" onclick="submitScheduleUpdate()">保存排班</button>
    </div>`);
  syncScheduleCheckboxes();
}

function syncScheduleCheckboxes() {
  const slotKey = document.getElementById('scSlot')?.value || '工作日晚餐';
  const spec = SCHEDULE_SLOT_MAP[slotKey];
  const tpl = APP.cache.scheduleTemplate || {};
  const warnEl = document.getElementById('scDiffWarn');
  if (!spec) return;
  const sets = spec.days.map(d => {
    const s = (tpl[d] || {})[spec.meal] || {};
    return s.enabled ? new Set(s.diners || []) : new Set();
  });
  const firstSig = sets.length ? Array.from(sets[0]).sort().join(',') : '';
  const differs = sets.some(st => Array.from(st).sort().join(',') !== firstSig);
  const selected = new Set();
  if (sets.length) {
    sets[0].forEach(id => {
      if (sets.every(st => st.has(id))) selected.add(id);
    });
  }
  document.querySelectorAll('#scDiners input[type="checkbox"]').forEach(el => {
    el.checked = selected.has(el.value);
  });
  if (warnEl) {
    if (differs) {
      warnEl.style.display = 'block';
      warnEl.textContent = '⚠️ 提示：该时段内不同日期的原有排班不完全一致，点击「保存排班」后将按本次勾选统一更新该时段所有日期。';
    } else {
      warnEl.style.display = 'none';
      warnEl.textContent = '';
    }
  }
}

async function submitScheduleUpdate() {
  const slot = document.getElementById('scSlot')?.value || '';
  const checked = Array.from(document.querySelectorAll('#scDiners input[type="checkbox"]:checked')).map(el => el.value);
  const diners = checked.length ? checked.join(',') : '不做';
  try {
    const r = await api('/api/admin/schedule', { method: 'POST', body: JSON.stringify({ selector: slot, diners }) });
    closeModal();
    toast(r.message ? String(r.message).split('\\n')[0].slice(0, 60) : '排班已更新');
    await renderAdmin();
  } catch (e) { toast(e.message); }
}

function openMemberForm(editId = '') {
  const existing = findCachedMember(editId);
  const isAdmin = existing && existing.role === 'admin';
  const defaultJoinSched = existing ? Boolean(existing.in_default_schedule) : true;
  openModal(`
    <h3 class="card-title">${existing ? '✏️ 编辑成员：' + esc(existing.display_name) : '➕ 添加新家庭成员'}</h3>
    ${!existing ? `<div class="info-box" style="font-size:12px;">💡 <b>防呆提示：</b>主管理员本人的手机<b>无需新建成员</b>，直接在「主管理员」卡片点「📱 扫码登录我的手机」或主微信发 <code>/打开app</code> 即可同步登录。</div>` : ''}
    <div>
      <label class="field-label">姓名 / 称呼（如：妻子、奶奶、张阿姨）</label>
      <input id="mfName" class="input" value="${esc(existing ? existing.display_name : '')}" placeholder="输入中文称呼" />
    </div>
    ${existing ? `<input type="hidden" id="mfId" value="${esc(existing.id)}" />` : `
    <div>
      <label class="field-label">系统角色（决定权限与手机界面）</label>
      <select id="mfRole" onchange="onNewRoleChange()">
        <option value="co_admin">共同管理 (co_admin · 共享厨房学习 + 个人私密隔离)</option>
        <option value="elder">长辈做饭端 (elder · 大字步骤图轮播)</option>
        <option value="helper">帮手/保姆 (helper · 限时买菜打勾与受限权限)</option>
        <option value="profile_only">仅排班与忌口档案 (如小朋友)</option>
      </select>
    </div>`}
    ${existing && !isAdmin ? `
    <div>
      <label class="field-label">系统角色</label>
      <select id="mfRole">
        <option value="co_admin" ${existing.role==='co_admin'?'selected':''}>共同管理 (co_admin)</option>
        <option value="elder" ${existing.role==='elder'?'selected':''}>长辈做饭端 (elder)</option>
        <option value="helper" ${existing.role==='helper'?'selected':''}>帮手/保姆 (helper)</option>
        <option value="member" ${existing.role==='member'?'selected':''}>普通家庭成员 (member)</option>
        <option value="profile_only" ${existing.role==='profile_only'?'selected':''}>仅排班档案 (profile_only)</option>
      </select>
    </div>` : ''}
    <div class="grid2">
      <div>
        <label class="field-label">年龄段（用于免辣/软烂食安）</label>
        <select id="mfAge">
          <option value="adult" ${(!existing || existing.age_group==='adult')?'selected':''}>成年人</option>
          <option value="elder" ${(existing && existing.age_group==='elder')?'selected':''}>长辈/老人</option>
          <option value="child" ${(existing && existing.age_group==='child')?'selected':''}>儿童/宝宝</option>
        </select>
      </div>
      <div>
        <label class="field-label">儿童年龄（选填）</label>
        <input id="mfChildAge" class="input" type="number" min="1" max="17" value="${existing && existing.child_age_years ? existing.child_age_years : ''}" placeholder="如：4" />
      </div>
    </div>
    <div>
      <label class="field-label">过敏原（用逗号分隔，如：花生,海鲜）</label>
      <input id="mfAllergies" class="input" value="${esc(existing ? (existing.allergies || []).join('，') : '')}" placeholder="没有可留空" />
    </div>
    <div>
      <label class="field-label">饮食忌口备注（如：不吃辣、少油软烂）</label>
      <input id="mfNotes" class="input" value="${esc(existing ? (existing.dietary_notes || '') : '')}" placeholder="没有可留空" />
    </div>
    <label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer;">
      <input type="checkbox" id="mfJoinSched" ${defaultJoinSched ? 'checked' : ''} />
      <span>加入家庭三餐默认排班（勾选后支持微信语音说“明晚我不吃”请假）</span>
    </label>
    <div class="row">
      <button class="btn" onclick="closeModal()">取消</button>
      <button class="btn primary" onclick="saveMemberForm()">保存成员</button>
    </div>`);
}

function onNewRoleChange() {
  const role = document.getElementById('mfRole')?.value || '';
  const chk = document.getElementById('mfJoinSched');
  if (chk) chk.checked = (role !== 'helper');
  const ageSel = document.getElementById('mfAge');
  if (ageSel && role === 'elder') ageSel.value = 'elder';
}

async function saveMemberForm() {
  const idEl = document.getElementById('mfId');
  const roleEl = document.getElementById('mfRole');
  const name = document.getElementById('mfName').value.trim();
  if (!name) return toast('请输入成员姓名');
  const algRaw = document.getElementById('mfAllergies').value.trim();
  const allergies = algRaw ? algRaw.split(/[,，、;；\\s]+/).map(x => x.trim()).filter(Boolean) : [];
  const cAgeRaw = document.getElementById('mfChildAge').value.trim();
  const joinSched = Boolean(document.getElementById('mfJoinSched')?.checked);
  const existing = idEl ? findCachedMember(idEl.value) : null;
  const payload = {
    id: idEl ? idEl.value : '',
    display_name: name,
    age_group: document.getElementById('mfAge').value,
    dietary_notes: document.getElementById('mfNotes').value.trim(),
    allergies,
    child_age_years: cAgeRaw ? Number(cAgeRaw) : null,
  };
  // 编辑已有成员时，仅当排班勾选状态实际发生变化才提交 join_default_schedule，避免改名等普通编辑误触排班
  if (!existing || joinSched !== Boolean(existing.in_default_schedule)) {
    payload.join_default_schedule = joinSched;
  }
  if (roleEl) payload.role = roleEl.value;
  try {
    await api('/api/admin/members', { method: 'POST', body: JSON.stringify(payload) });
    closeModal();
    toast('成员档案已保存');
    await renderAdmin();
  } catch (e) { toast(e.message); }
}

function deleteMemberById(memberId) {
  const m = findCachedMember(memberId);
  deleteMember(memberId, m ? m.display_name : memberId);
}

async function deleteMember(memberId, name) {
  openModal(`
    <h3 class="card-title">⚠️ 确认移除成员【${esc(name)}】？</h3>
    <div class="sub">移除后将同时吊销该成员全部已授权手机设备并解绑其微信扩展通道。</div>
    <div class="row">
      <button class="btn" onclick="closeModal()">取消</button>
      <button class="btn danger" onclick="confirmDeleteMember('${esc(memberId)}')">确认移除</button>
    </div>`);
}

async function confirmDeleteMember(memberId) {
  try {
    await api(`/api/admin/members/${encodeURIComponent(memberId)}`, { method: 'DELETE' });
    closeModal();
    toast('已移除成员并吊销其设备');
    await renderAdmin();
  } catch (e) { toast(e.message); }
}

function openInviteModalById(memberId) {
  const m = findCachedMember(memberId);
  if (!m) return;
  openInviteModal(m.id, m.display_name, m.role);
}

function openInviteModal(memberId, memberName, role) {
  const isHelper = role === 'helper';
  const isAdmin = role === 'admin';
  openModal(`
    <h3 class="card-title">${isAdmin ? '📱 扫码登录我的手机（主管理员）' : '📱 为【' + esc(memberName) + '】生成手机入口'}</h3>
    <div class="sub">角色：<b>${esc(ROLE_LABELS[role] || role)}</b>。生成后用手机浏览器扫码，或复制链接到 Safari/Chrome 打开登录。</div>
    <div>
      <label class="field-label">设备归属备注（登录时会自动叠加真实机型）</label>
      <input id="invLabel" class="input" value="${esc(isAdmin ? memberName + '的手机' : memberName)}" />
    </div>
    ${isHelper ? `
    <div>
      <label class="field-label">帮手会话有效期</label>
      <select id="invDays"><option value="7">7 天（推荐）</option><option value="30">30 天</option><option value="1">1 天临时</option></select>
    </div>` : ''}
    <div class="row">
      <button class="btn" onclick="closeModal()">取消</button>
      <button class="btn primary" id="invGenBtn" onclick="doIssueInvite('${esc(memberId)}','${esc(role)}')">生成离线二维码与链接</button>
    </div>`);
}

async function doIssueInvite(memberId, role) {
  const m = findCachedMember(memberId);
  const memberName = m ? m.display_name : memberId;
  const label = (document.getElementById('invLabel')?.value || memberName).trim();
  const days = Number(document.getElementById('invDays')?.value || 0);
  const btn = document.getElementById('invGenBtn');
  if (btn) { btn.disabled = true; btn.textContent = '生成中…'; }
  try {
    const r = await api('/api/admin/tickets', {
      method: 'POST',
      body: JSON.stringify({ member_id: memberId, role, device_label: label, session_ttl_days: days })
    });
    const fullUrl = r.url || (location.origin + r.path);
    let left = 60;
    openModal(`
      <h3 class="card-title">✅ 【${esc(memberName)}】一次性登录入口</h3>
      <div class="warn-box" style="font-size:12px;">
        <b>📲 正确登录姿势（防误烧 & 方便加桌面 App）：</b><br>
        1. 用微信扫下方二维码打开确认页后，<b>先不要点微信里的登录按钮</b>，直接点右上角 <code>···</code> → <b>「在默认浏览器打开」</b>（Safari / Chrome）再点确认登录！<br>
        2. 也可点下方「复制链接」直接粘贴到手机浏览器打开；复制和跳转均<b>不会消耗</b>链接。<br>
        3. 登录成功后点浏览器「添加到主屏幕」，以后直接点桌面图标秒开。
      </div>
      ${r.qr_data_url ? `<img class="qr-img" src="${r.qr_data_url}" alt="离线扫码登录二维码" />` : ''}
      <div style="text-align:center;font-weight:800;color:var(--primary);" id="qrCountdown">⏱ 剩余有效时间：60 秒</div>
      <input class="input mono" readonly value="${esc(fullUrl)}" onclick="this.select()" />
      <div class="row">
        <button class="btn primary" style="flex:1;" onclick="copyText('${esc(fullUrl)}','已复制一次性登录链接')">📋 一键复制转发链接</button>
        <button class="btn" onclick="closeModal()">完成</button>
      </div>`);
    const timer = setInterval(() => {
      left -= 1;
      const el = document.getElementById('qrCountdown');
      if (!el) { clearInterval(timer); return; }
      if (left <= 0) {
        el.textContent = '⚠️ 链接已过期，请关闭后重新生成';
        el.style.color = '#C92A2A';
        clearInterval(timer);
      } else {
        el.textContent = `⏱ 剩余有效时间：${left} 秒`;
      }
    }, 1000);
    APP.modalTimers.push(timer);
  } catch (e) {
    toast(e.message);
    if (btn) { btn.disabled = false; btn.textContent = '生成离线二维码与链接'; }
  }
}

function startWeixinBindById(memberId) {
  const m = findCachedMember(memberId);
  startWeixinBind(memberId, m ? m.display_name : memberId);
}

async function startWeixinBind(memberId, memberName) {
  openModal(`<h3 class="card-title">💬 正在获取【${esc(memberName)}】的微信绑定二维码…</h3><div class="sub">请稍候，正在连接微信服务器。注意：请使用【该成员本人】的微信号扫码，切勿拿主管理员微信号重复扫码。</div>`);
  try {
    const r = await api('/api/admin/weixin/bind/start', { method: 'POST', body: JSON.stringify({ member_id: memberId }) });
    renderWeixinBindModal(r);
    const timer = setInterval(async () => {
      try {
        const st = await api(`/api/admin/weixin/bind/${encodeURIComponent(r.bind_id)}`);
        renderWeixinBindModal(st);
        if (st.status === 'confirmed' || st.status === 'expired' || st.status === 'error') {
          clearInterval(timer);
          if (st.status === 'confirmed') await renderAdmin();
        }
      } catch (err) { clearInterval(timer); }
    }, 1500);
    APP.modalTimers.push(timer);
  } catch (e) {
    openModal(`<h3 class="card-title">⚠️ 获取微信二维码失败</h3><div class="warn-box">${esc(e.message)}</div><button class="btn" onclick="closeModal()">关闭</button>`);
  }
}

function renderWeixinBindModal(st) {
  const card = document.getElementById('modalCard');
  if (!card) return;
  const isDone = st.status === 'confirmed';
  const needCode = st.status === 'need_verifycode';
  card.innerHTML = `
    <h3 class="card-title">💬 为【${esc(st.member_name)}】绑定专属微信机器人</h3>
    <div class="${isDone ? 'info-box' : (st.status === 'error' || st.status === 'expired' ? 'warn-box' : 'sub')}">
      ${esc(st.message)}
    </div>
    ${st.qr_data_url ? `<img class="qr-img" src="${st.qr_data_url}" alt="微信扫码绑定二维码" />` : ''}
    ${needCode ? `
      <div class="row">
        <input id="wxVCode" class="input" placeholder="输入手机微信上显示的数字" style="flex:1;" />
        <button class="btn primary" onclick="submitWeixinVCode('${esc(st.bind_id)}')">提交验证码</button>
      </div>` : ''}
    <div class="row">
      <span class="sub">${st.remaining_seconds > 0 && !isDone ? '剩余 ' + st.remaining_seconds + ' 秒' : ''}</span>
      <button class="btn ${isDone ? 'primary' : ''}" onclick="closeModal()">${isDone ? '完成' : '关闭'}</button>
    </div>`;
}

async function submitWeixinVCode(bindId) {
  const code = (document.getElementById('wxVCode')?.value || '').trim();
  if (!code) return toast('请输入验证码数字');
  try {
    await api(`/api/admin/weixin/bind/${encodeURIComponent(bindId)}/verify`, { method: 'POST', body: JSON.stringify({ code }) });
    toast('验证码已提交，等待确认…');
  } catch (e) { toast(e.message); }
}

function unbindWeixinById(memberId) {
  const m = findCachedMember(memberId);
  unbindWeixin(memberId, m ? m.display_name : memberId);
}

async function unbindWeixin(memberId, name) {
  openModal(`
    <h3 class="card-title">解除【${esc(name)}】的微信绑定？</h3>
    <div class="sub">解除后将立即停止该成员的独立微信通道轮询，成员档案和历史记录会保留。</div>
    <div class="row">
      <button class="btn" onclick="closeModal()">取消</button>
      <button class="btn danger" onclick="confirmUnbindWeixin('${esc(memberId)}')">确认解绑</button>
    </div>`);
}

async function confirmUnbindWeixin(memberId) {
  try {
    await api(`/api/admin/weixin/${encodeURIComponent(memberId)}/unbind`, { method: 'POST', body: '{}' });
    closeModal();
    toast('已解除该成员微信绑定');
    await renderAdmin();
  } catch (e) { toast(e.message); }
}

function openRenameModalById(deviceId) {
  const s = (APP.cache.sessionsById || {})[deviceId];
  openRenameModal(deviceId, s ? (s.device_label || '') : '');
}

function openRenameModal(deviceId, oldLabel) {
  openModal(`
    <h3 class="card-title">✏️ 修改设备备注名</h3>
    <input id="renDevInput" class="input" value="${esc(oldLabel)}" placeholder="如：Mac mini 书房 / 妈妈的手机" />
    <div class="row">
      <button class="btn" onclick="closeModal()">取消</button>
      <button class="btn primary" onclick="submitRenameDev('${esc(deviceId)}')">保存</button>
    </div>`);
}

async function submitRenameDev(deviceId) {
  const label = (document.getElementById('renDevInput')?.value || '').trim();
  if (!label) return toast('设备名不能为空');
  try {
    await api(`/api/admin/devices/${encodeURIComponent(deviceId)}/rename`, { method: 'POST', body: JSON.stringify({ device_label: label }) });
    closeModal();
    toast('设备名称已更新');
    await renderAdmin();
  } catch (e) { toast(e.message); }
}

async function revokeDev(sid) {
  try {
    await api(`/api/admin/devices/${encodeURIComponent(sid)}/revoke`, { method: 'POST', body: '{}' });
    toast('设备会话已秒级吊销');
    await renderAdmin();
  } catch (e) { toast(e.message); }
}

async function retryJob(id) {
  try {
    await api(`/api/ops/jobs/${id}/retry`, { method: 'POST', body: '{}' });
    toast('已重新入队');
    await renderAdmin();
  } catch (e) { toast(e.message); }
}

/* ==================== 帮手专属隔离视图（不再误渲染无权子 Tab） ==================== */
async function renderHelperShopping() {
  const data = await api('/api/kitchen/shopping');
  document.getElementById('mainView').innerHTML = renderShoppingCardHtml(data, 'renderHelperShopping');
}

async function renderHelperMenu() {
  const data = await api('/api/elder/menu');
  const meals = data.meals || [];
  let html = `<div class="card"><div class="card-head"><h3 class="card-title">🍲 今日已定稿菜单（只读）</h3><span class="badge">${meals.length} 餐</span></div>`;
  if (!meals.length) html += `<div class="sub">今日暂无已定稿发布的菜单。</div>`;
  meals.forEach(m => {
    html += `<div class="list-item"><div><b>${esc(m.weekday_cn)} ${esc(m.meal_cn)}</b><div style="margin-top:3px;">${esc((m.dishes || []).map(d => d.name).join(' + '))}</div></div></div>`;
  });
  html += `</div>`;
  document.getElementById('mainView').innerHTML = html;
}

/* ==================== 老人端：做法步骤图片轮播优先 C 位 ==================== */
function stopElderAuto() {
  if (APP.elderAutoTimer) { clearInterval(APP.elderAutoTimer); APP.elderAutoTimer = null; }
  if (window.speechSynthesis) window.speechSynthesis.cancel();
}

function speakStep(text) {
  if (!window.speechSynthesis) return;
  window.speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(text);
  u.lang = 'zh-CN'; u.rate = 0.85;
  window.speechSynthesis.speak(u);
}

async function renderElderView() {
  const data = await api('/api/elder/menu');
  APP.elderMeals = data.meals || [];
  if (!APP.elderMeals.length) {
    document.getElementById('mainView').innerHTML = `<div class="card" style="font-size:24px;text-align:center;padding:30px;">🍲 本周菜单尚未定稿发布，家人定稿后会自动显示。</div>`;
    return;
  }
  if (APP.elderMealIdx >= APP.elderMeals.length) APP.elderMealIdx = 0;
  drawElderCurrent();
}

function drawElderCurrent() {
  const meal = APP.elderMeals[APP.elderMealIdx];
  const dishes = meal.dishes || [];
  if (APP.elderDishIdx >= dishes.length) APP.elderDishIdx = 0;
  const dish = dishes[APP.elderDishIdx] || { name: '家常菜', steps_media: [], ingredients: [] };
  const steps = dish.steps_media || [];
  if (APP.elderStepIdx >= steps.length) APP.elderStepIdx = 0;
  const curStep = steps[APP.elderStepIdx] || { step_index: 1, step_title: '按家常做法烹制', url: '' };
  const ings = (dish.ingredients || []).map(i => `${i.name}${i.quantity}${i.unit}`).join('、');

  const dishTabs = dishes.map((d, idx) =>
    `<button class="pill ${idx === APP.elderDishIdx ? 'active' : ''}" style="font-size:18px;padding:10px 16px;" onclick="selectElderDish(${idx})">${idx + 1}. ${esc(d.name)}</button>`
  ).join('');

  const autoRunning = Boolean(APP.elderAutoTimer);
  document.getElementById('mainView').innerHTML = `
    <div class="card" style="border:3px solid var(--primary);">
      <div class="row">
        <div style="font-size:26px;font-weight:900;color:var(--primary);">${esc(meal.weekday_cn)} · ${esc(meal.meal_cn)}</div>
        <div class="row">
          <button class="btn" onclick="stepElderMeal(-1)">⬅️ 上一顿</button>
          <button class="btn primary" onclick="stepElderMeal(1)">下一顿 ➡️</button>
        </div>
      </div>
      <div class="pill-bar">${dishTabs}</div>
      ${curStep.url ? `<img class="elder-step-img" src="${esc(curStep.url)}" alt="第${curStep.step_index}步" />` : ''}
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <span class="badge" style="font-size:16px;padding:6px 12px;">第 ${curStep.step_index} / ${Math.max(1, steps.length)} 步</span>
        <span class="sub" style="font-size:14px;">${curStep.source === 'ai_generated' ? '高清步骤图' : curStep.source === 'user_photo' ? '家里实拍图' : '清晰大字步骤卡'}</span>
      </div>
      <div class="elder-step-title">${esc(curStep.step_title)}</div>
      <div class="row" style="gap:10px;">
        <button class="elder-big-btn" onclick="stepElderStep(-1)">⬅️ 上一步</button>
        <button class="elder-big-btn primary" onclick="stepElderStep(1)">下一步 ➡️</button>
      </div>
      <div class="row" style="gap:10px;">
        <button class="elder-big-btn ${autoRunning ? 'playing' : 'primary'}" onclick="toggleElderAuto()">${autoRunning ? '⏹ 停止轮播' : '▶️ 自动轮播做法'}</button>
        <button class="elder-big-btn" onclick="speakStep('${esc(dish.name)}，第${curStep.step_index}步：${esc(curStep.step_title)}')">🔊 听这一步</button>
      </div>
      ${ings ? `<div style="font-size:20px;line-height:1.5;"><b>🥗 备料：</b>${esc(ings)}</div>` : ''}
      ${meal.elder_kid_tip ? `<div class="warn-box" style="font-size:20px;">👵👶 ${esc(meal.elder_kid_tip)}</div>` : ''}
    </div>`;
}

function selectElderDish(idx) { stopElderAuto(); APP.elderDishIdx = idx; APP.elderStepIdx = 0; drawElderCurrent(); }
function stepElderMeal(delta) {
  stopElderAuto();
  APP.elderMealIdx = (APP.elderMealIdx + delta + APP.elderMeals.length) % APP.elderMeals.length;
  APP.elderDishIdx = 0; APP.elderStepIdx = 0; drawElderCurrent();
}
function stepElderStep(delta) {
  const dish = (APP.elderMeals[APP.elderMealIdx]?.dishes || [])[APP.elderDishIdx];
  const n = (dish?.steps_media || []).length || 1;
  APP.elderStepIdx = (APP.elderStepIdx + delta + n) % n;
  drawElderCurrent();
}
function toggleElderAuto() {
  if (APP.elderAutoTimer) { stopElderAuto(); drawElderCurrent(); return; }
  const playNow = () => {
    const dish = (APP.elderMeals[APP.elderMealIdx]?.dishes || [])[APP.elderDishIdx];
    const step = (dish?.steps_media || [])[APP.elderStepIdx];
    if (dish && step) speakStep(`${dish.name}，第${step.step_index}步，${step.step_title}`);
  };
  playNow();
  APP.elderAutoTimer = setInterval(() => {
    stepElderStep(1);
    playNow();
  }, 5000);
  drawElderCurrent();
}

async function boot() {
  try {
    APP.me = await api('/api/me');
    const roleNames = { admin: '管理员', co_admin: '共同管理', member: '家庭成员', elder: '极简大字做饭', helper: '帮手(限时)' };
    document.getElementById('avatar').textContent = (APP.me.display_name || '家').slice(0, 1);
    document.getElementById('topTitle').textContent = `${APP.me.household_name || '幸福小家'} · ${APP.me.display_name || APP.me.member_id}`;
    document.getElementById('topSub').textContent = APP.me.is_internal ? '内网直连 · 会话已验证' : 'HTTPS 加密会话已验证';
    document.getElementById('roleBadge').textContent = roleNames[APP.me.role] || APP.me.role;
    const gBtn = document.getElementById('pwaGuideBtn');
    if (gBtn) gBtn.style.display = isStandaloneMode() ? 'none' : 'inline-block';
    setupNav();
    await renderView();
  } catch (e) {
    if (e.message !== 'UNAUTHORIZED') renderRevoked(e.message);
  }
}
boot();
</script>
</body>
</html>
"""
