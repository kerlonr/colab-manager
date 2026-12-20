// Presets tab + Dashboard quick-start preset cards, visual CRUD modal, and YAML editor.

import { state, SLUG_RE, el, showToast, confirmDialog } from './state.js';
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

function gpuLabel(p) {
  return p.gpu && p.gpu !== 'none' ? p.gpu : 'CPU';
}

function costText(p) {
  const est = state.rateEstimates[p.gpu];
  if (est) return { label: 'Consumo estimado', value: `≈ ${est.toFixed(2)} units/h` };
  if (!p.gpu || p.gpu === 'none') return { label: 'Consumo', value: 'CPU, baixo' };
  return { label: 'Consumo', value: 'Conforme o Colab' };
}

function facts(p) {
  const row = el('div', 'cm-facts');
  if (p.ollama_model) {
    const m = el('span');
    m.append('Modelo ', el('b', 'cm-mono', p.ollama_model));
    row.appendChild(m);
  }
  const idle = el('span');
  idle.append('Auto-stop ', el('b', '', p.idle_timeout_min > 0 ? `${p.idle_timeout_min} min` : 'desligado'));
  row.appendChild(idle);
  if (p.max_runtime_min > 0) {
    const mx = el('span');
    mx.append('Limite ', el('b', '', `${p.max_runtime_min} min`));
    row.appendChild(mx);
  }
  return row;
}

function startButton(id, action, extraClass = '') {
  const pending = state.pendingStarts.has(id);
  const btn = el(
    'button',
    `cm-btn cm-btn-primary ${extraClass}`.trim(),
    pending ? 'Iniciando...' : 'Iniciar'
  );
  btn.type = 'button';
  btn.dataset.action = action;
  btn.dataset.id = id;
  btn.disabled = pending;
  return btn;
}

function buildQuickPresetCard(id, p, index) {
  const card = el('div', 'cm-preset');
  card.dataset.presetId = id;
  card.style.animationDelay = `${Math.min(index, 8) * 45}ms`;

  const head = el('div', 'cm-preset-head');
  const titleWrap = el('div');
  const h = el('h3', 'cm-preset-name');
  const link = el('a', 'cm-card-link', p.name);
  link.href = `#/p/${encodeURIComponent(id)}`;
  link.title = 'Abrir detalhes';
  h.appendChild(link);
  titleWrap.append(h);
  if (p.description) titleWrap.appendChild(el('p', 'cm-preset-desc', p.description));
  head.append(titleWrap, el('span', 'cm-gpu', gpuLabel(p)));

  const foot = el('div', 'cm-preset-foot');
  const cost = costText(p);
  const costEl = el('div', 'cm-cost');
  costEl.append(el('span', '', cost.label), el('strong', '', cost.value));
  foot.append(costEl, startButton(id, 'start-preset'));

  card.append(head, facts(p), foot);
  return card;
}

function buildManagePresetCard(id, p, index) {
  const row = el('div', 'cm-prow');
  row.dataset.presetId = id;
  row.style.animationDelay = `${Math.min(index, 8) * 35}ms`;

  const main = el('div', 'cm-prow-main');
  const titleLine = el('div', 'cm-row');
  const nameLink = el('a', 'cm-link cm-strong', p.name);
  nameLink.href = `#/p/${encodeURIComponent(id)}`;
  titleLine.append(nameLink, el('span', 'cm-gpu', gpuLabel(p)));
  const sub = [p.ollama_model, p.description].filter(Boolean).join(' · ');
  main.append(titleLine, el('span', '', sub || id));

  const actions = el('div', 'cm-prow-actions');
  const editBtn = el('button', 'cm-btn cm-btn-ghost cm-btn-sm', 'Editar');
  editBtn.type = 'button';
  editBtn.dataset.action = 'edit-preset';
  editBtn.dataset.id = id;
  const delBtn = el('button', 'cm-btn cm-btn-ghost cm-btn-sm cm-danger-text', 'Excluir');
  delBtn.type = 'button';
  delBtn.dataset.action = 'delete-preset';
  delBtn.dataset.id = id;
  actions.append(editBtn, delBtn, startButton(id, 'start-preset-and-dash', 'cm-btn-sm'));

  row.append(main, actions);
  return row;
}

