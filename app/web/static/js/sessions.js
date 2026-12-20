// Session cards (zero-flicker DOM reconciliation), boot progress, 1s timers, SSE, header status, and session actions.

import {
  state,
  hooks,
  STANDARD_IDLE_OPTIONS,
  BOOT_STAGES,
  el,
  fmtDuration,
  fmtUnits,
  fmtBalanceHours,
  showToast,
  confirmDialog,
  setSseState,
  setText,
  tweenText,
  updateSegThumb,
} from './state.js';
import { api, openAuthModal, updateAuthUI, syncColabAuthBanner } from './api.js';
import { loadHistory } from './history.js';
import { markRunningPresets } from './presets.js';

const STATUS_LABEL = {
  running: 'Em execução',
  starting: 'Iniciando',
  error: 'Falhou',
  stopping: 'Encerrando',
};

function computeStepStates(session) {
  const status = session.status || 'starting';
  const stage = session.stage || 'provisioning';
  const failedStage = session.failed_stage || '';

  if (status === 'error' || stage === 'error') {
    const failId = failedStage || (stage !== 'error' ? stage : 'provisioning');
    const idx = BOOT_STAGES.findIndex((st) => st.id === failId);
    const failIdx = idx >= 0 ? idx : 0;
    return BOOT_STAGES.map((_, i) => (i < failIdx ? 'done' : i === failIdx ? 'error' : 'pending'));
  }
  if (status === 'running' || stage === 'ready') return BOOT_STAGES.map(() => 'done');

  const curIdx = BOOT_STAGES.findIndex((st) => st.id === stage);
  const activeIdx = curIdx >= 0 ? curIdx : 0;
  return BOOT_STAGES.map((_, i) => (i < activeIdx ? 'done' : i === activeIdx ? 'active' : 'pending'));
}

function setHidden(node, hidden) {
  if (node) node.classList.toggle('hidden', hidden);
}

function setIfChanged(node, text) {
  if (node && node.textContent !== text) node.textContent = text;
}

function role(card, name) {
  return card.querySelector(`[data-role="${name}"]`);
}

function syncIdleSelect(selectEl, session) {
  if (!selectEl) return;
  selectEl.disabled = false;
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
        opt.textContent = m === 0 ? 'Nunca' : `${m} min`;
        return opt;
      })
    );
  }
  const strVal = String(targetVal);
  if (selectEl.value !== strVal) selectEl.value = strVal;
}

function stat(labelText, roleName, tone) {
  const wrap = el('div', 'cm-stat');
  wrap.dataset.statRole = roleName;
  const value = el('div', 'cm-stat-v', '--');
  value.dataset.role = roleName;
  if (tone) value.dataset.tone = tone;
  wrap.append(el('span', 'cm-stat-l', labelText), value);
  return wrap;
}

