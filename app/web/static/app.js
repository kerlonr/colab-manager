'use strict';

// ---------- Constants ----------
const API_KEY_STORAGE_KEY = 'COLAB_MANAGER_API_KEY';
const SLUG_RE = /^[a-z0-9][a-z0-9_-]*$/;
const STANDARD_IDLE_OPTIONS = [0, 10, 15, 30, 60, 120];
const BOOT_STAGES = [
  { id: 'provisioning', label: '1. VM Colab' },
  { id: 'bootstrapping', label: '2. Bootstrap' },
  { id: 'tunneling', label: '3. Túnel' },
  { id: 'healthcheck', label: '4. Healthcheck' },
  { id: 'ready', label: '5. Pronto' },
];

// ---------- State ----------
let latestOverview = null;
let presetsCache = {};
let currentTab = 'dashboard';
let savedYamlSnapshot = '';
let sseSource = null;
let authPromptOpen = false;

let termInstance = null;
let termFitAddon = null;
let termResizeObserver = null;
let termSocket = null;
let termSessionName = null;
let termFullscreen = false;

// ---------- Helpers ----------
function getApiKey() {
  try {
    return localStorage.getItem(API_KEY_STORAGE_KEY) || '';
  } catch {
    return '';
  }
}

function setApiKey(value) {
  try {
    const trimmed = String(value || '').trim();
    if (trimmed) {
      localStorage.setItem(API_KEY_STORAGE_KEY, trimmed);
    } else {
      localStorage.removeItem(API_KEY_STORAGE_KEY);
    }
  } catch {
    // Ignore storage errors in restricted contexts
  }
  updateApiKeyButtonState();
}

function updateApiKeyButtonState() {
  const btn = document.getElementById('btn-api-key');
  if (!btn) return;
  const hasKey = Boolean(getApiKey());
  btn.textContent = hasKey ? 'API Key ✓' : 'API Key';
  btn.classList.toggle('text-emerald-300', hasKey);
  btn.classList.toggle('border-emerald-700/60', hasKey);
  btn.classList.toggle('text-slate-400', !hasKey);
}

