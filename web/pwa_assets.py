"""V3.1 纯离线自包含 4 角色家庭 PWA 前端资产（零外部 CDN 依赖）。

完整对齐 V3.1 架构与真人实测优化体验：
- admin：总览(含微信草稿协同)/菜与购(超市左侧居中 CSS 复选框+按天分组周菜单+一键生成+换菜+定稿+库存)/账本/学习/家庭监控(通用成员增删+双端离线二维码扫码入驻+微信网页扫码绑定+设备机型识别/当前设备保护/改名/一键吊销+AI双轨与预算监控大盘)
- co_admin：总览/菜与购/我的账本/学习（无管理监控，账本行级隔离）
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
            "icons": [],
        },
        ensure_ascii=False,
    )


PWA_SW_JS = """const CACHE_NAME = 'fhub-pwa-v31-r2';
const SHELL_URLS = ['/app', '/app/manifest.json'];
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
    <span class="badge" id="roleBadge">加载中</span>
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
  adminSub: 'family',
  elderMealIdx: 0,
  elderDishIdx: 0,
  elderStepIdx: 0,
  elderAutoTimer: null,
  elderMeals: [],
  modalTimers: [],
  cache: {}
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
  document.getElementById('roleBadge').textContent = '已失效 401';
  document.getElementById('mainView').innerHTML = `
    <div class="revoked-box">
      <div style="font-size:44px;margin-bottom:10px;">🔒</div>
      <h2 style="margin:0 0 8px;">会话已失效或被管理员吊销</h2>
      <p style="margin:0;font-size:14px;line-height:1.6;">${esc(msg)}</p>
      <p style="margin:12px 0 0;font-size:13px;color:#555;">请让家庭管理员重新生成扫码入口，或自己在微信发送 <code>/打开app</code> 获取新链接。</p>
    </div>`;
}

