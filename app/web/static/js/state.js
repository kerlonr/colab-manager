// Shared reactive state, constants, and pure DOM/formatting helpers.

export const SLUG_RE = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/;
export const STANDARD_IDLE_OPTIONS = [0, 10, 15, 30, 60, 120];
export const TABS = ['dashboard', 'presets', 'history', 'integrations'];
export const BOOT_STAGES = [
  { id: 'provisioning', label: '1. VM Colab' },
  { id: 'bootstrapping', label: '2. Bootstrap' },
  { id: 'tunneling', label: '3. Túnel' },
  { id: 'healthcheck', label: '4. Healthcheck' },
  { id: 'ready', label: '5. Pronto' },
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
};

/**
 * Cross-module lifecycle hooks wired by main.js to avoid circular imports.
 */
export const hooks = {
  onAuthSuccess: null,
  onLogoutCleanup: null,
  onColabAuthVerified: null,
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
  return mode === 'time' ? date.toLocaleTimeString() : date.toLocaleString();
}

/** Show a transient toast notification in the bottom-right stack. */
export function showToast(msg, isError = false) {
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
