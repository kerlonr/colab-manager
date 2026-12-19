// History tab loading, filtering, CSV export, and SQLite session history table rendering.

import { state, el, fmtDuration, formatTimestamp } from './state.js';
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

/** Render session history rows into #history-body. */
export function renderHistoryRows(items) {
  const body = document.getElementById('history-body');
  if (!body) return;

  if (!items || items.length === 0) {
    const tr = el('tr');
    const td = el('td', 'px-4 py-6 text-slate-500 text-center', 'Nenhum histórico encontrado para os filtros selecionados.');
    td.colSpan = 9;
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
          it.started_at ? formatTimestamp(it.started_at) : '-'
        ),
        el('td', 'px-4 py-2.5 tabular-nums', fmtDuration(it.duration_sec)),
        el('td', 'px-4 py-2.5 tabular-nums', `${Number(it.rate_per_hour || 0).toFixed(2)}/hr`),
        el('td', 'px-4 py-2.5 text-purple-300 font-medium tabular-nums', Number(it.estimated_units || 0).toFixed(3)),
        el('td', 'px-4 py-2.5', it.stop_reason || it.status),
        el('td', 'px-4 py-2.5 text-slate-300 font-mono', formatHistoryActor(it))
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