function setupNav() {
  const me = APP.me;
  const nav = document.getElementById('bottomNav');
  if (!me || me.role === 'elder') {
    nav.style.display = 'none';
    return;
  }
  let tabs = [];
  if (me.role === 'admin') {
    tabs = [
      ['home', '🏠', '总览'],
      ['kitchen', '🛒', '菜与购'],
      ['ledger', '💰', '账本'],
      ['study', '📚', '学习'],
      ['admin', '⚙️', '家庭监控']
    ];
  } else if (me.role === 'co_admin') {
    tabs = [
      ['home', '🏠', '总览'],
      ['kitchen', '🛒', '菜与购'],
      ['ledger', '💰', '我的账本'],
      ['study', '📚', '学习']
    ];
  } else {
    const sc = new Set(me.scopes || []);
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
  const [draftsData, shopData, studyData] = await Promise.all([
    api('/api/drafts'),
    api('/api/kitchen/shopping'),
    api('/api/study')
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

/* ==================== 账本 ==================== */
async function renderLedger() {
  const data = await api('/api/ledger?view=' + encodeURIComponent(APP.ledgerSub));
  let html = `
    <div class="pill-bar">
      <button class="pill ${APP.ledgerSub === 'mine' ? 'active' : ''}" onclick="APP.ledgerSub='mine';renderLedger()">🔒 我的账本（含私账）</button>
      <button class="pill ${APP.ledgerSub === 'shared' ? 'active' : ''}" onclick="APP.ledgerSub='shared';renderLedger()">🏠 家庭公共账</button>
    </div>
    <div class="card">
      <div class="card-head"><h3 class="card-title">➕ 快速记一笔</h3></div>
      <div class="grid2">
        <input id="lAmt" class="input" type="number" step="0.01" placeholder="金额(元)" />
        <select id="lCat">
          <option value="买菜">买菜</option><option value="外食">外食</option>
          <option value="交通">交通</option><option value="购物">购物</option>
          <option value="教育">教育</option><option value="居家">居家</option><option value="医疗">医疗</option>
        </select>
      </div>
      <div class="grid2">
        <input id="lNote" class="input" placeholder="备注说明" />
        <select id="lVis"><option value="private">🔒 仅自己可见(私账)</option><option value="shared">🏠 家庭公共可见</option></select>
      </div>
      <button class="btn primary" onclick="addLedger()">记账</button>
    </div>
    <div class="card"><div class="card-head"><h3 class="card-title">${APP.ledgerSub === 'shared' ? '🏠 家庭公共流水' : '🔒 我的流水明细'}</h3><span class="badge">${(data.entries || []).length} 笔</span></div>`;
  (data.entries || []).forEach(e => {
    const yuan = e.amount_cents != null ? (e.amount_cents / 100).toFixed(2) + ' 元' : '日记';
    html += `<div class="list-item">
      <div><b>${esc(e.category)}</b> · ${esc(e.evidence || '')}<div class="sub">${esc(e.day)} · ${esc(e.actor_name || e.member_id)} · ${e.visibility === 'shared' ? '🏠 公共' : '🔒 私密'}</div></div>
      <div style="font-weight:800;color:var(--primary);">${esc(yuan)}</div>
    </div>`;
  });
  html += `</div>`;
  document.getElementById('mainView').innerHTML = html;
}

async function addLedger() {
  const amount = Number(document.getElementById('lAmt').value);
  const category = document.getElementById('lCat').value;
  const text = document.getElementById('lNote').value.trim() || category;
  const visibility = document.getElementById('lVis').value;
  if (!amount || amount <= 0) return toast('请输入有效金额');
  try {
    await api('/api/ledger', { method: 'POST', body: JSON.stringify({ amount, category, text, visibility }) });
    toast('已记账');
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

/* ==================== 管理员端：通用多角色成员 + 双端扫码入驻 + 设备管理 + 监控大盘 ==================== */
async function renderAdmin() {
  let html = `
    <div class="pill-bar">
      <button class="pill ${APP.adminSub === 'family' ? 'active' : ''}" onclick="APP.adminSub='family';renderAdmin()">👨‍👩‍👧‍👦 成员与开通入口</button>
      <button class="pill ${APP.adminSub === 'security' ? 'active' : ''}" onclick="APP.adminSub='security';renderAdmin()">🛡️ 设备管理与帮手权限</button>
      <button class="pill ${APP.adminSub === 'ops' ? 'active' : ''}" onclick="APP.adminSub='ops';renderAdmin()">📊 内网监控大盘</button>
    </div>`;

  if (APP.adminSub === 'family') {
    const [mData, sData] = await Promise.all([api('/api/admin/members'), api('/api/admin/schedule')]);
    const members = mData.members || [];
    const wxSupported = Boolean(mData.weixin_qr_supported);
    APP.cache.members = members;

    html += `
      <div class="card">
        <div class="card-head">
          <div>
            <h3 class="card-title">👨‍👩‍👧‍👦 家庭成员与双端扫码开通</h3>
            <div class="sub">添加任意角色成员后，直接点对应按钮扫码即可开通手机端或微信机器人，无需翻手册。</div>
          </div>
          <button class="btn primary sm" onclick="openMemberForm()">➕ 添加成员</button>
        </div>`;

    members.forEach(m => {
      const roleTag = ROLE_LABELS[m.role] || m.role;
      const canInvitePWA = (m.role === 'elder' || m.role === 'helper' || (m.role === 'co_admin' && !m.weixin_bound));
      const canBindWX = (m.role === 'co_admin' || m.role === 'member') && m.age_group !== 'child';
      const wxBadge = m.weixin_bound
        ? `<span class="badge">${m.weixin_state === 'ok' ? '💬 微信在线' : '💬 已绑微信'}</span>`
        : (canBindWX ? `<span class="badge warn">💬 未绑微信</span>` : '');
      html += `
        <div class="list-item" style="flex-direction:column;align-items:stretch;gap:8px;">
          <div class="row">
            <div>
              <b>${esc(m.display_name)}</b>
              <span class="badge" style="margin-left:4px;">${esc(roleTag)}</span>
              ${wxBadge}
              <div class="sub" style="margin-top:3px;">ID: ${esc(m.id)} · 忌口：${esc(m.dietary_notes || '无')} ｜ 过敏：${esc((m.allergies || []).join('、') || '无')}</div>
            </div>
            <div class="row">
              <button class="btn sm" onclick="openMemberForm('${esc(m.id)}')">✏️ 编辑</button>
              ${m.role !== 'admin' ? `<button class="btn danger sm" onclick="deleteMember('${esc(m.id)}','${esc(m.display_name)}')">移除</button>` : ''}
            </div>
          </div>
          <div class="row" style="justify-content:flex-start;">
            ${canInvitePWA ? `<button class="btn primary sm" onclick="openInviteModal('${esc(m.id)}','${esc(m.display_name)}','${esc(m.role)}')">📱 邀请上手机(扫码/链接)</button>` : ''}
            ${m.role === 'co_admin' && m.weixin_bound ? `<span class="sub">✅ 已绑定独立微信：对方直接在微信发 <code>/打开app</code> 即可登录私密手机端</span>` : ''}
            ${canBindWX && wxSupported && !m.weixin_bound ? `<button class="btn sm" onclick="startWeixinBind('${esc(m.id)}','${esc(m.display_name)}')">💬 扫码绑定微信</button>` : ''}
            ${canBindWX && m.weixin_bound && !m.weixin_is_primary ? `<button class="btn sm danger" onclick="unbindWeixin('${esc(m.id)}','${esc(m.display_name)}')">解绑微信</button>` : ''}
          </div>
        </div>`;
    });
    html += `</div>
      <div class="card">
        <div class="card-head"><h3 class="card-title">📅 三餐排班默认模板</h3></div>
        <pre class="mono" style="white-space:pre-wrap;margin:0;">${esc(sData.summary || '')}</pre>
      </div>`;
  } else if (APP.adminSub === 'security') {
    const dData = await api('/api/admin/devices');
    const scopes = new Set(dData.helper_scopes || []);
    const sessions = dData.sessions || [];
    html += `
      <div class="card">
        <div class="card-head"><h3 class="card-title">🧑‍🍳 帮手细粒度模块开关（实时生效）</h3></div>
        <div class="row" style="justify-content:flex-start;gap:16px;">
          <label><input type="checkbox" id="hs_shopping" ${scopes.has('shopping') ? 'checked' : ''} onchange="saveHelperScopes()"> 超市买菜打勾</label>
          <label><input type="checkbox" id="hs_menu" ${scopes.has('menu') ? 'checked' : ''} onchange="saveHelperScopes()"> 今日菜单只读</label>
          <label><input type="checkbox" id="hs_study" ${scopes.has('study') ? 'checked' : ''} onchange="saveHelperScopes()"> 学习清单勾选</label>
        </div>
      </div>
      <div class="card">
        <div class="card-head">
          <div>
            <h3 class="card-title">📱 已授权设备会话</h3>
            <div class="sub">自动识别机型与浏览器，高亮“当前设备”防误踢；点击可自定义备注名称。</div>
          </div>
          <button class="btn primary sm" onclick="APP.adminSub='family';renderAdmin()">➕ 给家人开通入口</button>
        </div>`;
    if (!sessions.length) html += `<div class="sub">暂无已登录设备。</div>`;
    sessions.forEach(s => {
      const loginTime = (s.created_at || '').replace('T', ' ').slice(5, 16);
      const roleTag = ROLE_LABELS[s.role] || s.role;
      html += `
        <div class="list-item">
          <div style="min-width:0;flex:1;">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <b>${esc(s.device_label || s.member_name)}</b>
              <span class="badge">${esc(roleTag)}</span>
              ${s.is_current ? '<span class="badge solid">🟢 当前设备</span>' : ''}
            </div>
            <div class="sub" style="margin-top:3px;">
              归属：${esc(s.member_name || s.member_id)} · 登录于 ${esc(loginTime)} · ${s.active ? '✅ 有效至 ' + esc((s.expires_at || '').slice(0, 10)) : '🚫 已吊销'}
            </div>
          </div>
          <div class="row" style="flex-shrink:0;">
            ${s.active ? `<button class="btn sm" onclick="openRenameModal('${esc(s.device_id)}','${esc(s.device_label || '')}')">改名</button>` : ''}
            ${s.active && !s.is_current ? `<button class="btn danger sm" onclick="revokeDev('${esc(s.device_id)}')">吊销</button>` : ''}
            ${s.active && s.is_current ? `<span class="sub" style="font-size:11px;">本机保护中</span>` : ''}
          </div>
        </div>`;
    });
    html += `</div>`;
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

function openMemberForm(editId = '') {
  const existing = (APP.cache.members || []).find(m => m.id === editId);
  const isAdmin = existing && existing.role === 'admin';
  openModal(`
    <h3 class="card-title">${existing ? '✏️ 编辑成员：' + esc(existing.display_name) : '➕ 添加新家庭成员'}</h3>
    <div>
      <label class="field-label">姓名 / 称呼（如：妻子、奶奶、张阿姨）</label>
      <input id="mfName" class="input" value="${esc(existing ? existing.display_name : '')}" placeholder="输入中文称呼" />
    </div>
    ${existing ? `<input type="hidden" id="mfId" value="${esc(existing.id)}" />` : `
    <div>
      <label class="field-label">系统角色（决定权限与手机界面）</label>
      <select id="mfRole">
        <option value="co_admin">共同管理 (co_admin · 共享厨房学习 + 个人私账隔离)</option>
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
    <div class="row">
      <button class="btn" onclick="closeModal()">取消</button>
      <button class="btn primary" onclick="saveMemberForm()">保存成员</button>
    </div>`);
}

async function saveMemberForm() {
  const idEl = document.getElementById('mfId');
  const roleEl = document.getElementById('mfRole');
  const name = document.getElementById('mfName').value.trim();
  if (!name) return toast('请输入成员姓名');
  const algRaw = document.getElementById('mfAllergies').value.trim();
  const allergies = algRaw ? algRaw.split(/[,，、;；\\s]+/).map(x => x.trim()).filter(Boolean) : [];
  const cAgeRaw = document.getElementById('mfChildAge').value.trim();
  const payload = {
    id: idEl ? idEl.value : '',
    display_name: name,
    age_group: document.getElementById('mfAge').value,
    dietary_notes: document.getElementById('mfNotes').value.trim(),
    allergies,
    child_age_years: cAgeRaw ? Number(cAgeRaw) : null,
  };
  if (roleEl) payload.role = roleEl.value;
  try {
    await api('/api/admin/members', { method: 'POST', body: JSON.stringify(payload) });
    closeModal();
    toast('成员档案已保存');
    await renderAdmin();
  } catch (e) { toast(e.message); }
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

function openInviteModal(memberId, memberName, role) {
  const isHelper = role === 'helper';
  openModal(`
    <h3 class="card-title">📱 为【${esc(memberName)}】生成手机入口</h3>
    <div class="sub">角色：<b>${esc(ROLE_LABELS[role] || role)}</b>。生成后让对方手机直接扫码，或复制链接发给对方。</div>
    <div>
      <label class="field-label">设备归属备注（登录时会自动叠加真实机型）</label>
      <input id="invLabel" class="input" value="${esc(memberName)}" />
    </div>
    ${isHelper ? `
    <div>
      <label class="field-label">帮手会话有效期</label>
      <select id="invDays"><option value="7">7 天（推荐）</option><option value="30">30 天</option><option value="1">1 天临时</option></select>
    </div>` : ''}
    <div class="row">
      <button class="btn" onclick="closeModal()">取消</button>
      <button class="btn primary" id="invGenBtn" onclick="doIssueInvite('${esc(memberId)}','${esc(memberName)}','${esc(role)}')">生成离线二维码与链接</button>
    </div>`);
}

async function doIssueInvite(memberId, memberName, role) {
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
      <div class="info-box">
        <b>怎么用（两步防误烧）：</b><br>
        1. 面对面：让对方手机相机或微信扫下方二维码；<br>
        2. 远程发微信：点下方「复制链接」转发，<b>复制不会烧掉链接</b>，对方打开后点“确认在此设备登录”即生效！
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

async function startWeixinBind(memberId, memberName) {
  openModal(`<h3 class="card-title">💬 正在获取【${esc(memberName)}】的微信绑定二维码…</h3><div class="sub">请稍候，正在连接微信服务器。</div>`);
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

async function saveHelperScopes() {
  const scopes = [];
  if (document.getElementById('hs_shopping').checked) scopes.push('shopping');
  if (document.getElementById('hs_menu').checked) scopes.push('menu');
  if (document.getElementById('hs_study').checked) scopes.push('study');
  try {
    await api('/api/admin/helper/scopes', { method: 'POST', body: JSON.stringify({ scopes }) });
    toast('已实时更新帮手权限');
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
    const roleNames = { admin: '管理员', co_admin: '共同管理', elder: '极简大字做饭', helper: '帮手(限时)' };
    document.getElementById('avatar').textContent = (APP.me.display_name || '家').slice(0, 1);
    document.getElementById('topTitle').textContent = `${APP.me.household_name || '幸福小家'} · ${APP.me.display_name || APP.me.member_id}`;
    document.getElementById('topSub').textContent = APP.me.is_internal ? '内网直连 · 会话已验证' : 'HTTPS 加密会话已验证';
    document.getElementById('roleBadge').textContent = roleNames[APP.me.role] || APP.me.role;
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
