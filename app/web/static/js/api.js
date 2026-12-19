// HTTP API client, dashboard authentication state, login modal, and Colab auth banner.

import {
  state,
  hooks,
  setSseState,
  showToast,
  buildUrl,
  extractErrorDetail,
} from './state.js';

/** Build an auth-related URL with optional query parameters. */
export function buildAuthUrl(path, paramsObj = {}) {
  return buildUrl(path, paramsObj);
}

/** Synchronize navbar auth badge, login/logout buttons, and Google OAuth section. */
export function updateAuthUI() {
  const userBadge = document.getElementById('auth-user-badge');
  const loginBtn = document.getElementById('btn-login');
  const logoutBtn = document.getElementById('btn-logout');
  const googleSection = document.getElementById('auth-google-section');
  const googleLoginBtn = document.getElementById('btn-google-login');

  const enabled = Boolean(state.authState.auth_enabled);
  const authenticated = Boolean(state.authState.authenticated);

  if (userBadge) {
    if (enabled && authenticated && state.authState.subject) {
      userBadge.textContent = String(state.authState.subject);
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
    googleSection.classList.toggle('hidden', !state.authState.google_oauth_enabled);
  }
  if (googleLoginBtn) {
    googleLoginBtn.setAttribute('href', buildAuthUrl('/api/auth/google/login'));
  }
}

/** Fetch current authentication status from the backend. */
export async function fetchAuthStatus() {
  const res = await fetch(buildAuthUrl('/api/auth/status'), { credentials: 'same-origin' });
  const data = await res.json().catch(() => null);
  if (res.ok && data && typeof data === 'object') {
    state.authState = {
      auth_enabled: Boolean(data.auth_enabled),
      authenticated: Boolean(data.authenticated),
      subject: data.subject || null,
      auth_method: data.auth_method || null,
      google_oauth_enabled: Boolean(data.google_oauth_enabled),
      colab_auth_mode: data.colab_auth_mode || 'oauth2',
    };
  }
  updateAuthUI();
  return state.authState;
}

/** Open the API Key / Google OAuth login modal. */
export function openAuthModal(errorMsg = '') {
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
  state.authPromptOpen = true;
  input.focus();
}

/** Close the login modal. */
export function closeAuthModal() {
  const modal = document.getElementById('auth-modal');
  if (modal) modal.classList.add('hidden');
  state.authPromptOpen = false;
}

/** Submit API key login form and trigger post-auth boot on success. */
export async function submitApiKeyLogin(ev) {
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
    const res = await fetch(buildAuthUrl('/api/auth/login'), {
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
    if (typeof hooks.onAuthSuccess === 'function') {
      await hooks.onAuthSuccess();
    }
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

/** Log out of the web panel, close active streams/terminal, and re-check auth state. */
export async function logoutSession() {
  try {
    await fetch(buildAuthUrl('/api/auth/logout'), {
      method: 'POST',
      credentials: 'same-origin',
    });
  } catch {
    // Ignore network failures during logout cleanup
  }

  if (state.sseSource) {
    state.sseSource.close();
    state.sseSource = null;
  }
  if (typeof hooks.onLogoutCleanup === 'function') {
    hooks.onLogoutCleanup();
  }
  state.latestOverview = null;
  setSseState('unauthorized', 'Desconectado');
  syncColabAuthBanner(null, null);
  showToast('Sessão encerrada.');
  if (typeof hooks.onAuthSuccess === 'function') {
    await hooks.onAuthSuccess();
  }
}

/** Perform an authenticated JSON HTTP request with unified 401 handling. */
export async function api(url, opts = {}) {
  const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
  const res = await fetch(url, { credentials: 'same-origin', ...opts, headers });
  const data = await res.json().catch(() => ({}));

  if (res.status === 401) {
    setSseState('unauthorized', '401 Auth');
    if (state.sseSource) {
      state.sseSource.close();
      state.sseSource = null;
    }
    state.authState.authenticated = false;
    updateAuthUI();
    const detail = extractErrorDetail(data, 401) || 'Autenticação necessária (HTTP 401).';
    if (!state.authPromptOpen) {
      openAuthModal(detail);
    }
    throw new Error(detail);
  }

  if (!res.ok) {
    throw new Error(extractErrorDetail(data, res.status));
  }

  return data;
}

/** Describe Google Colab auth status for navbar pill and alert banner. */
export function getColabAuthDescriptor(colabAuth, usageError) {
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

/** Synchronize the navbar Colab auth pill and dashboard alert banner. */
export function syncColabAuthBanner(colabAuth, usageError) {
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
    const authMode = colabAuth?.auth_mode || state.authState.colab_auth_mode || 'oauth2';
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

/** Re-check google-colab-cli authentication status on the server. */
export async function refreshColabAuth() {
  const recheckBtn = document.getElementById('btn-colab-recheck');
  if (recheckBtn) {
    recheckBtn.disabled = true;
    recheckBtn.textContent = 'Verificando...';
  }
  try {
    const authInfo = await api(buildAuthUrl('/api/colab/auth', { refresh: 'true' }));
    if (!state.latestOverview) state.latestOverview = {};
    state.latestOverview.colab_auth = authInfo;
    syncColabAuthBanner(authInfo, state.latestOverview.usage?.error || null);
    if (authInfo.status === 'ok') {
      showToast('Autenticação Google Colab verificada: OK.');
      if (typeof hooks.onColabAuthVerified === 'function') {
        hooks.onColabAuthVerified();
      }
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

/** Clear local google-colab-cli credentials after confirmation. */
export async function logoutColabAuth() {
  if (!window.confirm('Limpar as credenciais locais do google-colab-cli? Será necessário reautenticar no servidor para iniciar novas sessões.')) {
    return;
  }
  const btn = document.getElementById('btn-colab-logout');
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Limpando...';
  }
  try {
    const res = await api(buildAuthUrl('/api/colab/auth/logout'), { method: 'POST' });
    if (!state.latestOverview) state.latestOverview = {};
    if (res.colab_auth) {
      state.latestOverview.colab_auth = res.colab_auth;
    }
    syncColabAuthBanner(state.latestOverview.colab_auth || null, state.latestOverview.usage?.error || null);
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