function fmtDuration(sec) {
  if (sec == null || Number.isNaN(sec)) return '--';
  const total = Math.max(0, Math.floor(sec));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}h ${m}m ${s}s`;
  if (m > 0) return `${m}m ${s}s`;
  return `${s}s`;
}

function escapeHtml(str) {
  return String(str ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function showToast(msg, isError = false) {
  const box = document.getElementById('toast-container');
  if (!box) return;
  const el = document.createElement('div');
  el.className = isError
    ? 'rounded-lg px-4 py-2.5 text-xs font-medium border shadow-lg bg-rose-950/95 border-rose-700 text-rose-100'
    : 'rounded-lg px-4 py-2.5 text-xs font-medium border shadow-lg bg-slate-900/95 border-emerald-600/60 text-emerald-200';
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 4500);
}

async function copyText(text, label = null) {
  try {
    await navigator.clipboard.writeText(text);
    showToast(label ? `Copiado: ${label}` : `Copiado: ${text}`);
  } catch {
    showToast('Não foi possível copiar automaticamente.', true);
  }
}

function setSseState(state, label) {
  const pill = document.getElementById('sse-pill');
  if (!pill) return;
  pill.dataset.state = state;
  const labelEl = pill.querySelector('.sse-pill-label');
  if (labelEl) labelEl.textContent = label;
}

// ---------- Auth Modal ----------
function openAuthModal(errorMsg = '') {
  const modal = document.getElementById('auth-modal');
  const input = document.getElementById('auth-api-key-input');
  const errEl = document.getElementById('auth-error');
  if (!modal || !input || !errEl) return;

  input.value = getApiKey();
  if (errorMsg) {
    errEl.textContent = errorMsg;
    errEl.classList.remove('hidden');
  } else {
    errEl.textContent = '';
    errEl.classList.add('hidden');
  }
  modal.classList.remove('hidden');
  authPromptOpen = true;
  input.focus();
}

function closeAuthModal() {
  const modal = document.getElementById('auth-modal');
  if (modal) modal.classList.add('hidden');
  authPromptOpen = false;
}

// ---------- API Client ----------
async function api(url, opts = {}) {
  const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
  const apiKey = getApiKey();
  if (apiKey && !headers['X-API-Key']) {
    headers['X-API-Key'] = apiKey;
  }

  const res = await fetch(url, { ...opts, headers });
  const data = await res.json().catch(() => ({}));

  if (res.status === 401) {
    setSseState('unauthorized', '401 Auth');
    if (sseSource) {
      sseSource.close();
      sseSource = null;
    }
    if (!authPromptOpen) {
      openAuthModal(data.detail || 'Autenticação necessária (HTTP 401). Informe a COLAB_MANAGER_API_KEY.');
    }
    throw new Error(data.detail || 'Autenticação necessária (HTTP 401)');
  }

  if (!res.ok) {
    const detail = Array.isArray(data.detail)
      ? data.detail.map((d) => d.msg || JSON.stringify(d)).join('; ')
      : data.detail;
    throw new Error(detail || `HTTP ${res.status}`);
  }

  return data;
}

// ---------- Tabs ----------
function switchTab(tab) {
  currentTab = tab;
  for (const name of ['dashboard', 'presets', 'history', 'integrations']) {
    const panel = document.getElementById(`tab-${name}`);
    const btn = document.getElementById(`tab-btn-${name}`);
    if (panel) panel.classList.toggle('hidden', name !== tab);
    if (btn) btn.dataset.active = name === tab ? 'true' : 'false';
  }
  if (tab === 'history') loadHistory().catch((e) => showToast(e.message, true));
  if (tab === 'presets') loadPresets().catch((e) => showToast(e.message, true));
  if (tab === 'integrations') renderIntegrationSnippets();
}

// ---------- SSE Real-time Stream ----------
function buildAuthUrl(path, extraParams = {}) {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(extraParams)) {
    if (v !== undefined && v !== null && v !== '') {
      params.set(k, String(v));
    }
  }
  const apiKey = getApiKey();
  if (apiKey) {
    params.set('api_key', apiKey);
  }
  const qs = params.toString();
  return qs ? `${path}?${qs}` : path;
}

function connectSSE() {
  if (sseSource) {
    sseSource.close();
    sseSource = null;
  }
  setSseState('connecting', 'Conectando');
  const es = new EventSource(buildAuthUrl('/api/events'));
  sseSource = es;

  es.onopen = () => {
    setSseState('connected', 'Ao vivo');
  };

  es.onmessage = (ev) => {
    try {
      const data = JSON.parse(ev.data);
      setSseState('connected', 'Ao vivo');
      applyOverview(data);
    } catch {
      // Ignore malformed heartbeat/data frame
    }
  };

  es.onerror = async () => {
    setSseState('reconnecting', 'Reconectando');
    try {
      const probeHeaders = {};
      const key = getApiKey();
      if (key) probeHeaders['X-API-Key'] = key;
      const probe = await fetch('/api/overview', { headers: probeHeaders });
      if (probe.status === 401) {
        es.close();
        if (sseSource === es) sseSource = null;
        setSseState('unauthorized', '401 Auth');
        if (!authPromptOpen) {
          openAuthModal('Autenticação necessária (HTTP 401). Informe a COLAB_MANAGER_API_KEY.');
        }
      }
    } catch {
      // Network offline; EventSource will retry automatically
    }
  };
}

async function fetchOverview() {
  const data = await api('/api/overview');
  applyOverview(data);
}

// ---------- Overview & Zero-Flicker Reconciliation ----------
function applyOverview(data) {
  latestOverview = data;
  const u = data.usage || {};
  const balStr = u.balance != null ? Number(u.balance).toFixed(2) : '--';
  const rateStr = u.usage_rate != null ? `${Number(u.usage_rate).toFixed(2)}/hr` : '--';
  const managed = data.managed_sessions || [];
  const unmanaged = data.unmanaged_sessions || [];
  const activeCount = managed.length + unmanaged.length;

  setText('kpi-balance', balStr);
  setText('nav-balance', balStr);
  setText('kpi-rate', rateStr);
  setText('nav-rate', rateStr);
  setText('kpi-active', String(u.active_assignments ?? activeCount));
  setText('kpi-history-units', Number(data.total_estimated_units_history ?? 0).toFixed(2));
  if (u.updated_at) {
    setText('kpi-sync-time', `Sync ${new Date(u.updated_at * 1000).toLocaleTimeString()}`);
  }

  const badge = document.getElementById('nav-active-badge');
  if (badge) {
    if (activeCount > 0) {
      badge.textContent = String(activeCount);
      badge.classList.remove('hidden');
    } else {
      badge.classList.add('hidden');
    }
  }

  reconcileSessions(managed, unmanaged);
  tickLiveTimers();
}

function setText(id, text) {
  const el = document.getElementById(id);
  if (el && el.textContent !== text) {
    el.textContent = text;
  }
}

function statusBadgeStyle(status) {
  if (status === 'running') return 'bg-emerald-500/20 text-emerald-300 border-emerald-500/40';
  if (status === 'starting') return 'bg-sky-500/20 text-sky-300 border-sky-500/40';
  if (status === 'error') return 'bg-rose-500/20 text-rose-300 border-rose-500/40';
  return 'bg-amber-500/20 text-amber-300 border-amber-500/40';
}

function computeStepStates(session) {
  const status = session.status || 'starting';
  const stage = session.stage || 'provisioning';
  const failedStage = session.failed_stage || '';

  if (status === 'error' || stage === 'error') {
    const failId = failedStage || (stage !== 'error' ? stage : 'provisioning');
    const idx = BOOT_STAGES.findIndex((st) => st.id === failId);
    const failIdx = idx >= 0 ? idx : 0;
    return BOOT_STAGES.map((_, i) => {
      if (i < failIdx) return 'done';
      if (i === failIdx) return 'error';
      return 'pending';
    });
  }

  if (status === 'running' || stage === 'ready') {
    return BOOT_STAGES.map(() => 'done');
  }

  const curIdx = BOOT_STAGES.findIndex((st) => st.id === stage);
  const activeIdx = curIdx >= 0 ? curIdx : 0;
  return BOOT_STAGES.map((_, i) => {
    if (i < activeIdx) return 'done';
    if (i === activeIdx) return 'active';
    return 'pending';
  });
}

function createStepperHtml() {
  return BOOT_STAGES.map(
    (st, i) =>
      `${i > 0 ? '<span class="boot-sep">→</span>' : ''}<span class="boot-step" data-step-id="${st.id}" data-state="pending">${escapeHtml(st.label)}</span>`
  ).join('');
}

function syncIdleSelect(selectEl, session) {
  if (!selectEl) return;
  const isDisabled = Boolean(session.keep_alive);
  if (selectEl.disabled !== isDisabled) {
    selectEl.disabled = isDisabled;
  }

  // Never overwrite a select while the user is actively interacting with it
  if (document.activeElement === selectEl) return;

  const targetVal = Number(session.idle_timeout_min ?? 0);
  const opts = [...STANDARD_IDLE_OPTIONS];
  if (!opts.includes(targetVal)) {
    opts.push(targetVal);
    opts.sort((a, b) => a - b);
  }

  const key = opts.join(',');
  if (selectEl.dataset.optsKey !== key) {
    selectEl.dataset.optsKey = key;
    selectEl.innerHTML = opts
      .map((m) => `<option value="${m}">${m === 0 ? 'Auto-stop: Off' : `Auto-stop: ${m}m`}</option>`)
      .join('');
  }

  const strVal = String(targetVal);
  if (selectEl.value !== strVal) {
    selectEl.value = strVal;
  }
}

function createManagedCard(s) {
  const card = document.createElement('article');
  card.className = 'bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-3';
  card.dataset.cardKey = `managed:${s.session_name}`;
  card.dataset.session = s.session_name;

  card.innerHTML = `
    <div class="flex flex-wrap items-start justify-between gap-3">
      <div class="space-y-1.5 min-w-0">
        <div class="flex items-center gap-2 flex-wrap">
          <span data-role="preset-name" class="font-semibold text-white text-sm"></span>
          <span data-role="status-badge" class="px-2 py-0.5 text-[11px] rounded-full border"></span>
          <span data-role="session-chip" class="px-2 py-0.5 text-[11px] rounded bg-slate-800 text-slate-300 font-mono"></span>
          <span data-role="gpu-chip" class="px-2 py-0.5 text-[11px] rounded bg-slate-800 text-sky-300"></span>
          <button type="button" data-role="endpoint-btn" data-action="copy-endpoint" title="Clique para copiar endpoint"
            class="hidden px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-emerald-300 font-mono text-[11px] border border-slate-700 tabular-nums"></button>
        </div>
        <div data-role="stepper" class="boot-stepper">${createStepperHtml()}</div>
        <div class="text-xs text-slate-400 flex flex-wrap gap-x-4 gap-y-1 pt-0.5 tabular-nums">
          <span>Tempo: <strong class="text-slate-200" data-live-elapsed="${escapeHtml(s.session_name)}">--</strong></span>
          <span>Taxa: <strong data-role="rate" class="text-amber-300">--</strong></span>
          <span>Gasto est.: <strong class="text-purple-300" data-live-units="${escapeHtml(s.session_name)}">--</strong></span>
          <span data-live-idle="${escapeHtml(s.session_name)}"></span>
          <span class="hidden" data-live-max-runtime="${escapeHtml(s.session_name)}"></span>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2">
        <button type="button" data-role="terminal-btn" data-action="open-terminal" data-session="${escapeHtml(s.session_name)}"
          class="hidden px-3 py-1.5 rounded-lg text-xs font-semibold bg-indigo-600 hover:bg-indigo-500 text-white transition">
          Terminal
        </button>
        <select data-role="idle-select" data-action="change-idle-timeout" data-session="${escapeHtml(s.session_name)}"
          aria-label="Auto-stop por inatividade"
          class="bg-slate-950 border border-slate-700 rounded-lg px-2 py-1.5 text-xs text-slate-300 disabled:opacity-40"></select>
        <button type="button" data-role="keepalive-btn" data-action="toggle-keepalive" data-session="${escapeHtml(s.session_name)}"
          class="px-3 py-1.5 rounded-lg text-xs font-medium border transition"></button>
        <button type="button" data-action="stop-session" data-session="${escapeHtml(s.session_name)}"
          class="px-3 py-1.5 rounded-lg text-xs font-semibold bg-rose-600 hover:bg-rose-500 text-white transition">
          Encerrar
        </button>
      </div>
    </div>
    <div data-role="error-box" class="hidden text-xs text-rose-300 bg-rose-950/60 border border-rose-800 rounded-lg p-2.5"></div>
    <pre data-role="logs" data-live-logs="${escapeHtml(s.session_name)}"
      class="bg-slate-950 border border-slate-800/90 rounded-lg p-3 text-[11px] font-mono text-slate-400 overflow-x-auto overflow-y-auto max-h-44 leading-relaxed"></pre>
  `;

  updateManagedCard(card, s);
  return card;
}

function updateManagedCard(card, s) {
  const nameEl = card.querySelector('[data-role="preset-name"]');
  const nextTitle = s.preset_name || s.session_name;
  if (nameEl && nameEl.textContent !== nextTitle) nameEl.textContent = nextTitle;

  const badgeEl = card.querySelector('[data-role="status-badge"]');
  if (badgeEl) {
    const nextBadgeClass = `px-2 py-0.5 text-[11px] rounded-full border ${statusBadgeStyle(s.status)}`;
    if (badgeEl.className !== nextBadgeClass) badgeEl.className = nextBadgeClass;
    if (badgeEl.textContent !== s.status) badgeEl.textContent = s.status;
  }

  const sessEl = card.querySelector('[data-role="session-chip"]');
  if (sessEl && sessEl.textContent !== s.session_name) sessEl.textContent = s.session_name;

  const gpuEl = card.querySelector('[data-role="gpu-chip"]');
  if (gpuEl && gpuEl.textContent !== (s.gpu || '')) gpuEl.textContent = s.gpu || '';

  const endpointEl = card.querySelector('[data-role="endpoint-btn"]');
  if (endpointEl) {
    const endpointUrl = s.local_port > 0 ? `http://localhost:${s.local_port}${s.ollama_model ? '/v1' : ''}` : '';
    if (endpointUrl) {
      endpointEl.classList.remove('hidden');
      endpointEl.dataset.endpoint = endpointUrl;
      const label = `${endpointUrl} ⧉`;
      if (endpointEl.textContent !== label) endpointEl.textContent = label;
    } else {
      endpointEl.classList.add('hidden');
    }
  }

  const stepperEl = card.querySelector('[data-role="stepper"]');
  if (stepperEl) {
    const states = computeStepStates(s);
    const stepNodes = stepperEl.querySelectorAll('.boot-step');
    stepNodes.forEach((node, idx) => {
      const nextState = states[idx] || 'pending';
      if (node.dataset.state !== nextState) {
        node.dataset.state = nextState;
      }
    });
  }

  const rateEl = card.querySelector('[data-role="rate"]');
  if (rateEl) {
    const rateText = `${Number(s.rate_per_hour || 0).toFixed(2)}/hr`;
    if (rateEl.textContent !== rateText) rateEl.textContent = rateText;
  }

  const termBtn = card.querySelector('[data-role="terminal-btn"]');
  if (termBtn) {
    termBtn.classList.toggle('hidden', s.status !== 'running');
  }

  const idleSelect = card.querySelector('[data-role="idle-select"]');
  syncIdleSelect(idleSelect, s);

  const kaBtn = card.querySelector('[data-role="keepalive-btn"]');
  if (kaBtn) {
    const enabled = Boolean(s.keep_alive);
    kaBtn.dataset.enabled = enabled ? 'true' : 'false';
    const nextText = enabled ? 'Keep-Alive: ON' : 'Keep-Alive: OFF';
    if (kaBtn.textContent !== nextText) kaBtn.textContent = nextText;
    const nextCls = `px-3 py-1.5 rounded-lg text-xs font-medium border transition ${
      enabled
        ? 'bg-emerald-600/20 border-emerald-500 text-emerald-300'
        : 'bg-slate-800 border-slate-700 text-slate-300 hover:bg-slate-700'
    }`;
    if (kaBtn.className !== nextCls) kaBtn.className = nextCls;
  }

  const errBox = card.querySelector('[data-role="error-box"]');
  if (errBox) {
    if (s.error_message) {
      errBox.classList.remove('hidden');
      if (errBox.textContent !== s.error_message) errBox.textContent = s.error_message;
    } else {
      errBox.classList.add('hidden');
      if (errBox.textContent) errBox.textContent = '';
    }
  }

  const logsEl = card.querySelector('[data-role="logs"]');
  if (logsEl) {
    const nextText = (s.logs || []).join('\n') || 'Aguardando logs...';
    const sel = window.getSelection();
    const hasSelectionInLogs = Boolean(sel && !sel.isCollapsed && logsEl.contains(sel.anchorNode));
    if (!hasSelectionInLogs && logsEl.textContent !== nextText) {
      const atBottom = logsEl.scrollHeight - logsEl.scrollTop - logsEl.clientHeight < 30;
      const prevScrollTop = logsEl.scrollTop;
      logsEl.textContent = nextText;
      if (atBottom) {
        logsEl.scrollTop = logsEl.scrollHeight;
      } else {
        logsEl.scrollTop = prevScrollTop;
      }
    }
  }
}