function createManagedCard(s) {
  const card = document.createElement('article');
  card.className = 'cm-session';
  card.dataset.cardKey = `managed:${s.session_name}`;
  card.dataset.session = s.session_name;

  // Title + state
  const top = el('div', 'cm-session-top');
  const titleCol = el('div', 'cm-session-title');
  const heading = el('h3', 'cm-session-name');
  const name = el('a', 'cm-card-link');
  name.href = `#/s/${encodeURIComponent(s.session_name)}`;
  name.dataset.role = 'preset-name';
  name.title = 'Abrir detalhes';
  heading.appendChild(name);
  const meta = el('div', 'cm-meta');
  const stateEl = el('span', 'cm-state');
  stateEl.dataset.role = 'state-label';
  const gpu = el('span', 'cm-gpu');
  gpu.dataset.role = 'gpu-chip';
  meta.append(stateEl, gpu);
  titleCol.append(heading, meta);
  top.append(titleCol);

  // Endpoint (primary thing to use)
  const endpoint = el('div', 'cm-endpoint hidden');
  endpoint.dataset.role = 'endpoint-row';
  const endpointCode = el('code');
  endpointCode.dataset.role = 'endpoint-text';
  const copyBtn = el('button', 'cm-btn cm-btn-primary cm-btn-sm', 'Copiar');
  copyBtn.type = 'button';
  copyBtn.dataset.action = 'copy-endpoint';
  copyBtn.dataset.role = 'endpoint-btn';
  copyBtn.title = 'Copiar o endereço da API (compatível com OpenAI)';
  endpoint.append(endpointCode, copyBtn);

  // Boot progress
  const progress = el('div', 'cm-progress hidden');
  progress.dataset.role = 'progress';
  const pLabel = el('div', 'cm-progress-label');
  const pStage = el('strong');
  pStage.dataset.role = 'stage-label';
  const pCount = el('span');
  pCount.dataset.role = 'stage-count';
  pLabel.append(pStage, pCount);
  const track = el('div', 'cm-progress-track');
  track.dataset.role = 'stepper';
  BOOT_STAGES.slice(0, -1).forEach((st) => {
    const seg = el('span', 'cm-seg-step');
    seg.dataset.stepId = st.id;
    seg.dataset.state = 'pending';
    track.appendChild(seg);
  });
  progress.append(pLabel, track);

  // Stats
  const stats = el('div', 'cm-stats hidden');
  stats.dataset.role = 'stats';
  stats.append(
    stat('Tempo ligada', 'live-elapsed'),
    stat('Consumo até agora', 'live-units'),
    stat('Auto-stop em', 'live-idle'),
    stat('Tempo máximo', 'live-max-runtime')
  );

  // Error
  const errorBox = el('div', 'cm-error-box hidden');
  errorBox.dataset.role = 'error-box';
  const errTitle = el('strong');
  errTitle.dataset.role = 'error-hint';
  const errRaw = el('span');
  errRaw.dataset.role = 'error-raw';
  errorBox.append(errTitle, errRaw);

  // Actions
  const actions = el('div', 'cm-actions');
  const retryBtn = el('button', 'cm-btn cm-btn-primary hidden', 'Tentar novamente');
  retryBtn.type = 'button';
  retryBtn.dataset.role = 'retry-btn';
  retryBtn.dataset.action = 'retry-preset';
  const termBtn = el('button', 'cm-btn cm-btn-secondary hidden', 'Abrir terminal');
  termBtn.type = 'button';
  termBtn.dataset.role = 'terminal-btn';
  termBtn.dataset.action = 'open-terminal';
  termBtn.dataset.session = s.session_name;
  const spacer = el('span', 'cm-spacer');
  const stopBtn = el('button', 'cm-btn cm-btn-danger', 'Encerrar');
  stopBtn.type = 'button';
  stopBtn.dataset.role = 'stop-btn';
  stopBtn.dataset.action = 'stop-session';
  stopBtn.dataset.session = s.session_name;
  actions.append(retryBtn, termBtn, spacer, stopBtn);

  // Details: settings + logs
  const details = el('details', 'cm-details');
  details.dataset.role = 'details';
  details.append(el('summary', '', 'Ajustes e registro'));
  const body = el('div', 'cm-details-body');
  const controls = el('div', 'cm-controls');
  controls.dataset.role = 'controls';

  const idleLabel = el('label');
  idleLabel.append('Desligar após inatividade');
  const idleSelect = el('select', 'cm-input cm-input-sm');
  idleSelect.dataset.role = 'idle-select';
  idleSelect.dataset.action = 'change-idle-timeout';
  idleSelect.dataset.session = s.session_name;
  idleSelect.setAttribute('aria-label', 'Auto-stop por inatividade');
  idleLabel.appendChild(idleSelect);

  const kaLabel = el('label');
  kaLabel.append('Manter ativa');
  const kaSwitch = el('button', 'cm-switch');
  kaSwitch.type = 'button';
  kaSwitch.setAttribute('role', 'switch');
  kaSwitch.dataset.role = 'keepalive-btn';
  kaSwitch.dataset.action = 'toggle-keepalive';
  kaSwitch.dataset.session = s.session_name;
  kaSwitch.title = 'Envia pings periódicos para o Colab não desligar a VM';
  kaLabel.appendChild(kaSwitch);

  const touchBtn = el('button', 'cm-btn cm-btn-ghost cm-btn-sm', 'Zerar inatividade');
  touchBtn.type = 'button';
  touchBtn.dataset.action = 'touch-session';
  touchBtn.dataset.session = s.session_name;

  controls.append(idleLabel, kaLabel, touchBtn);

  const logs = el('pre', 'cm-logs');
  logs.dataset.role = 'logs';
  body.append(controls, logs);
  details.appendChild(body);

  card.append(top, errorBox, endpoint, progress, stats, actions, details);
  updateManagedCard(card, s);
  return card;
}