/** Disable "Iniciar" on presets whose session is already starting/running. */
export function markRunningPresets(managed = []) {
  const active = new Set(
    managed.filter((s) => s.status === 'running' || s.status === 'starting').map((s) => s.preset_id)
  );
  for (const btn of document.querySelectorAll('[data-action="start-preset"], [data-action="start-preset-and-dash"]')) {
    const id = btn.dataset.id;
    if (active.has(id)) {
      if (!btn.dataset.running) {
        btn.dataset.running = '1';
        btn.disabled = true;
        btn.textContent = 'Em execução';
        btn.classList.replace('cm-btn-primary', 'cm-btn-secondary');
      }
    } else if (btn.dataset.running) {
      delete btn.dataset.running;
      btn.disabled = state.pendingStarts.has(id);
      btn.textContent = state.pendingStarts.has(id) ? 'Iniciando...' : 'Iniciar';
      btn.classList.replace('cm-btn-secondary', 'cm-btn-primary');
    }
  }
}

/** Load presets and raw YAML from backend, re-rendering Dashboard, Presets, and Integrations. */
export async function loadPresets() {
  const data = await api('/api/presets');
  state.presetsCache = data.presets || {};
  state.rateEstimates = data.rate_estimates || {};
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
      quickGrid.replaceChildren(
        el('div', 'cm-empty', 'Nenhum ambiente configurado. Crie o primeiro na aba Ambientes.')
      );
    } else {
      quickGrid.replaceChildren(...entries.map(([id, p], i) => buildQuickPresetCard(id, p, i)));
    }
  }

  const manageGrid = document.getElementById('presets-manage-grid');
  if (manageGrid) {
    if (entries.length === 0) {
      manageGrid.replaceChildren(el('div', 'cm-empty', 'Nenhum ambiente configurado ainda.'));
    } else {
      manageGrid.replaceChildren(...entries.map(([id, p], i) => buildManagePresetCard(id, p, i)));
    }
  }

  markRunningPresets(state.latestOverview?.managed_sessions || []);
  populateIntegrationsPresetSelect();
}

/** Turn a display name into a valid preset slug. */
export function slugify(name) {
  return String(name || '')
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 64);
}

/** Keep the slug in sync with the name while the user hasn't edited it manually. */
export function autoSlugFromName(nameValue) {
  const idInput = document.getElementById('pf-id');
  if (!idInput || idInput.disabled || idInput.dataset.touched === '1') return;
  idInput.value = slugify(nameValue);
  validatePresetSlug(idInput.value);
}

/** Validate a preset slug identifier and show/hide inline field feedback. */
export function validatePresetSlug(rawId) {
  const id = rawId.trim();
  const errEl = document.getElementById('pf-id-error');
  let msg = '';
  if (!id) {
    msg = 'Informe um identificador.';
  } else if (!SLUG_RE.test(id)) {
    msg = 'Use letras, números, "-" ou "_" (até 64 caracteres, começando por letra ou número).';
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
  document.getElementById('preset-modal-title').textContent = editId ? 'Editar ambiente' : 'Novo ambiente';

  const idInput = document.getElementById('pf-id');
  idInput.value = editId || '';
  idInput.disabled = Boolean(editId);
  idInput.dataset.touched = editId ? '1' : '';
  document.getElementById('pf-id-error').classList.add('hidden');
  const adv = document.querySelector('#preset-form .cm-adv');
  if (adv) adv.open = false;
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
  document.getElementById('pf-name').focus();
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
    showToast('Ambiente salvo.');
    closePresetModal();
    await loadPresets();
  } catch (e) {
    setPresetFormError(e.message);
    showToast(e.message, true);
  }
}

/** Delete a preset after confirmation. */
export async function deletePreset(id) {
  const ok = await confirmDialog({
    title: 'Excluir ambiente?',
    message: `"${state.presetsCache[id]?.name || id}" será removido do presets.yaml.`,
    confirmLabel: 'Excluir',
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/presets/${encodeURIComponent(id)}`, { method: 'DELETE' });
    showToast('Ambiente excluído.');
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
  if (state.yamlDirty) {
    const ok = await confirmDialog({
      title: 'Descartar alterações?',
      message: 'Há alterações não salvas no YAML. Recarregar do servidor vai descartá-las.',
      confirmLabel: 'Descartar e recarregar',
      danger: true,
    });
    if (!ok) return;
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
    showToast('YAML recarregado.');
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
    showToast('YAML salvo.');
    await loadPresets();
  } catch (e) {
    setYamlError(e.message);
    showToast(e.message, true);
  }
}