function createUnmanagedCard(r) {
  const card = document.createElement('article');
  card.className = 'bg-slate-900/70 border border-amber-800/40 rounded-xl p-4 flex flex-wrap items-center justify-between gap-3';
  card.dataset.cardKey = `unmanaged:${r.session_name}`;
  card.innerHTML = `
    <div>
      <div class="flex items-center gap-2 flex-wrap">
        <span data-role="title" class="font-semibold text-amber-200 text-sm"></span>
        <span data-role="hardware" class="px-2 py-0.5 text-[11px] rounded bg-slate-800 text-slate-300"></span>
        <span data-role="status" class="px-2 py-0.5 text-[11px] rounded bg-slate-800 text-slate-400"></span>
      </div>
      <div class="text-xs text-slate-400 mt-0.5">Iniciada fora do painel atual. Você pode abrir o terminal ou encerrar.</div>
    </div>
    <div class="flex items-center gap-2">
      <button type="button" data-action="open-terminal" data-session="${escapeHtml(r.session_name)}"
        class="px-3 py-1.5 rounded-lg text-xs font-semibold bg-indigo-600 hover:bg-indigo-500 text-white">
        Terminal
      </button>
      <button type="button" data-action="stop-session" data-session="${escapeHtml(r.session_name)}"
        class="px-3 py-1.5 rounded-lg text-xs font-semibold bg-rose-600 hover:bg-rose-500 text-white">
        Encerrar
      </button>
    </div>
  `;
  updateUnmanagedCard(card, r);
  return card;
}

