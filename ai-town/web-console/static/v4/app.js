const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];

const EMOJI_RE = /[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE0E}\u{FE0F}]/gu;
const esc = (s) =>
  String(s ?? '')
    .replace(EMOJI_RE, '')
    .replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const safeHref = (raw) => {
  const s = String(raw ?? '').trim();
  if (/^https?:\/\//i.test(s)) return s;
  if (s.startsWith('/') && !s.startsWith('//') && !s.startsWith('/\\')) return s;
  return '';
};

const normDiskUnit = (raw) => {
  const s = String(raw ?? '').trim();
  if (!s || s === '—') return ['—', 'GB'];
  const m = s.match(/^([\d.]+)\s*([KMGT])i?B?$/i);
  if (!m) return [s, 'GB'];
  const u = m[2].toUpperCase();
  if (u === 'T') return [m[1], 'TB'];
  if (u === 'M') return [m[1], 'MB'];
  if (u === 'K') return [m[1], 'KB'];
  return [m[1], 'GB'];
};

const Q = new URLSearchParams(location.search);
const STILL = Q.has('still');

const pad2 = (n) => String(n).padStart(2, '0');
const hm = (ms) => {
  const d = new Date(ms);
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
};
const dayHm = (ms) => {
  if (!ms) return '—';
  const d = new Date(ms),
    now = new Date();
  return (d.toDateString() === now.toDateString() ? '今天 ' : `${d.getMonth() + 1}-${pad2(d.getDate())} `) + hm(ms);
};
const ago = (ms) => {
  if (!ms) return '—';
  const m = Math.max(0, Math.round((Date.now() - ms) / 60000));
  if (m < 1) return '刚刚';
  if (m < 60) return `${m} 分钟前`;
  if (m < 1440) return `${Math.round(m / 60)} 小时前`;
  return `${Math.round(m / 1440)} 天前`;
};
const fmtBytes = (b) => {
  if (b == null || isNaN(b)) return '—';
  if (b >= 1e12) return (b / 1e12).toFixed(1) + ' TB';
  if (b >= 1e9) return Math.round(b / 1e9) + ' GB';
  return Math.round(b / 1e6) + ' MB';
};
const fmtDiskShort = (b) => {
  if (!b) return '—';
  if (b >= 1e12) {
    const tb = b / 1e12;
    return (Math.abs(tb - Math.round(tb)) < 0.15 ? Math.round(tb) : tb.toFixed(1)) + ' TB';
  }
  return Math.round(b / 1e9) + ' GB';
};
const fmtRate = (b) => {
  if (!b || b < 1024) return ['0', 'KB/s'];
  if (b >= 1e6) return [(b / 1e6).toFixed(1), 'MB/s'];
  return [String(Math.round(b / 1e3)), 'KB/s'];
};
const parseSizeStr = (s) => {
  const m = String(s || '').match(/([\d.]+)\s*([KMGT])i?/i);
  if (!m) return 0;
  const k = { K: 1e3, M: 1e6, G: 1e9, T: 1e12 }[m[2].toUpperCase()] || 1;
  return parseFloat(m[1]) * k;
};

const CASE_RULES = [
  [/\btokens?\b/gi, 'Token'],
  [/\bapps?\b/gi, 'App'],
  [/\bapi\b/gi, 'API'],
  [/\bcpu\b/gi, 'CPU'],
  [/\bgpu\b/gi, 'GPU'],
  [/\bssd\b/gi, 'SSD'],
  [/\bnvme\b/gi, 'NVMe'],
  [/\bmac ?mini\b/gi, 'Mac mini'],
  [/\bmac ?studio\b/gi, 'Mac Studio'],
  [/\bcomfyui\b/gi, 'ComfyUI'],
  [/\bmacos\b/gi, 'macOS'],
  [/\biphone\b/gi, 'iPhone'],
  [/\bios\b/gi, 'iOS'],
  [/\bwebhid\b/gi, 'WebHID'],
  [/\brtx ?(\d{4})\b/gi, 'RTX $1'],
];
function fixCase(root) {
  if (!root) return;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (n) => (n.parentElement?.closest('code, a, input, script, style') ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  for (let n; (n = walker.nextNode()); ) {
    let t = n.nodeValue;
    if (!/[a-z]/i.test(t)) continue;
    for (const [re, rep] of CASE_RULES) t = t.replace(re, rep);
    if (t !== n.nodeValue) n.nodeValue = t;
  }
}

const setHTML = (el, html) => {
  if (el && el.innerHTML !== html) {
    el.innerHTML = html;
    fixCase(el);
  }
};
const localViewer = document.body.dataset.watch === 'viewer';
const loginEnabled = document.body.dataset.login === 'enabled';
let viewerSession = null;
if (loginEnabled && document.body.dataset.watch === 'guest') {
  try { viewerSession = localStorage.getItem('town.viewer'); } catch { /* Storage blocked, keep guest view. */ }
}
window.addEventListener('storage', ev => {
  if (viewerSession && (ev.key === 'town.viewer' || ev.key === null)) location.reload();
});
if (viewerSession) document.body.dataset.watch = 'viewer';
const viewHeaders = localViewer ? {'X-Town-Local':'1'} :
  viewerSession ? {'X-Town-View':viewerSession} : {};

function leaveViewer() {
  localStorage.removeItem('town.viewer');
  location.replace('/#watch');
  location.reload();
}

function setupViewer() {
  const dialog = $('#viewLogin');
  const input = $('#viewKey');
  const error = $('#viewError');
  const open = $('#lockedConsole');
  open.textContent = '查看详情';
  open.onclick = () => { error.hidden = true; dialog.showModal(); };
  dialog.onclose = () => { input.value = ''; };
  $('#viewCancel').onclick = () => dialog.close();
  $('#viewForm').onsubmit = async ev => {
    ev.preventDefault();
    const submit = $('#viewSubmit');
    submit.disabled = true;
    error.hidden = true;
    try {
      const response = await fetch('/api/view/login', {
        method:'POST', headers:{'Content-Type':'application/json'}, credentials:'omit',
        body:JSON.stringify({key:input.value.trim()}), signal:AbortSignal.timeout(8000)
      });
      input.value = '';
      if (!response.ok) throw Error('denied');
      const {session} = await response.json();
      if (!session) throw Error('denied');
      localStorage.setItem('town.viewer', session);
      location.replace('/#overview');
      location.reload();
    } catch (err) {
      error.hidden = false;
      error.textContent = err.message === 'denied' ? '密钥不正确或当前来源未获准。' : '连接失败，请检查网络和浏览器存储。';
      input.focus();
    } finally { submit.disabled = false; }
  };
}

const fetchJSON = (url) =>
  fetch(url, { cache: 'no-store', headers: viewHeaders })
    .then(async (r) => {
      if (r.status === 401 || r.status === 403) {
        if (viewerSession) leaveViewer();
        state.authRequired = true;
        return null;
      }
      if (!r.ok) return null;
      return r.json();
    })
    .catch(() => null);

function showToast(msg) {
  const el = $('#toast');
  if (!el) return;
  el.textContent = msg;
  el.classList.add('is-on');
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.remove('is-on'), 2400);
}

// ───────────────── 动态算力节点元数据（由后端 /api/town 的 nodes 动态下发，支持 1~N 台集群） ─────────────────
let NODE_ORDER = ['local'];
let NODE_META = {
  local: {
    name: 'Local Mac',
    shortRole: '本机工作站 · 会话与常驻服务',
    role: '本机工作站 · 本地会话、守护服务与存储监控',
    code: 'MC',
    kind: 'mac',
    local: true,
    img: '/v3/assets/mac-studio.webp',
    fans: [],
    nas: 0,
  },
};

function syncNodesFromBackend(nodes) {
  if (!Array.isArray(nodes) || !nodes.length) return;
  const nextOrder = nodes.map((n) => n.id);
  const changed = JSON.stringify(nextOrder) !== JSON.stringify(NODE_ORDER);
  NODE_ORDER = nextOrder;
  NODE_META = Object.fromEntries(
    nodes.map((n, idx) => [
      n.id,
      {
        name: n.name || n.id,
        shortRole: n.shortRole || n.role || '计算节点',
        role: n.role || n.shortRole || '计算节点',
        code: n.code || `N${idx + 1}`,
        kind: n.kind || 'mac',
        local: Boolean(n.local),
        img: n.img || '/v3/assets/mac-studio.webp',
        fans: n.fans || [],
        nas: Number(n.nas || 0),
      },
    ])
  );
  if (state.infraIdx >= NODE_ORDER.length) state.infraIdx = 0;
  if (changed) {
    galBuilt = false;
  }
  const cmpBtn = $('#infraCompareBtn');
  if (cmpBtn) {
    cmpBtn.textContent = NODE_ORDER.length > 1 ? `${NODE_ORDER.length} 机并排对比` : '节点参数总览';
  }
}

const STATE_INFO = {
  on: ['在岗', 'is-on'],
  rest: ['轮休', ''],
  sick: ['异常', 'is-err'],
  off: ['已停用', ''],
};

let state = {
  authRequired: false,
  town: null,
  live: null,
  tickets: null,
  caps: null,
  projects: null,
  schedule: null,
  hub: null,
  usage: null,
  selectedSid: '',
  sessionPreview: null,
  previewLoading: false,
  view: 'overview',
  infraMode: 'stage',
  infraIdx: 0,
  ticketFilter: 'all',
  botFilter: '',
  drawerKey: '',
  badges: {},
  unitMap: {},
};

function rebuildMaps() {
  const crew = state.town?.crew || [];
  state.unitMap = Object.fromEntries(crew.map((u) => [u.id, u]));
  state.badges = {};
  for (const m of NODE_ORDER) {
    const code = NODE_META[m].code;
    crew
      .filter((u) => u.machine === m)
      .sort((a, b) => a.key.localeCompare(b.key))
      .forEach((u, idx) => {
        state.badges[u.id] = `${code}-${String(idx + 1).padStart(3, '0')}`;
      });
  }
}

const fleetOf = (id) => (state.live?.fleet || state.town?.fleet || {})[id];
const hwOf = (id) => (state.live?.hw || {})[id];
const machState = (id) => (state.town?.machines || {})[id] || {};
const isMacNode = (id) => ['mac', 'windows', 'linux'].includes(NODE_META[id]?.kind || 'mac');
const isAppleMac = (id) => (NODE_META[id]?.kind || 'mac') === 'mac';
const isGpuNode = (id) => (NODE_META[id]?.kind || '') === 'gpu';
const isStandby = (id) => {
  const ms = machState(id);
  if (ms.standby) return true;
  if (!NODE_META[id]?.local && !hwOf(id) && !fleetOf(id)?.online && !ms.online) return true;
  return false;
};
const isOnline = (id) => {
  if (isStandby(id)) return false;
  if (isMacNode(id)) return Boolean(NODE_META[id]?.local || fleetOf(id)?.online || machState(id).online);
  return Boolean(hwOf(id) || fleetOf(id)?.online || machState(id).online);
};
const statVal = (id, label) => fleetOf(id)?.stats?.find((s) => s.label === label);
const waitReason = () => null;

// ───────────────── 导航横线与分段器滑块 ─────────────────
function syncNavIndicator() {
  const ind = $('#navInd');
  const active = $('#mainNav .tab.is-on');
  if (!ind || !active || active.offsetWidth <= 0) return;
  const pad = 14;
  ind.style.width = `${Math.max(16, active.offsetWidth - pad * 2)}px`;
  ind.style.transform = `translateX(${active.offsetLeft + pad}px)`;
}

function syncInfraSeg() {
  const seg = $('#infraSeg');
  const pill = $('#infraSegPill');
  const active = seg?.querySelector('.seg-btn.is-on');
  if (!seg || !pill || !active || active.offsetWidth <= 0) return;
  pill.style.width = `${active.offsetWidth}px`;
  pill.style.transform = `translateX(${active.offsetLeft - 3}px)`;
}

const watchMode = document.body.dataset.watch;
const VIEW_ALIASES = {
  ...(watchMode ? { watch: 'watch' } : {}),
  overview: 'overview',
  town: 'overview',
  work: 'work',
  ideas: 'work',
  matrix: 'matrix',
  caps: 'matrix',
  projects: 'matrix',
  schedule: 'schedule',
  plan: 'schedule',
  infra: 'infra',
};

function switchView(rawView, pushHash = true) {
  const v = watchMode === 'guest' ? 'watch' : VIEW_ALIASES[rawView] || 'overview';
  state.view = v;
  $$('#mainNav .tab').forEach((b) => b.classList.toggle('is-on', b.dataset.nav === v));
  syncNavIndicator();

  for (const id of ['watch', 'overview', 'work', 'matrix', 'schedule', 'infra']) {
    const pane = $('#view-' + id);
    if (pane) {
      const entering = pane.hidden && id === v;
      pane.hidden = id !== v;
      if (entering && !STILL) {
        pane.classList.remove('view-enter');
        void pane.offsetWidth;
        pane.classList.add('view-enter');
        setTimeout(() => pane.classList.remove('view-enter'), 550);
      }
    }
  }

  if (v === 'watch') refreshWatch();
  else if (v === 'overview') renderOverview();
  else if (v === 'work') renderWork();
  else if (v === 'matrix') renderMatrix();
  else if (v === 'schedule') renderSchedule();
  else if (v === 'infra') {
    renderInfra();
    requestAnimationFrame(() => {
      syncInfraSeg();
      layoutGallery(0);
    });
  }

  if (pushHash && !STILL) {
    history.replaceState(null, '', location.pathname + location.search + '#' + v);
  }
  window.scrollTo({ top: 0, behavior: 'instant' });
}

// ───────────────── 顶部状态与真实待办事项过滤 ─────────────────
function isDiskIssueResolved(key) {
  if (!key?.startsWith('disk:')) return false;
  const [, host, mount] = key.split(':');
  const liveVol = (state.town?.disks?.[host] || []).find((v) => v.mount === mount);
  return Boolean(liveVol && Number(liveVol.pct) < 90);
}

function collectActionItems() {
  const items = [];
  if (state.authRequired) {
    items.push({
      title: '需要局域网访问令牌',
      desc: '当前总控台已启用令牌门禁，请在地址栏附加 ?token=<令牌> 完成授权',
      act: '',
    });
  }
  const iss = state.town?.health?.issues || {};
  const hub = state.hub;
  const appr = (hub?.jobs || []).filter((j) => j.status === 'awaiting_approval');
  if (appr.length) items.push({ title: `${appr.length} 项派活待确认`, desc: appr[0].title, act: 'hub' });
  if (hub?.alert?.level === 'bad') items.push({ title: '派活中枢提示', desc: hub.alert.text, act: 'hub' });
  const sysBad = Object.entries(iss).filter(([k, v]) => !k.startsWith('acct:') && v.level !== 'info' && !isDiskIssueResolved(k));
  for (const [, v] of sysBad) items.push({ title: v.name || '巡检提示', desc: v.detail || '', act: 'issues' });
  const sickUnits = (state.town?.crew || []).filter((u) => u.state === 'sick');
  if (sickUnits.length && !sysBad.length) {
    items.push({ title: `${sickUnits.length} 项定时服务异常`, desc: sickUnits.map((u) => u.name).slice(0, 3).join('、'), act: `unit:${sickUnits[0].id}` });
  }
  return items;
}

function renderTopbar() {
  const crew = state.town?.crew || [];
  const onCount = crew.filter((u) => u.state === 'on').length;
  const onlineNodes = NODE_ORDER.filter((id) => isOnline(id)).length;
  const sess = state.live?.sessions || state.town?.sessions || {};
  const busySess = sess.counts?.busy ?? 0;

  setHTML($('#topPulse'), `${onlineNodes} 台在线 · ${onCount} 项服务在岗 · ${busySess} 个活跃会话`);

  const h = state.hub;
  const cap = $('#hubCapsule');
  if (cap) {
    if (!h || h.hub_state === 'standalone') {
      cap.hidden = true;
      setHTML(cap, '');
    } else {
      cap.hidden = false;
      const runningN = (h.running || []).length;
      const dotCls = h.hub_state === 'waiting_switch' ? 'is-bad' : h.paused ? '' : 'is-on';
      const stTxt = h.hub_state === 'waiting_switch' ? '等切号' : h.paused ? '已暂停' : runningN ? `${runningN} 在跑` : '值守中';
      const needRes = h.paused || h.hub_state === 'waiting_switch';
      setHTML(
        cap,
        `<button class="pill-hub" data-act="hub" type="button"><span class="dot-state ${dotCls}"></span><span>派活 · ${esc(stTxt)}</span></button>` +
          `<button class="hub-mini-btn" data-hub="${needRes ? 'resume' : 'pause'}" type="button">${needRes ? '续上' : '暂停'}</button>`
      );
    }
  }
}

// ───────────────── NAS 缩略与大图拟真机箱 ─────────────────
function nasMiniChassisHTML(id, slots) {
  const hx = hwOf(id);
  const disks = (hx?.disks || []).slice().sort((a, b) => (a.ssd ? 1 : 0) - (b.ssd ? 1 : 0));
  const items = (disks.length ? disks : Array.from({ length: slots }, () => ({}))).slice(0, slots);
  return `<div class="nas-chassis ${slots === 4 ? 'is-4' : ''}">${items
    .map((d) => `<span class="nas-caddy"><i class="nas-led ${d.ssd ? 'is-ssd' : ''}"></i><i class="nas-latch"></i></span>`)
    .join('')}</div>`;
}

function shortVolName(raw, isSsd) {
  if (!raw) return isSsd ? 'NVMe' : 'SYS';
  const name = raw.split('/').pop() || raw;
  const m = name.match(/^(?:volume|vol)(\d+)$/i);
  if (m) return (isSsd ? 'NVMe ' : '卷 ') + m[1];
  return name.slice(0, 6);
}

function nasHeroChassisHTML(id, slots) {
  const hx = hwOf(id);
  const disks = (hx?.disks || []).slice().sort((a, b) => (a.ssd ? 1 : 0) - (b.ssd ? 1 : 0) || a.dev.localeCompare(b.dev));
  const vols = (hx?.vols || []).filter((v) => v.mount !== '/');
  const avgPct = vols.length
    ? Math.round(vols.reduce((acc, vv) => acc + (vv.total > 0 ? (vv.used / vv.total) * 100 : 0), 0) / vols.length)
    : 0;
  const items = (disks.length ? disks : Array.from({ length: slots }, (_, i) => ({ dev: `bay${i}`, size: 0 }))).slice(0, slots);
  return `<div class="nas-hero-chassis">
    ${items
      .map((d, idx) => {
        const v = vols.find((vv) => (vv.disks || []).includes(d.dev));
        const pct = v ? Math.round((v.used / v.total) * 100) : avgPct;
        const io = (d.read || 0) + (d.write || 0);
        const pinCls = io > 2e5 ? 'is-busy' : io > 0 ? 'is-on' : '';
        return `<div class="nas-hero-bay" title="${esc(d.dev)} · ${esc(d.model || '')} · 已用 ${pct}%">
          <div class="nh-top"><span>${pad2(idx + 1)}</span><i class="nh-pin ${pinCls}" data-baydev="${esc(d.dev)}"></i></div>
          <div class="nh-slot"><i class="${pct >= 88 ? 'is-hot' : ''}" style="height:${Math.max(8, pct)}%"></i></div>
          <div class="nh-cap">${esc(fmtDiskShort(d.size))}</div>
          <div class="nh-vol">${esc(shortVolName(v?.mount, d.ssd))}</div>
        </div>`;
      })
      .join('')}
  </div>`;
}

// ───────────────── 视图 1：总览 ─────────────────
function renderOverview() {
  // 待处理柔和提示条
  const actions = collectActionItems();
  const wb = $('#warnBar');
  if (wb) {
    if (actions.length) {
      wb.hidden = false;
      setHTML(
        wb,
        `<div class="warn-items"><span class="warn-tag">待处理</span>${actions
          .slice(0, 4)
          .map((a) => `<button class="warn-item" data-act="${esc(a.act)}" type="button"><b>${esc(a.title)}</b><span>${esc(a.desc)}</span></button>`)
          .join('')}</div><button class="more-link" data-act="${esc(actions[0].act)}" type="button">查看详情 ›</button>`
      );
    } else {
      wb.hidden = true;
    }
  }

  // 第一层：7 台设备真机卡片
  setHTML(
    $('#fleetGrid'),
    NODE_ORDER.map((id) => {
      const m = NODE_META[id];
      const sb = isStandby(id);
      const ms = machState(id);
      let metric = '待命',
        unit = '',
        pct = 0,
        foot = '按需唤醒';
      if (!sb) {
        if (isMacNode(id)) {
          const c = Number(statVal(id, 'CPU')?.value ?? 0);
          const mem = statVal(id, '内存')?.value ?? '—';
          metric = String(c);
          unit = '% CPU';
          pct = c;
          foot = `内存 ${mem} GB · ${ms.on || 0} 在岗`;
        } else if (isGpuNode(id)) {
          const g = hwOf(id)?.gpu || {};
          const u = Math.round(g.util ?? Number(statVal(id, 'GPU')?.value ?? statVal(id, 'GPU 利用率')?.value ?? 0));
          metric = String(u);
          unit = '% GPU';
          pct = Math.max(6, u);
          foot = `${g.temp != null ? Math.round(g.temp) + '°C' : '在线'} · 显存 ${g.mem_used ? Math.round(g.mem_used / 2 ** 30) : 0} GB`;
        } else {
          const vols = (hwOf(id)?.vols || []).filter((v) => v.mount !== '/');
          const maxP = vols.length ? Math.max(...vols.map((v) => Math.round((v.used / v.total) * 100))) : 0;
          metric = String(maxP);
          unit = '% 峰值卷';
          pct = maxP;
          foot = `${vols.length} 个存储卷在线`;
        }
      }
      return `<div class="mach-card ${sb ? 'is-standby' : ''}" data-act="infra:${esc(id)}">
        <div class="mach-stage">${m.nas ? nasMiniChassisHTML(id, m.nas) : `<img src="${esc(m.img)}" alt="${esc(m.name)}">`}</div>
        <div class="mach-name">${esc(m.name)}</div>
        <div class="mach-role">${esc(m.shortRole)}</div>
        <div class="mach-metric">${esc(metric)}<small>${esc(unit)}</small></div>
        <div class="mach-bar"><i class="${pct >= 88 ? 'is-hot' : ''}" style="width:${sb ? 0 : Math.max(5, pct)}%"></i></div>
        <div class="mach-foot">${esc(foot)}</div>
      </div>`;
    }).join('')
  );

  // 第二层左：实时协同流水
  const sess = state.live?.sessions || state.town?.sessions || {};
  const busyN = sess.counts?.busy ?? 0;
  const sess24 = sess.counts?.sessions24h ?? (sess.sessions || []).length;
  const tkList = state.tickets?.tickets || [];
  const patrols = state.schedule?.patrols || [];

  const onUnitCount = (state.town?.crew || []).filter((u) => u.state === 'on').length;
  setHTML($('#ovFeedSub'), `${busyN} 个会话正在执行 · 24h 流转 ${sess24} 个`);
  setHTML(
    $('#ovKpiStrip'),
    `<div class="kpi-cell"><span>活跃会话</span><b>${busyN}<small>/ ${sess24}</small></b></div>
     <div class="kpi-cell"><span>在岗守护服务</span><b>${onUnitCount}<small>项</small></b></div>
     <div class="kpi-cell"><span>工作区项目</span><b>${(state.projects?.projects || []).length}<small>个</small></b></div>
     <div class="kpi-cell"><span>高频巡逻哨兵</span><b>${patrols.length}<small>项</small></b></div>`
  );

  const feeds = [];
  for (const s of (sess.sessions || []).slice(0, 6)) {
    feeds.push({
      ts: s.lastActivity || 0,
      cls: s.status === 'busy' ? 'is-run' : '',
      tag: s.status === 'busy' ? '运行中' : '近期会话',
      title: s.title || '未命名会话',
      meta: `${s.agent || 'Antigravity'} · ${s.machineName || NODE_META[s.machine]?.name || '本机'}${s.project ? ' · ' + s.project : ''}`,
      act: `preview:${s.sid}`,
    });
  }
  for (const t of tkList.slice(0, 2)) {
    feeds.push({
      ts: t.updated || 0,
      cls: t.stage === '执行中' ? 'is-run' : t.stage === '没做成' ? 'is-err' : '',
      tag: t.stage,
      title: t.title,
      meta: `协作工单 · ${t.bot_name} · ${t.category}`,
      act: `ticket:${t.id}`,
    });
  }
  feeds.sort((a, b) => (b.cls === 'is-run' ? 1 : 0) - (a.cls === 'is-run' ? 1 : 0) || b.ts - a.ts);

  setHTML(
    $('#ovFeedList'),
    feeds
      .slice(0, 6)
      .map(
        (f) => `<li class="feed-item is-click" data-act="${esc(f.act)}">
        <span class="tag ${f.cls}">${esc(f.tag)}</span>
        <div style="min-width:0">
          <div class="feed-title">${esc(f.title)}</div>
          <div class="feed-meta">${esc(f.meta)}</div>
        </div>
        <span class="feed-time">${esc(ago(f.ts))}</span>
      </li>`
      )
      .join('') || '<p class="view-sub" style="padding:10px 0">本机暂无近期 AI 会话记录</p>'
  );

  // 第二层右上：本机真实 7 日 Token 用量（由内置 usage_collect.py 采集，无数据时诚实显示 0，绝不伪造 100% 余量）
  const fmtTokShort = (n) => {
    const v = Number(n || 0);
    if (v <= 0) return '0';
    if (v >= 1e8) return (v / 1e8).toFixed(1) + '亿';
    if (v >= 1e6) return (v / 1e6).toFixed(1) + 'M';
    if (v >= 1e3) return Math.round(v / 1e3) + 'K';
    return String(v);
  };
  const isStandaloneHub = !state.hub || state.hub.hub_state === 'standalone';
  const acc0 = !isStandaloneHub ? (state.hub?.usage?.accounts?.[0] || state.hub?.account) : null;
  const hasRealQuota = Boolean(acc0 && (acc0.five?.remaining_pct != null || acc0.five?.pct != null));
  const rawUsageDays = (state.usage?.days || []).slice(-7);
  const sevenDays = rawUsageDays.length
    ? rawUsageDays
    : Array.from({ length: 7 }, (_, i) => {
        const d = new Date(Date.now() - (6 - i) * 86400000);
        return { date: `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`, total_tokens: 0, cost_usd: 0 };
      });
  const total7dTokens = sevenDays.reduce((a, d) => a + Number(d.total_tokens || 0), 0);
  const todayRec = sevenDays[sevenDays.length - 1] || {};
  const todayTokens = Number(todayRec.total_tokens || 0);
  const todayCost = Number(todayRec.cost_usd || 0);
  const maxBarTok = Math.max(1, ...sevenDays.map((d) => Number(d.total_tokens || 0)));

  const headlineBlock = hasRealQuota
    ? `<div class="big-stat">${Math.max(0, Math.round((acc0.five?.remaining_pct ?? (100 - (acc0.five?.pct ?? 0))) * 10) / 10)}<small>% 5h 窗口余量</small></div>
       <div class="sub-kv">
         <span>今日吞吐 <b>${fmtTokShort(todayTokens)} Token</b></span>
         <span>今日折算 <b>$${todayCost.toFixed(2)}</b></span>
       </div>`
    : `<div class="big-stat">${fmtTokShort(todayTokens)}<small> 今日 Token 吞吐</small></div>
       <div class="sub-kv">
         <span>近 7 日累计 <b>${fmtTokShort(total7dTokens)} Token</b></span>
         <span>今日等效折算 <b>$${todayCost > 0 ? todayCost.toFixed(2) : '0'}</b></span>
       </div>`;

  setHTML(
    $('#ovQuotaCard'),
    `<div class="panel-head">
      <h2>本机 7 日 Token 用量</h2>
      ${!isStandaloneHub ? '<button class="more-link" data-act="hub" type="button">调度舱 ›</button>' : ''}
    </div>
    <div class="chart-card-body">
      <div>${headlineBlock}</div>
      <div class="day-bars">
        ${sevenDays
          .map((d, i) => {
            const tok = Number(d.total_tokens || 0);
            const h = tok > 0 ? Math.max(10, Math.round((tok / maxBarTok) * 100)) : 4;
            const lbl = String(d.date || d.day || '').slice(5);
            return `<div class="db-col ${i === sevenDays.length - 1 ? 'is-today' : ''}" title="${esc(lbl)}: ${tok.toLocaleString()} Token ($${Number(d.cost_usd || 0).toFixed(2)})">
              <span class="db-val">${fmtTokShort(tok)}</span>
              <div class="db-track"><div class="db-fill" style="height:${h}%;opacity:${tok > 0 ? 1 : 0.22}"></div></div>
              <span class="db-lbl">${esc(lbl)}</span>
            </div>`;
          })
          .join('')}
      </div>
    </div>`
  );

  // 第二层右下：排班与后台巡检概览
  const schedItems = state.schedule?.items || [];
  const totalCrew = (state.town?.crew || []).length;
  setHTML(
    $('#ovSleepCard'),
    `<div class="panel-head">
      <h2>守护服务与定时排班</h2>
      <button class="more-link" data-nav="schedule" type="button">排班详情 ›</button>
    </div>
    <div class="chart-card-body">
      <div>
        <div class="big-stat">${onUnitCount}<small>/ ${totalCrew} 在岗</small></div>
        <div class="sub-kv">
          <span>定点排班任务 <b>${schedItems.length} 项</b></span>
          <span>周期巡逻哨兵 <b>${patrols.length} 项</b></span>
        </div>
      </div>
    </div>`
  );

  // 第三层左：存储空间（动态枚举本机挂载卷与所有在线 NAS 卷）
  const vols = [];
  const palette = ['#0071e3', '#32ade6', '#5856d6', '#e8590c', '#8e8e93', '#aeaeb2'];
  let colorIdx = 0;
  for (const id of NODE_ORDER) {
    if (NODE_META[id]?.nas) {
      for (const v of (hwOf(id)?.vols || []).filter((x) => x.mount !== '/')) {
        const pct = Math.round((v.used / v.total) * 100);
        const nm = v.mount.split('/').pop();
        vols.push({
          name: `${NODE_META[id]?.name || id} ${nm}`,
          used: v.used,
          total: v.total,
          pct,
          avail: fmtBytes(v.avail),
          color: pct >= 88 ? '#e8590c' : palette[colorIdx++ % palette.length],
        });
      }
    } else {
      for (const d of state.town?.disks?.[id] || []) {
        const tot = parseSizeStr(d.size) || 5e11;
        const [avVal, avUnit] = normDiskUnit(d.avail);
        const cleanAvail = avVal === '—' ? '—' : `${avVal} ${avUnit}`;
        const mntRaw = String(d.mount || '/');
        const volLabel =
          mntRaw === '/' || mntRaw.toUpperCase() === 'C:'
            ? `${NODE_META[id]?.name || id} 系统盘 (${mntRaw})`
            : `${NODE_META[id]?.name || id} ${mntRaw.split('/').pop() || mntRaw}`;
        const parsedUsed = parseSizeStr(d.used);
        const pctVal = d.pct != null ? Number(d.pct) : 0;
        const usedBytes = parsedUsed != null ? parsedUsed : (tot * pctVal) / 100;
        vols.push({
          name: volLabel,
          used: usedBytes,
          total: tot,
          pct: pctVal,
          avail: cleanAvail,
          color: pctVal >= 88 ? '#e8590c' : palette[colorIdx++ % palette.length],
        });
      }
    }
  }
  const sumTot = vols.reduce((a, x) => a + x.total, 0) || 1;
  const sumUsed = vols.reduce((a, x) => a + x.used, 0);
  const sumFree = Math.max(0, sumTot - sumUsed);

  setHTML(
    $('#ovStorageCard'),
    `<div class="panel-head">
      <div><h2>存储空间总览<span class="panel-sub">已用 ${fmtBytes(sumUsed)} · 可用 ${fmtBytes(sumFree)} / 共 ${fmtBytes(sumTot)}</span></h2></div>
      <button class="more-link" data-nav="infra" type="button">硬件详情 ›</button>
    </div>
    <div class="storage-bar">
      ${vols.map((v) => `<i style="flex:${Math.max(0.015, v.used / sumTot)};background:${v.color}"></i>`).join('')}
      <i style="flex:${Math.max(0.05, sumFree / sumTot)};background:transparent"></i>
    </div>
    <div class="vol-grid">
      ${vols
        .map(
          (v) => `<div class="vol-item">
          <span class="vol-left"><i class="vol-dot" style="background:${v.color}"></i>${esc(v.name)}</span>
          <span class="vol-right ${v.pct >= 88 ? 'is-hot' : ''}">${v.pct}% · 剩 ${esc(v.avail)}</span>
        </div>`
        )
        .join('')}
    </div>`
  );

  // 第三层右：核心工作区项目
  const allProjs = state.projects?.projects || [];
  const projs = allProjs.slice(0, 6);
  const totalCaps = (state.caps?.cards || []).length;
  const activeCaps = (state.caps?.cards || []).filter((c) => (c.runs_7d || 0) > 0).length;
  setHTML(
    $('#ovAppsCard'),
    `<div class="panel-head">
      <div><h2>工作区项目直达<span class="panel-sub">${activeCaps}/${totalCaps} 项能力近 7 日活跃</span></h2></div>
      <button class="more-link" data-nav="matrix" type="button">全部 ${allProjs.length} 个项目 ›</button>
    </div>
    <div class="app-grid">
      ${projs
        .map((p) => {
          const href = safeHref(p.url);
          return href
            ? `<a class="app-tile" href="${esc(href)}" target="_blank" rel="noopener">
                <div><b>${esc(p.name)}</b><span>${esc(p.status || '本地项目')} · ${esc(href.replace(/^https?:\/\//i, ''))}</span></div>
                <span class="app-arrow">›</span>
              </a>`
            : `<button class="app-tile" data-act="proj:${esc(p.id)}" type="button" style="text-align:left;cursor:pointer">
                <div><b>${esc(p.name)}</b><span>${esc(p.status || '本地项目')}</span></div>
                <span class="app-arrow">›</span>
              </button>`;
        })
        .join('') || '<p class="view-sub">工作区暂无项目目录</p>'}
    </div>`
  );
}

// ───────────────── 视图 2：本地会话与右侧实时消息流预览 ─────────────────
async function selectSessionForPreview(sid) {
  if (!sid) return;
  state.selectedSid = sid;
  state.previewLoading = true;
  renderSessionPreviewPane();
  const data = await fetchJSON('/api/session-preview?sid=' + encodeURIComponent(sid));
  if (state.selectedSid === sid) {
    state.sessionPreview = data;
    state.previewLoading = false;
    renderSessionPreviewPane();
    if (state.view === 'work') renderWorkListOnly();
  }
}

function renderSessionPreviewPane() {
  const box = $('#sessionPreviewBox');
  const sub = $('#previewSub');
  if (!box) return;
  const sessList = (state.live?.sessions || state.town?.sessions || {}).sessions || [];
  if (!sessList.length) {
    if (sub) setHTML(sub, '等待本地会话产生');
    setHTML(
      box,
      `<p class="view-sub" style="padding:14px 4px;line-height:1.6">本机暂无 AI 会话日志。在 Antigravity、Claude Code 或 Codex CLI 中发起对话后，点击左侧会话即可在此实时预览最近消息流。</p>`
    );
    return;
  }
  if (state.previewLoading) {
    if (sub) setHTML(sub, '正在读取本地会话轨迹…');
    setHTML(box, `<p class="view-sub" style="padding:14px 4px">正在加载会话消息流…</p>`);
    return;
  }
  const pv = state.sessionPreview;
  if (!pv || !pv.ok || pv.sid !== state.selectedSid) {
    if (sub) setHTML(sub, '点击左侧任意会话加载最近消息流');
    setHTML(box, `<p class="view-sub" style="padding:14px 4px">在左侧选择一条会话即可预览最近提问与回复。</p>`);
    return;
  }
  if (sub) {
    setHTML(
      sub,
      `${esc(pv.agent || 'Antigravity')}${pv.project ? ' · ' + esc(pv.project) : ''} · 共 ${pv.totalTurns || 0} 条消息`
    );
  }
  const msgs = pv.messages || [];
  if (!msgs.length) {
    setHTML(box, `<p class="view-sub" style="padding:14px 4px">该会话暂无可展示的文本消息。</p>`);
    return;
  }
  setHTML(
    box,
    msgs
      .map((m) => {
        const isUser = m.role === 'user';
        return `<div class="feed-item" style="display:block;padding:12px 14px;border-radius:12px;margin-bottom:8px;background:${isUser ? 'rgba(0,113,227,0.06)' : 'rgba(0,0,0,0.025)'}">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
            <span class="tag ${isUser ? 'is-run' : ''}">${isUser ? '用户提问' : 'AI 回复'}</span>
            <span class="feed-time">${esc(m.time || '')}</span>
          </div>
          <div style="font-size:13.5px;line-height:1.6;white-space:pre-wrap;word-break:break-word;color:var(--ink,#1d1d1f)">${esc(m.text)}</div>
        </div>`;
      })
      .join('')
  );
}

function renderWorkListOnly() {
  const sess = state.live?.sessions || state.town?.sessions || {};
  const sessList = sess.sessions || [];
  setHTML($('#agySub'), `共扫描到最近 ${sessList.length} 个本地会话，点击任意一行在右侧预览对话`);
  setHTML(
    $('#agyList'),
    sessList
      .slice(0, 24)
      .map((s) => {
        const busy = s.status === 'busy';
        const isSel = s.sid === state.selectedSid;
        return `<li class="feed-item is-click" data-sid="${esc(s.sid)}" style="${isSel ? 'background:rgba(0,113,227,0.08);border-radius:10px;padding-left:10px;padding-right:10px' : ''}">
          <span class="tag ${busy ? 'is-run' : ''}">${busy ? '运行中' : (s.agent || '会话')}</span>
          <div style="min-width:0">
            <div class="feed-title">${esc(s.title || '未命名会话')}</div>
            <div class="feed-meta">${esc(s.machineName || NODE_META[s.machine]?.name || s.machine)}${s.project ? ' · ' + esc(s.project) : ''}</div>
          </div>
          <span class="feed-time">${esc(ago(s.lastActivity))}</span>
        </li>`;
      })
      .join('') || '<p class="view-sub" style="padding:10px 0">暂无本地会话记录</p>'
  );
}

function renderWork() {
  const sess = state.live?.sessions || state.town?.sessions || {};
  const sessList = sess.sessions || [];
  const rawUsageDays = state.usage?.days || [];
  const todayTokens = Number((rawUsageDays[rawUsageDays.length - 1] || {}).total_tokens || 0);
  const fmtTok = todayTokens >= 1e6 ? (todayTokens / 1e6).toFixed(1) + 'M' : (todayTokens >= 1e3 ? Math.round(todayTokens / 1e3) + 'K' : String(todayTokens));

  setHTML(
    $('#workKpiPanel'),
    `<div class="kpi-strip is-plain">
      <div class="kpi-cell"><span>正在运行会话</span><b>${sess.counts?.busy ?? 0}</b><div class="kpi-note">24h 共活跃 ${sess.counts?.sessions24h ?? sessList.length} 个</div></div>
      <div class="kpi-cell"><span>本地会话总数</span><b>${sess.counts?.total ?? sessList.length}</b><div class="kpi-note">Antigravity / Claude / Codex</div></div>
      <div class="kpi-cell"><span>今日 Token 吞吐</span><b>${fmtTok}</b><div class="kpi-note">本机实时统计</div></div>
      <div class="kpi-cell"><span>在线节点</span><b>${NODE_ORDER.filter((id) => isOnline(id)).length}</b><div class="kpi-note">共配置 ${NODE_ORDER.length} 台设备</div></div>
    </div>`
  );

  if (!state.selectedSid && sessList.length > 0) {
    state.selectedSid = sessList[0].sid;
    selectSessionForPreview(state.selectedSid);
  } else if (state.selectedSid && (!state.sessionPreview || state.sessionPreview.sid !== state.selectedSid)) {
    selectSessionForPreview(state.selectedSid);
  }

  renderWorkListOnly();
  renderSessionPreviewPane();
}

// ───────────────── 视图 3：能力与项目 ─────────────────
function renderMatrix() {
  const projs = state.projects?.projects || [];
  const cards = state.caps?.cards || [];
  const wired = cards.filter((c) => c.state === 'ok' || (c.runs_7d || 0) > 0).length;
  setHTML($('#matrixSub'), `共 ${projs.length} 个现役独立项目 · ${wired}/${cards.length} 项自动化能力已接通`);

  setHTML(
    $('#projectRows'),
    projs
      .map((p) => {
        const active = String(p.status || '').includes('活跃') || (p.units_on || 0) > 0;
        const cleanGoal = String(p.goal || '').replace('纯黑总控台', '苹果风总控台');
        return `<li class="proj-row" data-act="proj:${esc(p.id)}">
          <span class="tag ${active ? 'is-run' : ''}">${esc(p.status || (active ? '活跃运行' : '常驻值守'))}</span>
          <span class="proj-name">${esc(p.name)}</span>
          <span class="proj-goal">${esc(cleanGoal)}</span>
          <span class="proj-right">
            <span>${p.units_on ?? 0}/${(p.units || []).length} 在岗</span>
            ${safeHref(p.url) ? `<a href="${esc(safeHref(p.url))}" target="_blank" rel="noopener" data-stop="1">打开 ›</a>` : ''}
          </span>
        </li>`;
      })
      .join('')
  );

  const active7d = cards.filter((c) => (c.runs_7d || 0) > 0).length;
  setHTML($('#capSub'), `近 7 天共 ${active7d} 项能力产生真实执行记录`);
  setHTML(
    $('#capGrid'),
    cards
      .map((c) => {
        const hasRuns = c.runs_7d != null;
        const n = c.runs_7d ?? 0;
        const uIds = c.units || [];
        const onCnt = uIds.filter((uid) => state.unitMap[uid]?.state === 'on').length;
        const unitLabel = uIds.length ? `${onCnt}/${uIds.length} 在岗` : '按需直调';
        return `<button class="cap-card" data-act="cap:${esc(c.id)}" type="button">
          <div class="cap-top">
            <b>${esc(c.name)}</b>
            <span class="cap-runs ${hasRuns && n > 0 ? '' : 'is-zero'}">${hasRuns ? `近 7 日 ${n} 次` : '常驻就绪'}</span>
          </div>
          <div class="cap-desc">${esc(c.what)}</div>
          <div class="cap-foot">
            <span>触发：${esc(c.trigger)}</span>
            <span>${unitLabel}</span>
          </div>
        </button>`;
      })
      .join('')
  );
}

// ───────────────── 视图 4：排班与睡眠 ─────────────────
function renderSchedule() {
  const sc = state.schedule || {};
  const rawItems = sc.items || [];
  const now = new Date();
  const nowMin = now.getHours() * 60 + now.getMinutes();

  const laneOf = (it) => {
    if (/备份|归档|清理/.test(it.name || '')) return 2;
    if (/日报|推送|通知|统计/.test(it.name || '')) return 1;
    return 0;
  };
  const laneNames = ['系统巡检与守护', '数据采集与报表', '备份与归档维护'];
  const laneBuckets = [[], [], []];
  const flatPoints = [];

  for (const it of rawItems) {
    const times = it.times || [];
    if (!times.length || times.length > 8) continue;
    const ln = laneOf(it);
    times.forEach((m, idx) => {
      const tStr = it.times_text?.[idx] || `${pad2(Math.floor(m / 60))}:${pad2(m % 60)}`;
      const past = m <= nowMin;
      const xPct = (m / 1440) * 100;
      const nearby = laneBuckets[ln].filter((p) => Math.abs(p.xPct - xPct) < 1.35);
      const offset = nearby.length ? (nearby.length % 2 === 1 ? -9 : 9) * Math.ceil(nearby.length / 2) : 0;
      const pt = {
        min: m,
        time: tStr,
        past,
        name: it.name,
        job: it.job || it.name,
        machine: it.machine,
        unit_id: it.unit,
        xPct,
        yOff: Math.max(-13, Math.min(13, offset)),
      };
      laneBuckets[ln].push(pt);
      flatPoints.push(pt);
    });
  }
  flatPoints.sort((a, b) => a.min - b.min);
  const nextJob = flatPoints.find((e) => !e.past) || flatPoints[0];

  setHTML(
    $('#timelinePanel'),
    `<div class="panel-head">
      <div><h2>今日 24 小时排班轴<span class="panel-sub">共 ${flatPoints.length} 个定点班次，点击圆点查看守护服务</span></h2></div>
    </div>
    <div class="tl-box">
      <div class="tl-lanes">
        <div class="tl-now" style="left:calc(118px + (100% - 118px) * ${(nowMin / 1440).toFixed(4)})"><span>${pad2(Math.floor(nowMin / 60))}:${pad2(nowMin % 60)}</span></div>
        ${laneNames
          .map(
            (nm, idx) => `<div class="tl-lane">
            <div class="tl-label">${nm}</div>
            <div class="tl-track">
              ${laneBuckets[idx]
                .map(
                  (pt) =>
                    `<button class="tl-dot ${pt.past ? '' : 'is-future'}" style="left:${pt.xPct.toFixed(2)}%;top:calc(50% + ${pt.yOff}px)" title="${esc(pt.time)} · ${esc(pt.name)}（${esc(NODE_META[pt.machine]?.name || pt.machine)}）" data-act="unit:${esc(pt.unit_id)}" type="button"></button>`
                )
                .join('')}
            </div>
          </div>`
          )
          .join('')}
      </div>
      <div class="tl-hours"><span>00:00</span><span>04:00</span><span>08:00</span><span>12:00</span><span>16:00</span><span>20:00</span><span>24:00</span></div>
    </div>
    ${nextJob ? `<div class="tl-next"><span>下一班触发：<b>${esc(nextJob.name)}</b>（${esc(NODE_META[nextJob.machine]?.name || nextJob.machine)}）</span><b>${esc(nextJob.time)}</b></div>` : ''}`
  );

  const residentUnits = (state.town?.crew || []).filter((u) => u.state === 'on');
  setHTML(
    $('#sleepFullPanel'),
    `<div class="panel-head">
      <div><h2>常驻守护服务状态<span class="panel-sub">当前共 ${residentUnits.length} 项后台服务在岗运行</span></h2></div>
    </div>
    <ul class="feed-list">
      ${residentUnits
        .slice(0, 8)
        .map(
          (u) => `<li class="feed-item is-click" data-act="unit:${esc(u.id)}">
          <span class="tag is-run">在岗</span>
          <div style="min-width:0">
            <div class="feed-title">${esc(u.job || u.name)}</div>
            <div class="feed-meta">${esc(NODE_META[u.machine]?.name || u.machine)}${u.ports?.[0] ? ` · :${u.ports[0]}` : ''}</div>
          </div>
          <span class="feed-time">${esc(u.schedule || '常驻')}</span>
        </li>`
        )
        .join('') || '<p class="view-sub" style="padding:10px 0">当前无常驻服务</p>'}
    </ul>`
  );

  const pushItems = rawItems.slice().sort((a, b) => (a.times?.[0] ?? 9999) - (b.times?.[0] ?? 9999));

  setHTML(
    $('#pushPanel'),
    `<div class="panel-head">
      <div><h2>定点定时任务排班<span class="panel-sub">按今日触发时间顺序排列</span></h2></div>
    </div>
    <ul class="feed-list">
      ${pushItems
        .slice(0, 10)
        .map((p) => {
          const sent = p.last?.ts ? dayHm(p.last.ts * 1000) : p.next_text || '待触发';
          const st = p.last?.text ? ` · ${p.last.text}` : '';
          return `<li class="feed-item">
            <span class="tag">${esc(p.times_text?.[0] || '定时')}</span>
            <div style="min-width:0">
              <div class="feed-title">${esc(p.name)}</div>
              <div class="feed-meta">${esc(sent)}${esc(st)}</div>
            </div>
          </li>`;
        })
        .join('') || '<p class="view-sub" style="padding:10px 0">当前无定点排班任务</p>'}
    </ul>`
  );

  const patrols = sc.patrols || [];
  setHTML(
    $('#patrolPanel'),
    `<div class="panel-head">
      <div><h2>高频后台巡逻哨兵<span class="panel-sub">${patrols.length} 个分钟级与小时级常驻循环任务</span></h2></div>
    </div>
    <div class="unit-grid">
      ${patrols
        .map(
          (p) => `<button class="unit-tile" data-act="unit:${esc(p.unit)}" type="button">
          <span class="u-pip ${p.state === 'on' ? 'is-on' : p.state === 'sick' ? 'is-err' : ''}"></span>
          <div>
            <b>${esc(p.job)}</b>
            <small>${esc(NODE_META[p.machine]?.name || p.machine)} · ${esc(p.schedule || '')}${p.today?.n != null ? ` · 今日约 ${p.today.n} 次` : ''}</small>
          </div>
        </button>`
        )
        .join('')}
    </div>`
  );
}

// ───────────────── 视图 5：机房画廊（继承 fleet 轮播与对比） ─────────────────
let galBuilt = false;
let galSlides = [];
let fanAngle = 0;

function ensureGalleryBuilt() {
  if (galBuilt) return;
  const track = $('#galTrack');
  const dots = $('#infraDots');
  if (!track || !dots) return;
  track.innerHTML = '';
  dots.innerHTML = '';
  galSlides = [];

  NODE_ORDER.forEach((id, i) => {
    const m = NODE_META[id];
    const slide = document.createElement('div');
    slide.className = 'gal-slide';
    slide.dataset.gidx = String(i);

    const prod = document.createElement('div');
    prod.className = 'gal-prod';
    let fans = [];
    if (m.nas) {
      prod.innerHTML = nasHeroChassisHTML(id, m.nas);
    } else {
      const img = document.createElement('img');
      img.className = 'base';
      img.src = m.img;
      img.alt = m.name;
      img.draggable = false;
      prod.appendChild(img);
      fans = (m.fans || []).map((f) => {
        const fi = document.createElement('img');
        fi.className = 'fan';
        fi.src = f.src;
        fi.alt = '';
        fi.draggable = false;
        fi.style.left = f.left + '%';
        fi.style.top = f.top + '%';
        fi.style.width = f.width + '%';
        prod.appendChild(fi);
        return fi;
      });
    }
    slide.appendChild(prod);
    track.appendChild(slide);
    galSlides.push({ id, el: slide, prod, fans });

    const dot = document.createElement('button');
    dot.type = 'button';
    dot.className = 'dot';
    dot.dataset.iidx = String(i);
    dot.setAttribute('aria-label', m.name);
    dots.appendChild(dot);
  });

  // 鼠标/触控横向拖拽切机（fleet 同款阻尼回弹）
  const stage = $('#galStage');
  let drag = null;
  stage.addEventListener('pointerdown', (e) => {
    if (e.button && e.button !== 0) return;
    drag = { x0: e.clientX, dx: 0, moved: false, pid: e.pointerId };
    stage.setPointerCapture?.(e.pointerId);
  });
  stage.addEventListener('pointermove', (e) => {
    if (!drag) return;
    drag.dx = e.clientX - drag.x0;
    if (Math.abs(drag.dx) > 6) drag.moved = true;
    layoutGallery(drag.dx * 0.65, true);
  });
  const endDrag = () => {
    if (!drag) return;
    const { dx, moved } = drag;
    drag = null;
    if (moved && Math.abs(dx) > 48) {
      state.infraIdx = Math.max(0, Math.min(NODE_ORDER.length - 1, state.infraIdx + (dx < 0 ? 1 : -1)));
      renderInfra(true);
    } else {
      layoutGallery(0, false);
    }
  };
  stage.addEventListener('pointerup', endDrag);
  stage.addEventListener('pointercancel', endDrag);
  stage.addEventListener('click', (e) => {
    const sl = e.target.closest('.gal-slide');
    if (sl && Number(sl.dataset.gidx) !== state.infraIdx) {
      state.infraIdx = Number(sl.dataset.gidx);
      renderInfra(true);
    }
  });

  galBuilt = true;
}

function layoutGallery(dx = 0, dragging = false) {
  if (!galBuilt) return;
  const stage = $('#galStage');
  const W = stage?.clientWidth || 960;
  const spacing = Math.min(W * 0.38, 480);
  galSlides.forEach((s, i) => {
    const off = i - state.infraIdx;
    const a = Math.abs(off);
    const scale = a === 0 ? 1 : 0.56;
    const x = off * spacing + dx;
    s.el.style.transition = dragging ? 'none' : '';
    s.el.style.transform = `translateX(calc(-50% + ${x.toFixed(1)}px)) scale(${scale})`;
    s.el.style.opacity = String(a === 0 ? 1 : a === 1 ? 0.44 : 0);
    s.el.classList.toggle('is-side', a === 1);
    s.el.style.pointerEvents = a <= 1 ? 'auto' : 'none';
    s.el.style.zIndex = String(10 - a);
    s.prod.classList.toggle('is-off', isStandby(s.id));
    if (NODE_META[s.id].nas) {
      s.prod.innerHTML = nasHeroChassisHTML(s.id, NODE_META[s.id].nas);
    }
  });
  $$('#infraDots .dot').forEach((d, i) => d.classList.toggle('is-on', i === state.infraIdx));
  const prev = $('#infraPrev'),
    next = $('#infraNext');
  if (prev) prev.disabled = state.infraIdx === 0;
  if (next) next.disabled = state.infraIdx === NODE_ORDER.length - 1;
}

function machineGalleryStats(id) {
  const sb = isStandby(id);
  const ms = machState(id);
  if (sb) {
    return [
      { lbl: '运行状态', val: '待命', unit: '', note: '按需开机', meter: null },
      { lbl: '在岗服务', val: '0', unit: `/ ${ms.count || 0}`, note: '常驻已迁出', meter: null },
      { lbl: '节点定位', val: '备用', unit: '', note: '保留环境', meter: null },
      { lbl: '网络状态', val: '离线', unit: '', note: '零误报', meter: null },
      { lbl: '唤醒策略', val: '按需', unit: '', note: '手动或远程', meter: null },
    ];
  }
  if (isMacNode(id)) {
    const cpu = statVal(id, 'CPU');
    const mem = statVal(id, '内存');
    const gpu = statVal(id, 'GPU');
    const cpuN = Number(cpu?.value ?? 0);
    const gpuN = Number(gpu?.value ?? 0);
    const memTot = mem?.unit ? parseFloat(mem.unit.replace(/[^\d.]/g, '')) || 64 : 64;
    const memPct = mem?.value ? Math.round((Number(mem.value) / memTot) * 100) : 0;
    const disks = state.town?.disks?.[id] || [];
    const primaryDisk = disks.find((v) => v.mount !== '/') || disks[0];
    const [dVal, dUnit] = normDiskUnit(primaryDisk?.avail);
    const diskCell = primaryDisk
      ? {
          lbl: primaryDisk.mount === '/' ? '系统盘可用' : `${primaryDisk.mount.split('/').pop()} 可用`,
          val: dVal,
          unit: dUnit,
          note: `已用 ${primaryDisk.pct ?? 0}%`,
          meter: primaryDisk.pct ?? 0,
        }
      : { lbl: '内置盘可用', val: statVal(id, '磁盘可用')?.value ?? '—', unit: 'GB', note: '系统与服务', meter: null };
    const memLabel = isAppleMac(id) ? '统一内存' : '系统内存';
    return [
      { lbl: '处理器', val: cpu?.value ?? '—', unit: '%', note: cpu?.note || '实时负载', meter: cpuN },
      { lbl: memLabel, val: mem?.value ?? '—', unit: 'GB', note: `共 ${memTot} GB`, meter: memPct },
      { lbl: '图形核心', val: gpu?.value ?? '—', unit: '%', note: gpu?.note || '实时负载', meter: gpuN },
      diskCell,
      { lbl: '在岗服务', val: String(ms.on || 0), unit: `/ ${ms.count || 0}`, note: '守护与定时', meter: null },
    ];
  }
  if (isGpuNode(id)) {
    const g = hwOf(id)?.gpu || {};
    const u = g.util != null ? Math.round(g.util) : 0;
    const memU = g.mem_used ? (g.mem_used / 2 ** 30).toFixed(1) : '—';
    const memT = g.mem_total ? Math.round(g.mem_total / 2 ** 30) : 32;
    const memP = g.mem_used && g.mem_total ? Math.round((g.mem_used / g.mem_total) * 100) : 0;
    return [
      { lbl: 'GPU 利用率', val: String(u), unit: '%', note: 'CUDA / OptiX', meter: u },
      { lbl: '显存占用', val: memU, unit: 'GB', note: `共 ${memT} GB`, meter: memP },
      { lbl: '核心温度', val: g.temp != null ? String(Math.round(g.temp)) : '—', unit: '°C', note: '风冷散热', meter: null },
      { lbl: '实时功耗', val: g.power != null ? String(Math.round(g.power)) : '—', unit: 'W', note: '整卡供电', meter: null },
      { lbl: '在岗服务', val: String(ms.on || 0), unit: `/ ${ms.count || 0}`, note: '渲染守护', meter: null },
    ];
  }
  const hx = hwOf(id) || {};
  const io = (hx.disks || []).reduce((a, d) => a + (d.read || 0) + (d.write || 0), 0);
  const net = (hx.net_rx || 0) + (hx.net_tx || 0);
  const [ioV, ioU] = fmtRate(io);
  const [ntV, ntU] = fmtRate(net);
  const memP = hx.mem_used && hx.mem_total ? Math.round((hx.mem_used / hx.mem_total) * 100) : 0;
  return [
    { lbl: '处理器', val: String(hx.cpu ?? '—'), unit: '%', note: '阵列控制器', meter: Number(hx.cpu || 0) },
    { lbl: '内存占用', val: hx.mem_used ? (hx.mem_used / 2 ** 30).toFixed(1) : '—', unit: 'GB', note: `共 ${hx.mem_total ? Math.round(hx.mem_total / 2 ** 30) : '—'} GB`, meter: memP },
    { lbl: '磁盘总读写', val: ioV, unit: ioU, note: '实时吞吐', meter: null },
    { lbl: '网络吞吐', val: ntV, unit: ntU, note: '局域网传输', meter: null },
    { lbl: '驻机任务', val: String(ms.on || 0), unit: `/ ${ms.count || 0}`, note: '定时与容器', meter: null },
  ];
}

const KIND_ORDER = [
  ['problem', '待处理与异常'],
  ['resident', '常驻核心服务'],
  ['patrol', '高频后台巡逻'],
  ['cron', '定时排班任务'],
  ['manual', '按需手动工具'],
];
function kindKeyOf(u) {
  if (u.state === 'sick' || waitReason(u)) return 'problem';
  if (u.schedule === '常驻') return 'resident';
  if (/^每 \d+ (秒|分钟)|每小时/.test(u.schedule || '')) return 'patrol';
  if (/每天|每周|每月|登录时/.test(u.schedule || '')) return 'cron';
  return 'manual';
}

function buildRosterHTML(machId) {
  const units = (state.town?.crew || []).filter((u) => u.machine === machId);
  const buckets = Object.fromEntries(KIND_ORDER.map(([k]) => [k, []]));
  for (const u of units) buckets[kindKeyOf(u)].push(u);

  const groups = KIND_ORDER.filter(([k]) => buckets[k].length)
    .map(([k, title], idx) => {
      const list = buckets[k];
      const openAttr = k === 'problem' || k === 'resident' || idx === 0 ? 'open' : '';
      return `<details class="roster-group" ${openAttr}>
        <summary>${esc(title)}<span>${list.length} 项</span></summary>
        <div class="unit-grid">
          ${list
            .map((u) => {
              const w = waitReason(u);
              const [, pipCls] = w ? [w, 'is-warn'] : STATE_INFO[u.state] || ['', ''];
              const sub = w || (u.state === 'sick' ? '异常' : u.ports?.[0] ? `:${u.ports[0]}` : u.schedule || '待命');
              return `<button class="unit-tile" data-act="unit:${esc(u.id)}" type="button">
                <span class="u-pip ${pipCls}"></span>
                <div>
                  <b>${esc(u.job)}</b>
                  <small>${esc(state.badges[u.id] || '')} · ${esc(sub)}</small>
                </div>
              </button>`;
            })
            .join('')}
        </div>
      </details>`;
    })
    .join('');

  const onN = units.filter((u) => u.state === 'on').length;
  return `<div class="panel-head">
      <div><h2>驻机服务名册<span class="panel-sub">共 ${units.length} 项 · 在岗 ${onN} 项</span></h2></div>
    </div>
    ${groups || '<p class="view-sub">当前节点暂无登记任务</p>'}`;
}

function updateInfraLiveNumbers() {
  if (state.view !== 'infra' || state.infraMode !== 'stage') return;
  const id = NODE_ORDER[state.infraIdx];
  const meta = NODE_META[id];
  const sb = isStandby(id);

  setHTML($('#infraEyebrow'), sb ? '按需待命节点' : '在线现役节点');
  setHTML($('#infraTitle'), meta.name);
  setHTML($('#infraSub'), sb ? `${meta.role} · 当前关机待命` : meta.role);

  const volStrip = $('#infraNasVols');
  if (meta.nas) {
    const vols = (hwOf(id)?.vols || []).filter((v) => v.mount !== '/');
    volStrip.hidden = !vols.length;
    setHTML(
      volStrip,
      vols
        .map((v) => {
          const pct = Math.round((v.used / v.total) * 100);
          return `<div class="nv-box">
            <div class="nv-top"><span>${esc(v.mount.split('/').pop())}</span><span>${pct}%</span></div>
            <div class="nv-bar"><i class="${pct >= 88 ? 'is-hot' : ''}" style="width:${pct}%"></i></div>
            <div class="nv-sub">剩 ${esc(fmtBytes(v.avail))} / 共 ${esc(fmtBytes(v.total))}</div>
          </div>`;
        })
        .join('')
    );
  } else {
    volStrip.hidden = true;
  }

  const stats = machineGalleryStats(id);
  setHTML(
    $('#infraStats'),
    stats
      .map(
        (s) => `<div class="g-stat">
        <p class="g-stat-lbl">${esc(s.lbl)}</p>
        <p class="g-stat-num">${esc(s.val)}${s.unit ? `<small>${esc(s.unit)}</small>` : ''}</p>
        <p class="g-stat-note">${esc(s.note)}</p>
        ${s.meter != null ? `<div class="g-meter"><span class="${s.meter >= 88 ? 'is-hot' : ''}" style="width:${Math.max(4, Math.min(100, s.meter))}%"></span></div>` : ''}
      </div>`
      )
      .join('')
  );
}

function renderInfraCompare() {
  const heads = NODE_ORDER.map((id) => {
    const m = NODE_META[id];
    const sb = isStandby(id);
    return `<div class="cmp-head ${sb ? 'is-off' : ''}" data-goinfra="${esc(id)}">
      <div class="cmp-img">${m.nas ? nasMiniChassisHTML(id, m.nas) : `<img src="${esc(m.img)}" alt="${esc(m.name)}">`}</div>
      <div class="cmp-name">${esc(m.name)}</div>
      <div class="cmp-sub">${esc(sb ? '休眠待命' : '在线运行')}</div>
    </div>`;
  }).join('');

  const row = (lbl, fn) =>
    `<div class="cmp-row-lbl">${esc(lbl)}</div>` +
    NODE_ORDER.map((id) => {
      const [v, u, na] = fn(id);
      return `<div class="cmp-val ${na ? 'is-na' : ''}">${esc(v)}${u ? `<small>${esc(u)}</small>` : ''}</div>`;
    }).join('');

  setHTML(
    $('#infraCompareWrap'),
    `<div class="panel-head">
      <div><h2>${NODE_ORDER.length} 节点参数总览<span class="panel-sub">点击任意设备进入单机画廊与服务名册</span></h2></div>
    </div>
    <div class="cmp-scroll"><div class="cmp-table" style="grid-template-columns:160px repeat(${NODE_ORDER.length}, minmax(130px, 1fr))">
      <div class="cmp-corner"></div>
      ${heads}
      ${row('处理器负载', (id) => {
        if (isStandby(id)) return ['—', '', true];
        if (isMacNode(id)) return [statVal(id, 'CPU')?.value ?? '—', '%'];
        return [hwOf(id)?.cpu ?? '—', '%'];
      })}
      ${row('统一内存 / 显存占用', (id) => {
        if (isStandby(id)) return ['—', '', true];
        if (isMacNode(id)) return [statVal(id, '内存')?.value ?? '—', isAppleMac(id) ? 'GB 统一' : 'GB 内存'];
        if (isGpuNode(id)) {
          const g = hwOf(id)?.gpu;
          return [g?.mem_used ? (g.mem_used / 2 ** 30).toFixed(1) : '—', 'GB 显存'];
        }
        const hx = hwOf(id);
        return [hx?.mem_used ? (hx.mem_used / 2 ** 30).toFixed(1) : '—', 'GB'];
      })}
      ${row('图形核心 / 磁盘读写', (id) => {
        if (isStandby(id)) return ['—', '', true];
        if (isMacNode(id)) return [statVal(id, 'GPU')?.value ?? '—', '% GPU'];
        if (isGpuNode(id)) return [hwOf(id)?.gpu?.util != null ? Math.round(hwOf(id).gpu.util) : '—', '% GPU'];
        const io = (hwOf(id)?.disks || []).reduce((a, d) => a + (d.read || 0) + (d.write || 0), 0);
        return fmtRate(io);
      })}
      ${row('在岗守护任务', (id) => {
        const ms = machState(id);
        return isStandby(id) ? ['待命', '', true] : [String(ms.on || 0), `/ ${ms.count || 0}`];
      })}
    </div></div>`
  );
}

function renderInfra() {
  $$('#infraSeg .seg-btn').forEach((b) => b.classList.toggle('is-on', b.dataset.imode === state.infraMode));
  syncInfraSeg();

  const stageWrap = $('#infraStageWrap');
  const cmpWrap = $('#infraCompareWrap');
  if (state.infraMode === 'compare') {
    stageWrap.hidden = true;
    cmpWrap.hidden = false;
    renderInfraCompare();
    return;
  }

  stageWrap.hidden = false;
  cmpWrap.hidden = true;
  ensureGalleryBuilt();
  layoutGallery(0, false);
  updateInfraLiveNumbers();

  const id = NODE_ORDER[state.infraIdx];
  const hubBox = $('#infraHubRuns');
  const hm2 = (state.hub?.machines || []).find((m) => m.id === id);
  const runningHere = (state.hub?.running || []).filter((r) => (r.machine_name || r.machine) === hm2?.name);
  if (hm2 && runningHere.length) {
    hubBox.hidden = false;
    setHTML(
      hubBox,
      `<div class="panel-head"><h2>派活中枢正在本机执行</h2></div>
      <div class="unit-grid">${runningHere
        .map((r) => `<button class="unit-tile" data-act="hub" type="button"><span class="u-pip is-on"></span><div><b>${esc(r.title)}</b><small>${esc(r.kind_name || '')}</small></div></button>`)
        .join('')}</div>`
    );
  } else {
    hubBox.hidden = true;
  }

  setHTML($('#infraRoster'), buildRosterHTML(id));
}

// ───────────────── 右侧详情抽屉 ─────────────────
function openDrawer(kicker, html, key = '') {
  state.drawerKey = key;
  setHTML($('#drawerKicker'), kicker);
  setHTML($('#drawerBody'), html);
  $('#drawerBackdrop').hidden = false;
  const dr = $('#detailDrawer');
  dr.hidden = false;
  dr.setAttribute('aria-hidden', 'false');
}

function closeDrawer() {
  state.drawerKey = '';
  $('#drawerBackdrop').hidden = true;
  const dr = $('#detailDrawer');
  dr.hidden = true;
  dr.setAttribute('aria-hidden', 'true');
}

$('#drawerClose')?.addEventListener('click', closeDrawer);
$('#drawerBackdrop')?.addEventListener('click', closeDrawer);

const kv = (k, v) => (v !== undefined && v !== null && v !== '' ? `<div><dt>${esc(k)}</dt><dd>${v}</dd></div>` : '');

function buildUnitDrawer(u) {
  const iss = state.town?.health?.issues || {};
  const myIssue = u.issue_key && !isDiskIssueResolved(u.issue_key) && iss[u.issue_key];
  const w = waitReason(u);
  const [stTxt] = w ? [w] : STATE_INFO[u.state] || ['未知'];
  return `<h2>${esc(u.job)}</h2>
    <p class="d-desc">${esc(u.name)}${u.desc ? ' · ' + esc(u.desc) : ''}</p>
    ${myIssue ? `<div class="d-diag">巡检诊断：${esc(myIssue.detail)}</div>` : ''}
    <dl class="kv-list">
      ${kv('当前状态', esc(stTxt))}
      ${kv('所属节点', esc(NODE_META[u.machine]?.name || u.machine))}
      ${kv('任务工号', esc(state.badges[u.id] || '—'))}
      ${kv('排班周期', esc(u.schedule || '手动'))}
      ${kv('今日执行', u.today?.n != null ? `${u.today.n} 次` : esc(u.today?.basis || ''))}
      ${kv('累计拉起', u.total?.n != null ? `${u.total.n} 次` : '')}
      ${kv('最近活跃', u.last ? `${esc(dayHm(u.last.ts * 1000))} · ${esc(u.last.text)}` : '')}
      ${kv('监听端口', u.ports?.length ? u.ports.map((p) => `<code>:${p}</code>`).join(' ') : '')}
      ${kv('服务标识', `<code>${esc(u.key)}</code>`)}
      ${kv('日志文件', u.log ? `<code>${esc(u.log)}</code>` : '')}
    </dl>`;
}

function buildTicketDrawer(t) {
  return `<h2>${esc(t.title)}</h2>
    <p class="d-desc">${esc(t.bot_name)} · ${esc(t.category)} · ${esc(t.stage)}</p>
    <dl class="kv-list">
      ${kv('发起时间', esc(dayHm(t.started)))}
      ${kv('最后更新', esc(dayHm(t.updated)))}
      ${kv('对话轮数', `${t.turns || 1} 轮`)}
      ${kv('处理结果', esc(t.outcome || '—'))}
    </dl>
    <div class="d-sec">
      <h3>对话记录</h3>
      ${(t.messages || [])
        .map(
          (m) => `<div class="d-row" style="display:block">
          <small>${m.dir === 'in' ? '用户' : esc(t.bot_name)} · ${esc(hm(m.ts))}</small>
          <div style="margin-top:3px">${esc(m.text)}</div>
        </div>`
        )
        .join('')}
    </div>`;
}

function buildProjectDrawer(p) {
  const unitObjs = (p.units || []).map((uid) => (typeof uid === 'string' ? state.unitMap[uid] : uid)).filter(Boolean);
  return `<h2>${esc(p.name)}</h2>
    <p class="d-desc">${esc(String(p.goal || '').replace('纯黑总控台', '苹果风总控台'))}</p>
    ${safeHref(p.url) ? `<p style="margin-top:14px"><a class="btn btn-primary" href="${esc(safeHref(p.url))}" target="_blank" rel="noopener">打开工作台 ›</a></p>` : ''}
    <dl class="kv-list">
      ${kv('运行状态', esc(p.status))}
      ${kv('在岗服务', `${p.units_on ?? 0} / ${(p.units || []).length}`)}
    </dl>
    <div class="d-sec">
      <h3>关联守护服务</h3>
      ${unitObjs
        .map(
          (u) => `<div class="d-row">
          <div><b>${esc(u.job)}</b><small>${esc(NODE_META[u.machine]?.name || u.machine)} · ${esc(u.schedule || '')}</small></div>
          <button class="more-link" data-act="unit:${esc(u.id)}" type="button">查看 ›</button>
        </div>`
        )
        .join('')}
    </div>`;
}

function buildCapDrawer(c) {
  const unitObjs = (c.units || []).map((uid) => (typeof uid === 'string' ? state.unitMap[uid] : uid)).filter(Boolean);
  return `<h2>${esc(c.name)}</h2>
    <p class="d-desc">${esc(c.what)}</p>
    <dl class="kv-list">
      ${kv('触发口令', esc(c.trigger))}
      ${kv('近 7 日调用', `${c.runs_7d ?? 0} 次`)}
      ${kv('最近记录', c.last?.text ? `${esc(dayHm(c.last.ts * 1000))} · ${esc(c.last.text)}` : '')}
    </dl>
    <div class="d-sec">
      <h3>关联守护服务</h3>
      ${unitObjs
        .map(
          (u) => `<div class="d-row">
          <div><b>${esc(u.job)}</b><small>${esc(NODE_META[u.machine]?.name || u.machine)}</small></div>
          <button class="more-link" data-act="unit:${esc(u.id)}" type="button">查看 ›</button>
        </div>`
        )
        .join('') || '<p class="view-sub">纯指令触发型技能，按需直接执行</p>'}
    </div>`;
}

function buildHubDrawer() {
  const h = state.hub;
  if (!h) return '<p class="view-sub">正在读取派活中枢状态…</p>';
  const running = h.running || [];
  const appr = (h.jobs || []).filter((j) => j.status === 'awaiting_approval');
  const accs = h.usage?.accounts || [];
  const needRes = h.paused || h.hub_state === 'waiting_switch';

  return `<h2>派活与额度调度</h2>
    <p class="d-desc">${h.hub_state === 'standalone' ? '当前为单机直连模式（可在 config/hosts.json 配置 hub_url 接入独立调度中枢）' : (h.paused ? '当前已暂停自动派活' : '值守运行中')}</p>
    <div style="display:flex;gap:10px;margin-top:16px">
      <button class="btn btn-primary" data-hub="${needRes ? 'resume' : 'pause'}" type="button">${needRes ? '恢复派活' : '暂停派活'}</button>
      <button class="btn btn-secondary" data-hub="drain" type="button">排空队列</button>
    </div>

    ${
      appr.length
        ? `<div class="d-sec"><h3>待确认任务 (${appr.length})</h3>${appr
            .map(
              (j) => `<div class="d-row">
              <div><b>${esc(j.title)}</b><small>${esc(j.reason || '')}</small></div>
              <div style="display:flex;gap:6px">
                <button class="btn btn-primary btn-xs" data-hub="approve:${j.id}" type="button">批准</button>
                <button class="btn btn-secondary btn-xs" data-hub="reject:${j.id}" type="button">驳回</button>
              </div>
            </div>`
            )
            .join('')}</div>`
        : ''
    }

    <div class="d-sec">
      <h3>正在执行 (${running.length})</h3>
      ${
        running.length
          ? running
              .map(
                (r) => `<div class="d-row">
                <div><b>${esc(r.title)}</b><small>${esc(r.machine_name || r.machine)} · ${esc(r.kind_name || '')}</small></div>
                <button class="btn btn-secondary btn-xs" data-hub="stop:${r.id}" type="button">叫停</button>
              </div>`
              )
              .join('')
          : '<p class="view-sub">当前无后台在跑任务</p>'
      }
    </div>

    <div class="d-sec">
      <h3>订阅窗口余量</h3>
      ${accs
        .map((a) => {
          const wRem = Math.max(0, 100 - Math.round(a.weekly?.pct || 0));
          const fRem = Math.max(0, 100 - Math.round(a.five?.pct || 0));
          return `<div class="d-row">
            <div><b>${esc(a.label)}</b><small>5 小时窗口余量 ${fRem}%</small></div>
            <b>7 日余量 ${wRem}%</b>
          </div>`;
        })
        .join('')}
    </div>

    <div class="d-sec">
      <h3>算力节点开关</h3>
      ${(h.machines || [])
        .map(
          (m) => `<div class="d-row">
          <div><b>${esc(m.name)}</b><small>${m.online ? '在线' : '离线'}${m.note ? ' · ' + esc(m.note) : ''}</small></div>
          <button class="btn btn-secondary btn-xs" data-hub="toggle:machine:${m.id}:${m.enabled ? 0 : 1}" type="button">${m.enabled ? '已启用' : '已停用'}</button>
        </div>`
        )
        .join('')}
    </div>`;
}

function dispatchAction(spec) {
  if (!spec) return;
  const [kind, ...rest] = spec.split(':');
  const val = rest.join(':');
  if (kind === 'nav') {
    switchView(val);
  } else if (kind === 'infra') {
    state.infraMode = 'stage';
    state.infraIdx = Math.max(0, NODE_ORDER.indexOf(val));
    switchView('infra');
  } else if (kind === 'unit') {
    const u = state.unitMap[val];
    if (u) openDrawer('守护服务详情', buildUnitDrawer(u), 'unit:' + val);
  } else if (kind === 'preview') {
    state.selectedSid = val;
    switchView('work');
    selectSessionForPreview(val);
  } else if (kind === 'ticket') {
    const t = (state.tickets?.tickets || []).find((x) => String(x.id) === val);
    if (t) openDrawer('协作工单详情', buildTicketDrawer(t));
  } else if (kind === 'proj') {
    const p = (state.projects?.projects || []).find((x) => x.id === val);
    if (p) openDrawer('独立项目详情', buildProjectDrawer(p));
  } else if (kind === 'cap') {
    const c = (state.caps?.cards || []).find((x) => x.id === val);
    if (c) openDrawer('自动化能力详情', buildCapDrawer(c));
  } else if (kind === 'hub') {
    openDrawer('派活与额度', buildHubDrawer(), 'hub');
    loadHub();
  } else if (kind === 'issues') {
    const iss = Object.entries(state.town?.health?.issues || {}).filter(([k, v]) => v.level !== 'info' && !isDiskIssueResolved(k));
    openDrawer(
      '待处理事项',
      `<h2>系统待处理事项</h2>` +
        (iss
          .map(
            ([, v]) => `<div class="d-sec"><h3>${esc(v.name)}</h3><p class="view-sub">${esc(v.detail)}</p>${
              v.diagnosis?.cause ? `<p class="view-sub" style="margin-top:6px">原因：${esc(v.diagnosis.cause)}</p>` : ''
            }</div>`
          )
          .join('') || '<p class="view-sub">当前无异常</p>')
    );
  }
}

async function execHubOp(spec) {
  if (watchMode === 'viewer') return;
  const [op, a, b, c] = spec.split(':');
  let path = op,
    body = {};
  if (op === 'toggle') {
    path = 'toggle';
    body = { type: a, id: b, enabled: c === '1' };
  } else if (op === 'stop') {
    path = `runs/${a}/stop`;
  } else if (op === 'approve' || op === 'reject') {
    path = `jobs/${a}/${op}`;
  }
  try {
    const r = await fetch('/api/hub/' + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const d = await r.json().catch(() => ({}));
    showToast(d.message || d.error || (r.ok ? '已生效' : '请求失败'));
  } catch {
    showToast('派活中枢连接失败');
  }
  await loadHub();
}

// ───────────────── 事件委托与键盘快捷键 ─────────────────
document.addEventListener('click', (e) => {
  if (e.target.closest('[data-stop]')) return;

  const hubBtn = e.target.closest('[data-hub]');
  if (hubBtn && !hubBtn.disabled) {
    e.preventDefault();
    e.stopPropagation();
    execHubOp(hubBtn.dataset.hub);
    return;
  }

  const imgTrigger = e.target.closest('[data-img]');
  if (imgTrigger) {
    e.preventDefault();
    e.stopPropagation();
    $('#lightboxImg').src = imgTrigger.dataset.img;
    $('#lightbox').hidden = false;
    return;
  }

  const navBtn = e.target.closest('[data-nav]');
  if (navBtn) {
    e.preventDefault();
    closeDrawer();
    switchView(navBtn.dataset.nav);
    return;
  }

  const imodeBtn = e.target.closest('[data-imode]');
  if (imodeBtn) {
    state.infraMode = imodeBtn.dataset.imode;
    renderInfra();
    return;
  }

  const goInfra = e.target.closest('[data-goinfra]');
  if (goInfra) {
    state.infraMode = 'stage';
    state.infraIdx = Math.max(0, NODE_ORDER.indexOf(goInfra.dataset.goinfra));
    renderInfra();
    return;
  }

  const iidxBtn = e.target.closest('[data-iidx]');
  if (iidxBtn) {
    state.infraIdx = Number(iidxBtn.dataset.iidx);
    renderInfra();
    return;
  }

  const botBtn = e.target.closest('[data-bot]');
  if (botBtn) {
    state.botFilter = botBtn.dataset.bot;
    renderWork();
    return;
  }

  const stgBtn = e.target.closest('[data-tstage]');
  if (stgBtn) {
    state.ticketFilter = stgBtn.dataset.tstage;
    renderWork();
    return;
  }

  const sidRow = e.target.closest('[data-sid]');
  if (sidRow) {
    e.preventDefault();
    selectSessionForPreview(sidRow.dataset.sid);
    return;
  }

  const actEl = e.target.closest('[data-act]');
  if (actEl) {
    e.preventDefault();
    dispatchAction(actEl.dataset.act);
  }
});

$('#infraPrev')?.addEventListener('click', () => {
  if (state.infraIdx > 0) {
    state.infraIdx--;
    renderInfra();
  }
});
$('#infraNext')?.addEventListener('click', () => {
  if (state.infraIdx < NODE_ORDER.length - 1) {
    state.infraIdx++;
    renderInfra();
  }
});

$('#lightbox')?.addEventListener('click', () => {
  $('#lightbox').hidden = true;
});
$('#lightboxClose')?.addEventListener('click', () => {
  $('#lightbox').hidden = true;
});

// ───────────────── 全局搜索 ─────────────────
function buildSearchIndex() {
  const idx = [];
  for (const id of NODE_ORDER) {
    const m = NODE_META[id];
    idx.push({ title: m.name, sub: m.role, kind: '硬件设备', key: `${m.name} ${id} ${m.role}`.toLowerCase(), act: `infra:${id}` });
  }
  for (const p of state.projects?.projects || []) {
    idx.push({ title: p.name, sub: `${p.status} · ${p.goal}`, kind: '独立项目', key: `${p.name} ${p.id} ${p.goal} ${p.url || ''}`.toLowerCase(), act: `proj:${p.id}` });
  }
  for (const c of state.caps?.cards || []) {
    idx.push({ title: c.name, sub: c.what, kind: '自动化能力', key: `${c.name} ${c.id} ${c.what} ${c.trigger}`.toLowerCase(), act: `cap:${c.id}` });
  }
  for (const u of state.town?.crew || []) {
    const ports = (u.ports || []).map((pt) => `:${pt}`).join(' ');
    idx.push({
      title: u.job,
      sub: `${NODE_META[u.machine]?.name || u.machine} · ${state.badges[u.id] || ''} ${ports}`,
      kind: '守护服务',
      key: `${u.job} ${u.name} ${u.key} ${state.badges[u.id] || ''} ${ports}`.toLowerCase(),
      act: `unit:${u.id}`,
    });
  }
  return idx;
}

function openSpotlight() {
  $('#spotlightMask').hidden = false;
  const inp = $('#spotlightInput');
  inp.value = '';
  renderSpotlightHits('');
  setTimeout(() => inp.focus(), 20);
}

function closeSpotlight() {
  $('#spotlightMask').hidden = true;
}

function renderSpotlightHits(q) {
  const all = buildSearchIndex();
  const clean = q.trim().toLowerCase();
  const hits = (clean ? all.filter((x) => x.key.includes(clean)) : all.slice(0, 10)).slice(0, 12);
  setHTML(
    $('#spotlightResults'),
    hits
      .map(
        (h, i) => `<button class="sp-hit ${i === 0 ? 'is-sel' : ''}" data-act="${esc(h.act)}" data-spclose="1" type="button">
        <div><b>${esc(h.title)}</b><span>${esc(h.sub)}</span></div>
        <span>${esc(h.kind)}</span>
      </button>`
      )
      .join('') || '<p class="view-sub" style="padding:12px">未找到匹配项</p>'
  );
}

$('#searchTrigger')?.addEventListener('click', openSpotlight);
$('#spotlightClose')?.addEventListener('click', closeSpotlight);
$('#spotlightMask')?.addEventListener('click', (e) => {
  if (e.target.id === 'spotlightMask' || e.target.closest('[data-spclose]')) closeSpotlight();
});
$('#spotlightInput')?.addEventListener('input', (e) => renderSpotlightHits(e.target.value));
$('#spotlightInput')?.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    const first = $('#spotlightResults .sp-hit');
    if (first) {
      closeSpotlight();
      dispatchAction(first.dataset.act);
    }
  }
});

window.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    closeSpotlight();
    closeDrawer();
    $('#lightbox').hidden = true;
  } else if (e.key === '/' && !e.target.closest('input, textarea')) {
    e.preventDefault();
    if (state.view === 'watch') $('#watchSearch').focus();
    else openSpotlight();
  } else if (state.view === 'infra' && state.infraMode === 'stage' && !e.target.closest('input, textarea')) {
    if (e.key === 'ArrowRight' && state.infraIdx < NODE_ORDER.length - 1) {
      state.infraIdx++;
      renderInfra();
    } else if (e.key === 'ArrowLeft' && state.infraIdx > 0) {
      state.infraIdx--;
      renderInfra();
    }
  }
});

