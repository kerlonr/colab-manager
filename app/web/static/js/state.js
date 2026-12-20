// Shared reactive state, constants, and pure DOM/formatting helpers.

export const SLUG_RE = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/;
export const STANDARD_IDLE_OPTIONS = [0, 10, 15, 30, 60, 120];
export const TABS = ['dashboard', 'presets', 'history', 'integrations'];
export const BOOT_STAGES = [
  { id: 'provisioning', label: 'Reservando a VM no Colab' },
  { id: 'bootstrapping', label: 'Preparando o ambiente' },
  { id: 'tunneling', label: 'Abrindo o túnel' },
  { id: 'healthcheck', label: 'Verificando o modelo' },
  { id: 'ready', label: 'Pronto' },
];

export const state = {
  latestOverview: null,
  presetsCache: {},
  currentTab: 'dashboard',
  savedYamlSnapshot: '',
  yamlDirty: false,
  sseSource: null,
  authPromptOpen: false,
  authState: {
    auth_enabled: false,
    authenticated: false,
    subject: null,
    auth_method: null,
    google_oauth_enabled: false,
    colab_auth_mode: 'oauth2',
  },
  pendingStarts: new Set(),
  pendingStops: new Set(),
  rateEstimates: {},
};

/**
 * Cross-module lifecycle hooks wired by main.js to avoid circular imports.
 */
export const hooks = {
  onAuthSuccess: null,
  onLogoutCleanup: null,
  onColabAuthVerified: null,
  onOverview: null,
};

/** Create a DOM element with optional className and textContent. */
export function el(tag, className = '', text = null) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== null && text !== undefined) node.textContent = String(text);
  return node;
}