function updateUnmanagedCard(card, r) {
  const titleEl = card.querySelector('[data-role="title"]');
  const titleText = `Sessão Externa: ${r.session_name}`;
  if (titleEl && titleEl.textContent !== titleText) titleEl.textContent = titleText;

  const hwEl = card.querySelector('[data-role="hardware"]');
  if (hwEl && hwEl.textContent !== (r.hardware || '')) hwEl.textContent = r.hardware || '';

  const stEl = card.querySelector('[data-role="status"]');
  if (stEl && stEl.textContent !== (r.status || '')) stEl.textContent = r.status || '';
}

function reconcileSessions(managed, unmanaged) {
  const container = document.getElementById('active-sessions');
  if (!container) return;

  const desiredEntries = [
    ...managed.map((s) => ({ key: `managed:${s.session_name}`, type: 'managed', data: s })),
    ...unmanaged.map((r) => ({ key: `unmanaged:${r.session_name}`, type: 'unmanaged', data: r })),
  ];

  if (desiredEntries.length === 0) {
    if (!container.querySelector('[data-empty-state="true"]')) {
      container.innerHTML =
        '<div data-empty-state="true" class="text-xs text-slate-500 bg-slate-900/50 border border-slate-800/80 rounded-xl p-5 text-center">Nenhuma sessão ativa no momento (consumo <strong class="text-emerald-400 tabular-nums">0.00/hr</strong>). Inicie um preset abaixo.</div>';
    }
    return;
  }

  const emptyEl = container.querySelector('[data-empty-state="true"]');
  if (emptyEl) emptyEl.remove();

  const desiredKeys = new Set(desiredEntries.map((e) => e.key));
  const existingByKey = new Map();
  for (const child of Array.from(container.children)) {
    const key = child.dataset.cardKey;
    if (!key || !desiredKeys.has(key)) {
      child.remove();
    } else {
      existingByKey.set(key, child);
    }
  }

  desiredEntries.forEach((entry, idx) => {
    let card = existingByKey.get(entry.key);
    if (!card) {
      card = entry.type === 'managed' ? createManagedCard(entry.data) : createUnmanagedCard(entry.data);
    } else if (entry.type === 'managed') {
      updateManagedCard(card, entry.data);
    } else {
      updateUnmanagedCard(card, entry.data);
    }

    const currentAtIdx = container.children[idx];
    if (currentAtIdx !== card) {
      container.insertBefore(card, currentAtIdx || null);
    }
  });
}

// ---------- Client-side 1s Live Timers ----------
function tickLiveTimers() {
  if (!latestOverview) return;
  const now = Date.now() / 1000;

  for (const s of latestOverview.managed_sessions || []) {
    const escName = CSS.escape(s.session_name);
    const elapsed = Math.max(0, now - (s.started_at || now));
    const estUnits = (elapsed / 3600) * (s.rate_per_hour || 0);

    const elElapsed = document.querySelector(`[data-live-elapsed="${escName}"]`);
    if (elElapsed) elElapsed.textContent = fmtDuration(elapsed);

    const elUnits = document.querySelector(`[data-live-units="${escName}"]`);
    if (elUnits) elUnits.textContent = `${estUnits.toFixed(3)} u`;

    const elIdle = document.querySelector(`[data-live-idle="${escName}"]`);
    if (elIdle) {
      if (s.keep_alive) {
        const nextHtml = `<span class="text-emerald-400 font-medium">Keep-alive ativo (ping ${Number(s.keep_alive_interval_min || 10)}m)</span>`;
        if (elIdle.innerHTML !== nextHtml) elIdle.innerHTML = nextHtml;
      } else if (s.status === 'running' && s.idle_timeout_min > 0) {
        const idleSec = Math.max(0, now - (s.last_activity_at || now));
        const rem = Math.max(0, s.idle_timeout_min * 60 - idleSec);
        const nextHtml = `<span class="text-amber-300">Auto-stop em <strong>${fmtDuration(rem)}</strong></span>`;
        if (elIdle.innerHTML !== nextHtml) elIdle.innerHTML = nextHtml;
      } else {
        const nextHtml = '<span class="text-slate-500">Auto-stop off</span>';
        if (elIdle.innerHTML !== nextHtml) elIdle.innerHTML = nextHtml;
      }
    }

    const elMaxRt = document.querySelector(`[data-live-max-runtime="${escName}"]`);
    if (elMaxRt) {
      const maxMin = Number(s.max_runtime_min || 0);
      if (maxMin > 0) {
        const remRt = Math.max(0, maxMin * 60 - elapsed);
        elMaxRt.classList.remove('hidden');
        const nextHtml = `Max runtime: <strong class="text-sky-300">${fmtDuration(remRt)}</strong>`;
        if (elMaxRt.innerHTML !== nextHtml) elMaxRt.innerHTML = nextHtml;
      } else {
        elMaxRt.classList.add('hidden');
      }
    }
  }
}

// ---------- Presets (Visual + YAML) ----------
function updateYamlDirtyState() {
  const ta = document.getElementById('yaml-textarea');
  const badge = document.getElementById('yaml-dirty-badge');
  const revertBtn = document.getElementById('btn-yaml-revert');
  if (!ta || !badge || !revertBtn) return;

  const dirty = ta.value !== savedYamlSnapshot;
  badge.classList.toggle('hidden', !dirty);
  revertBtn.classList.toggle('hidden', !dirty);
}

function setYamlError(msg = '') {
  const errEl = document.getElementById('yaml-error');
  if (!errEl) return;
  if (msg) {
    errEl.textContent = msg;
    errEl.classList.remove('hidden');
  } else {
    errEl.textContent = '';
    errEl.classList.add('hidden');
  }
}

