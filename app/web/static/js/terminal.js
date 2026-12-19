// Interactive SSH terminal modal powered by xterm.js, FitAddon, ResizeObserver, and WebSocket PTY.

/* global Terminal, FitAddon */

import { state, el, buildUrl, showToast } from './state.js';
import { openAuthModal, updateAuthUI } from './api.js';

let termInstance = null;
let termFitAddon = null;
let termResizeObserver = null;
let termSocket = null;
let termSessionName = null;
let termFullscreen = false;

function ensureReconnectBanner() {
  let banner = document.getElementById('terminal-reconnect-banner');
  if (banner) return banner;

  const box = document.getElementById('terminal-box');
  const container = document.getElementById('terminal-container');
  if (!box || !container) return null;

  banner = el(
    'div',
    'hidden flex flex-wrap items-center justify-between gap-2 px-3 py-2 bg-amber-950/60 border-b border-amber-700/60 text-xs text-amber-200 shrink-0'
  );
  banner.id = 'terminal-reconnect-banner';

  const msg = el('span', '', 'Conexão do terminal encerrada.');
  msg.dataset.role = 'banner-msg';

  const btns = el('div', 'flex items-center gap-2');
  const reconnBtn = el(
    'button',
    'px-2.5 py-1 rounded bg-slate-800 hover:bg-slate-700 text-[11px] font-medium text-slate-100 border border-slate-600',
    'Reconectar'
  );
  reconnBtn.type = 'button';
  reconnBtn.dataset.action = 'reconnect-terminal';
  reconnBtn.dataset.force = 'false';

  const forceBtn = el(
    'button',
    'px-2.5 py-1 rounded bg-amber-700/80 hover:bg-amber-600 text-[11px] font-semibold text-white',
    'Reconectar (--force)'
  );
  forceBtn.type = 'button';
  forceBtn.dataset.action = 'reconnect-terminal';
  forceBtn.dataset.force = 'true';

  btns.append(reconnBtn, forceBtn);
  banner.append(msg, btns);
  box.insertBefore(banner, container);
  return banner;
}

function setReconnectBanner(visible, message = 'Conexão do terminal encerrada.') {
  const banner = ensureReconnectBanner();
  if (!banner) return;
  const msgNode = banner.querySelector('[data-role="banner-msg"]');
  if (msgNode) msgNode.textContent = message;
  banner.classList.toggle('hidden', !visible);
  setTimeout(fitTerminal, 30);
}

/** Fit xterm.js viewport to its container and send PTY resize over WebSocket. */
export function fitTerminal() {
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

/** Show or hide scoped quick-command buttons based on the active session metadata. */
function updateTerminalQuickShortcuts(sessionName) {
  const overview = state.latestOverview || state.overview || {};
  const managed = (overview.managed_sessions || []).find((s) => s.session_name === sessionName);
  const hasGpu = !managed || Boolean(managed.gpu && String(managed.gpu).toLowerCase() !== 'none');
  const hasOllama = !managed || Boolean(managed.ollama_model);

  for (const btn of document.querySelectorAll('[data-shortcut-scope]')) {
    const scope = btn.dataset.shortcutScope;
    const shouldHide =
      (scope === 'gpu' && !hasGpu) ||
      (scope === 'ollama' && !hasOllama);
    btn.hidden = shouldHide;
    btn.classList.toggle('hidden', shouldHide);
  }
}

/** Open the terminal modal and connect to /ws/terminal/{sessionName}. */
export function openTerminal(sessionName, force = false) {
  closeTerminal();
  termSessionName = sessionName;
  const modal = document.getElementById('terminal-modal');
  const container = document.getElementById('terminal-container');
  const titleEl = document.getElementById('terminal-title');
  const statusEl = document.getElementById('terminal-status');
  const dotEl = document.getElementById('terminal-dot');

  updateTerminalQuickShortcuts(sessionName);
  setReconnectBanner(false);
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
    setReconnectBanner(false);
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
      state.authState.authenticated = false;
      updateAuthUI();
      showToast('Não autorizado para abrir o terminal. Faça login novamente.', true);
      openAuthModal('Sua sessão expirou ou não está autorizada para abrir o terminal (código 1008). Faça login novamente.');
      return;
    }
    statusEl.textContent = 'desconectado';
    dotEl.className = 'w-2.5 h-2.5 rounded-full bg-slate-500';
    if (termInstance) termInstance.write('\r\n\x1b[33m[Conexão encerrada]\x1b[0m\r\n');
    setReconnectBanner(true, 'Conexão encerrada. Reconecte ou use --force para renovar o socket SSH.');
  };

  termSocket.onerror = () => {
    statusEl.textContent = 'erro na conexão';
    dotEl.className = 'w-2.5 h-2.5 rounded-full bg-rose-500';
    setReconnectBanner(true, 'Erro na conexão do terminal. Tente Reconectar ou Reconectar (--force).');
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

/** Reconnect the active terminal session (optionally with force=true ControlMaster reset). */
export function reconnectTerminal(force = false) {
  if (termSessionName) openTerminal(termSessionName, force);
}

/** Send a predefined command string followed by newline to the active terminal. */
export function sendQuickCmd(cmd) {
  if (termSocket && termSocket.readyState === WebSocket.OPEN) {
    termSocket.send(JSON.stringify({ type: 'input', data: `${cmd}\n` }));
    if (termInstance) termInstance.focus();
  }
}

/** Toggle fullscreen CSS mode on the terminal modal box and refit. */
export function toggleTerminalFullscreen() {
  termFullscreen = !termFullscreen;
  const box = document.getElementById('terminal-box');
  const btn = document.getElementById('btn-term-fs');
  if (box) box.classList.toggle('terminal-box--fullscreen', termFullscreen);
  if (btn) btn.textContent = termFullscreen ? 'Restaurar' : 'Maximizar';
  setTimeout(fitTerminal, 80);
}

/** Dispose xterm.js, close WebSocket/ResizeObserver, and hide the terminal modal. */
export function closeTerminal() {
  setReconnectBanner(false);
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