function updateManagedCard(card, s) {
  const isError = s.status === 'error';
  const isRunning = s.status === 'running';
  const isStarting = !isError && !isRunning;

  if (card.dataset.status !== s.status) {
    if (card.dataset.status === 'starting' && s.status === 'running') {
      card.classList.add('just-ready');
      setTimeout(() => card.classList.remove('just-ready'), 1300);
    }
    card.dataset.status = s.status;
  }
  setIfChanged(role(card, 'preset-name'), s.preset_name || s.session_name);

  const stateEl = role(card, 'state-label');
  if (stateEl) {
    if (stateEl.dataset.state !== s.status) stateEl.dataset.state = s.status;
    setIfChanged(stateEl, STATUS_LABEL[s.status] || s.status);
  }
  const gpuEl = role(card, 'gpu-chip');
  if (gpuEl) {
    const g = s.gpu && s.gpu !== 'none' ? s.gpu : 'CPU';
    setIfChanged(gpuEl, g);
  }

  // Endpoint
  const endpointUrl = s.openai_base_url || s.ollama_base_url || '';
  const endpointRow = role(card, 'endpoint-row');
  if (endpointRow) {
    const show = isRunning && Boolean(endpointUrl);
    setHidden(endpointRow, !show);
    if (show) {
      setIfChanged(role(card, 'endpoint-text'), endpointUrl);
      role(card, 'endpoint-btn').dataset.endpoint = endpointUrl;
    }
  }

  // Progress (only while starting)
  const progress = role(card, 'progress');
  setHidden(progress, !isStarting);
  if (isStarting) {
    const states = computeStepStates(s);
    card.querySelectorAll('.cm-seg-step').forEach((node, idx) => {
      const next = states[idx] || 'pending';
      if (node.dataset.state !== next) node.dataset.state = next;
    });
    const activeIdx = Math.max(0, states.findIndex((x) => x === 'active'));
    setIfChanged(role(card, 'stage-label'), BOOT_STAGES[activeIdx]?.label || 'Iniciando');
    setIfChanged(role(card, 'stage-count'), `Etapa ${activeIdx + 1} de ${BOOT_STAGES.length - 1}`);
  }

  // Stats (only while running)
  setHidden(role(card, 'stats'), !isRunning);

  // Error
  const errBox = role(card, 'error-box');
  if (errBox) {
    const show = isError && Boolean(s.error_message || s.error_hint);
    setHidden(errBox, !show);
    if (show) {
      setIfChanged(role(card, 'error-hint'), s.error_hint || 'Não foi possível iniciar.');
      setIfChanged(role(card, 'error-raw'), s.error_message || '');
    }
  }

  // Actions
  const retryBtn = role(card, 'retry-btn');
  if (retryBtn) {
    const showRetry = isError && Boolean(s.preset_id);
    setHidden(retryBtn, !showRetry);
    retryBtn.dataset.presetId = s.preset_id || '';
    const starting = Boolean(s.preset_id && state.pendingStarts.has(s.preset_id));
    retryBtn.disabled = starting;
    setIfChanged(retryBtn, starting ? 'Iniciando...' : 'Tentar novamente');
  }
  setHidden(role(card, 'terminal-btn'), !isRunning);

  const stopBtn = role(card, 'stop-btn');
  if (stopBtn) {
    const stopping = state.pendingStops.has(s.session_name);
    stopBtn.disabled = stopping;
    setIfChanged(stopBtn, stopping ? 'Encerrando...' : isError ? 'Remover' : 'Encerrar');
  }

  // Settings
  setHidden(role(card, 'controls'), isError);
  const idleSelect = role(card, 'idle-select');
  if (idleSelect && !isError) syncIdleSelect(idleSelect, s);
  const kaBtn = role(card, 'keepalive-btn');
  if (kaBtn && !isError) {
    const enabled = Boolean(s.keep_alive);
    kaBtn.dataset.enabled = enabled ? 'true' : 'false';
    kaBtn.setAttribute('aria-checked', enabled ? 'true' : 'false');
  }

  // Logs
  const logsEl = role(card, 'logs');
  if (logsEl) {
    const nextText = (s.logs || []).join('\n') || 'Aguardando registros...';
    const sel = window.getSelection();
    const hasSelection = Boolean(sel && !sel.isCollapsed && logsEl.contains(sel.anchorNode));
    if (!hasSelection && logsEl.textContent !== nextText) {
      const atBottom = logsEl.scrollHeight - logsEl.scrollTop - logsEl.clientHeight < 30;
      const prev = logsEl.scrollTop;
      logsEl.textContent = nextText;
      logsEl.scrollTop = atBottom ? logsEl.scrollHeight : prev;
    }
  }
}

