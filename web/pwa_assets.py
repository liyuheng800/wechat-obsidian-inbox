"""V3.1 纯离线自包含 4 角色家庭 PWA 前端资产（零外部 CDN 依赖）。

完整对齐 docs/v3.1/family-pwa-prototype.html：
- admin：总览(含微信草稿协同)/菜与购(换菜+定稿+超市打勾+待核重+库存)/账本(私账与公共账)/学习/家庭与监控(成员过敏原+排班+设备一键吊销+帮手模块开关+内网监控大盘)
- co_admin：总览/菜与购/我的账本/学习（无管理监控，账本行级隔离）
- elder：做法步骤图片轮播优先 C 位（分菜切换 + 手动翻步 + 自动轮播 + 图文声同步播报 + 备料与食安分盛贴士）
- helper：限时受限视图（按管理员动态勾选的 shopping / menu / study 渲染）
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


PWA_SW_JS = """const CACHE_NAME = 'fhub-pwa-v31';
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
    --danger: #C92A2A; --danger-bg: #FFF0F0;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--fg);
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    padding-bottom: 84px;
  }
  .app-wrap { max-width: 780px; margin: 0 auto; }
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
  .sub { font-size: 12px; color: var(--muted); }
  .badge {
    font-size: 11px; padding: 3px 9px; border-radius: 999px;
    background: var(--secondary); color: var(--primary); border: 1px solid var(--border); font-weight: 700;
  }
  .main { padding: 14px; display: flex; flex-direction: column; gap: 12px; }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 16px;
    padding: 14px; display: flex; flex-direction: column; gap: 10px;
  }
  .card-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .card-title { font-size: 15px; font-weight: 800; margin: 0; }
  .row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .pill-bar { display: flex; gap: 6px; overflow-x: auto; padding-bottom: 2px; }
  .pill {
    padding: 6px 12px; border-radius: 999px; border: 1px solid var(--border);
    background: var(--card); color: var(--fg); font-size: 13px; font-weight: 600; cursor: pointer; white-space: nowrap;
  }
  .pill.active { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
  .btn {
    border: 1px solid var(--border); background: var(--card); color: var(--fg);
    border-radius: 10px; padding: 8px 12px; font-size: 13px; font-weight: 700; cursor: pointer;
  }
  .btn.primary { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
  .btn.danger { background: var(--danger-bg); color: var(--danger); border-color: #F5B5B5; }
  .btn.sm { padding: 5px 9px; font-size: 12px; }
  .input, select {
    border: 1px solid var(--border); border-radius: 10px; padding: 8px 10px;
    font-size: 14px; background: var(--card); color: var(--fg); width: 100%;
  }
  .list-item {
    border: 1px solid var(--border); border-radius: 12px; padding: 10px 12px;
    display: flex; align-items: center; justify-content: space-between; gap: 10px; background: #FCFCFA;
  }
  .list-item.done { opacity: 0.6; text-decoration: line-through; }
  .warn-box {
    background: var(--warn-bg); border: 1px solid var(--warn-border); color: var(--warn-fg);
    border-radius: 12px; padding: 10px 12px; font-size: 13px; font-weight: 600;
  }
  .toast {
    position: fixed; top: 64px; left: 50%; transform: translateX(-50%); z-index: 50;
    background: #143D29; color: #FFF; padding: 10px 16px; border-radius: 12px;
    font-size: 13px; font-weight: 700; box-shadow: 0 6px 20px rgba(0,0,0,0.2); display: none;
  }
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
  cache: {}
};

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(APP._toastTimer);
  APP._toastTimer = setTimeout(() => { el.style.display = 'none'; }, 2800);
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
  document.getElementById('bottomNav').style.display = 'none';
  document.getElementById('roleBadge').textContent = '已失效 401';
  document.getElementById('mainView').innerHTML = `
    <div class="revoked-box">
      <div style="font-size:44px;margin-bottom:10px;">🔒</div>
      <h2 style="margin:0 0 8px;">会话已失效或被管理员吊销</h2>
      <p style="margin:0;font-size:14px;line-height:1.6;">${esc(msg)}</p>
      <p style="margin:12px 0 0;font-size:13px;color:#555;">请让家庭管理员在微信发送 <code>/打开app</code> 重新生成 60 秒一次性入口链接。</p>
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

async function renderKitchen() {
  let html = `
    <div class="pill-bar">
      <button class="pill ${APP.kitchenSub === 'shopping' ? 'active' : ''}" onclick="APP.kitchenSub='shopping';renderKitchen()">🛒 超市打勾核销</button>
      <button class="pill ${APP.kitchenSub === 'menu' ? 'active' : ''}" onclick="APP.kitchenSub='menu';renderKitchen()">🍲 一周菜单与换菜</button>
      <button class="pill ${APP.kitchenSub === 'stock' ? 'active' : ''}" onclick="APP.kitchenSub='stock';renderKitchen()">🧊 冰箱库存</button>
    </div>`;

  if (APP.kitchenSub === 'shopping') {
    const data = await api('/api/kitchen/shopping');
    const items = data.items || [];
    html += `<div class="card"><div class="card-head"><h3 class="card-title">🛒 差额备货采购清单</h3><span class="badge">${esc(data.week_key || '本周')}</span></div>`;
    if (data.unrecorded_warning) html += `<div class="warn-box">${esc(data.unrecorded_warning)}</div>`;
    const checks = items.filter(i => i.stock_check);
    if (checks.length) {
      html += `<div class="warn-box">⚖️ 待核重食材（录入单包装克重后自动抵扣）：</div>`;
      checks.forEach(c => {
        const u0 = (c.unresolved_units && c.unresolved_units[0] && c.unresolved_units[0].unit) ? c.unresolved_units[0].unit : '袋';
        html += `<div class="list-item"><div><div style="font-weight:700;">${esc(c.std_name)}</div><div class="sub">${esc(c.stock_check)}</div></div>
          <button class="btn sm primary" onclick="promptWeight('${esc(c.std_name)}','${esc(u0)}')">核重(${esc(u0)})</button></div>`;
      });
    }
    const buys = items.filter(i => !i.stock_check && !i.is_staple_check);
    if (!buys.length) html += `<div class="sub">🎉 当前冰箱主食材充足，暂无采购缺口。</div>`;
    buys.forEach(it => {
      const doneCls = it.is_bought ? 'done' : '';
      html += `
        <div class="list-item ${doneCls}" onclick="toggleShop('${esc(it.std_name)}','${esc(it.unit)}',${it.is_bought ? 'false' : 'true'})" style="cursor:pointer;">
          <div>
            <div style="font-weight:800;">${it.is_bought ? '☑️' : '⬜'} ${esc(it.std_name)} · 建议买 ${it.display_buy_qty || it.to_buy_qty}${esc(it.display_unit || it.unit)}</div>
            <div class="sub">${esc(it.aisle_category)} · ${esc(it.buy_timing)}</div>
          </div>
        </div>`;
    });
    html += `</div>`;
  } else if (APP.kitchenSub === 'menu') {
    const data = await api('/api/kitchen/menu');
    const plan = data.plan;
    APP.cache.planId = plan ? (plan.id || '') : '';
    APP.cache.planDigest = data.plan_digest || '';
    html += `<div class="card"><div class="card-head"><h3 class="card-title">🍲 一周家庭菜单</h3>
      <div class="row">
        ${plan && plan.status === 'draft' && APP.me.role === 'admin' ? '<button class="btn primary sm" onclick="publishMenu()">🚀 一键定稿（秒回）</button>' : ''}
        <span class="badge">${plan ? (plan.status === 'published' ? '✅ 已定稿 v' + plan.revision : '📝 草稿') : '暂无'}</span>
      </div></div>`;
    if (!plan) {
      html += `<div class="sub">当前暂无菜单，请在微信发 <code>/生成菜单</code>。</div>`;
    } else {
      (plan.items || []).forEach(m => {
        const dNames = (m.dishes || []).map(d => d.name).join(' + ');
        html += `
          <div class="list-item">
            <div>
              <div style="font-weight:800;">${esc(m.weekday_cn)} ${esc(m.meal_cn)}（${esc(m.meal_date.slice(5))}）</div>
              <div style="font-size:14px;margin-top:2px;">${esc(dNames)}</div>
              <div class="sub">用餐：${esc((m.diners || []).join('、'))}</div>
            </div>
            <button class="btn sm" onclick="promptSwap('${esc(m.weekday_cn + m.meal_cn)}')">换菜</button>
          </div>`;
      });
    }
    html += `</div>`;
  } else {
    const data = await api('/api/kitchen/inventory');
    html += `<div class="card"><div class="card-head"><h3 class="card-title">🧊 冰箱当前库存</h3></div>
      <div class="row"><input id="invInput" class="input" placeholder="补充库存，如：鲜虾10只，豆腐2盒" style="flex:1;" />
      <button class="btn primary" onclick="addInv()">入库</button></div>`;
    (data.items || []).forEach(it => {
      html += `<div class="list-item"><div><b>${esc(it.std_name)}</b> ${it.quantity}${esc(it.unit)} <span class="sub">(${esc(it.storage_zone)} · Tier${it.freshness_tier})</span></div>
        <button class="btn danger sm" onclick="delInv('${esc(it.std_name)}')">清空</button></div>`;
    });
    html += `</div>`;
  }
  document.getElementById('mainView').innerHTML = html;
}

async function toggleShop(stdName, unit, bought) {
  try {
    await api('/api/kitchen/shopping/toggle', { method: 'POST', body: JSON.stringify({ std_name: stdName, unit, bought }) });
    toast(bought ? `已勾选：${stdName}` : `已取消勾选：${stdName}`);
    await renderKitchen();
  } catch (e) { toast(e.message); }
}

async function promptWeight(stdName, unit = '袋') {
  const val = prompt(`请输入 1 ${unit}【${stdName}】大约多少克（数字）：`, '500');
  if (!val) return;
  try {
    await api('/api/kitchen/shopping/resolve_weight', { method: 'POST', body: JSON.stringify({ std_name: stdName, unit, grams_per_unit: Number(val) }) });
    toast(`已保存 ${stdName}(1${unit}=${val}g)，采购单已重算`);
    await renderKitchen();
  } catch (e) { toast(e.message); }
}

async function promptSwap(slotLabel) {
  const req = prompt(`把【${slotLabel}】换成什么菜？（如：换成清蒸鲈鱼）`, '换成清蒸鲈鱼');
  if (!req) return;
  try {
    const r = await api('/api/kitchen/swap', { method: 'POST', body: JSON.stringify({ slot: slotLabel, requirement: req }) });
    toast(r.message || '已换菜');
    await renderKitchen();
  } catch (e) { toast(e.message); }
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

async function renderStudy() {
  const data = await api('/api/study');
  const tasks = data.tasks || [];
  const canManage = APP.me && (APP.me.role === 'admin' || APP.me.role === 'co_admin');
  let html = `
    <div class="card">
      <div class="card-head"><h3 class="card-title">📚 极简学习任务清单</h3><span class="badge">${tasks.filter(t => t.status === 'done').length}/${tasks.length} 已完成</span></div>
      ${canManage ? `<div class="row">
        <select id="sSubj" style="width:92px;"><option>数学</option><option>语文</option><option>英语</option><option>其他</option></select>
        <input id="sTitle" class="input" placeholder="添加今日作业，如：口算第12页" style="flex:1;" />
        <button class="btn primary" onclick="addStudy()">添加</button>
      </div>` : ''}`;
  if (!tasks.length) html += `<div class="sub">🎉 今日暂无作业任务。</div>`;
  tasks.forEach(t => {
    const isDone = t.status === 'done';
    html += `<div class="list-item ${isDone ? 'done' : ''}">
      <div onclick="toggleStudy(${t.id})" style="cursor:pointer;flex:1;">
        <b>${isDone ? '✅' : '⬜'} [${esc(t.subject)}] ${esc(t.title)}</b>
        <div class="sub">到期：${esc(t.due_date || '今日')}</div>
      </div>
      ${canManage ? `<button class="btn danger sm" onclick="delStudy(${t.id})">删</button>` : ''}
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

async function renderAdmin() {
  let html = `
    <div class="pill-bar">
      <button class="pill ${APP.adminSub === 'family' ? 'active' : ''}" onclick="APP.adminSub='family';renderAdmin()">👨‍👩‍👧‍👦 成员与排班</button>
      <button class="pill ${APP.adminSub === 'security' ? 'active' : ''}" onclick="APP.adminSub='security';renderAdmin()">🛡️ 设备吊销与帮手权限</button>
      <button class="pill ${APP.adminSub === 'ops' ? 'active' : ''}" onclick="APP.adminSub='ops';renderAdmin()">📊 内网监控大盘</button>
    </div>`;

  if (APP.adminSub === 'family') {
    const [mData, sData] = await Promise.all([api('/api/admin/members'), api('/api/admin/schedule')]);
    html += `<div class="card"><div class="card-head"><h3 class="card-title">👨‍👩‍👧‍👦 家庭成员与过敏原档案</h3></div>`;
    (mData.members || []).forEach(m => {
      html += `<div class="list-item"><div><b>${esc(m.display_name)}</b> (${esc(m.id)} · ${esc(m.role)} · ${esc(m.age_group)})
        <div class="sub">忌口：${esc(m.dietary_notes || '无')} ｜ 过敏：${esc((m.allergies || []).join('、') || '无')}</div></div></div>`;
    });
    html += `</div><div class="card"><div class="card-head"><h3 class="card-title">📅 三餐排班默认模板</h3></div>
      <pre class="mono" style="white-space:pre-wrap;margin:0;">${esc(sData.summary || '')}</pre></div>`;
  } else if (APP.adminSub === 'security') {
    const dData = await api('/api/admin/devices');
    const scopes = new Set(dData.helper_scopes || []);
    html += `<div class="card"><div class="card-head"><h3 class="card-title">🧑‍🍳 帮手细粒度模块开关（实时生效）</h3></div>
      <div class="row">
        <label><input type="checkbox" id="hs_shopping" ${scopes.has('shopping') ? 'checked' : ''} onchange="saveHelperScopes()"> 超市买菜打勾</label>
        <label><input type="checkbox" id="hs_menu" ${scopes.has('menu') ? 'checked' : ''} onchange="saveHelperScopes()"> 今日菜单只读</label>
        <label><input type="checkbox" id="hs_study" ${scopes.has('study') ? 'checked' : ''} onchange="saveHelperScopes()"> 学习清单勾选</label>
      </div></div>
      <div class="card"><div class="card-head"><h3 class="card-title">📱 已授权设备会话</h3><button class="btn primary sm" onclick="issueTicket('helper')">签发帮手入口</button></div>`;
    (dData.sessions || []).forEach(s => {
      html += `<div class="list-item"><div><b>${esc(s.device_label)}</b> <span class="badge">${esc(s.role)}</span>
        <div class="sub">${esc(s.member_id)} · ${s.active ? '✅ 有效至 ' + esc(s.expires_at.slice(0, 10)) : '🚫 已吊销'}</div></div>
        ${s.active ? `<button class="btn danger sm" onclick="revokeDev('${esc(s.device_id)}')">一键吊销</button>` : ''}</div>`;
    });
    html += `</div>`;
  } else {
    const oData = await api('/api/ops/overview');
    html += `<div class="card"><div class="card-head"><h3 class="card-title">📊 内网企业级监控大盘</h3><span class="badge">${esc(oData.health && oData.health.status || 'ok')}</span></div>
      <div class="grid2">
        <div class="list-item"><div><div class="sub">本月 AI 美元花费</div><b>$${Number(oData.usd_spend || 0).toFixed(4)} / $${Number(oData.usd_budget || 90)}</b></div></div>
        <div class="list-item"><div><div class="sub">后台任务队列</div><b>待办 ${oData.jobs?.pending || 0} · 死信 ${oData.jobs?.dead || 0}</b></div></div>
      </div></div>`;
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

async function issueTicket(role) {
  try {
    const r = await api('/api/admin/tickets', { method: 'POST', body: JSON.stringify({ member_id: role, role, device_label: role + ' 手机' }) });
    prompt('一次性 60 秒登录链接（请转发给对应家人）：', location.origin + r.path);
  } catch (e) { toast(e.message); }
}

async function retryJob(id) {
  try {
    await api(`/api/ops/jobs/${id}/retry`, { method: 'POST', body: '{}' });
    toast('已重新入队');
    await renderAdmin();
  } catch (e) { toast(e.message); }
}

async function renderHelperShopping() {
  APP.kitchenSub = 'shopping';
  await renderKitchen();
}

async function renderHelperMenu() {
  const data = await api('/api/elder/menu');
  const meals = data.meals || [];
  let html = `<div class="card"><h3 class="card-title">🍲 今日已定稿菜单（只读）</h3>`;
  meals.forEach(m => {
    html += `<div class="list-item"><div><b>${esc(m.weekday_cn)} ${esc(m.meal_cn)}</b><div>${esc((m.dishes || []).map(d => d.name).join(' + '))}</div></div></div>`;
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