async function loadPresets() {
  const data = await api('/api/presets');
  presetsCache = data.presets || {};
  savedYamlSnapshot = data.raw_yaml || '';

  const ta = document.getElementById('yaml-textarea');
  if (ta && document.activeElement !== ta) {
    ta.value = savedYamlSnapshot;
    updateYamlDirtyState();
  }

  const entries = Object.entries(presetsCache);

  const quickGrid = document.getElementById('quick-presets-grid');
  if (quickGrid) {
    quickGrid.innerHTML =
      entries
        .map(
          ([id, p]) => `
        <div class="bg-slate-900/80 border border-slate-800 hover:border-slate-700 rounded-xl p-4 flex flex-col justify-between gap-3 transition">
          <div class="space-y-1">
            <div class="flex items-center justify-between gap-2">
              <h3 class="font-semibold text-sm text-white">${escapeHtml(p.name)}</h3>
              <span class="px-2 py-0.5 text-[11px] rounded bg-sky-500/15 text-sky-300 border border-sky-500/30">${escapeHtml(p.gpu)}</span>
            </div>
            <p class="text-xs text-slate-400">${escapeHtml(p.description)}</p>
            <div class="flex flex-wrap gap-1.5 pt-1 text-[11px] text-slate-400">
              <span class="px-2 py-0.5 rounded bg-slate-800 font-mono">${escapeHtml(p.session)}</span>
              ${p.ollama_model ? `<span class="px-2 py-0.5 rounded bg-slate-800 font-mono text-slate-300">${escapeHtml(p.ollama_model)}</span>` : ''}
              ${p.local_port ? `<span class="px-2 py-0.5 rounded bg-slate-800 tabular-nums">:${p.local_port}→:${p.remote_port ?? p.local_port}</span>` : ''}
              <span class="px-2 py-0.5 rounded bg-slate-800 tabular-nums">${p.keep_alive ? `keep-alive (${p.keep_alive_interval_min ?? 10}m)` : `idle ${p.idle_timeout_min}m`}</span>
              ${p.max_runtime_min > 0 ? `<span class="px-2 py-0.5 rounded bg-slate-800 tabular-nums">max ${p.max_runtime_min}m</span>` : ''}
            </div>
          </div>
          <div class="flex justify-end">
            <button type="button" data-action="start-preset" data-id="${escapeHtml(id)}"
              class="px-4 py-1.5 rounded-lg bg-sky-600 hover:bg-sky-500 text-xs font-semibold text-white transition">
              Iniciar
            </button>
          </div>
        </div>
      `
        )
        .join('') || '<div class="text-xs text-slate-500">Nenhum preset configurado.</div>';
  }

  const manageGrid = document.getElementById('presets-manage-grid');
  if (manageGrid) {
    manageGrid.innerHTML =
      entries
        .map(
          ([id, p]) => `
        <div class="bg-slate-900 border border-slate-800 rounded-xl p-4 flex flex-col justify-between gap-3">
          <div class="space-y-1.5">
            <div class="flex items-center justify-between gap-2">
              <div>
                <h3 class="font-semibold text-sm text-white">${escapeHtml(p.name)}</h3>
                <span class="text-[11px] font-mono text-slate-500">${escapeHtml(id)}</span>
              </div>
              <span class="px-2 py-0.5 text-[11px] rounded bg-sky-500/15 text-sky-300 border border-sky-500/30">${escapeHtml(p.gpu)}</span>
            </div>
            <p class="text-xs text-slate-400">${escapeHtml(p.description)}</p>
            <div class="flex flex-wrap gap-1.5 text-[11px] text-slate-400 tabular-nums">
              <span class="px-2 py-0.5 rounded bg-slate-800 font-mono">sessão: ${escapeHtml(p.session)}</span>
              <span class="px-2 py-0.5 rounded bg-slate-800">portas: ${p.local_port ?? 0}→${p.remote_port ?? 0}</span>
              ${p.max_runtime_min > 0 ? `<span class="px-2 py-0.5 rounded bg-slate-800">max ${p.max_runtime_min}m</span>` : ''}
            </div>
          </div>
          <div class="flex items-center justify-between pt-2 border-t border-slate-800/80">
            <div class="flex gap-2">
              <button type="button" data-action="edit-preset" data-id="${escapeHtml(id)}" class="px-2.5 py-1 rounded bg-slate-800 hover:bg-slate-700 text-xs text-slate-300">Editar</button>
              <button type="button" data-action="delete-preset" data-id="${escapeHtml(id)}" class="px-2.5 py-1 rounded bg-slate-800 hover:bg-rose-900/60 text-xs text-rose-300">Excluir</button>
            </div>
            <button type="button" data-action="start-preset-and-dash" data-id="${escapeHtml(id)}"
              class="px-3 py-1 rounded-lg bg-sky-600 hover:bg-sky-500 text-xs font-semibold text-white">
              Iniciar
            </button>
          </div>
        </div>
      `
        )
        .join('') || '<div class="text-xs text-slate-500">Nenhum preset configurado.</div>';
  }

  populateIntegrationsPresetSelect();
}

function validatePresetSlug(rawId) {
  const id = rawId.trim();
  const errEl = document.getElementById('pf-id-error');
  let msg = '';
  if (!id) {
    msg = 'Informe um ID para o preset.';
  } else if (!SLUG_RE.test(id)) {
    msg = 'Use apenas letras minúsculas (a-z), números (0-9), "-" ou "_" (sem espaços, começando por letra ou número).';
  }
  if (errEl) {
    errEl.textContent = msg;
    errEl.classList.toggle('hidden', !msg);
  }
  return msg === '';
}

function setPresetFormError(msg = '') {
  const errEl = document.getElementById('pf-form-error');
  if (!errEl) return;
  errEl.textContent = msg;
  errEl.classList.toggle('hidden', !msg);
}

function openPresetModal(editId = null) {
  const p = editId ? presetsCache[editId] : null;
  document.getElementById('preset-modal-title').textContent = editId ? `Editar Preset: ${editId}` : 'Novo Preset';

  const idInput = document.getElementById('pf-id');
  idInput.value = editId || '';
  idInput.disabled = Boolean(editId);
  document.getElementById('pf-id-error').classList.add('hidden');
  setPresetFormError('');

  document.getElementById('pf-name').value = p?.name || '';
  document.getElementById('pf-description').value = p?.description || '';
  document.getElementById('pf-session').value = p?.session || 'ia';
  document.getElementById('pf-gpu').value = p?.gpu || 'L4';
  document.getElementById('pf-local-port').value = p?.local_port ?? 11434;
  document.getElementById('pf-remote-port').value = p?.remote_port ?? 11434;
  document.getElementById('pf-idle').value = p?.idle_timeout_min ?? 30;
  document.getElementById('pf-keepalive-interval').value = p?.keep_alive_interval_min ?? 10;
  document.getElementById('pf-max-runtime').value = p?.max_runtime_min ?? 0;
  document.getElementById('pf-model').value = p?.ollama_model || '';
  document.getElementById('pf-ctx').value = p?.ollama_context_length ?? 32768;
  document.getElementById('pf-highmem').checked = Boolean(p?.high_mem);
  document.getElementById('pf-keepalive').checked = Boolean(p?.keep_alive);
  document.getElementById('pf-script').value = p?.bootstrap_script || '';

  document.getElementById('preset-modal').classList.remove('hidden');
}