window.addEventListener('resize', () => {
  syncNavIndicator();
  if (state.view === 'infra') {
    syncInfraSeg();
    layoutGallery(0, false);
  }
});

// 3090 风扇帧循环（开机运行时按真实负载转动）
function tickFans() {
  if (!STILL && state.view === 'infra' && state.infraMode === 'stage' && galBuilt) {
    const curSlide = galSlides[state.infraIdx];
    if (curSlide?.fans?.length && !isStandby(curSlide.id)) {
      const util = hwOf(curSlide.id)?.gpu?.util ?? 0;
      const speed = 0.5 + (Number(util) || 0) * 0.06;
      fanAngle = (fanAngle + speed) % 360;
      for (const f of curSlide.fans) f.style.transform = `rotate(${fanAngle.toFixed(1)}deg)`;
    }
  }
  requestAnimationFrame(tickFans);
}

let watchData, watchPending;
const metric = n => n ?? '—';
const flags = {codex:'Codex', dsh:'DSH', claude:'Claude'};

function renderServices() {
  if (!watchData) return;
  const {services, stale} = watchData;
  const issues = services.filter(s => stale || s.ok !== true);
  const only = $('#onlyIssues').ariaPressed === 'true';
  $('#allServices').textContent = '全部 ' + services.length;
  $('#onlyIssues').textContent = '需关注 ' + issues.length;
  const query = $('#watchSearch').value.trim().toLowerCase();
  const rows = (only ? issues : services).filter(s => s.name.toLowerCase().includes(query));
  setHTML($('#watchServices'), rows.map(s => {
    const label = stale ? '已过期' : s.ok == null ? '未知' : s.ok ? '正常' : '异常';
    const url = safeHref(s.url);
    return `<div class="watch-row"><span class="watch-status ${label === '正常' ? '' : 'issue'}">${label}</span>
      <span>${esc(s.name)}</span><small>${stale || s.ms == null ? '—' : s.ms+' ms'}</small>
      ${url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer" aria-label="打开${esc(s.name)}">打开 ↗</a>` : '<small>仅监测</small>'}</div>`;
  }).join('') || `<p class="watch-empty">${query ? '没有匹配的服务' : stale ? '等待导航服务返回数据' : '当前没有异常'}</p>`);
}

function renderNas(n, now) {
  const up = n.seen && now - n.seen <= 60;
  const fraction = (used,total) => used == null || !total ? '—' : fmtBytes(used)+' / '+fmtBytes(total);
  const duration = n.uptime == null ? '—' : Math.floor(n.uptime/86400)+' 天 '+Math.floor(n.uptime/3600)%24+' 小时';
  return `<article class="panel watch-machine">
    <div class="watch-summary"><div class="watch-nas" aria-hidden="true">${nasMiniChassisHTML('',4)}</div>
      <div><h2>NAS</h2><span class="watch-status ${up?'':'issue'}">${up?'在线':'采集超时'}</span> <small>${ago(n.seen*1000)}</small></div></div>
    ${up ? `<dl>
      <dt>处理器</dt><dd>${n.cpu == null?'—':n.cpu+'%'}</dd>
      <dt>内存</dt><dd>${fraction(n.mem_used,n.mem_total)}</dd>
      <dt>存储</dt><dd>${fraction(n.used,n.total)} <small>${n.volumes} 个数据卷</small></dd>
      <dt>已运行</dt><dd>${duration}</dd>
    </dl>` : '<p class="watch-note">暂无最新数据，请检查 NAS 的硬件采集。</p>'}
  </article>`;
}

function renderRenewal(machines, now, ttl) {
  const host = machines.find(m => m.kind === 'mac' && m.renewal);
  const panel = $('#watchRenewal');
  const alert = $('#renewalAlert');
  panel.hidden = !host;
  if (!host) {
    alert.hidden = true;
    alert.replaceChildren();
    panel.replaceChildren();
    return;
  }
  const {checked, interval, fault, devices} = host.renewal;
  const stamp = seconds => {
    if (!seconds) return '暂无记录';
    const d = new Date(seconds * 1000);
    return d.getMonth()+1 + '月' + d.getDate() + '日 ' + hm(d.getTime());
  };
  const stale = now - host.seen > ttl || !checked || now - checked > interval * 2;
  const warnings = [];
  if (fault) warnings.push('续签任务异常，请检查 Mac 上的续签记录。');
  else if (stale) warnings.push('Mac 已离线或检查逾期，以下为上次记录。');
  const rows = ['iPhone', 'iPad'].map(name => {
    const item = devices[name];
    if (!item) return '';
    const failed = item.result !== 'ok';
    const expired = item.expires && item.expires <= now;
    const outcome = item.result === 'sign' ? '签名失败' : failed ? '待补装' : '成功';
    if (expired) warnings.push(name + ' 签名已到期。');
    if (item.result === 'sign') {
      const reason = '签名更新失败，请检查 Mac 的 Xcode 账户和网络。';
      if (!warnings.includes(reason)) warnings.push(reason);
    } else if (failed) warnings.push(name + ' 安装失败，请解锁设备并连接 Mac。');
    const width = name === 'iPhone' ? 14 : 21;
    const next = fault || stale || item.next <= now ? '等待检查' : stamp(item.next);
    return `<div class="renewal-row">
      <strong><svg aria-hidden="true" width="24" height="26" viewBox="0 0 24 26" fill="none" stroke="currentColor" stroke-width="1.5">
        <rect x="${(24-width)/2}" y="1.5" width="${width}" height="23" rx="3"/><path d="M10 21.5h4" stroke-linecap="round"/>
      </svg>${name}</strong>
      <div><small>上次续签</small><span class="watch-status ${failed?'issue':''}">${outcome}</span> ${stamp(item.at)}</div>
      <div class="${expired?'issue':''}"><small>签名到期</small>${stamp(item.expires)}${expired?' · 已到期':''}</div>
      <div><small>${failed?'预计重试':'预计下次续签'}</small>${failed?'<span class="renew-retry">重试 · </span>':''}${next}</div>
    </div>`;
  }).join('');
  const text = warnings.join(' ');
  if (alert.textContent !== text) alert.textContent = text;
  alert.hidden = !text;
  setHTML(panel, `<div class="panel-head"><h2>小组件自动续签</h2><small>Mac 上次检查 · ${stamp(checked)}</small></div>
    ${rows ? '<div class="renewal-row renewal-head" aria-hidden="true"><span>设备</span><span>上次续签</span><span>签名到期</span><span>预计下次续签</span></div>' + rows : ''}`);
}

const ciStage = {discovery:'发现', auth:'授权', sync:'同步', build:'构建', release:'发布', deploy:'部署', private:'私有检查'};
const ciState = {manual:'已纳管', auto:'自动发现', local:'本地检查', private:'仅私有', waiting:'等待中',
  running:'进行中', pending:'待发布', idle:'等待标签', metadata:'仅元数据', published:'已发布',
  failed:'失败', missing:'缺失', blocked:'已阻止', stale:'已过期', unknown:'查询失败', denied:'未获准', deploy_error:'部署失败'};
const ciBad = new Set(['failed','missing','blocked','stale','unknown','denied','deploy_error']);
let ciIssues = false;

function renderDelivery(data) {
  $('#ciPanel').hidden = !data;
  if (!data) {
    for (const id of ['ciProjects','ciEvents','ciStats']) $('#'+id).replaceChildren();
    return;
  }
  const {rows, health={}, events=[], checked, stale} = data;
  const alerts = Object.entries(health).filter(([,v]) => ciBad.has(v)).map(([k,v]) => ciStage[k]+ciState[v]);
  if (stale) alerts.unshift('采集异常，以下为上次记录');
  if (data.failed) alerts.push(data.failed+' 个项目异常');
  $('#ciAlert').hidden = !alerts.length;
  $('#ciAlert').textContent = alerts.join(' · ');
  $('#ciTime').textContent = checked ? dayHm(checked*1000)+' 采集' : '暂无有效数据';
  $('#ciFilters').hidden = $('#ciSearch').hidden = !rows;
  const stats = [['项目',data.total],['已授权',data.authorized],['私有检查',data.private],
    ['构建中',data.running],['已发布',data.published],['异常',data.failed]];
  setHTML($('#ciStats'), checked ? stats.map(([title,value]) =>
    `<div class="${title==='异常' && value?'issue':''}"><strong>${value}</strong>${title}</div>`).join('') : '');
  $('#ciNote').textContent = !checked ? '请检查 NAS 采集服务。' : !rows ? '授权查看各项目的发现、授权、构建和发布状态。' :
    '授权状态每 5 分钟复核。发布只统计 NAS 的交付记录，私有项目不发布。';
  $('#ciHistory').hidden = !events.length;
  setHTML($('#ciEvents'),events.map(e=>`<div class="watch-event"><span class="watch-status ${e.failed?'issue':''}">${e.failed?'异常':'恢复'}</span> ${esc(e.name)} · ${ciStage[e.stage]}<small>${dayHm(e.at*1000)}</small></div>`).join(''));
  renderCiRows(rows);
}

function renderCiRows(rows) {
  const box = $('#ciProjects');
  if (!rows) { box.replaceChildren(); return; }
  const query = $('#ciSearch').value.trim().toLowerCase();
  const show = rows.filter(r => (!ciIssues || r.failed) && r.name.toLowerCase().includes(query))
    .sort((a,b) => Number(b.failed)-Number(a.failed) || Number(b.build==='running')-Number(a.build==='running') || a.name.localeCompare(b.name));
  const columns = ['discovery','auth','build','release'];
  function cell(r,k) {
    const v=r[k];
    const status = v==='ok' ? (k==='auth'?'已授权':'通过') : ciState[v];
    const pack = k==='release' && r.package ? `<small class="ci-pack ${ciBad.has(r.package)?'issue':''}">打包${r.package==='ok'?'通过':ciState[r.package]}${r.packageNumber?' #'+r.packageNumber:''}</small>` : '';
    const extra = k==='build' && r.number ? '#'+r.number : k==='release' ? r.tag : '';
    return `<td data-stage="${ciStage[k]}"><span class="${ciBad.has(v)?'issue':v==='ok' || v==='published'?'ci-ok':v==='running'?'ci-run':''}">${status}</span>${extra?` <small>${esc(extra)}</small>`:''}${pack}</td>`;
  }
  setHTML(box,show.length ? `<table aria-label="项目交付状态"><thead><tr><th>项目名称</th><th>自动发现</th><th>GitHub 授权</th><th>最近构建</th><th>NAS 发布</th></tr></thead>
    <tbody>${show.map(r=>`<tr><th scope="row">${esc(r.name)}</th>${columns.map(k=>cell(r,k)).join('')}</tr>`).join('')}</tbody></table>` :
    `<p class="watch-empty">${query?'没有匹配的项目':ciIssues?'当前没有异常项目':'等待项目接入'}</p>`);
}
$('#ciSearch').oninput = () => renderCiRows(watchData?.delivery?.rows);
$$('#ciFilters button').forEach((btn,i) => btn.onclick = () => {
  ciIssues = i===1;
  for (const el of $$('#ciFilters button')) el.ariaPressed = String(el===btn);
  renderCiRows(watchData?.delivery?.rows);
});

function renderWatch(data) {
  watchData = data;
  const {machines, services, events, checked, now, ttl, stale, nas=[]} = data;
  const online = machines.filter(m => now - m.seen <= ttl);
  const versions = new Set(online.map(m => m.revision).filter(Boolean));
  const ok = services.filter(s => s.ok).length;
  const summary = stale ? '服务数据已过期' : `${ok} / ${services.length} 项服务正常`;
  if (watchMode === 'guest') $('#topPulse').textContent = '局域网只读';
  $('#watchTime').textContent = `${summary} · ${online.length + nas.filter(n => n.seen && now - n.seen <= 60).length} / ${machines.length + nas.length} 台设备在线 · 探测于 ${dayHm(checked*1000)}`;
  $('#watchError').hidden = !stale;
  $('#watchError').textContent = stale ? '内网导航未返回最新探测结果，请检查导航服务。' : '';
  renderRenewal(machines, now, ttl);
  renderDelivery(data.delivery);
  setHTML($('#watchNodes'), [...machines].sort((a,b) => a.kind.localeCompare(b.kind)).map(m => {
    const mac = m.kind === 'mac';
    const up = online.includes(m);
    const fresh = up && m.sample && now - m.sample <= ttl;
    const syncOk = fresh && m.sync && now - m.synced < 900 && versions.size === 1 && m.revision;
    const sync = !fresh || m.sync == null ? '未采集' : !m.sync ? '同步失败' : now - m.synced >= 900 ? '同步过期' : !m.revision ? '版本未知' : versions.size > 1 ? '版本不一致' : '同步正常';
    const agents = m.agents?.map(a => flags[a]).join('、');
    const plugins = [m.subscription && 'Codex 订阅', m.go && 'OpenCode Go'].filter(Boolean).join('、');
    const jobs = m.automation == null ? '未采集' : m.automation ? `${metric(m.enabled)} / ${m.automation} 已启用` : '未设置';
    const runs = m.runs ? `近 ${m.runs} 次调度 · ${metric(m.failed)} 次失败` : '';
    return `<article class="panel watch-machine">
      <div class="watch-summary"><img alt="" src="/v3/assets/${mac?'mac-studio':'rtx5090'}.webp">
        <div><h2>${mac?'Mac':'Windows PC'}</h2><span class="watch-status ${up?'':'issue'}">${up?'在线':'心跳超时'}</span> <small>${ago(m.seen*1000)}</small></div></div>
      ${fresh ? `<dl>
        <dt>Agent</dt><dd>${esc(agents || (m.agents ? '未检测到' : '未采集'))} · ${metric(m.active)} 活跃 · ${metric(m.bots)} 个 Bot</dd>
        <dt>DSH 插件</dt><dd>${esc(plugins || '未检测到')}</dd>
        <dt>规则同步</dt><dd class="${syncOk?'':'issue'}">${sync} · ${esc(metric(m.revision))} · ${ago(m.synced*1000)}</dd>
        <dt>自动化</dt><dd>${jobs}${runs ? `<small class="${m.failed?'issue':''}">${runs}</small>` : ''}</dd>
      </dl>` : '<p class="watch-note">暂缺最新状态，请检查工作站的 SymHost 同步任务。</p>'}
    </article>`;
  }).join('') + nas.map(n => renderNas(n, now)).join('') || '<p class="watch-note">等待工作站上报心跳</p>');
  renderServices();
  setHTML($('#watchEvents'), events.map(e => `<div class="watch-event"><span class="watch-status ${e.ok?'':'issue'}">${e.ok?'恢复':'异常'}</span> ${esc(e.name)}<small>${dayHm(e.at*1000)}</small></div>`).join('') ||
    '<p class="watch-empty">暂无故障或恢复记录</p>');
}

function refreshWatch() {
  if (watchPending) return watchPending;
  $('#watchRefresh').disabled = true;
  watchPending = fetch('/api/watch', {cache:'no-store',
    headers:watchMode === 'guest' ? {} : {...viewHeaders, 'X-Town-CI':'1'}, signal:AbortSignal.timeout(8000)})
    .then(r => { if (!r.ok) throw Error(String(r.status)); return r.json(); })
    .then(renderWatch).catch(err => {
      $('#watchError').hidden = false;
      $('#watchError').textContent = err.message === '403' ? '请从可信内网直接访问，或使用总控台令牌。' : '暂时无法读取状态，请稍后刷新。';
      $('#watchTime').textContent = '状态不可用';
      for (const id of ['watchNodes','watchServices','watchEvents']) $('#'+id).replaceChildren();
      renderRenewal([]);
      renderDelivery(null);
      watchData = null;
    }).finally(() => { watchPending = null; $('#watchRefresh').disabled = false; });
  return watchPending;
}
$('#watchRefresh').onclick = refreshWatch;
$('#watchSearch').oninput = renderServices;
for (const button of $$('.watch-columns .watch-filter button')) button.onclick = () => {
  for (const el of $$('.watch-columns .watch-filter button')) el.ariaPressed = String(el === button);
  renderServices();
};


async function loadAllData() {
  const [town, live, tickets, caps, projects, schedule, usage] = await Promise.all([
    fetchJSON('/api/town'),
    fetchJSON('/api/live'),
    fetchJSON('/api/tickets'),
    fetchJSON('/api/capabilities'),
    fetchJSON('/api/projects'),
    fetchJSON('/api/schedule'),
    fetchJSON('/api/usage'),
  ]);
  if (town && !town.loading) {
    state.authRequired = false;
    state.town = town;
    syncNodesFromBackend(town.nodes);
  }
  if (live && !live.loading) state.live = live;
  if (tickets && !tickets.loading) state.tickets = tickets;
  if (caps && !caps.loading) state.caps = caps;
  if (projects && !projects.loading) state.projects = projects;
  if (schedule && !schedule.loading) state.schedule = schedule;
  if (usage && Array.isArray(usage.days)) state.usage = usage;
  rebuildMaps();
  renderTopbar();
  if (state.view === 'overview') renderOverview();
  else if (state.view === 'work') renderWork();
  else if (state.view === 'matrix') renderMatrix();
  else if (state.view === 'schedule') renderSchedule();
  else if (state.view === 'infra') renderInfra();
}

async function loadHub() {
  const d = await fetchJSON('/api/hub/state');
  if (d && !d.error) {
    state.hub = d;
    renderTopbar();
    if (state.view === 'overview') renderOverview();
    if (state.drawerKey === 'hub') setHTML($('#drawerBody'), buildHubDrawer());
  }
}

async function pollLive() {
  const lv = await fetchJSON('/api/live');
  if (!lv || lv.loading) return;
  state.live = lv;
  renderTopbar();
  if (state.view === 'overview') renderOverview();
  else if (state.view === 'work') renderWork();
  else if (state.view === 'infra') {
    layoutGallery(0, false);
    updateInfraLiveNumbers();
  }
}

let knownVer = null;
async function checkVersion() {
  const d = await fetchJSON('/version?_=' + Date.now());
  if (!d?.v) return;
  if (knownVer === null) {
    knownVer = d.v;
    return;
  }
  if (d.v !== knownVer) location.reload();
}

(async function boot() {
  if (watchMode) {
    $('#watchTab').hidden = false;
    if (watchMode === 'guest') {
      $$('#mainNav button:not(#watchTab)').forEach(button => button.hidden = true);
      $('.brand-btn').dataset.nav = 'watch';
      $('.nav-right').innerHTML = '<button class="more-link" id="lockedConsole">总控台需授权</button>';
      $('#lockedConsole').onclick = () => showToast('请用带令牌的原总控台链接访问会话、项目和操作。');
      if (loginEnabled) setupViewer();
      switchView('watch', false);
      await refreshWatch();
      if (!STILL) setInterval(refreshWatch, 20000);
      window.__ready = true;
      return;
    }
    if (viewerSession) {
      $('#viewLogout').hidden = false;
      $('#viewLogout').onclick = async () => {
        try {
          const response = await fetch('/api/view/logout', {method:'POST', headers:{...viewHeaders, 'Content-Type':'application/json'},
            body:'{}', credentials:'omit', signal:AbortSignal.timeout(5000)});
          if (!response.ok) throw Error();
          leaveViewer();
        } catch { showToast('未能退出，请检查连接后重试。'); }
      };
    }
    if (!STILL) setInterval(() => { if (state.view === 'watch') refreshWatch(); }, 20000);
  }
  await Promise.all([loadAllData(), loadHub()]);

  const startRaw = Q.get('v') || location.hash.slice(1) || 'overview';
  switchView(startRaw, false);
  requestAnimationFrame(syncNavIndicator);

  if (Q.get('go')) {
    dispatchAction(Q.get('go'));
  }

  window.addEventListener('hashchange', () => {
    const h = location.hash.slice(1);
    if (h && VIEW_ALIASES[h] && VIEW_ALIASES[h] !== state.view) {
      closeDrawer();
      switchView(h, false);
    }
  });

  requestAnimationFrame(tickFans);

  if (!STILL) {
    setInterval(pollLive, 5000);
    setInterval(loadHub, 15000);
    setInterval(loadAllData, 30000);
    checkVersion();
    setInterval(checkVersion, 6000);
  }
  window.__ready = true;
})();