function createUnmanagedCard(r) {
  const card = document.createElement('article');
  card.className = 'cm-session';
  card.dataset.cardKey = `unmanaged:${r.session_name}`;
  card.dataset.status = 'running';

  const top = el('div', 'cm-session-top');
  const col = el('div', 'cm-session-title');
  const heading = el('h3', 'cm-session-name');
  const title = el('a', 'cm-card-link');
  title.dataset.role = 'title';
  title.href = `#/s/${encodeURIComponent(r.session_name)}`;
  heading.appendChild(title);
  const meta = el('div', 'cm-meta');
  const st = el('span', 'cm-state');
  st.dataset.state = 'running';
  st.dataset.role = 'status';
  const hw = el('span', 'cm-gpu');
  hw.dataset.role = 'hardware';
  meta.append(st, hw, el('span', '', 'Iniciada fora do painel'));
  col.append(heading, meta);
  top.appendChild(col);

  const actions = el('div', 'cm-actions');
  const termBtn = el('button', 'cm-btn cm-btn-secondary', 'Abrir terminal');
  termBtn.type = 'button';
  termBtn.dataset.action = 'open-terminal';
  termBtn.dataset.session = r.session_name;
  const stopBtn = el('button', 'cm-btn cm-btn-danger', 'Encerrar');
  stopBtn.type = 'button';
  stopBtn.dataset.role = 'stop-btn';
  stopBtn.dataset.action = 'stop-session';
  stopBtn.dataset.session = r.session_name;
  actions.append(termBtn, el('span', 'cm-spacer'), stopBtn);

  card.append(top, actions);
  updateUnmanagedCard(card, r);
  return card;
}

function updateUnmanagedCard(card, r) {
  setIfChanged(role(card, 'title'), r.session_name);
  setIfChanged(role(card, 'hardware'), r.hardware || '');
  setIfChanged(role(card, 'status'), STATUS_LABEL[r.status] || r.status || 'Em execução');
  const stopBtn = role(card, 'stop-btn');
  if (stopBtn) {
    const stopping = state.pendingStops.has(r.session_name);
    stopBtn.disabled = stopping;
    setIfChanged(stopBtn, stopping ? 'Encerrando...' : 'Encerrar');
  }
}

/** Fade a card out, then remove it. */
function retireCard(card) {
  if (card.dataset.leaving) return;
  card.dataset.leaving = '1';
  card.classList.add('cm-leaving');
  setTimeout(() => card.remove(), 230);
}

function buildEmptyState() {
  const empty = el('div', 'cm-empty');
  empty.dataset.emptyState = 'true';
  empty.append(el('strong', '', 'Nenhuma sessão rodando'), el('span', '', 'Escolha um ambiente abaixo para começar.'));
  return empty;
}

/** Reconcile managed and unmanaged session cards in place without flickering. */
export function reconcileSessions(managed, unmanaged) {
  const container = document.getElementById('active-sessions');
  if (!container) return;

  const desired = [
    ...managed.map((s) => ({ key: `managed:${s.session_name}`, type: 'managed', data: s })),
    ...unmanaged.map((r) => ({ key: `unmanaged:${r.session_name}`, type: 'unmanaged', data: r })),
  ];

  if (desired.length === 0) {
    if (!container.querySelector('[data-empty-state="true"]')) {
      const leaving = Array.from(container.children).filter((c) => c.dataset.cardKey);
      if (leaving.length === 0) {
        container.replaceChildren(buildEmptyState());
      } else {
        leaving.forEach(retireCard);
        const empty = buildEmptyState();
        empty.style.animationDelay = '0.18s';
        container.appendChild(empty);
      }
    }
    return;
  }
  container.querySelector('[data-empty-state="true"]')?.remove();

  const desiredKeys = new Set(desired.map((e) => e.key));
  const existing = new Map();
  for (const child of Array.from(container.children)) {
    if (child.dataset.leaving) continue;
    const key = child.dataset.cardKey;
    if (!key) child.remove();
    else if (!desiredKeys.has(key)) retireCard(child);
    else existing.set(key, child);
  }

  desired.forEach((entry, idx) => {
    let card = existing.get(entry.key);
    if (!card) card = entry.type === 'managed' ? createManagedCard(entry.data) : createUnmanagedCard(entry.data);
    else if (entry.type === 'managed') updateManagedCard(card, entry.data);
    else updateUnmanagedCard(card, entry.data);

    const live = Array.from(container.children).filter((c) => !c.dataset.leaving);
    const at = live[idx];
    if (at !== card) container.insertBefore(card, at || null);
  });
}

