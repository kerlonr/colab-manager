// Application entry point: tab navigation, global event delegation, lifecycle hooks, and boot.

import { state, hooks, TABS, showToast, copyText, setSseState } from './state.js';
import {
  fetchAuthStatus,
  openAuthModal,
  closeAuthModal,
  submitApiKeyLogin,
  logoutSession,
  refreshColabAuth,
  logoutColabAuth,
} from './api.js';
import {
  reconcileSessions,
  tickLiveTimers,
  connectSSE,
  fetchOverview,
  forceSyncColab,
  startPreset,
  stopSession,
  toggleKeepAlive,
  changeIdleTimeout,
  touchSession,
} from './sessions.js';
import {
  updateYamlDirtyState,
  loadPresets,
  validatePresetSlug,
  openPresetModal,
  closePresetModal,
  submitPresetForm,
  deletePreset,
  toggleYamlMode,
  revertYaml,
  reloadYaml,
  saveYaml,
} from './presets.js';
import {
  openTerminal,
  reconnectTerminal,
  sendQuickCmd,
  toggleTerminalFullscreen,
  closeTerminal,
} from './terminal.js';
import { renderIntegrationSnippets } from './integrations.js';
import { loadHistory, exportHistoryCsv } from './history.js';

let historyFilterTimer = null;

/** Switch visible dashboard tab and refresh tab-specific data when needed. */
export function switchTab(tab) {
  state.currentTab = tab;
  for (const name of TABS) {
    const panel = document.getElementById(`tab-${name}`);
    const btn = document.getElementById(`tab-btn-${name}`);
    if (panel) panel.classList.toggle('hidden', name !== tab);
    if (btn) btn.dataset.active = name === tab ? 'true' : 'false';
  }
  if (tab === 'history') loadHistory().catch((e) => showToast(e.message, true));
  if (tab === 'presets') loadPresets().catch((e) => showToast(e.message, true));
  if (tab === 'integrations') renderIntegrationSnippets();
}

function registerEventDelegation() {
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
      case 'export-history-csv':
        exportHistoryCsv();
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
      case 'touch-session':
        touchSession(target.dataset.session);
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
    } else if (target.matches('[data-history-filter]')) {
      clearTimeout(historyFilterTimer);
      loadHistory().catch((e) => showToast(e.message, true));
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
    } else if (target.id === 'history-filter-preset') {
      clearTimeout(historyFilterTimer);
      historyFilterTimer = setTimeout(() => {
        loadHistory().catch((e) => showToast(e.message, true));
      }, 250);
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
      if (state.currentTab === 'presets' && yamlPanel && !yamlPanel.classList.contains('hidden')) {
        ev.preventDefault();
        saveYaml();
      }
    }
  });
}

/** Authenticate if required, load initial overview/presets, and start live SSE stream. */
export async function init() {
  try {
    await fetchAuthStatus();
  } catch {
    // Fallback if status check fails transiently
  }

  if (state.authState.auth_enabled && !state.authState.authenticated) {
    if (state.sseSource) {
      state.sseSource.close();
      state.sseSource = null;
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

hooks.onAuthSuccess = init;
hooks.onLogoutCleanup = () => {
  closeTerminal();
  reconcileSessions([], []);
};
hooks.onColabAuthVerified = () => {
  fetchOverview().catch(() => {});
};

registerEventDelegation();
init();
setInterval(tickLiveTimers, 1000);
