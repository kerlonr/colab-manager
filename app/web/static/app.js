'use strict';

// ---------- Constants ----------
const SLUG_RE = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/;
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
let yamlDirty = false;
let sseSource = null;
let authPromptOpen = false;
let authState = {
  auth_enabled: false,
  authenticated: false,
  subject: null,
  auth_method: null,
  google_oauth_enabled: false,
  colab_auth_mode: 'oauth2',
};

const pendingStarts = new Set();
const pendingStops = new Set();

let termInstance = null;
let termFitAddon = null;
let termResizeObserver = null;
let termSocket = null;
let termSessionName = null;
let termFullscreen = false;

// ---------- Helpers ----------
function el(tag, className = '', text = null) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== null && text !== undefined) node.textContent = String(text);
  return node;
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

function showToast(msg, isError = false) {
  const box = document.getElementById('toast-container');
  if (!box) return;
  const toast = el(
    'div',
    isError
      ? 'rounded-lg px-4 py-2.5 text-xs font-medium border shadow-lg bg-rose-950/95 border-rose-700 text-rose-100'
      : 'rounded-lg px-4 py-2.5 text-xs font-medium border shadow-lg bg-slate-900/95 border-emerald-600/60 text-emerald-200',
    msg
  );
  box.appendChild(toast);
  setTimeout(() => toast.remove(), 4500);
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

function setText(id, text) {
  const node = document.getElementById(id);
  if (node && node.textContent !== text) {
    node.textContent = text;
  }
}

function buildUrl(path, paramsObj = {}) {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(paramsObj)) {
    if (v !== undefined && v !== null && v !== '') {
      params.set(k, String(v));
    }
  }
  const qs = params.toString();
  return qs ? `${path}?${qs}` : path;
}

function extractErrorDetail(data, fallbackStatus) {
  if (!data || typeof data !== 'object') return `HTTP ${fallbackStatus}`;
  if (Array.isArray(data.detail)) {
    return data.detail.map((d) => d.msg || JSON.stringify(d)).join('; ');
  }
  return data.detail || `HTTP ${fallbackStatus}`;
}

// ---------- Auth & Session State ----------
function updateAuthUI() {
  const userBadge = document.getElementById('auth-user-badge');
  const loginBtn = document.getElementById('btn-login');
  const logoutBtn = document.getElementById('btn-logout');
  const googleSection = document.getElementById('auth-google-section');

  const enabled = Boolean(authState.auth_enabled);
  const authenticated = Boolean(authState.authenticated);

  if (userBadge) {
    if (enabled && authenticated && authState.subject) {
      userBadge.textContent = String(authState.subject);
      userBadge.classList.remove('hidden');
    } else {
      userBadge.textContent = '';
      userBadge.classList.add('hidden');
    }
  }
  if (loginBtn) {
    loginBtn.classList.toggle('hidden', !(enabled && !authenticated));
  }
  if (logoutBtn) {
    logoutBtn.classList.toggle('hidden', !(enabled && authenticated));
  }
  if (googleSection) {
    googleSection.classList.toggle('hidden', !authState.google_oauth_enabled);
  }
}

async function fetchAuthStatus() {
  const res = await fetch('/api/auth/status', { credentials: 'same-origin' });
  const data = await res.json().catch(() => null);
  if (res.ok && data && typeof data === 'object') {
    authState = {
      auth_enabled: Boolean(data.auth_enabled),
      authenticated: Boolean(data.authenticated),
      subject: data.subject || null,
      auth_method: data.auth_method || null,
      google_oauth_enabled: Boolean(data.google_oauth_enabled),
      colab_auth_mode: data.colab_auth_mode || 'oauth2',
    };
  }
  updateAuthUI();
  return authState;
}

function openAuthModal(errorMsg = '') {
  const modal = document.getElementById('auth-modal');
  const input = document.getElementById('auth-api-key-input');
  const errEl = document.getElementById('auth-error');
  if (!modal || !input || !errEl) return;

  updateAuthUI();
  input.value = '';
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

async function submitApiKeyLogin(ev) {
  ev.preventDefault();
  const input = document.getElementById('auth-api-key-input');
  const errEl = document.getElementById('auth-error');
  const submitBtn = document.getElementById('btn-auth-submit');
  if (!input || !errEl) return;

  const apiKey = input.value.trim();
  if (!apiKey) {
    errEl.textContent = 'Informe a API Key.';
    errEl.classList.remove('hidden');
    input.focus();
    return;
  }

  errEl.textContent = '';
  errEl.classList.add('hidden');
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = 'Autenticando...';
  }

  try {
    const res = await fetch('/api/auth/login', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ api_key: apiKey }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const msg = res.status === 401 ? (data.detail || 'API Key inválida.') : extractErrorDetail(data, res.status);
      errEl.textContent = msg;
      errEl.classList.remove('hidden');
      input.focus();
      return;
    }

    input.value = '';
    closeAuthModal();
    showToast('Autenticado com sucesso.');
    await init();
  } catch (e) {
    errEl.textContent = e.message || 'Falha de rede ao autenticar.';
    errEl.classList.remove('hidden');
  } finally {
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = 'Entrar com API Key';
    }
  }
}

async function logoutSession() {
  try {
    await fetch('/api/auth/logout', {
      method: 'POST',
      credentials: 'same-origin',
    });
  } catch {
    // Ignore network failures during logout cleanup
  }

  if (sseSource) {
    sseSource.close();
    sseSource = null;
  }
  closeTerminal();
  latestOverview = null;
  setSseState('unauthorized', 'Desconectado');
  reconcileSessions([], []);
  renderColabAuth(null, null);
  showToast('Sessão encerrada.');
  await init();
}