/** Update elapsed time, estimated units, idle countdown, and max-runtime countdown every 1s. */
export function tickLiveTimers() {
  if (!state.latestOverview) return;
  const container = document.getElementById('active-sessions');
  if (!container) return;

  const cards = new Map();
  for (const child of container.children) if (child.dataset.session) cards.set(child.dataset.session, child);

  const now = Date.now() / 1000;
  for (const s of state.latestOverview.managed_sessions || []) {
    const card = cards.get(s.session_name);
    if (!card || s.status !== 'running') continue;

    const elapsed = Math.max(0, now - (s.started_at || now));
    const estUnits = (elapsed / 3600) * (s.rate_per_hour || 0);

    setIfChanged(role(card, 'live-elapsed'), fmtDuration(elapsed));

    const unitsEl = role(card, 'live-units');
    if (unitsEl) {
      const text = `${estUnits.toFixed(2)} `;
      const rate = Number(s.rate_per_hour || 0);
      const key = `${text}|${rate}`;
      if (unitsEl.dataset.renderKey !== key) {
        unitsEl.dataset.renderKey = key;
        unitsEl.replaceChildren(text, el('small', '', rate > 0 ? `units · ${rate.toFixed(2)}/h` : 'units'));
      }
    }

    const idleEl = role(card, 'live-idle');
    const idleWrap = idleEl?.closest('.cm-stat');
    if (idleEl) {
      if (s.idle_timeout_min > 0) {
        const idleSec = Math.max(0, now - (s.last_activity_at || now));
        const rem = Math.max(0, s.idle_timeout_min * 60 - idleSec);
        setIfChanged(idleEl, fmtDuration(rem));
        idleEl.dataset.tone = rem < 120 ? 'warn' : '';
        setHidden(idleWrap, false);
      } else {
        setHidden(idleWrap, true);
      }
    }

    const maxEl = role(card, 'live-max-runtime');
    const maxWrap = maxEl?.closest('.cm-stat');
    if (maxEl) {
      const maxMin = Number(s.max_runtime_min || 0);
      if (maxMin > 0) {
        setIfChanged(maxEl, fmtDuration(Math.max(0, maxMin * 60 - elapsed)));
        setHidden(maxWrap, false);
      } else {
        setHidden(maxWrap, true);
      }
    }
  }
}

/** Apply an overview snapshot from /api/overview or SSE /api/events. */
export function applyOverview(data) {
  state.latestOverview = data;
  const u = data.usage || {};
  const managed = data.managed_sessions || [];
  const unmanaged = data.unmanaged_sessions || [];
  const activeCount = managed.length + unmanaged.length;

  if (u.balance != null) tweenText('nav-balance', u.balance, (v) => v.toFixed(2));
  else setText('nav-balance', '--');
  const rate = Number(u.usage_rate);
  setText('nav-rate', Number.isFinite(rate) && rate > 0 ? `${rate.toFixed(2)}/h` : '');

  for (const id of ['nav-active-badge', 'tabbar-badge']) {
    const badge = document.getElementById(id);
    if (!badge) continue;
    if (activeCount > 0) {
      if (id === 'nav-active-badge') badge.textContent = String(activeCount);
      badge.classList.remove('hidden');
    } else {
      badge.classList.add('hidden');
    }
  }

  updateSegThumb(document.getElementById('main-tabs'));

  const left = fmtBalanceHours(u.balance, u.usage_rate);
  const noBalance = u.balance != null && Number(u.balance) <= 0;
  let sub = activeCount > 0 && left ? `Saldo para cerca de ${left} neste ritmo` : '';
  if (noBalance) sub = 'Sem saldo de Compute Units: GPUs podem ser recusadas.';
  setText('dash-sub', sub);
  setText('quick-title', activeCount > 0 ? 'Iniciar outro ambiente' : 'Iniciar um ambiente');

  syncColabAuthBanner(data.colab_auth || null, u.error || null);
  reconcileSessions(managed, unmanaged);
  markRunningPresets(managed);
  tickLiveTimers();
  hooks.onOverview?.();
}

