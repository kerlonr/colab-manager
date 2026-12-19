// Session cards zero-flicker DOM reconciliation, 5-stage stepper, 1s timers, SSE, and session actions.

import {
  state,
  STANDARD_IDLE_OPTIONS,
  BOOT_STAGES,
  el,
  fmtDuration,
  formatTimestamp,
  showToast,
  setSseState,
  setText,
} from './state.js';
import {
  api,
  openAuthModal,
  updateAuthUI,
  syncColabAuthBanner,
} from './api.js';
import { loadHistory } from './history.js';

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
  if (selectEl.disabled) {
    selectEl.disabled = false;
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

  const startedBySpan = el('span', 'hidden text-slate-500');
  startedBySpan.dataset.role = 'started-by';

  metricsRow.append(elapsedWrap, rateWrap, unitsWrap, liveIdleSpan, liveMaxRtSpan, startedBySpan);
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

  const startedByEl = card.querySelector('[data-role="started-by"]');
  if (startedByEl) {
    const startedBy = String(s.started_by || '').trim();
    if (startedBy) {
      startedByEl.classList.remove('hidden');
      const nextText = `por: ${startedBy}`;
      if (startedByEl.textContent !== nextText) startedByEl.textContent = nextText;
    } else {
      startedByEl.classList.add('hidden');
      if (startedByEl.textContent) startedByEl.textContent = '';
    }
  }

  const retryBtn = card.querySelector('[data-role="retry-btn"]');
  if (retryBtn) {
    const showRetry = isError && Boolean(s.preset_id);
    retryBtn.classList.toggle('hidden', !showRetry);
    retryBtn.dataset.presetId = s.preset_id || '';
    const isStarting = Boolean(s.preset_id && state.pendingStarts.has(s.preset_id));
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
    const isStopping = state.pendingStops.has(s.session_name);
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
    const isStopping = state.pendingStops.has(r.session_name);
    stopBtn.disabled = isStopping;
    const stopText = isStopping ? 'Encerrando...' : 'Encerrar';
    if (stopBtn.textContent !== stopText) stopBtn.textContent = stopText;
  }
}

/** Reconcile managed and unmanaged session cards in place without flickering. */
export function reconcileSessions(managed, unmanaged) {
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

/** Update elapsed time, estimated units, idle countdown, and max-runtime countdown every 1s. */
export function tickLiveTimers() {
  if (!state.latestOverview) return;
  const container = document.getElementById('active-sessions');
  if (!container) return;

  const cardsBySession = new Map();
  for (const child of container.children) {
    if (child.dataset.session) {
      cardsBySession.set(child.dataset.session, child);
    }
  }

  const now = Date.now() / 1000;
  for (const s of state.latestOverview.managed_sessions || []) {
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
        const hasIdleCountdown = s.status === 'running' && s.idle_timeout_min > 0;
        const kaInterval = Number(s.keep_alive_interval_min || 10);
        const kaLabel = s.keep_alive ? `Keep-alive ON (${kaInterval}m)` : '';

        if (hasIdleCountdown) {
          const idleSec = Math.max(0, now - (s.last_activity_at || now));
          const rem = Math.max(0, s.idle_timeout_min * 60 - idleSec);
          const durText = fmtDuration(rem);
          const renderKey = `idle:${durText}|ka:${kaLabel}`;
          if (elIdle.dataset.renderKey !== renderKey) {
            elIdle.dataset.renderKey = renderKey;
            const nodes = [];
            const idleSpan = el('span', 'text-amber-300', 'Auto-stop em ');
            idleSpan.appendChild(el('strong', '', durText));
            nodes.push(idleSpan);
            if (kaLabel) {
              nodes.push(el('span', 'text-slate-500', ' · '));
              nodes.push(el('span', 'text-emerald-400 font-medium', kaLabel));
            }
            elIdle.replaceChildren(...nodes);
          }
        } else if (s.keep_alive) {
          const idleOffText = s.idle_timeout_min === 0 ? 'Auto-stop off · ' : '';
          const renderKey = `idle-off:${idleOffText}|ka:${kaLabel}`;
          if (elIdle.dataset.renderKey !== renderKey) {
            elIdle.dataset.renderKey = renderKey;
            const nodes = [];
            if (idleOffText) {
              nodes.push(el('span', 'text-slate-500', idleOffText));
            }
            nodes.push(el('span', 'text-emerald-400 font-medium', kaLabel));
            elIdle.replaceChildren(...nodes);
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

/** Apply an overview snapshot from /api/overview or SSE /api/events. */
export function applyOverview(data) {
  state.latestOverview = data;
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
    setText('kpi-sync-time', `Sync ${formatTimestamp(u.updated_at, 'time')}`);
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

  syncColabAuthBanner(data.colab_auth || null, u.error || null);
  reconcileSessions(managed, unmanaged);
  tickLiveTimers();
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
        if (state.sseSource === es) state.sseSource = null;
        setSseState('unauthorized', '401 Auth');
        state.authState.authenticated = false;
        updateAuthUI();
        if (!state.authPromptOpen) {
          openAuthModal('Sessão expirada ou não autenticada (HTTP 401). Faça login novamente.');
        }
      }
    } catch {
      // Network offline; EventSource will retry automatically
    }
  };
}

/** Fetch current overview once via HTTP. */
export async function fetchOverview() {
  const data = await api('/api/overview');
  applyOverview(data);
}

/** Sync button disabled/text state for preset start and retry triggers. */
export function syncStartButtonsState(presetId) {
  const isStarting = state.pendingStarts.has(presetId);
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

/** Start a preset VM + bootstrap + tunnel asynchronously. */
export async function startPreset(id) {
  if (!id || state.pendingStarts.has(id)) return;
  state.pendingStarts.add(id);
  syncStartButtonsState(id);
  try {
    await api(`/api/presets/${encodeURIComponent(id)}/start`, { method: 'POST' });
    showToast(`Iniciando '${id}'... acompanhe o progresso ao vivo.`);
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
  if (!window.confirm(`Encerrar a sessão '${name}'? A VM no Colab será desligada.`)) {
    return;
  }
  state.pendingStops.add(name);
  syncStopButtonsState(name);
  try {
    await api(`/api/sessions/${encodeURIComponent(name)}/stop`, { method: 'POST' });
    showToast(`Sessão '${name}' encerrada.`);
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
    showToast(`Keep-alive ${enabled ? 'ativado' : 'desativado'}.`);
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
    showToast(minutes === 0 ? 'Auto-stop desativado.' : `Auto-stop ajustado para ${minutes} min.`);
  } catch (e) {
    showToast(e.message, true);
  }
}

/** Reset the inactivity timer on a running session. */
export async function touchSession(name) {
  if (!name) return;
  try {
    await api(`/api/sessions/${encodeURIComponent(name)}/touch`, { method: 'POST' });
    showToast(`Timer de inatividade resetado para '${name}'.`);
  } catch (e) {
    showToast(e.message, true);
  }
}
