// Presets tab + Dashboard quick-start preset cards, visual CRUD modal, and YAML editor.

import { state, SLUG_RE, el, showToast } from './state.js';
import { api } from './api.js';
import { populateIntegrationsPresetSelect } from './integrations.js';

/** Update the YAML editor's dirty indicator and revert button visibility. */
export function updateYamlDirtyState() {
  const ta = document.getElementById('yaml-textarea');
  const badge = document.getElementById('yaml-dirty-badge');
  const revertBtn = document.getElementById('btn-yaml-revert');
  if (!ta) return;

  state.yamlDirty = ta.value !== state.savedYamlSnapshot;
  if (badge) badge.classList.toggle('hidden', !state.yamlDirty);
  if (revertBtn) revertBtn.classList.toggle('hidden', !state.yamlDirty);
}

/** Display or clear an inline error message above the YAML editor. */
export function setYamlError(msg = '') {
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
  const idleLabel = p.idle_timeout_min > 0 ? `idle ${p.idle_timeout_min}m` : 'idle off';
  chips.appendChild(el('span', 'px-2 py-0.5 rounded bg-slate-800 tabular-nums', idleLabel));
  if (p.keep_alive) {
    chips.appendChild(
      el(
        'span',
        'px-2 py-0.5 rounded bg-emerald-950/60 text-emerald-300 border border-emerald-800/60 tabular-nums',
        `keep-alive (${p.keep_alive_interval_min ?? 10}m)`
      )
    );
  }
  if (p.max_runtime_min > 0) {
    chips.appendChild(el('span', 'px-2 py-0.5 rounded bg-slate-800 tabular-nums', `max ${p.max_runtime_min}m`));
  }

  body.append(header, desc, chips);

  const footer = el('div', 'flex justify-end');
  const startBtn = el(
    'button',
    'px-4 py-1.5 rounded-lg bg-sky-600 hover:bg-sky-500 disabled:opacity-50 text-xs font-semibold text-white transition',
    state.pendingStarts.has(id) ? 'Iniciando...' : 'Iniciar'
  );
  startBtn.type = 'button';
  startBtn.dataset.action = 'start-preset';
  startBtn.dataset.id = id;
  startBtn.disabled = state.pendingStarts.has(id);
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
    state.pendingStarts.has(id) ? 'Iniciando...' : 'Iniciar'
  );
  startBtn.type = 'button';
  startBtn.dataset.action = 'start-preset-and-dash';
  startBtn.dataset.id = id;
  startBtn.disabled = state.pendingStarts.has(id);

  footer.append(leftBtns, startBtn);
  card.append(body, footer);
  return card;
}

/** Load presets and raw YAML from backend, re-rendering Dashboard, Presets, and Integrations. */
export async function loadPresets() {
  const data = await api('/api/presets');
  state.presetsCache = data.presets || {};
  state.savedYamlSnapshot = data.raw_yaml || '';

  const ta = document.getElementById('yaml-textarea');
  if (ta && !state.yamlDirty && document.activeElement !== ta) {
    ta.value = state.savedYamlSnapshot;
    updateYamlDirtyState();
  }

  const entries = Object.entries(state.presetsCache);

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

/** Validate a preset slug identifier and show/hide inline field feedback. */
export function validatePresetSlug(rawId) {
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

/** Show or clear an inline error banner inside the preset CRUD modal. */
export function setPresetFormError(msg = '') {
  const errEl = document.getElementById('pf-form-error');
  if (!errEl) return;
  errEl.textContent = msg;
  errEl.classList.toggle('hidden', !msg);
}

/** Open the preset visual modal in create (editId=null) or edit mode. */
export function openPresetModal(editId = null) {
  const p = editId ? state.presetsCache[editId] : null;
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

/** Close the preset visual modal. */
export function closePresetModal() {
  document.getElementById('preset-modal').classList.add('hidden');
}

/** Validate and save the visual preset form via POST /api/presets/{id}. */
export async function submitPresetForm(ev) {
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

/** Delete a preset after confirmation. */
export async function deletePreset(id) {
  if (!window.confirm(`Excluir preset '${id}'?`)) return;
  try {
    await api(`/api/presets/${encodeURIComponent(id)}`, { method: 'DELETE' });
    showToast(`Preset '${id}' excluído.`);
    await loadPresets();
  } catch (e) {
    showToast(e.message, true);
  }
}

/** Toggle visibility of the raw YAML editor panel. */
export function toggleYamlMode() {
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

/** Discard unsaved YAML edits and restore the last saved snapshot. */
export function revertYaml() {
  const ta = document.getElementById('yaml-textarea');
  if (!ta) return;
  ta.value = state.savedYamlSnapshot;
  state.yamlDirty = false;
  setYamlError('');
  updateYamlDirtyState();
}

/** Reload presets.yaml from the server, prompting if dirty. */
export async function reloadYaml() {
  if (state.yamlDirty && !window.confirm('Existem alterações não salvas no YAML. Descartar e recarregar do servidor?')) {
    return;
  }
  state.yamlDirty = false;
  setYamlError('');
  try {
    await loadPresets();
    const ta = document.getElementById('yaml-textarea');
    if (ta) {
      ta.value = state.savedYamlSnapshot;
      updateYamlDirtyState();
    }
    showToast('presets.yaml recarregado.');
  } catch (e) {
    showToast(e.message, true);
  }
}

/** Save the full presets.yaml via PUT /api/presets and show inline errors on failure (e.g. HTTP 400). */
export async function saveYaml() {
  const ta = document.getElementById('yaml-textarea');
  if (!ta) return;
  setYamlError('');
  try {
    const content = ta.value;
    await api('/api/presets', { method: 'PUT', body: JSON.stringify({ content }) });
    state.savedYamlSnapshot = content;
    state.yamlDirty = false;
    updateYamlDirtyState();
    showToast('presets.yaml salvo!');
    await loadPresets();
  } catch (e) {
    setYamlError(e.message);
    showToast(e.message, true);
  }
}