/** Open the SSE stream /api/events for live overview snapshots. */
export function connectSSE() {
  if (state.sseSource) {
    state.sseSource.close();
    state.sseSource = null;
  }
  setSseState('connecting', 'Conectando');
  const es = new EventSource('/api/events');
  state.sseSource = es;

  es.onopen = () => setSseState('connected', 'Ao vivo');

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
        if (state.sseSource === es) state.sseSource = null;
        setSseState('unauthorized', 'Sem acesso');
        state.authState.authenticated = false;
        updateAuthUI();
        if (!state.authPromptOpen) {
          openAuthModal('Sessão expirada ou não autenticada. Entre novamente.');
        }
      }
    } catch {
      // Network offline; EventSource will retry automatically
    }
  };
}

/** Fetch current overview once via HTTP. */
export async function fetchOverview(refresh = false) {
  const data = await api(refresh ? '/api/overview?refresh=true' : '/api/overview');
  applyOverview(data);
}

/** Sync button disabled/text state for preset start and retry triggers. */
export function syncStartButtonsState(presetId) {
  const isStarting = state.pendingStarts.has(presetId);
  for (const btn of document.querySelectorAll('[data-action="start-preset"], [data-action="start-preset-and-dash"]')) {
    if (btn.dataset.id === presetId && !btn.dataset.running) {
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

/** Sync button disabled/text state for session stop triggers. */
export function syncStopButtonsState(sessionName) {
  const isStopping = state.pendingStops.has(sessionName);
  for (const btn of document.querySelectorAll('[data-action="stop-session"]')) {
    if (btn.dataset.session === sessionName) {
      btn.disabled = isStopping;
      btn.textContent = isStopping ? 'Encerrando...' : 'Encerrar';
    }
  }
}

/** Force a live Colab balance/runtime refresh via /api/overview?refresh=true. */
export async function forceSyncColab() {
  try {
    await fetchOverview(true);
    showToast('Saldo atualizado.');
  } catch (e) {
    showToast(e.message, true);
  }
}

/** Start a preset VM + bootstrap + tunnel asynchronously. */
export async function startPreset(id) {
  if (!id || state.pendingStarts.has(id)) return;
  state.pendingStarts.add(id);
  syncStartButtonsState(id);
  try {
    await api(`/api/presets/${encodeURIComponent(id)}/start`, { method: 'POST' });
    showToast('Iniciando o ambiente...');
  } catch (e) {
    showToast(e.message, true);
  } finally {
    state.pendingStarts.delete(id);
    syncStartButtonsState(id);
  }
}

/** Stop an active session after confirmation. */
export async function stopSession(name) {
  if (!name || state.pendingStops.has(name)) return;
  const ok = await confirmDialog({
    title: 'Encerrar sessão?',
    message: 'A VM no Colab será desligada e o que estiver nela será perdido.',
    confirmLabel: 'Encerrar',
    danger: true,
  });
  if (!ok) return;
  state.pendingStops.add(name);
  syncStopButtonsState(name);
  try {
    await api(`/api/sessions/${encodeURIComponent(name)}/stop`, { method: 'POST' });
    showToast('Sessão encerrada.');
    loadHistory().catch(() => {});
  } catch (e) {
    showToast(e.message, true);
  } finally {
    state.pendingStops.delete(name);
    syncStopButtonsState(name);
  }
}

/** Toggle periodic keep-alive pings on a running session. */
export async function toggleKeepAlive(name, enabled) {
  try {
    await api(`/api/sessions/${encodeURIComponent(name)}/keepalive`, {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    });
    showToast(enabled ? 'A sessão será mantida ativa.' : 'Keep-alive desligado.');
  } catch (e) {
    showToast(e.message, true);
  }
}

/** Update idle auto-stop timeout (minutes) on a session. */
export async function changeIdleTimeout(name, val) {
  try {
    const minutes = parseInt(val, 10);
    await api(`/api/sessions/${encodeURIComponent(name)}/idle-timeout`, {
      method: 'POST',
      body: JSON.stringify({ minutes }),
    });
    showToast(minutes === 0 ? 'Auto-stop desligado.' : `Desliga após ${minutes} min sem uso.`);
  } catch (e) {
    showToast(e.message, true);
  }
}

/** Reset the inactivity timer on a running session. */
export async function touchSession(name) {
  if (!name) return;
  try {
    await api(`/api/sessions/${encodeURIComponent(name)}/touch`, { method: 'POST' });
    showToast('Contador de inatividade zerado.');
  } catch (e) {
    showToast(e.message, true);
  }
}