// ---------- API Client ----------
async function api(url, opts = {}) {
  const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
  const res = await fetch(url, { credentials: 'same-origin', ...opts, headers });
  const data = await res.json().catch(() => ({}));

  if (res.status === 401) {
    setSseState('unauthorized', '401 Auth');
    if (sseSource) {
      sseSource.close();
      sseSource = null;
    }
    authState.authenticated = false;
    updateAuthUI();
    const detail = extractErrorDetail(data, 401) || 'Autenticação necessária (HTTP 401).';
    if (!authPromptOpen) {
      openAuthModal(detail);
    }
    throw new Error(detail);
  }

  if (!res.ok) {
    throw new Error(extractErrorDetail(data, res.status));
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
function connectSSE() {
  if (sseSource) {
    sseSource.close();
    sseSource = null;
  }
  setSseState('connecting', 'Conectando');
  const es = new EventSource('/api/events');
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
      const probe = await fetch('/api/overview', { credentials: 'same-origin' });
      if (probe.status === 401) {
        es.close();
        if (sseSource === es) sseSource = null;
        setSseState('unauthorized', '401 Auth');
        authState.authenticated = false;
        updateAuthUI();
        if (!authPromptOpen) {
          openAuthModal('Sessão expirada ou não autenticada (HTTP 401). Faça login novamente.');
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

// ---------- Colab Auth Status & Banner ----------
function getColabAuthDescriptor(colabAuth, usageError) {
  const status = colabAuth?.status || 'unknown';
  const hasUsageError = Boolean(usageError && String(usageError).trim());

  if (status === 'ok' && !hasUsageError) {
    return { pillState: 'ok', pillLabel: 'Colab: OK', title: 'Google Colab autenticado' };
  }
  if (status === 'ok' && hasUsageError) {
    return { pillState: 'error', pillLabel: 'Colab: Erro uso', title: 'Falha ao consultar saldo/uso do Colab' };
  }
  if (status === 'expired') {
    return { pillState: 'expired', pillLabel: 'Colab: Token expirado', title: 'Token do Google Colab expirado' };
  }
  if (status === 'missing') {
    return { pillState: 'missing', pillLabel: 'Colab: Não autenticado', title: 'Credenciais do Google Colab ausentes' };
  }
  if (status === 'ssh_missing') {
    return { pillState: 'ssh_missing', pillLabel: 'Colab: Sem chave SSH', title: 'Chave SSH do Google Colab não encontrada' };
  }
  if (status === 'error') {
    return { pillState: 'error', pillLabel: 'Colab: Erro auth', title: 'Erro na autenticação do Google Colab' };
  }
  return { pillState: 'unknown', pillLabel: 'Colab: Desconhecido', title: 'Status de autenticação do Google Colab desconhecido' };
}

function renderColabAuth(colabAuth, usageError) {
  const pill = document.getElementById('colab-auth-pill');
  const banner = document.getElementById('colab-auth-banner');
  const titleEl = document.getElementById('colab-auth-banner-title');
  const detailEl = document.getElementById('colab-auth-banner-detail');
  const hintEl = document.getElementById('colab-auth-banner-hint');

  if (!colabAuth && !usageError) {
    if (pill) {
      pill.dataset.state = 'unknown';
      pill.title = 'Status da autenticação Google Colab';
      const labelNode = pill.querySelector('.colab-auth-label');
      if (labelNode) labelNode.textContent = 'Colab: --';
    }
    if (banner) banner.classList.add('hidden');
    return;
  }

  const desc = getColabAuthDescriptor(colabAuth, usageError);
  if (pill) {
    pill.dataset.state = desc.pillState;
    const labelNode = pill.querySelector('.colab-auth-label');
    if (labelNode && labelNode.textContent !== desc.pillLabel) {
      labelNode.textContent = desc.pillLabel;
    }
    const tipParts = [colabAuth?.detail, usageError].filter(Boolean);
    pill.title = tipParts.length > 0 ? tipParts.join(' — ') : desc.title;
  }

  if (!banner) return;
  const status = colabAuth?.status || 'unknown';
  const hasUsageError = Boolean(usageError && String(usageError).trim());
  const shouldShowBanner = status !== 'ok' || hasUsageError;

  if (!shouldShowBanner) {
    banner.classList.add('hidden');
    return;
  }

  const isSevere = status === 'missing' || status === 'error' || status === 'expired';
  banner.className = isSevere
    ? 'rounded-xl border p-4 flex flex-wrap items-start justify-between gap-4 bg-rose-950/45 border-rose-700/70'
    : 'rounded-xl border p-4 flex flex-wrap items-start justify-between gap-4 bg-amber-950/40 border-amber-700/70';

  if (titleEl) {
    titleEl.className = isSevere ? 'text-sm font-semibold text-rose-200' : 'text-sm font-semibold text-amber-200';
    titleEl.textContent = desc.title;
  }

  if (detailEl) {
    const parts = [];
    if (colabAuth?.detail) parts.push(String(colabAuth.detail));
    if (hasUsageError && String(usageError) !== String(colabAuth?.detail || '')) {
      parts.push(`Uso Colab: ${usageError}`);
    }
    detailEl.className = isSevere
      ? 'text-xs font-mono text-rose-100/90 break-words'
      : 'text-xs font-mono text-amber-100/90 break-words';
    detailEl.textContent = parts.join(' | ') || 'Credenciais do google-colab-cli não validadas.';
  }

  if (hintEl) {
    const authMode = colabAuth?.auth_mode || authState.colab_auth_mode || 'oauth2';
    let hintText = '';
    if (status === 'ssh_missing' || colabAuth?.ssh_key_found === false) {
      hintText = 'Chave SSH do Colab ausente. Verifique as chaves SSH locais ou reautentique o google-colab-cli no servidor e clique em Reverificar.';
    } else if (authMode === 'adc') {
      hintText = 'Modo ADC ativo: execute "gcloud auth application-default login" no servidor e clique em Reverificar.';
    } else {
      hintText = 'Modo OAuth2 ativo: execute "colab usage" no servidor para reautenticar o google-colab-cli e clique em Reverificar.';
    }
    hintEl.className = isSevere ? 'text-[11px] text-rose-200/80' : 'text-[11px] text-amber-200/80';
    hintEl.textContent = hintText;
  }

  banner.classList.remove('hidden');
}

async function refreshColabAuth() {
  const recheckBtn = document.getElementById('btn-colab-recheck');
  if (recheckBtn) {
    recheckBtn.disabled = true;
    recheckBtn.textContent = 'Verificando...';
  }
  try {
    const authInfo = await api('/api/colab/auth?refresh=true');
    if (!latestOverview) latestOverview = {};
    latestOverview.colab_auth = authInfo;
    renderColabAuth(authInfo, latestOverview.usage?.error || null);
    if (authInfo.status === 'ok') {
      showToast('Autenticação Google Colab verificada: OK.');
      fetchOverview().catch(() => {});
    } else {
      showToast(authInfo.detail || `Status Colab: ${authInfo.status}`, true);
    }
  } catch (e) {
    showToast(e.message, true);
  } finally {
    if (recheckBtn) {
      recheckBtn.disabled = false;
      recheckBtn.textContent = 'Reverificar';
    }
  }
}

async function logoutColabAuth() {
  if (!window.confirm('Limpar as credenciais locais do google-colab-cli? Será necessário reautenticar no servidor para iniciar novas sessões.')) {
    return;
  }
  const btn = document.getElementById('btn-colab-logout');
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Limpando...';
  }
  try {
    const res = await api('/api/colab/auth/logout', { method: 'POST' });
    if (!latestOverview) latestOverview = {};
    if (res.colab_auth) {
      latestOverview.colab_auth = res.colab_auth;
    }
    renderColabAuth(latestOverview.colab_auth || null, latestOverview.usage?.error || null);
    showToast(res.output ? `Credenciais Colab limpas: ${res.output}` : 'Credenciais Colab desconectadas.');
  } catch (e) {
    showToast(e.message, true);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = 'Limpar credenciais Colab';
    }
  }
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

  renderColabAuth(data.colab_auth || null, u.error || null);
  reconcileSessions(managed, unmanaged);
  tickLiveTimers();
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
    selectEl.replaceChildren(
      ...opts.map((m) => {
        const opt = document.createElement('option');
        opt.value = String(m);
        opt.textContent = m === 0 ? 'Auto-stop: Off' : `Auto-stop: ${m}m`;
        return opt;
      })
    );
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

  const topRow = el('div', 'flex flex-wrap items-start justify-between gap-3');
  const leftCol = el('div', 'space-y-1.5 min-w-0');

  const chipsRow = el('div', 'flex items-center gap-2 flex-wrap');
  const presetNameEl = el('span', 'font-semibold text-white text-sm');
  presetNameEl.dataset.role = 'preset-name';
  const statusBadgeEl = el('span', 'px-2 py-0.5 text-[11px] rounded-full border');
  statusBadgeEl.dataset.role = 'status-badge';
  const sessionChipEl = el('span', 'px-2 py-0.5 text-[11px] rounded bg-slate-800 text-slate-300 font-mono');
  sessionChipEl.dataset.role = 'session-chip';
  const gpuChipEl = el('span', 'px-2 py-0.5 text-[11px] rounded bg-slate-800 text-sky-300');
  gpuChipEl.dataset.role = 'gpu-chip';

  const endpointBtn = el(
    'button',
    'hidden px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-emerald-300 font-mono text-[11px] border border-slate-700 tabular-nums'
  );
  endpointBtn.type = 'button';
  endpointBtn.dataset.role = 'endpoint-btn';
  endpointBtn.dataset.action = 'copy-endpoint';
  endpointBtn.title = 'Clique para copiar endpoint';

  chipsRow.append(presetNameEl, statusBadgeEl, sessionChipEl, gpuChipEl, endpointBtn);

  const stepperEl = el('div', 'boot-stepper');
  stepperEl.dataset.role = 'stepper';
  BOOT_STAGES.forEach((st, i) => {
    if (i > 0) stepperEl.appendChild(el('span', 'boot-sep', '→'));
    const step = el('span', 'boot-step', st.label);
    step.dataset.stepId = st.id;
    step.dataset.state = 'pending';
    stepperEl.appendChild(step);
  });

  const metricsRow = el('div', 'text-xs text-slate-400 flex flex-wrap gap-x-4 gap-y-1 pt-0.5 tabular-nums');

  const elapsedWrap = el('span', '', 'Tempo: ');
  const elapsedStrong = el('strong', 'text-slate-200', '--');
  elapsedStrong.dataset.role = 'live-elapsed';
  elapsedWrap.appendChild(elapsedStrong);

  const rateWrap = el('span', '', 'Taxa: ');
  const rateStrong = el('strong', 'text-amber-300', '--');
  rateStrong.dataset.role = 'rate';
  rateWrap.appendChild(rateStrong);

  const unitsWrap = el('span', '', 'Gasto est.: ');
  const unitsStrong = el('strong', 'text-purple-300', '--');
  unitsStrong.dataset.role = 'live-units';
  unitsWrap.appendChild(unitsStrong);

  const liveIdleSpan = el('span');
  liveIdleSpan.dataset.role = 'live-idle';

  const liveMaxRtSpan = el('span', 'hidden');
  liveMaxRtSpan.dataset.role = 'live-max-runtime';

  metricsRow.append(elapsedWrap, rateWrap, unitsWrap, liveIdleSpan, liveMaxRtSpan);
  leftCol.append(chipsRow, stepperEl, metricsRow);

  const controlsCol = el('div', 'flex flex-wrap items-center gap-2');

  const retryBtn = el(
    'button',
    'hidden px-3 py-1.5 rounded-lg text-xs font-semibold bg-sky-600 hover:bg-sky-500 disabled:opacity-50 text-white transition',
    'Tentar novamente'
  );
  retryBtn.type = 'button';
  retryBtn.dataset.role = 'retry-btn';
  retryBtn.dataset.action = 'retry-preset';

  const termBtn = el(
    'button',
    'hidden px-3 py-1.5 rounded-lg text-xs font-semibold bg-indigo-600 hover:bg-indigo-500 text-white transition',
    'Terminal'
  );
  termBtn.type = 'button';
  termBtn.dataset.role = 'terminal-btn';
  termBtn.dataset.action = 'open-terminal';
  termBtn.dataset.session = s.session_name;

  const idleSelect = el(
    'select',
    'bg-slate-950 border border-slate-700 rounded-lg px-2 py-1.5 text-xs text-slate-300 disabled:opacity-40'
  );
  idleSelect.dataset.role = 'idle-select';
  idleSelect.dataset.action = 'change-idle-timeout';
  idleSelect.dataset.session = s.session_name;
  idleSelect.setAttribute('aria-label', 'Auto-stop por inatividade');

  const kaBtn = el('button', 'px-3 py-1.5 rounded-lg text-xs font-medium border transition');
  kaBtn.type = 'button';
  kaBtn.dataset.role = 'keepalive-btn';
  kaBtn.dataset.action = 'toggle-keepalive';
  kaBtn.dataset.session = s.session_name;

  const stopBtn = el(
    'button',
    'px-3 py-1.5 rounded-lg text-xs font-semibold bg-rose-600 hover:bg-rose-500 disabled:opacity-50 text-white transition',
    'Encerrar'
  );
  stopBtn.type = 'button';
  stopBtn.dataset.role = 'stop-btn';
  stopBtn.dataset.action = 'stop-session';
  stopBtn.dataset.session = s.session_name;

  controlsCol.append(retryBtn, termBtn, idleSelect, kaBtn, stopBtn);
  topRow.append(leftCol, controlsCol);

  const errorBox = el('div', 'hidden text-xs text-rose-300 bg-rose-950/60 border border-rose-800 rounded-lg p-2.5');
  errorBox.dataset.role = 'error-box';

  const logsPre = el(
    'pre',
    'bg-slate-950 border border-slate-800/90 rounded-lg p-3 text-[11px] font-mono text-slate-400 overflow-x-auto overflow-y-auto max-h-44 leading-relaxed'
  );
  logsPre.dataset.role = 'logs';

  card.append(topRow, errorBox, logsPre);
  updateManagedCard(card, s);
  return card;
}

function updateManagedCard(card, s) {
  const isError = s.status === 'error';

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
    const endpointUrl = s.openai_base_url || s.ollama_base_url || '';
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

  const retryBtn = card.querySelector('[data-role="retry-btn"]');
  if (retryBtn) {
    const showRetry = isError && Boolean(s.preset_id);
    retryBtn.classList.toggle('hidden', !showRetry);
    retryBtn.dataset.presetId = s.preset_id || '';
    const isStarting = Boolean(s.preset_id && pendingStarts.has(s.preset_id));
    retryBtn.disabled = isStarting;
    const retryText = isStarting ? 'Iniciando...' : 'Tentar novamente';
    if (retryBtn.textContent !== retryText) retryBtn.textContent = retryText;
  }

  const termBtn = card.querySelector('[data-role="terminal-btn"]');
  if (termBtn) {
    termBtn.classList.toggle('hidden', s.status !== 'running');
  }

  const idleSelect = card.querySelector('[data-role="idle-select"]');
  if (idleSelect) {
    idleSelect.classList.toggle('hidden', isError);
    if (!isError) {
      syncIdleSelect(idleSelect, s);
    }
  }

  const kaBtn = card.querySelector('[data-role="keepalive-btn"]');
  if (kaBtn) {
    kaBtn.classList.toggle('hidden', isError);
    if (!isError) {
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
  }

  const stopBtn = card.querySelector('[data-role="stop-btn"]');
  if (stopBtn) {
    const isStopping = pendingStops.has(s.session_name);
    stopBtn.disabled = isStopping;
    const stopText = isStopping ? 'Encerrando...' : 'Encerrar';
    if (stopBtn.textContent !== stopText) stopBtn.textContent = stopText;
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

  const left = el('div');
  const top = el('div', 'flex items-center gap-2 flex-wrap');
  const titleEl = el('span', 'font-semibold text-amber-200 text-sm');
  titleEl.dataset.role = 'title';
  const hwEl = el('span', 'px-2 py-0.5 text-[11px] rounded bg-slate-800 text-slate-300');
  hwEl.dataset.role = 'hardware';
  const stEl = el('span', 'px-2 py-0.5 text-[11px] rounded bg-slate-800 text-slate-400');
  stEl.dataset.role = 'status';
  top.append(titleEl, hwEl, stEl);
  left.append(
    top,
    el('div', 'text-xs text-slate-400 mt-0.5', 'Iniciada fora do painel atual. Você pode abrir o terminal ou encerrar.')
  );

  const actions = el('div', 'flex items-center gap-2');
  const termBtn = el(
    'button',
    'px-3 py-1.5 rounded-lg text-xs font-semibold bg-indigo-600 hover:bg-indigo-500 text-white',
    'Terminal'
  );
  termBtn.type = 'button';
  termBtn.dataset.action = 'open-terminal';
  termBtn.dataset.session = r.session_name;

  const stopBtn = el(
    'button',
    'px-3 py-1.5 rounded-lg text-xs font-semibold bg-rose-600 hover:bg-rose-500 disabled:opacity-50 text-white',
    'Encerrar'
  );
  stopBtn.type = 'button';
  stopBtn.dataset.role = 'stop-btn';
  stopBtn.dataset.action = 'stop-session';
  stopBtn.dataset.session = r.session_name;

  actions.append(termBtn, stopBtn);
  card.append(left, actions);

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

  const stopBtn = card.querySelector('[data-role="stop-btn"]');
  if (stopBtn) {
    const isStopping = pendingStops.has(r.session_name);
    stopBtn.disabled = isStopping;
    const stopText = isStopping ? 'Encerrando...' : 'Encerrar';
    if (stopBtn.textContent !== stopText) stopBtn.textContent = stopText;
  }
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
      const empty = el(
        'div',
        'text-xs text-slate-500 bg-slate-900/50 border border-slate-800/80 rounded-xl p-5 text-center'
      );
      empty.dataset.emptyState = 'true';
      empty.append('Nenhuma sessão ativa no momento (consumo ');
      empty.appendChild(el('strong', 'text-emerald-400 tabular-nums', '0.00/hr'));
      empty.append('). Inicie um preset abaixo.');
      container.replaceChildren(empty);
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
  const container = document.getElementById('active-sessions');
  if (!container) return;

  const cardsBySession = new Map();
  for (const child of container.children) {
    if (child.dataset.session) {
      cardsBySession.set(child.dataset.session, child);
    }
  }

  const now = Date.now() / 1000;
  for (const s of latestOverview.managed_sessions || []) {
    const card = cardsBySession.get(s.session_name);
    if (!card) continue;

    const elapsed = Math.max(0, now - (s.started_at || now));
    const estUnits = (elapsed / 3600) * (s.rate_per_hour || 0);

    const elElapsed = card.querySelector('[data-role="live-elapsed"]');
    if (elElapsed) elElapsed.textContent = fmtDuration(elapsed);

    const elUnits = card.querySelector('[data-role="live-units"]');
    if (elUnits) elUnits.textContent = `${estUnits.toFixed(3)} u`;

    const elIdle = card.querySelector('[data-role="live-idle"]');
    if (elIdle) {
      if (s.status === 'error') {
        elIdle.classList.add('hidden');
      } else {
        elIdle.classList.remove('hidden');
        if (s.keep_alive) {
          const text = `Keep-alive ativo (ping ${Number(s.keep_alive_interval_min || 10)}m)`;
          if (elIdle.dataset.renderKey !== `ka:${text}`) {
            elIdle.dataset.renderKey = `ka:${text}`;
            elIdle.replaceChildren(el('span', 'text-emerald-400 font-medium', text));
          }
        } else if (s.status === 'running' && s.idle_timeout_min > 0) {
          const idleSec = Math.max(0, now - (s.last_activity_at || now));
          const rem = Math.max(0, s.idle_timeout_min * 60 - idleSec);
          const durText = fmtDuration(rem);
          if (elIdle.dataset.renderKey !== `idle:${durText}`) {
            elIdle.dataset.renderKey = `idle:${durText}`;
            const span = el('span', 'text-amber-300', 'Auto-stop em ');
            span.appendChild(el('strong', '', durText));
            elIdle.replaceChildren(span);
          }
        } else if (elIdle.dataset.renderKey !== 'off') {
          elIdle.dataset.renderKey = 'off';
          elIdle.replaceChildren(el('span', 'text-slate-500', 'Auto-stop off'));
        }
      }
    }

    const elMaxRt = card.querySelector('[data-role="live-max-runtime"]');
    if (elMaxRt) {
      const maxMin = Number(s.max_runtime_min || 0);
      if (maxMin > 0 && s.status !== 'error') {
        const remRt = Math.max(0, maxMin * 60 - elapsed);
        const durText = fmtDuration(remRt);
        elMaxRt.classList.remove('hidden');
        if (elMaxRt.dataset.renderKey !== `max:${durText}`) {
          elMaxRt.dataset.renderKey = `max:${durText}`;
          elMaxRt.replaceChildren('Max runtime: ', el('strong', 'text-sky-300', durText));
        }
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
  if (!ta) return;

  yamlDirty = ta.value !== savedYamlSnapshot;
  if (badge) badge.classList.toggle('hidden', !yamlDirty);
  if (revertBtn) revertBtn.classList.toggle('hidden', !yamlDirty);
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

function buildQuickPresetCard(id, p) {
  const card = el(
    'div',
    'bg-slate-900/80 border border-slate-800 hover:border-slate-700 rounded-xl p-4 flex flex-col justify-between gap-3 transition'
  );
  const body = el('div', 'space-y-1');

  const header = el('div', 'flex items-center justify-between gap-2');
  header.append(
    el('h3', 'font-semibold text-sm text-white', p.name),
    el('span', 'px-2 py-0.5 text-[11px] rounded bg-sky-500/15 text-sky-300 border border-sky-500/30', p.gpu)
  );

  const desc = el('p', 'text-xs text-slate-400', p.description || '');
  const chips = el('div', 'flex flex-wrap gap-1.5 pt-1 text-[11px] text-slate-400');
  chips.appendChild(el('span', 'px-2 py-0.5 rounded bg-slate-800 font-mono', p.session));
  if (p.ollama_model) {
    chips.appendChild(el('span', 'px-2 py-0.5 rounded bg-slate-800 font-mono text-slate-300', p.ollama_model));
  }
  if (p.local_port) {
    chips.appendChild(el('span', 'px-2 py-0.5 rounded bg-slate-800 tabular-nums', `:${p.local_port}→:${p.remote_port ?? p.local_port}`));
  }
  const idleText = p.keep_alive
    ? `keep-alive (${p.keep_alive_interval_min ?? 10}m)`
    : `idle ${p.idle_timeout_min}m`;
  chips.appendChild(el('span', 'px-2 py-0.5 rounded bg-slate-800 tabular-nums', idleText));
  if (p.max_runtime_min > 0) {
    chips.appendChild(el('span', 'px-2 py-0.5 rounded bg-slate-800 tabular-nums', `max ${p.max_runtime_min}m`));
  }

  body.append(header, desc, chips);

  const footer = el('div', 'flex justify-end');
  const startBtn = el(
    'button',
    'px-4 py-1.5 rounded-lg bg-sky-600 hover:bg-sky-500 disabled:opacity-50 text-xs font-semibold text-white transition',
    pendingStarts.has(id) ? 'Iniciando...' : 'Iniciar'
  );
  startBtn.type = 'button';
  startBtn.dataset.action = 'start-preset';
  startBtn.dataset.id = id;
  startBtn.disabled = pendingStarts.has(id);
  footer.appendChild(startBtn);

  card.append(body, footer);
  return card;
}

function buildManagePresetCard(id, p) {
  const card = el('div', 'bg-slate-900 border border-slate-800 rounded-xl p-4 flex flex-col justify-between gap-3');
  const body = el('div', 'space-y-1.5');

  const header = el('div', 'flex items-center justify-between gap-2');
  const titleWrap = el('div');
  titleWrap.append(
    el('h3', 'font-semibold text-sm text-white', p.name),
    el('span', 'text-[11px] font-mono text-slate-500', id)
  );
  header.append(
    titleWrap,
    el('span', 'px-2 py-0.5 text-[11px] rounded bg-sky-500/15 text-sky-300 border border-sky-500/30', p.gpu)
  );

  const desc = el('p', 'text-xs text-slate-400', p.description || '');
  const chips = el('div', 'flex flex-wrap gap-1.5 text-[11px] text-slate-400 tabular-nums');
  chips.append(
    el('span', 'px-2 py-0.5 rounded bg-slate-800 font-mono', `sessão: ${p.session}`),
    el('span', 'px-2 py-0.5 rounded bg-slate-800', `portas: ${p.local_port ?? 0}→${p.remote_port ?? 0}`),
    el('span', 'px-2 py-0.5 rounded bg-slate-800', `ready: ${p.ready_timeout_sec ?? 420}s`)
  );
  if (p.max_runtime_min > 0) {
    chips.appendChild(el('span', 'px-2 py-0.5 rounded bg-slate-800', `max ${p.max_runtime_min}m`));
  }

  body.append(header, desc, chips);

  const footer = el('div', 'flex items-center justify-between pt-2 border-t border-slate-800/80');
  const leftBtns = el('div', 'flex gap-2');

  const editBtn = el('button', 'px-2.5 py-1 rounded bg-slate-800 hover:bg-slate-700 text-xs text-slate-300', 'Editar');
  editBtn.type = 'button';
  editBtn.dataset.action = 'edit-preset';
  editBtn.dataset.id = id;

  const delBtn = el('button', 'px-2.5 py-1 rounded bg-slate-800 hover:bg-rose-900/60 text-xs text-rose-300', 'Excluir');
  delBtn.type = 'button';
  delBtn.dataset.action = 'delete-preset';
  delBtn.dataset.id = id;

  leftBtns.append(editBtn, delBtn);

  const startBtn = el(
    'button',
    'px-3 py-1 rounded-lg bg-sky-600 hover:bg-sky-500 disabled:opacity-50 text-xs font-semibold text-white',
    pendingStarts.has(id) ? 'Iniciando...' : 'Iniciar'
  );
  startBtn.type = 'button';
  startBtn.dataset.action = 'start-preset-and-dash';
  startBtn.dataset.id = id;
  startBtn.disabled = pendingStarts.has(id);

  footer.append(leftBtns, startBtn);
  card.append(body, footer);
  return card;
}

async function loadPresets() {
  const data = await api('/api/presets');
  presetsCache = data.presets || {};
  savedYamlSnapshot = data.raw_yaml || '';

  const ta = document.getElementById('yaml-textarea');
  if (ta && !yamlDirty && document.activeElement !== ta) {
    ta.value = savedYamlSnapshot;
    updateYamlDirtyState();
  }

  const entries = Object.entries(presetsCache);

  const quickGrid = document.getElementById('quick-presets-grid');
  if (quickGrid) {
    if (entries.length === 0) {
      quickGrid.replaceChildren(el('div', 'text-xs text-slate-500', 'Nenhum preset configurado.'));
    } else {
      quickGrid.replaceChildren(...entries.map(([id, p]) => buildQuickPresetCard(id, p)));
    }
  }

  const manageGrid = document.getElementById('presets-manage-grid');
  if (manageGrid) {
    if (entries.length === 0) {
      manageGrid.replaceChildren(el('div', 'text-xs text-slate-500', 'Nenhum preset configurado.'));
    } else {
      manageGrid.replaceChildren(...entries.map(([id, p]) => buildManagePresetCard(id, p)));
    }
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
    msg = 'Use apenas letras (a-z, A-Z), números (0-9), "-" ou "_" (1 a 64 caracteres, começando por letra ou número).';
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
  document.getElementById('pf-ready-timeout').value = p?.ready_timeout_sec ?? 420;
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
    ready_timeout_sec: Math.max(1, parseInt(document.getElementById('pf-ready-timeout').value || '420', 10)),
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
  if (!window.confirm(`Excluir preset '${id}'?`)) return;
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
  yamlDirty = false;
  setYamlError('');
  updateYamlDirtyState();
}

async function reloadYaml() {
  if (yamlDirty && !window.confirm('Existem alterações não salvas no YAML. Descartar e recarregar do servidor?')) {
    return;
  }
  yamlDirty = false;
  setYamlError('');
  try {
    await loadPresets();
    const ta = document.getElementById('yaml-textarea');
    if (ta) {
      ta.value = savedYamlSnapshot;
      updateYamlDirtyState();
    }
    showToast('presets.yaml recarregado.');
  } catch (e) {
    showToast(e.message, true);
  }
}

async function saveYaml() {
  const ta = document.getElementById('yaml-textarea');
  if (!ta) return;
  setYamlError('');
  try {
    const content = ta.value;
    await api('/api/presets', { method: 'PUT', body: JSON.stringify({ content }) });
    savedYamlSnapshot = content;
    yamlDirty = false;
    updateYamlDirtyState();
    showToast('presets.yaml salvo!');
    await loadPresets();
  } catch (e) {
    setYamlError(e.message);
    showToast(e.message, true);
  }
}

// ---------- Actions ----------
function syncStartButtonsState(presetId) {
  const isStarting = pendingStarts.has(presetId);
  for (const btn of document.querySelectorAll('[data-action="start-preset"], [data-action="start-preset-and-dash"]')) {
    if (btn.dataset.id === presetId) {
      btn.disabled = isStarting;
      btn.textContent = isStarting ? 'Iniciando...' : 'Iniciar';
    }
  }
  for (const btn of document.querySelectorAll('[data-action="retry-preset"]')) {
    if (btn.dataset.presetId === presetId) {
      btn.disabled = isStarting;
      btn.textContent = isStarting ? 'Iniciando...' : 'Tentar novamente';
    }
  }
}

function syncStopButtonsState(sessionName) {
  const isStopping = pendingStops.has(sessionName);
  for (const btn of document.querySelectorAll('[data-action="stop-session"]')) {
    if (btn.dataset.session === sessionName) {
      btn.disabled = isStopping;
      btn.textContent = isStopping ? 'Encerrando...' : 'Encerrar';
    }
  }
}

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
  if (!id || pendingStarts.has(id)) return;
  pendingStarts.add(id);
  syncStartButtonsState(id);
  try {
    await api(`/api/presets/${encodeURIComponent(id)}/start`, { method: 'POST' });
    showToast(`Iniciando '${id}'... acompanhe o progresso ao vivo.`);
  } catch (e) {
    showToast(e.message, true);
  } finally {
    pendingStarts.delete(id);
    syncStartButtonsState(id);
  }
}

async function stopSession(name) {
  if (!name || pendingStops.has(name)) return;
  if (!window.confirm(`Encerrar a sessão '${name}'? A VM no Colab será desligada.`)) {
    return;
  }
  pendingStops.add(name);
  syncStopButtonsState(name);
  try {
    await api(`/api/sessions/${encodeURIComponent(name)}/stop`, { method: 'POST' });
    showToast(`Sessão '${name}' encerrada.`);
    loadHistory().catch(() => {});
  } catch (e) {
    showToast(e.message, true);
  } finally {
    pendingStops.delete(name);
    syncStopButtonsState(name);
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
    const tr = el('tr');
    const td = el('td', 'px-4 py-6 text-slate-500 text-center', 'Nenhum histórico registrado ainda.');
    td.colSpan = 8;
    tr.appendChild(td);
    body.replaceChildren(tr);
    return;
  }

  body.replaceChildren(
    ...items.map((it) => {
      const tr = el('tr', 'hover:bg-slate-800/40');
      tr.append(
        el('td', 'px-4 py-2.5 font-mono text-white', it.session_name),
        el('td', 'px-4 py-2.5 font-mono', it.preset_id || '-'),
        el('td', 'px-4 py-2.5', it.gpu || '-'),
        el(
          'td',
          'px-4 py-2.5 text-slate-400 tabular-nums',
          it.started_at ? new Date(it.started_at * 1000).toLocaleString() : '-'
        ),
        el('td', 'px-4 py-2.5 tabular-nums', fmtDuration(it.duration_sec)),
        el('td', 'px-4 py-2.5 tabular-nums', `${Number(it.rate_per_hour || 0).toFixed(2)}/hr`),
        el('td', 'px-4 py-2.5 text-purple-300 font-medium tabular-nums', Number(it.estimated_units || 0).toFixed(3)),
        el('td', 'px-4 py-2.5', it.stop_reason || it.status)
      );
      return tr;
    })
  );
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
    const opt = document.createElement('option');
    opt.value = '';
    opt.textContent = '(nenhum preset configurado)';
    select.replaceChildren(opt);
  } else {
    select.replaceChildren(
      ...ids.map((id) => {
        const opt = document.createElement('option');
        opt.value = id;
        opt.textContent = `${id} (${presetsCache[id].gpu})`;
        return opt;
      })
    );
    if (prev && ids.includes(prev)) {
      select.value = prev;
    } else {
      select.value = ids[0];
    }
  }
  renderIntegrationSnippets();
}

function renderIntegrationSnippets() {
  const select = document.getElementById('integrations-preset-select');
  const baseInput = document.getElementById('integrations-base-url');
  const firstPresetId = Object.keys(presetsCache)[0] || '';
  const presetId = (select && select.value) || firstPresetId || 'meu-preset';
  const baseUrl = ((baseInput && baseInput.value) || window.location.origin).replace(/\/+$/, '');
  const preset = presetsCache[presetId] || {
    session: 'ia',
    local_port: 11434,
    ollama_model: 'qwen3:14b',
  };

  const port = Number(preset.local_port) > 0 ? Number(preset.local_port) : 11434;
  const model = preset.ollama_model || 'qwen3:14b';
  const sessionName = preset.session || 'ia';

  const pythonCode = `import os
import httpx
from openai import OpenAI

MANAGER_URL = "${baseUrl}"
PRESET_ID = "${presetId}"
HEADERS = {"X-API-Key": os.environ["COLAB_MANAGER_API_KEY"]}  # Remova se autenticação estiver desativada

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
        openai_base_url = session.get("openai_base_url") or f"http://localhost:{session.get('local_port', ${port})}/v1"

    os.environ.setdefault("OPENAI_API_KEY", "ollama")
    with OpenAI(base_url=openai_base_url) as client:
        completion = client.chat.completions.create(
            model="${model}",
            messages=[{"role": "user", "content": "Responda apenas: OK"}],
        )
        print(completion.choices[0].message.content)
finally:
    with httpx.Client(timeout=30.0) as http:
        http.post(
            f"{MANAGER_URL}/api/sessions/{session_name}/stop",
            headers=HEADERS,
        )`;

  const envCode = `# Variáveis de ambiente para clientes OpenAI-compatible e agentes locais
export OPENAI_BASE_URL="http://localhost:${port}/v1"
export OPENAI_API_KEY="ollama"
export OPENAI_MODEL="${model}"
export OLLAMA_HOST="http://localhost:${port}"
export COLAB_MANAGER_API_KEY="sua-api-key-aqui"

# Subir o preset antes de iniciar os clientes (opcional via API)
curl -sf -X POST "${baseUrl}/api/presets/${presetId}/start?wait=true" \\
  -H "X-API-Key: $COLAB_MANAGER_API_KEY"`;

  const curlCode = `# 1. Subir preset e aguardar estar pronto (ready)
curl -sS -X POST "${baseUrl}/api/presets/${presetId}/start?wait=true" \\
  -H "X-API-Key: $COLAB_MANAGER_API_KEY" | jq .

# 2. Testar endpoint OpenAI-compatible no túnel local
curl -sS "http://localhost:${port}/v1/chat/completions" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "${model}",
    "messages": [{"role": "user", "content": "Responda apenas: OK"}]
  }'

# 3. Encerrar sessão ao concluir
curl -sS -X POST "${baseUrl}/api/sessions/${sessionName}/stop" \\
  -H "X-API-Key: $COLAB_MANAGER_API_KEY"`;

  setText('snippet-python', pythonCode);
  setText('snippet-env', envCode);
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
  container.replaceChildren();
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
  const wsPath = buildUrl(`/ws/terminal/${encodeURIComponent(sessionName)}`, {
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

  termSocket.onclose = (ev) => {
    if (ev && ev.code === 1008) {
      statusEl.textContent = 'não autorizado (1008)';
      dotEl.className = 'w-2.5 h-2.5 rounded-full bg-rose-500';
      if (termInstance) {
        termInstance.write('\r\n\x1b[31m[Não autorizado (1008). Faça login para abrir o terminal.]\x1b[0m\r\n');
      }
      authState.authenticated = false;
      updateAuthUI();
      showToast('Não autorizado para abrir o terminal. Faça login novamente.', true);
      openAuthModal('Sua sessão expirou ou não está autorizada para abrir o terminal (código 1008). Faça login novamente.');
      return;
    }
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
    case 'logout':
      logoutSession();
      break;
    case 'refresh-colab-auth':
      refreshColabAuth();
      break;
    case 'logout-colab-auth':
      logoutColabAuth();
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
    case 'retry-preset':
      startPreset(target.dataset.presetId);
      break;
    case 'start-preset-and-dash':
      startPreset(target.dataset.id);
      switchTab('dashboard');
      break;
    case 'toggle-yaml':
      toggleYamlMode();
      break;
    case 'reload-yaml':
      reloadYaml();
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
    submitApiKeyLogin(ev);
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
async function init() {
  try {
    await fetchAuthStatus();
  } catch {
    // Fallback if status check fails transiently
  }

  if (authState.auth_enabled && !authState.authenticated) {
    if (sseSource) {
      sseSource.close();
      sseSource = null;
    }
    setSseState('unauthorized', 'Login');
    const urlParams = new URLSearchParams(window.location.search);
    const oauthErr = urlParams.get('auth_error') || '';
    openAuthModal(oauthErr);
    return;
  }

  closeAuthModal();
  fetchOverview().catch(() => {});
  loadPresets().catch(() => {});
  connectSSE();
}

init();
setInterval(tickLiveTimers, 1000);
