// History tab loading, filtering, CSV export, and SQLite session history table rendering.

import { state, el, fmtDuration, formatTimestamp, setText } from './state.js';
import { api, buildAuthUrl } from './api.js';

function formatHistoryActor(it) {
  const startedBy = String(it.started_by || '').trim();
  const stoppedBy = String(it.stopped_by || '').trim();
  if (!startedBy && !stoppedBy) return '-';
  if (startedBy && stoppedBy && startedBy !== stoppedBy) {
    return `${startedBy} → ${stoppedBy}`;
  }
  return startedBy || stoppedBy;
}

/** Populate the datalist suggestions for the history preset filter from cached presets. */
export function populateHistoryPresetOptions() {
  const datalist = document.getElementById('history-preset-list');
  if (!datalist) return;
  const ids = Object.keys(state.presetsCache);
  datalist.replaceChildren(
    ...ids.map((id) => {
      const opt = document.createElement('option');
      opt.value = id;
      return opt;
    })
  );
}

/** Collect active history filter values as query parameters. */
export function getHistoryFilters() {
  const presetEl = document.getElementById('history-filter-preset');
  const gpuEl = document.getElementById('history-filter-gpu');
  const reasonEl = document.getElementById('history-filter-reason');
  const limitEl = document.getElementById('history-filter-limit');

  return {
    preset_id: presetEl ? presetEl.value.trim() : '',
    gpu: gpuEl ? gpuEl.value : '',
    stop_reason: reasonEl ? reasonEl.value : '',
    limit: limitEl ? limitEl.value : '30',
  };
}

const REASON_LABEL = {
  manual: 'Encerrada por você',
  idle_timeout: 'Inatividade',
  max_runtime: 'Tempo máximo',
  external: 'Fora do painel',
  error: 'Erro',
  running: 'Em execução',
  stopped: 'Encerrada',
};

function renderHistorySummary(items) {
  const total = state.latestOverview?.total_estimated_units_history;
  setText('hist-total-units', total != null ? Number(total).toFixed(2) : '--');
  setText('hist-count', String(items.length));
  const seconds = items.reduce((acc, it) => acc + Number(it.duration_sec || 0), 0);
  setText('hist-time', items.length ? fmtDuration(seconds) : '--');
}

/** Render session history rows into #history-body. */
export function renderHistoryRows(items) {
  const body = document.getElementById('history-body');
  if (!body) return;
  renderHistorySummary(items || []);

  if (!items || items.length === 0) {
    const tr = el('tr');
    const td = el('td', 'cm-empty-cell', 'Nenhuma sessão encontrada com esses filtros.');
    td.colSpan = 6;
    tr.appendChild(td);
    body.replaceChildren(tr);
    return;
  }

  body.replaceChildren(
    ...items.map((it) => {
      const tr = el('tr', 'cm-row-link');
      if (it.id != null) tr.dataset.historyId = String(it.id);
      const actor = formatHistoryActor(it);
      if (actor !== '-') tr.title = `Por: ${actor}`;
      const reason = it.stop_reason || it.status || '-';
      tr.append(
        el('td', 'cm-strong', state.presetsCache[it.preset_id]?.name || it.preset_id || it.session_name),
        el('td', '', it.gpu && it.gpu !== 'none' ? it.gpu : 'CPU'),
        el('td', '', it.started_at ? formatTimestamp(it.started_at) : '-'),
        el('td', 'cm-num', fmtDuration(it.duration_sec)),
        el('td', 'cm-num cm-strong', Number(it.estimated_units || 0).toFixed(2)),
        el('td', '', REASON_LABEL[reason] || reason)
      );
      return tr;
    })
  );
}

/** Fetch filtered session history from the backend and render the table. */
export async function loadHistory() {
  populateHistoryPresetOptions();
  const url = buildAuthUrl('/api/history', getHistoryFilters());
  const data = await api(url);
  renderHistoryRows(data.items || []);
}

/** Trigger download of filtered session history CSV via /api/history.csv. */
export function exportHistoryCsv() {
  const url = buildAuthUrl('/api/history.csv', getHistoryFilters());
  const link = document.createElement('a');
  link.href = url;
  link.download = 'colab-history.csv';
  document.body.appendChild(link);
  link.click();
  link.remove();
}