function closePresetModal() {
  document.getElementById('preset-modal').classList.add('hidden');
}

async function submitPresetForm(ev) {
  ev.preventDefault();
  setPresetFormError('');

  const idInput = document.getElementById('pf-id');
  const id = idInput.value.trim();
  if (!idInput.disabled && !validatePresetSlug(id)) {
    return;
  }

  const body = {
    name: document.getElementById('pf-name').value.trim(),
    description: document.getElementById('pf-description').value.trim(),
    session: document.getElementById('pf-session').value.trim(),
    gpu: document.getElementById('pf-gpu').value,
    high_mem: document.getElementById('pf-highmem').checked,
    idle_timeout_min: parseInt(document.getElementById('pf-idle').value || '0', 10),
    keep_alive: document.getElementById('pf-keepalive').checked,
    keep_alive_interval_min: Math.max(1, parseInt(document.getElementById('pf-keepalive-interval').value || '10', 10)),
    max_runtime_min: Math.max(0, parseInt(document.getElementById('pf-max-runtime').value || '0', 10)),
    local_port: parseInt(document.getElementById('pf-local-port').value || '0', 10),
    remote_port: parseInt(document.getElementById('pf-remote-port').value || '0', 10),
    ollama_model: document.getElementById('pf-model').value.trim(),
    ollama_context_length: parseInt(document.getElementById('pf-ctx').value || '32768', 10),
    bootstrap_script: document.getElementById('pf-script').value,
  };

  try {
    await api(`/api/presets/${encodeURIComponent(id)}`, { method: 'POST', body: JSON.stringify(body) });
    showToast(`Preset '${id}' salvo!`);
    closePresetModal();
    await loadPresets();
  } catch (e) {
    setPresetFormError(e.message);
    showToast(e.message, true);
  }
}

async function deletePreset(id) {
  if (!confirm(`Excluir preset '${id}'?`)) return;
  try {
    await api(`/api/presets/${encodeURIComponent(id)}`, { method: 'DELETE' });
    showToast(`Preset '${id}' excluído.`);
    await loadPresets();
  } catch (e) {
    showToast(e.message, true);
  }
}

function toggleYamlMode() {
  const panel = document.getElementById('presets-yaml-panel');
  if (!panel) return;
  const opening = panel.classList.contains('hidden');
  panel.classList.toggle('hidden');
  if (opening) {
    setYamlError('');
    const ta = document.getElementById('yaml-textarea');
    if (ta) ta.focus();
  }
}

function revertYaml() {
  const ta = document.getElementById('yaml-textarea');
  if (!ta) return;
  ta.value = savedYamlSnapshot;
  setYamlError('');
  updateYamlDirtyState();
}

async function saveYaml() {
  const ta = document.getElementById('yaml-textarea');
  if (!ta) return;
  setYamlError('');
  try {
    const content = ta.value;
    await api('/api/presets', { method: 'PUT', body: JSON.stringify({ content }) });
    savedYamlSnapshot = content;
    updateYamlDirtyState();
    showToast('presets.yaml salvo!');
    await loadPresets();
  } catch (e) {
    setYamlError(e.message);
    showToast(e.message, true);
  }
}

// ---------- Actions ----------
async function forceSyncColab() {
  const btn = document.getElementById('btn-sync');
  if (btn) {
    btn.textContent = 'Sincronizando...';
    btn.disabled = true;
  }
  try {
    const data = await api('/api/overview?refresh=true');
    applyOverview(data);
    showToast('Colab sincronizado.');
  } catch (e) {
    showToast(e.message, true);
  } finally {
    if (btn) {
      btn.textContent = 'Sincronizar';
      btn.disabled = false;
    }
  }
}

async function startPreset(id) {
  try {
    await api(`/api/presets/${encodeURIComponent(id)}/start`, { method: 'POST' });
    showToast(`Iniciando '${id}'... acompanhe o progresso ao vivo.`);
  } catch (e) {
    showToast(e.message, true);
  }
}

async function stopSession(name) {
  try {
    await api(`/api/sessions/${encodeURIComponent(name)}/stop`, { method: 'POST' });
    showToast(`Sessão '${name}' encerrada.`);
    loadHistory().catch(() => {});
  } catch (e) {
    showToast(e.message, true);
  }
}

async function toggleKeepAlive(name, enabled) {
  try {
    await api(`/api/sessions/${encodeURIComponent(name)}/keepalive`, {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    });
    showToast(`Keep-alive ${enabled ? 'ativado' : 'desativado'}.`);
  } catch (e) {
    showToast(e.message, true);
  }
}

async function changeIdleTimeout(name, val) {
  try {
    const minutes = parseInt(val, 10);
    await api(`/api/sessions/${encodeURIComponent(name)}/idle-timeout`, {
      method: 'POST',
      body: JSON.stringify({ minutes }),
    });
    showToast(minutes === 0 ? 'Auto-stop desativado.' : `Auto-stop ajustado para ${minutes} min.`);
  } catch (e) {
    showToast(e.message, true);
  }
}

async function loadHistory() {
  const data = await api('/api/history?limit=30');
  const body = document.getElementById('history-body');
  if (!body) return;
  const items = data.items || [];
  if (items.length === 0) {
    body.innerHTML = '<tr><td colspan="8" class="px-4 py-6 text-slate-500 text-center">Nenhum histórico registrado ainda.</td></tr>';
    return;
  }
  body.innerHTML = items
    .map(
      (it) => `
    <tr class="hover:bg-slate-800/40">
      <td class="px-4 py-2.5 font-mono text-white">${escapeHtml(it.session_name)}</td>
      <td class="px-4 py-2.5 font-mono">${escapeHtml(it.preset_id || '-')}</td>
      <td class="px-4 py-2.5">${escapeHtml(it.gpu || '-')}</td>
      <td class="px-4 py-2.5 text-slate-400 tabular-nums">${it.started_at ? new Date(it.started_at * 1000).toLocaleString() : '-'}</td>
      <td class="px-4 py-2.5 tabular-nums">${fmtDuration(it.duration_sec)}</td>
      <td class="px-4 py-2.5 tabular-nums">${Number(it.rate_per_hour || 0).toFixed(2)}/hr</td>
      <td class="px-4 py-2.5 text-purple-300 font-medium tabular-nums">${Number(it.estimated_units || 0).toFixed(3)}</td>
      <td class="px-4 py-2.5">${escapeHtml(it.stop_reason || it.status)}</td>
    </tr>
  `
    )
    .join('');
}