/** Escape HTML special characters for safe string interpolation. */
export function escapeHtml(value) {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

/** Format a duration in seconds as human-readable h/m/s. */
export function fmtDuration(sec) {
  if (sec == null || Number.isNaN(sec)) return '--';
  const total = Math.max(0, Math.floor(sec));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}h ${m}m ${s}s`;
  if (m > 0) return `${m}m ${s}s`;
  return `${s}s`;
}

/** Format a Unix epoch timestamp (seconds) into locale date/time or time string. */
export function formatTimestamp(epochSec, mode = 'datetime') {
  if (epochSec == null || Number.isNaN(Number(epochSec))) return '-';
  const date = new Date(Number(epochSec) * 1000);
  if (mode === 'time') {
    return date.toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit', hour12: false });
  }
  return date.toLocaleString('pt-BR', {
    day: '2-digit',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}

/** Show a transient toast notification (centered pill with enter/leave motion). */
export function showToast(msg, isError = false) {
  const box = document.getElementById('toast-container');
  if (!box) return;
  const toast = el('div', 'cm-toast', msg);
  toast.dataset.error = isError ? 'true' : 'false';
  box.appendChild(toast);
  while (box.children.length > 3) box.firstElementChild.remove();
  setTimeout(
    () => {
      toast.classList.add('leaving');
      setTimeout(() => toast.remove(), 260);
    },
    isError ? 6000 : 3200
  );
}

/** Styled confirmation dialog. Resolves true when confirmed. */
export function confirmDialog({ title = 'Confirmar', message = '', confirmLabel = 'Confirmar', danger = false } = {}) {
  const modal = document.getElementById('confirm-modal');
  if (!modal) return Promise.resolve(window.confirm(message || title));
  const okBtn = document.getElementById('confirm-ok');
  const cancelBtn = document.getElementById('confirm-cancel');
  document.getElementById('confirm-title').textContent = title;
  document.getElementById('confirm-text').textContent = message;
  okBtn.textContent = confirmLabel;
  okBtn.className = `cm-btn ${danger ? 'cm-btn-danger' : 'cm-btn-primary'}`;
  modal.classList.remove('hidden');
  okBtn.focus();

  return new Promise((resolve) => {
    const done = (value) => {
      modal.classList.add('hidden');
      okBtn.removeEventListener('click', onOk);
      cancelBtn.removeEventListener('click', onCancel);
      modal.removeEventListener('click', onBackdrop);
      document.removeEventListener('keydown', onKey, true);
      resolve(value);
    };
    const onOk = () => done(true);
    const onCancel = () => done(false);
    const onBackdrop = (ev) => {
      if (ev.target === modal) done(false);
    };
    const onKey = (ev) => {
      if (ev.key === 'Escape') {
        ev.stopPropagation();
        done(false);
      }
    };
    okBtn.addEventListener('click', onOk);
    cancelBtn.addEventListener('click', onCancel);
    modal.addEventListener('click', onBackdrop);
    document.addEventListener('keydown', onKey, true);
  });
}

/** Copy text to clipboard and notify the user via toast. */
export async function copyText(text, label = null) {
  try {
    await navigator.clipboard.writeText(text);
    showToast(label ? `Copiado: ${label}` : `Copiado: ${text}`);
  } catch {
    showToast('Não foi possível copiar automaticamente.', true);
  }
}

/** Update the navbar SSE status indicator pill. */
export function setSseState(sseState, label) {
  const pill = document.getElementById('sse-pill');
  if (!pill) return;
  pill.dataset.state = sseState;
  const labelEl = pill.querySelector('.sse-pill-label');
  if (labelEl) labelEl.textContent = label;
}

/** Update an element's textContent only when changed to prevent unnecessary DOM writes. */
export function setText(id, text) {
  const node = document.getElementById(id);
  if (node && node.textContent !== text) {
    node.textContent = text;
  }
}

/** Build a URL path with non-empty query parameters. */
export function buildUrl(path, paramsObj = {}) {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(paramsObj)) {
    if (v !== undefined && v !== null && v !== '') {
      params.set(k, String(v));
    }
  }
  const qs = params.toString();
  return qs ? `${path}?${qs}` : path;
}

/** Extract a human-readable error message from a FastAPI JSON error payload. */
export function extractErrorDetail(data, fallbackStatus) {
  if (!data || typeof data !== 'object') return `HTTP ${fallbackStatus}`;
  if (Array.isArray(data.detail)) {
    return data.detail.map((d) => d.msg || JSON.stringify(d)).join('; ');
  }
  return data.detail || `HTTP ${fallbackStatus}`;
}

/** Format a number of compute units with at most 2 decimals. */
export function fmtUnits(value, digits = 2) {
  if (value == null || Number.isNaN(Number(value))) return '--';
  return Number(value).toFixed(digits);
}

/** Human-friendly "how long the balance lasts" given balance and units/hour. */
export function fmtBalanceHours(balance, rate) {
  const b = Number(balance);
  const r = Number(rate);
  if (!Number.isFinite(b) || !Number.isFinite(r) || b <= 0 || r <= 0) return '';
  const hours = b / r;
  if (hours >= 100) return `${Math.round(hours)} h`;
  if (hours >= 1) return `${hours.toFixed(1).replace('.', ',')} h`;
  return `${Math.max(1, Math.round(hours * 60))} min`;
}

/** Smoothly tween a numeric text node (respects prefers-reduced-motion). */
export function tweenText(id, target, format = (v) => v.toFixed(2)) {
  const node = document.getElementById(id);
  if (!node) return;
  const to = Number(target);
  if (!Number.isFinite(to)) {
    setText(id, '--');
    return;
  }
  const from = node.dataset.value !== undefined ? Number(node.dataset.value) : null;
  node.dataset.value = String(to);
  const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (from === null || from === to || reduce) {
    node.textContent = format(to);
    return;
  }
  const start = performance.now();
  const dur = 500;
  const step = (now) => {
    const t = Math.min(1, (now - start) / dur);
    const eased = 1 - (1 - t) ** 3;
    node.textContent = format(from + (to - from) * eased);
    if (t < 1 && node.dataset.value === String(to)) requestAnimationFrame(step);
    else node.textContent = format(Number(node.dataset.value));
  };
  requestAnimationFrame(step);
}

/** Slide the thumb of a segmented control under its active button. */
export function updateSegThumb(container) {
  if (!container) return;
  const thumb = container.querySelector('.cm-seg-thumb');
  const active = container.querySelector('.cm-seg-btn[data-active="true"]');
  if (!thumb || !active || active.offsetWidth === 0) return;
  thumb.style.width = `${active.offsetWidth}px`;
  thumb.style.transform = `translateX(${active.offsetLeft}px)`;
}

/** Briefly turn a button into a "done" state (used after copying). */
export function flashButton(btn, text = '✓ Copiado', ms = 1400) {
  if (!btn) return;
  if (btn.dataset.flashing !== '1') btn.dataset.orig = btn.textContent;
  btn.dataset.flashing = '1';
  btn.textContent = text;
  btn.classList.add('is-done');
  clearTimeout(btn._flashTimer);
  btn._flashTimer = setTimeout(() => {
    btn.textContent = btn.dataset.orig || '';
    btn.classList.remove('is-done');
    delete btn.dataset.flashing;
  }, ms);
}