// ---------- Integrations & API Tab ----------
function populateIntegrationsPresetSelect() {
  const select = document.getElementById('integrations-preset-select');
  const baseInput = document.getElementById('integrations-base-url');
  if (baseInput && !baseInput.value) {
    baseInput.value = window.location.origin;
  }
  if (!select) return;

  const prev = select.value;
  const ids = Object.keys(presetsCache);
  if (ids.length === 0) {
    select.innerHTML = '<option value="midas-batch-l4">midas-batch-l4</option>';
  } else {
    select.innerHTML = ids
      .map((id) => `<option value="${escapeHtml(id)}">${escapeHtml(id)} (${escapeHtml(presetsCache[id].gpu)})</option>`)
      .join('');
    if (prev && ids.includes(prev)) {
      select.value = prev;
    } else if (ids.includes('midas-batch-l4')) {
      select.value = 'midas-batch-l4';
    } else {
      select.value = ids[0];
    }
  }
  renderIntegrationSnippets();
}

function renderIntegrationSnippets() {
  const select = document.getElementById('integrations-preset-select');
  const baseInput = document.getElementById('integrations-base-url');
  const presetId = (select && select.value) || 'midas-batch-l4';
  const baseUrl = ((baseInput && baseInput.value) || window.location.origin).replace(/\/+$/, '');
  const preset = presetsCache[presetId] || {
    session: 'midas',
    local_port: 11434,
    ollama_model: 'qwen3:14b',
  };

  const port = preset.local_port || 11434;
  const model = preset.ollama_model || 'qwen3:14b';
  const sessionName = preset.session || 'midas';
  const apiKey = getApiKey();
  const keyHeaderLine = apiKey ? 'HEADERS = {"X-API-Key": os.environ.get("COLAB_MANAGER_API_KEY", "' + apiKey + '")}' : 'HEADERS = {}  # Opcional: {"X-API-Key": os.environ["COLAB_MANAGER_API_KEY"]}';
  const curlAuthFlag = apiKey ? ` \\\n  -H "X-API-Key: ${apiKey}"` : '';

  const midasCode = `import os
import httpx
from openai import OpenAI

MANAGER_URL = "${baseUrl}"
PRESET_ID = "${presetId}"
${keyHeaderLine}

session_name = "${sessionName}"
try:
    with httpx.Client(timeout=660.0) as http:
        resp = http.post(
            f"{MANAGER_URL}/api/presets/{PRESET_ID}/start",
            params={"wait": "true", "timeout_sec": 600},
            headers=HEADERS,
        )
        resp.raise_for_status()
        session = resp.json()
        session_name = session["session_name"]
        local_port = session.get("local_port", ${port})

    client = OpenAI(
        base_url=f"http://localhost:{local_port}/v1",
        api_key="ollama",
    )
    completion = client.chat.completions.create(
        model="${model}",
        messages=[{"role": "user", "content": "Resuma o Fato Relevante anexado."}],
    )
    print(completion.choices[0].message.content)
finally:
    with httpx.Client(timeout=30.0) as http:
        http.post(
            f"{MANAGER_URL}/api/sessions/{session_name}/stop",
            headers=HEADERS,
        )`;

  const maestriCode = `# Variáveis de ambiente para nós do Maestri / OpenCode / agentes
export OPENAI_BASE_URL="http://localhost:${port}/v1"
export OPENAI_API_KEY="ollama"
export OPENAI_MODEL="${model}"
export OLLAMA_HOST="http://localhost:${port}"

# Subir o preset antes de iniciar os agentes (opcional via API)
curl -sf -X POST "${baseUrl}/api/presets/${presetId}/start?wait=true"${curlAuthFlag}`;

  const curlCode = `# 1. Subir preset e aguardar estar pronto (ready)
curl -sS -X POST "${baseUrl}/api/presets/${presetId}/start?wait=true"${curlAuthFlag} | jq .

# 2. Testar endpoint OpenAI-compatible no túnel local
curl -sS "http://localhost:${port}/v1/chat/completions" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "${model}",
    "messages": [{"role": "user", "content": "Responda apenas: OK"}]
  }'

# 3. Encerrar sessão ao concluir
curl -sS -X POST "${baseUrl}/api/sessions/${sessionName}/stop"${curlAuthFlag}`;

  setText('snippet-midas', midasCode);
  setText('snippet-maestri', maestriCode);
  setText('snippet-curl', curlCode);
}

// ---------- Terminal (xterm.js) ----------
function fitTerminal() {
  if (!termFitAddon || !termInstance) return;
  const modal = document.getElementById('terminal-modal');
  if (!modal || modal.classList.contains('hidden')) return;
  try {
    termFitAddon.fit();
    if (termSocket && termSocket.readyState === WebSocket.OPEN) {
      termSocket.send(JSON.stringify({ type: 'resize', cols: termInstance.cols, rows: termInstance.rows }));
    }
  } catch {
    // Ignore fit while container has zero size
  }
}

function openTerminal(sessionName, force = false) {
  closeTerminal();
  termSessionName = sessionName;
  const modal = document.getElementById('terminal-modal');
  const container = document.getElementById('terminal-container');
  const titleEl = document.getElementById('terminal-title');
  const statusEl = document.getElementById('terminal-status');
  const dotEl = document.getElementById('terminal-dot');

  titleEl.textContent = `SSH · ${sessionName}`;
  statusEl.textContent = force ? 'reconectando (--force)...' : 'conectando...';
  dotEl.className = 'w-2.5 h-2.5 rounded-full bg-amber-400 animate-pulse';
  container.innerHTML = '';
  modal.classList.remove('hidden');

  termInstance = new Terminal({
    cursorBlink: true,
    fontSize: 13,
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
    theme: { background: '#0b1120', foreground: '#e2e8f0' },
  });
  termFitAddon = new FitAddon.FitAddon();
  termInstance.loadAddon(termFitAddon);
  termInstance.open(container);

  // Ctrl+Shift+C / Ctrl+Shift+V clipboard support; Esc passes through and never closes modal
  termInstance.attachCustomKeyEventHandler((ev) => {
    if (ev.type !== 'keydown') return true;
    const key = ev.key.toLowerCase();
    if (ev.ctrlKey && ev.shiftKey && key === 'c') {
      const selected = termInstance.getSelection();
      if (selected) {
        navigator.clipboard?.writeText(selected).catch(() => {});
      }
      return false;
    }
    if (ev.ctrlKey && ev.shiftKey && key === 'v') {
      navigator.clipboard
        ?.readText()
        .then((text) => {
          if (text && termSocket && termSocket.readyState === WebSocket.OPEN) {
            termSocket.send(JSON.stringify({ type: 'input', data: text }));
          }
        })
        .catch(() => {});
      return false;
    }
    return true;
  });

  termResizeObserver = new ResizeObserver(() => {
    window.requestAnimationFrame(fitTerminal);
  });
  termResizeObserver.observe(container);
  setTimeout(fitTerminal, 60);

  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const wsPath = buildAuthUrl(`/ws/terminal/${encodeURIComponent(sessionName)}`, {
    force: force ? 'true' : 'false',
  });
  termSocket = new WebSocket(`${proto}//${location.host}${wsPath}`);

  termSocket.onopen = () => {
    statusEl.textContent = 'conectado';
    dotEl.className = 'w-2.5 h-2.5 rounded-full bg-emerald-400';
    fitTerminal();
    if (termInstance) termInstance.focus();
  };

  termSocket.onmessage = (ev) => {
    if (termInstance) termInstance.write(ev.data);
  };

  termSocket.onclose = () => {
    statusEl.textContent = 'desconectado';
    dotEl.className = 'w-2.5 h-2.5 rounded-full bg-slate-500';
    if (termInstance) termInstance.write('\r\n\x1b[33m[Conexão encerrada]\x1b[0m\r\n');
  };

  termSocket.onerror = () => {
    statusEl.textContent = 'erro na conexão';
    dotEl.className = 'w-2.5 h-2.5 rounded-full bg-rose-500';
  };

  termInstance.onData((data) => {
    if (termSocket && termSocket.readyState === WebSocket.OPEN) {
      termSocket.send(JSON.stringify({ type: 'input', data }));
    }
  });

  termInstance.onResize(({ cols, rows }) => {
    if (termSocket && termSocket.readyState === WebSocket.OPEN) {
      termSocket.send(JSON.stringify({ type: 'resize', cols, rows }));
    }
  });
}

function reconnectTerminal(force = false) {
  if (termSessionName) openTerminal(termSessionName, force);
}

function sendQuickCmd(cmd) {
  if (termSocket && termSocket.readyState === WebSocket.OPEN) {
    termSocket.send(JSON.stringify({ type: 'input', data: `${cmd}\n` }));
    if (termInstance) termInstance.focus();
  }
}

function toggleTerminalFullscreen() {
  termFullscreen = !termFullscreen;
  const box = document.getElementById('terminal-box');
  const btn = document.getElementById('btn-term-fs');
  if (box) box.classList.toggle('terminal-box--fullscreen', termFullscreen);
  if (btn) btn.textContent = termFullscreen ? 'Restaurar' : 'Maximizar';
  setTimeout(fitTerminal, 80);
}

function closeTerminal() {
  if (termResizeObserver) {
    termResizeObserver.disconnect();
    termResizeObserver = null;
  }
  if (termSocket) {
    try {
      termSocket.close();
    } catch {
      // Ignore close error
    }
    termSocket = null;
  }
  if (termInstance) {
    try {
      termInstance.dispose();
    } catch {
      // Ignore dispose error
    }
    termInstance = null;
  }
  termFitAddon = null;
  termFullscreen = false;
  const box = document.getElementById('terminal-box');
  const btn = document.getElementById('btn-term-fs');
  if (box) box.classList.remove('terminal-box--fullscreen');
  if (btn) btn.textContent = 'Maximizar';
  const modal = document.getElementById('terminal-modal');
  if (modal) modal.classList.add('hidden');
}

// ---------- Event Delegation ----------
document.addEventListener('click', (ev) => {
  const target = ev.target.closest('[data-action]');
  if (!target) return;

  const action = target.dataset.action;
  switch (action) {
    case 'switch-tab':
      switchTab(target.dataset.tab);
      break;
    case 'sync':
      forceSyncColab();
      break;
    case 'open-auth-modal':
      openAuthModal('');
      break;
    case 'close-auth-modal':
      closeAuthModal();
      break;
    case 'clear-api-key':
      setApiKey('');
      closeAuthModal();
      showToast('API Key removida.');
      boot();
      break;
    case 'open-preset-modal':
      openPresetModal(null);
      break;
    case 'close-preset-modal':
      closePresetModal();
      break;
    case 'edit-preset':
      openPresetModal(target.dataset.id);
      break;
    case 'delete-preset':
      deletePreset(target.dataset.id);
      break;
    case 'start-preset':
      startPreset(target.dataset.id);
      break;
    case 'start-preset-and-dash':
      startPreset(target.dataset.id);
      switchTab('dashboard');
      break;
    case 'toggle-yaml':
      toggleYamlMode();
      break;
    case 'revert-yaml':
      revertYaml();
      break;
    case 'save-yaml':
      saveYaml();
      break;
    case 'load-history':
      loadHistory().catch((e) => showToast(e.message, true));
      break;
    case 'open-terminal':
      openTerminal(target.dataset.session, false);
      break;
    case 'reconnect-terminal':
      reconnectTerminal(target.dataset.force === 'true');
      break;
    case 'toggle-terminal-fullscreen':
      toggleTerminalFullscreen();
      break;
    case 'close-terminal':
      closeTerminal();
      break;
    case 'quick-cmd':
      sendQuickCmd(target.dataset.cmd || '');
      break;
    case 'stop-session':
      stopSession(target.dataset.session);
      break;
    case 'toggle-keepalive':
      toggleKeepAlive(target.dataset.session, target.dataset.enabled !== 'true');
      break;
    case 'copy-endpoint':
      copyText(target.dataset.endpoint || '');
      break;
    case 'copy-target': {
      const pre = document.getElementById(target.dataset.target);
      if (pre) copyText(pre.textContent || '', 'snippet');
      break;
    }
    default:
      break;
  }
});

document.addEventListener('change', (ev) => {
  const target = ev.target;
  if (target.matches('[data-action="change-idle-timeout"]')) {
    changeIdleTimeout(target.dataset.session, target.value);
    target.blur();
  } else if (target.id === 'integrations-preset-select') {
    renderIntegrationSnippets();
  }
});

document.addEventListener('input', (ev) => {
  const target = ev.target;
  if (target.id === 'yaml-textarea') {
    updateYamlDirtyState();
  } else if (target.id === 'pf-id' && !target.disabled) {
    validatePresetSlug(target.value);
  } else if (target.id === 'integrations-base-url') {
    renderIntegrationSnippets();
  }
});

document.addEventListener('submit', (ev) => {
  if (ev.target.id === 'preset-form') {
    submitPresetForm(ev);
  } else if (ev.target.id === 'auth-form') {
    ev.preventDefault();
    const keyVal = document.getElementById('auth-api-key-input').value;
    setApiKey(keyVal);
    closeAuthModal();
    showToast('API Key salva.');
    boot();
  }
});

// Ctrl+S / Cmd+S to save YAML when YAML editor is open; Esc NEVER closes terminal modal
document.addEventListener('keydown', (ev) => {
  if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 's') {
    const yamlPanel = document.getElementById('presets-yaml-panel');
    if (currentTab === 'presets' && yamlPanel && !yamlPanel.classList.contains('hidden')) {
      ev.preventDefault();
      saveYaml();
    }
  }
});

// ---------- Boot ----------
function boot() {
  updateApiKeyButtonState();
  fetchOverview().catch(() => {});
  loadPresets().catch(() => {});
  connectSSE();
}

boot();
setInterval(tickLiveTimers, 1000);
