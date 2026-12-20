// Detail sheet: opens over the list for a session (#/s/<name>), an environment (#/p/<id>)
// or a history entry (#/h/<id>). The route lives in the URL hash, so Back and reload work.

import { state, el, showToast, copyText, flashButton, fmtDuration, formatTimestamp, BOOT_STAGES } from './state.js';
import { api } from './api.js';
import { startPreset } from './sessions.js';

const root = () => document.getElementById('detail-root');
const body = () => document.getElementById('detail-body');

let current = null; // { kind, id, update(snapshot) }
let lastTrigger = null;
let pushed = false;
let historyCache = [];

/* ---------- Routing ---------- */

function parseHash() {
  const m = /^#\/([spha])\/(.+)$/.exec(location.hash);
  if (!m) return null;
  try {
    return { kind: m[1], id: decodeURIComponent(m[2]) };
  } catch {
    return null;
  }
}

export function routeHref(kind, id) {
  return `#/${kind}/${encodeURIComponent(id)}`;
}

export function initDetail() {
  window.addEventListener('hashchange', () => {
    pushed = true;
    syncRoute();
  });
  document.addEventListener(
    'click',
    (ev) => {
      const a = ev.target.closest?.('a.cm-card-link');
      if (a) lastTrigger = a;
      const row = ev.target.closest?.('tr[data-history-id]');
      if (row && !ev.target.closest('a,button,select,input,label,summary')) {
        lastTrigger = row;
        location.hash = routeHref('h', row.dataset.historyId);
      }
    },
    true
  );
  document.addEventListener(
    'keydown',
    (ev) => {
      if (ev.key !== 'Escape' || !current) return;
      // Only the top layer closes: any open modal wins over the sheet.
      const modalOpen = document.querySelector('.cm-overlay:not(.hidden)');
      if (!modalOpen) closeDetail();
    },
    true
  );
  document.addEventListener('click', (ev) => {
    if (ev.target.closest('[data-action="close-detail"]')) closeDetail();
  });
}

export function closeDetail() {
  if (!parseHash()) return;
  if (pushed) {
    history.back();
  } else {
    history.replaceState(null, '', location.pathname + location.search);
    syncRoute();
  }
}

/** Reconcile the sheet with the current hash. Called on hashchange and when data arrives. */
export function syncRoute() {
  const r = parseHash();
  const wrap = root();
  if (!wrap) return;
  if (!r) {
    if (current || !wrap.classList.contains('hidden')) hideSheet();
    return;
  }
  if (!current || current.kind !== r.kind || current.id !== r.id) {
    openSheet(r);
  } else {
    current.update?.();
  }
}

/** Called after every overview/preset update to keep the open sheet live. */
export function refreshDetail() {
  if (current) current.update?.();
  else if (parseHash()) syncRoute();
}

function showSheet() {
  const wrap = root();
  wrap.classList.remove('hidden');
  wrap.setAttribute('aria-hidden', 'false');
  document.body.classList.add('cm-sheet-open');
  requestAnimationFrame(() => wrap.classList.add('is-open'));
}

function hideSheet() {
  const wrap = root();
  wrap.classList.remove('is-open');
  wrap.setAttribute('aria-hidden', 'true');
  document.body.classList.remove('cm-sheet-open');
  current = null;
  const trigger = lastTrigger;
  lastTrigger = null;
  setTimeout(() => {
    if (!wrap.classList.contains('is-open')) {
      wrap.classList.add('hidden');
      body().replaceChildren();
    }
  }, 260);
  if (trigger && document.body.contains(trigger)) trigger.focus({ preventScroll: true });
}

function setHead(title, sub) {
  document.getElementById('detail-title').textContent = title;
  document.getElementById('detail-sub').textContent = sub || '';
}

function skeleton() {
  const wrap = el('div', 'cm-detail-skel');
  for (let i = 0; i < 3; i += 1) wrap.appendChild(el('div', 'cm-skel cm-skel-block'));
  body().replaceChildren(wrap);
}

function openSheet(r) {
  showSheet();
  setHead('Carregando…', '');
  skeleton();
  const builders = { s: openSession, p: openPreset, h: openHistory };
  current = { kind: r.kind, id: r.id, update: null };
  builders[r.kind]?.(r.id, current);
  body().scrollTop = 0;
  root().querySelector('.cm-sheet')?.focus({ preventScroll: true });
}

/* ---------- Small builders ---------- */

function section(title, ...children) {
  const sec = el('section', 'cm-sec');
  if (title) sec.appendChild(el('h3', 'cm-sec-title', title));
  sec.append(...children);
  return sec;
}

function kv(label, role) {
  const box = el('div', 'cm-stat');
  box.appendChild(el('span', 'cm-stat-l', label));
  const v = el('strong', 'cm-stat-v');
  v.dataset.role = role;
  box.appendChild(v);
  return box;
}

function btn(text, cls, action, data = {}) {
  const b = el('button', `cm-btn ${cls}`, text);
  b.type = 'button';
  if (action) b.dataset.action = action;
  Object.assign(b.dataset, data);
  return b;
}

function put(node, text) {
  const t = String(text ?? '');
  if (node && node.textContent !== t) node.textContent = t;
}

function q(rootNode, name) {
  return rootNode.querySelector(`[data-role="${name}"]`);
}

function fmtSize(n) {
  const v = Number(n || 0);
  if (v < 1024) return `${v} B`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
  if (v < 1024 ** 3) return `${(v / 1024 ** 2).toFixed(1)} MB`;
  return `${(v / 1024 ** 3).toFixed(2)} GB`;
}

async function rawFetch(url, opts = {}) {
  const res = await fetch(url, { credentials: 'same-origin', ...opts });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    const d = data.detail;
    throw new Error(typeof d === 'string' ? d : `Erro HTTP ${res.status}`);
  }
  return res;
}

/* ---------- Session detail ---------- */

function snippetFor(kind, url, model) {
  const m = model || 'MODELO';
  if (kind === 'curl') {
    return `curl ${url}/chat/completions \\\n  -H 'Content-Type: application/json' \\\n  -d '{"model":"${m}","messages":[{"role":"user","content":"Olá!"}]}'`;
  }
  if (kind === 'env') {
    return `export OPENAI_BASE_URL=${url}\nexport OPENAI_API_KEY=ollama\nexport OPENAI_MODEL=${m}`;
  }
  return `from openai import OpenAI\n\nclient = OpenAI(base_url="${url}", api_key="ollama")\nr = client.chat.completions.create(\n    model="${m}",\n    messages=[{"role": "user", "content": "Olá!"}],\n)\nprint(r.choices[0].message.content)`;
}

function findSession(name) {
  const o = state.latestOverview;
  if (!o) return { loaded: false };
  const m = (o.managed_sessions || []).find((s) => s.session_name === name);
  if (m) return { loaded: true, managed: m };
  const u = (o.unmanaged_sessions || []).find((s) => s.session_name === name);
  return { loaded: true, unmanaged: u || null };
}

function openSession(name, cur) {
  let built = null;
  let ended = false;

  cur.update = () => {
    const f = findSession(name);
    if (!f.loaded) return;
    if (!f.managed && !f.unmanaged) {
      if (!ended) renderEnded(name);
      ended = true;
      built = null;
      return;
    }
    ended = false;
    if (f.unmanaged) {
      renderUnmanaged(f.unmanaged);
      return;
    }
    if (!built) built = buildSession(name);
    updateSession(built, f.managed);
  };
  cur.update();
}

function renderEnded(name) {
  setHead(name, 'Sessão encerrada');
  const msg = el('div', 'cm-empty');
  msg.append(
    el('strong', '', 'Esta sessão foi encerrada'),
    el('p', '', 'Ela não está mais ativa. O consumo e o motivo ficam no histórico.')
  );
  const go = btn('Ver no histórico', 'cm-btn-primary', 'switch-tab', { tab: 'history' });
  go.addEventListener('click', () => closeDetail());
  msg.appendChild(go);
  body().replaceChildren(msg);
}

function renderUnmanaged(r) {
  setHead(r.session_name, 'Fora do painel');
  body().replaceChildren(
    section(
      'Sessão externa',
      el('p', 'cm-muted', 'Criada fora deste painel, então não há endereço da API nem métricas. Você pode encerrá-la.'),
      kvList([
        ['Hardware', r.hardware],
        ['Formato', r.shape],
        ['Estado', r.status],
      ]),
      btn('Encerrar', 'cm-btn-danger', 'stop-session', { session: r.session_name })
    )
  );
}

function kvList(rows) {
  const dl = el('dl', 'cm-kv');
  for (const [k, v] of rows) {
    if (v === '' || v == null) continue;
    dl.append(el('dt', '', k), el('dd', '', v));
  }
  return dl;
}

function buildSession(name) {
  const wrap = el('div', 'cm-detail');
  wrap.dataset.session = name;

  // Summary
  const stateRow = el('div', 'cm-meta');
  const st = el('span', 'cm-state');
  st.dataset.role = 'state';
  const gpu = el('span', 'cm-gpu');
  gpu.dataset.role = 'gpu';
  stateRow.append(st, gpu);
  const stats = el('div', 'cm-stats');
  stats.append(kv('Tempo ligada', 'elapsed'), kv('Consumo até agora', 'units'), kv('Auto-stop em', 'idle'), kv('Tempo máximo', 'maxrt'));
  const summary = section('', stateRow, stats);

  // Boot / error
  const boot = section('Andamento');
  boot.dataset.role = 'boot';
  const bootLabel = el('p', 'cm-boot-label');
  bootLabel.dataset.role = 'boot-label';
  const bootErr = el('div', 'cm-error-box hidden');
  bootErr.dataset.role = 'boot-error';
  boot.append(bootLabel, bootErr);

  // Use
  const urlRow = el('div', 'cm-endpoint');
  const urlCode = el('code');
  urlCode.dataset.role = 'url';
  const copy = btn('Copiar', 'cm-btn-primary cm-btn-sm', 'copy-endpoint');
  copy.dataset.role = 'copy-url';
  urlRow.append(urlCode, copy);

  const tabs = el('div', 'cm-snip-tabs');
  const pre = el('pre', 'cm-code');
  pre.dataset.role = 'snippet';
  let snipKind = 'python';
  for (const [k, label] of [['python', 'Python'], ['curl', 'curl'], ['env', 'Variáveis']]) {
    const t = btn(label, 'cm-btn-ghost cm-btn-sm', null);
    t.dataset.kind = k;
    t.addEventListener('click', () => {
      snipKind = k;
      wrap._snipKind = k;
      wrap._renderSnippet?.();
    });
    tabs.appendChild(t);
  }
  const snipCopy = btn('Copiar código', 'cm-btn-ghost cm-btn-sm', null);
  snipCopy.addEventListener('click', () => {
    copyText(pre.textContent, 'código');
    flashButton(snipCopy);
  });
  const ssh = el('div', 'cm-ssh hidden');
  ssh.dataset.role = 'ssh';
  const sshHint = el('p', 'cm-muted', 'Para usar do seu computador, abra um túnel (rode no seu PC):');
  const sshCode = el('code');
  sshCode.dataset.role = 'ssh-cmd';
  const sshCopy = btn('Copiar', 'cm-btn-ghost cm-btn-sm', null);
  sshCopy.addEventListener('click', () => {
    copyText(sshCode.textContent, 'comando');
    flashButton(sshCopy);
  });
  ssh.append(sshHint, sshCode, sshCopy);
  const modelLine = el('p', 'cm-muted');
  modelLine.dataset.role = 'model';
  const use = section('Usar', urlRow, modelLine, tabs, pre, snipCopy, ssh);
  use.dataset.role = 'use';
  wrap._renderSnippet = () => {
    const s = wrap._last;
    if (!s || !s.openai_base_url) return;
    pre.textContent = snippetFor(wrap._snipKind || snipKind, s.openai_base_url, s.ollama_model);
    for (const t of tabs.children) t.classList.toggle('is-active', t.dataset.kind === (wrap._snipKind || snipKind));
  };

  // Test
  const prompt = el('textarea', 'cm-input');
  prompt.rows = 3;
  prompt.placeholder = 'Escreva uma pergunta para o modelo…';
  prompt.maxLength = 4000;
  const send = btn('Enviar', 'cm-btn-primary cm-btn-sm', null);
  const check = btn('Ver modelos carregados', 'cm-btn-ghost cm-btn-sm', null);
  const reply = el('pre', 'cm-reply hidden');
  const chips = el('div', 'cm-chips hidden');
  const runChat = async () => {
    const text = prompt.value.trim();
    if (!text) return;
    send.disabled = true;
    send.textContent = 'Pensando…';
    reply.classList.remove('hidden');
    reply.dataset.state = 'loading';
    reply.textContent = '';
    try {
      const r = await api(`/api/sessions/${encodeURIComponent(name)}/chat-test`, {
        method: 'POST',
        body: JSON.stringify({ prompt: text, max_tokens: 256 }),
      });
      reply.dataset.state = 'ok';
      reply.textContent = r.reply || '(sem resposta)';
    } catch (e) {
      reply.dataset.state = 'error';
      reply.textContent = e.message;
    } finally {
      send.disabled = false;
      send.textContent = 'Enviar';
    }
  };
  send.addEventListener('click', runChat);
  prompt.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' && (ev.metaKey || ev.ctrlKey)) runChat();
  });
  check.addEventListener('click', async () => {
    check.disabled = true;
    try {
      const h = await api(`/api/sessions/${encodeURIComponent(name)}/health`);
      chips.replaceChildren(
        ...(h.models || []).map((m) => el('span', 'cm-chip', m)),
        ...(h.models?.length ? [] : [el('span', 'cm-muted', h.detail || 'Nenhum modelo carregado.')])
      );
      chips.classList.remove('hidden');
    } catch (e) {
      showToast(e.message, true);
    } finally {
      check.disabled = false;
    }
  });
  const actions = el('div', 'cm-row');
  actions.append(send, check);
  const test = section('Testar o modelo', prompt, actions, reply, chips);
  test.dataset.role = 'test';

  // Files
  const files = buildFiles(name);

  // Controls
  const term = btn('Abrir terminal', 'cm-btn-ghost', 'open-terminal', { session: name });
  const stop = btn('Encerrar', 'cm-btn-danger', 'stop-session', { session: name });
  const ka = el('button', 'cm-switch');
  ka.type = 'button';
  ka.dataset.action = 'toggle-keepalive';
  ka.dataset.session = name;
  ka.dataset.role = 'keepalive';
  ka.setAttribute('role', 'switch');
  const kaWrap = el('label', 'cm-switch-row');
  kaWrap.append(ka, el('span', '', 'Manter ativa'));
  const bar = el('div', 'cm-row cm-row-between');
  bar.append(term, kaWrap, stop);
  const controls = section('Controle', bar);
  const who = el('p', 'cm-muted');
  who.dataset.role = 'who';
  controls.appendChild(who);

  // Log
  const log = el('details', 'cm-adv');
  log.dataset.role = 'log-box';
  log.append(el('summary', '', 'Registro'));
  const logPre = el('pre', 'cm-code cm-log');
  logPre.dataset.role = 'log';
  log.appendChild(logPre);

  wrap.append(summary, boot, use, test, files, controls, log);
  body().replaceChildren(wrap);
  return wrap;
}

function buildFiles(name) {
  const pathInput = el('input', 'cm-input');
  pathInput.value = '/content';
  pathInput.setAttribute('aria-label', 'Pasta remota');
  const refresh = btn('Abrir', 'cm-btn-ghost cm-btn-sm', null);
  const up = el('input');
  up.type = 'file';
  up.className = 'hidden';
  const upBtn = btn('Enviar arquivo', 'cm-btn-primary cm-btn-sm', null);
  const list = el('ul', 'cm-files');
  const note = el('p', 'cm-muted', 'Escolha uma pasta e clique em Abrir.');

  const load = async () => {
    refresh.disabled = true;
    note.textContent = 'Carregando…';
    try {
      const r = await api(
        `/api/sessions/${encodeURIComponent(name)}/files?path=${encodeURIComponent(pathInput.value || '/content')}`
      );
      const items = r.items || [];
      note.textContent = items.length ? `${items.length} item(ns)` : 'Pasta vazia.';
      list.replaceChildren(
        ...items.map((it) => {
          const li = el('li', 'cm-file');
          li.append(el('span', 'cm-file-name', `${it.is_dir ? '📁 ' : ''}${it.name}`));
          li.appendChild(el('span', 'cm-muted', it.is_dir ? '' : fmtSize(it.size)));
          if (it.is_dir) {
            const open = btn('Abrir', 'cm-btn-ghost cm-btn-sm', null);
            open.addEventListener('click', () => {
              pathInput.value = `${pathInput.value.replace(/\/$/, '')}/${it.name}`;
              load();
            });
            li.appendChild(open);
          } else {
            const dl = btn('Baixar', 'cm-btn-ghost cm-btn-sm', null);
            dl.addEventListener('click', () => download(`${pathInput.value.replace(/\/$/, '')}/${it.name}`, it.name));
            li.appendChild(dl);
          }
          return li;
        })
      );
    } catch (e) {
      note.textContent = e.message;
      list.replaceChildren();
    } finally {
      refresh.disabled = false;
    }
  };

  const download = async (remote, fileName) => {
    try {
      const res = await rawFetch(`/api/sessions/${encodeURIComponent(name)}/files/download?path=${encodeURIComponent(remote)}`);
      const blob = await res.blob();
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = fileName;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 4000);
    } catch (e) {
      showToast(e.message, true);
    }
  };

  upBtn.addEventListener('click', () => up.click());
  up.addEventListener('change', async () => {
    const f = up.files?.[0];
    if (!f) return;
    upBtn.disabled = true;
    upBtn.textContent = 'Enviando…';
    try {
      await rawFetch(
        `/api/sessions/${encodeURIComponent(name)}/files?filename=${encodeURIComponent(f.name)}&dest_dir=${encodeURIComponent(pathInput.value || '/content')}`,
        { method: 'POST', body: f, headers: { 'Content-Type': 'application/octet-stream' } }
      );
      showToast(`${f.name} enviado`);
      await load();
    } catch (e) {
      showToast(e.message, true);
    } finally {
      upBtn.disabled = false;
      upBtn.textContent = 'Enviar arquivo';
      up.value = '';
    }
  });
  refresh.addEventListener('click', load);
  pathInput.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') load();
  });

  const row = el('div', 'cm-row cm-files-bar');
  row.append(pathInput, refresh, upBtn, up);
  const sec = section('Arquivos', row, note, list);
  sec.dataset.role = 'files';
  sec._load = load;
  return sec;
}

function updateSession(w, s) {
  w._last = s;
  const running = s.status === 'running';
  const starting = s.status === 'starting';
  setHead(s.preset_name || s.session_name, s.session_name);

  const st = q(w, 'state');
  const label = { running: 'Em execução', starting: 'Iniciando', error: 'Com erro', stopping: 'Encerrando' }[s.status] || s.status;
  put(st, label);
  st.dataset.state = s.status;
  put(q(w, 'gpu'), s.gpu && s.gpu !== 'none' ? s.gpu : 'CPU');
  put(q(w, 'elapsed'), fmtDuration(s.elapsed_sec));
  put(q(w, 'units'), `${Number(s.estimated_units || 0).toFixed(2)} units`);
  put(q(w, 'idle'), s.idle_remaining_sec != null ? fmtDuration(s.idle_remaining_sec) : '—');
  put(q(w, 'maxrt'), s.max_runtime_remaining_sec != null ? fmtDuration(s.max_runtime_remaining_sec) : '—');

  const boot = q(w, 'boot');
  boot.classList.toggle('hidden', running);
  const stageIdx = BOOT_STAGES.findIndex((b) => b.id === s.stage);
  put(
    q(w, 'boot-label'),
    starting ? `${BOOT_STAGES[stageIdx]?.label || 'Preparando'}${stageIdx >= 0 ? ` · etapa ${Math.min(stageIdx + 1, 4)} de 4` : ''}` : ''
  );
  const err = q(w, 'boot-error');
  err.classList.toggle('hidden', !s.error_message);
  if (s.error_message) put(err, s.error_hint ? `${s.error_hint}\n\n${s.error_message}` : s.error_message);

  const hasApi = Boolean(s.openai_base_url);
  q(w, 'use').classList.toggle('hidden', !hasApi);
  q(w, 'test').classList.toggle('hidden', !(hasApi && running && s.internal_tunnel_port > 0));
  q(w, 'files').classList.toggle('hidden', !running);
  if (running && !w._filesLoaded) {
    w._filesLoaded = true;
    q(w, 'files')._load();
  }
  if (hasApi) {
    put(q(w, 'url'), s.openai_base_url);
    const copy = q(w, 'copy-url');
    copy.dataset.endpoint = s.openai_base_url;
    put(q(w, 'model'), s.ollama_model ? `Modelo: ${s.ollama_model}` : '');
    w._renderSnippet();
    const local = /127\.0\.0\.1|localhost/.test(s.openai_base_url) && !['127.0.0.1', 'localhost'].includes(location.hostname);
    const ssh = q(w, 'ssh');
    ssh.classList.toggle('hidden', !local);
    if (local) put(q(w, 'ssh-cmd'), `ssh -N -L ${s.local_port}:127.0.0.1:${s.local_port} usuario@${location.hostname}`);
  }

  const ka = q(w, 'keepalive');
  ka.setAttribute('aria-checked', String(Boolean(s.keep_alive)));
  ka.dataset.enabled = String(Boolean(s.keep_alive));
  put(q(w, 'who'), s.started_by ? `Iniciada por ${s.started_by}` : '');
  const logBox = q(w, 'log-box');
  const logPre = q(w, 'log');
  const logText = (s.logs || []).join('\n');
  put(logPre, logText || 'Sem registros ainda.');
  if (!w._logTouched && (starting || s.status === 'error')) logBox.open = true;
}

/* ---------- Preset detail ---------- */

function openPreset(id, cur) {
  let built = null;
  cur.update = async () => {
    const p = state.presetsCache[id];
    if (!Object.keys(state.presetsCache).length) return;
    if (!p) {
      setHead('Ambiente não encontrado', id);
      body().replaceChildren(el('div', 'cm-empty', 'Este ambiente não existe mais.'));
      built = null;
      return;
    }
    if (built) return;
    built = true;
    setHead(p.name, p.description || id);
    const facts = kvList([
      ['Hardware', p.gpu && p.gpu !== 'none' ? p.gpu : 'CPU'],
      ['Modelo', p.ollama_model],
      ['Auto-stop', p.idle_timeout_min ? `${p.idle_timeout_min} min` : 'Desligado'],
      ['Tempo máximo', p.max_runtime_min ? `${p.max_runtime_min} min` : 'Sem limite'],
      ['Porta local', p.local_port || ''],
      ['Nome da sessão', p.session],
      ['Custo estimado', state.rateEstimates[String(p.gpu || '').toUpperCase()] ? `≈ ${Number(state.rateEstimates[String(p.gpu).toUpperCase()]).toFixed(2)} units/h` : 'Conforme o Colab'],
    ]);
    const go = btn('Iniciar', 'cm-btn-primary', null);
    go.addEventListener('click', async () => {
      await startPreset(id);
      if (p.session) location.hash = routeHref('s', p.session);
    });
    const edit = btn('Editar', 'cm-btn-ghost', 'edit-preset', { id });
    const runs = el('ul', 'cm-runs');
    const runsNote = el('p', 'cm-muted', 'Carregando…');
    const bar = el('div', 'cm-row');
    bar.append(go, edit);
    body().replaceChildren(section('', facts, bar), section('Últimas execuções', runsNote, runs));
    try {
      const r = await api(`/api/history?preset_id=${encodeURIComponent(id)}&limit=8`);
      const items = r.items || [];
      runsNote.textContent = items.length ? '' : 'Ainda não foi usado.';
      runs.replaceChildren(...items.map((it) => runItem(it)));
    } catch (e) {
      runsNote.textContent = e.message;
    }
  };
  cur.update();
}

function runItem(it) {
  const li = el('li', 'cm-run');
  li.append(
    el('span', '', it.started_at ? formatTimestamp(it.started_at) : '-'),
    el('span', 'cm-num', fmtDuration(it.duration_sec)),
    el('strong', 'cm-num', `${Number(it.estimated_units || 0).toFixed(2)} units`)
  );
  const a = el('a', 'cm-link', 'Detalhes');
  a.href = routeHref('h', it.id);
  li.appendChild(a);
  return li;
}

/* ---------- History detail ---------- */

const REASON = {
  manual: 'Encerrada por você',
  idle_timeout: 'Inatividade',
  max_runtime: 'Tempo máximo',
  external: 'Fora do painel',
  error: 'Erro',
  running: 'Em execução',
  stopped: 'Encerrada',
};

function openHistory(id, cur) {
  cur.update = () => {};
  const render = (it) => {
    if (!it) {
      setHead('Registro não encontrado', id);
      body().replaceChildren(el('div', 'cm-empty', 'Esse registro não está mais no histórico.'));
      return;
    }
    const name = state.presetsCache[it.preset_id]?.name || it.preset_id || it.session_name;
    setHead(name, it.session_name);
    const reason = it.stop_reason || it.status || '';
    const rows = kvList([
      ['Início', it.started_at ? formatTimestamp(it.started_at) : ''],
      ['Fim', it.ended_at ? formatTimestamp(it.ended_at) : ''],
      ['Duração', fmtDuration(it.duration_sec)],
      ['Hardware', it.gpu && it.gpu !== 'none' ? it.gpu : 'CPU'],
      ['Consumo', `${Number(it.estimated_units || 0).toFixed(2)} units`],
      ['Taxa', it.rate_per_hour ? `${Number(it.rate_per_hour).toFixed(2)} units/h` : ''],
      ['Motivo', REASON[reason] || reason],
      ['Iniciada por', it.started_by],
      ['Encerrada por', it.stopped_by],
    ]);
    const nodes = [section('', rows)];
    if (it.preset_id && state.presetsCache[it.preset_id]) {
      const open = el('a', 'cm-btn cm-btn-ghost', 'Ver o ambiente');
      open.href = routeHref('p', it.preset_id);
      nodes.push(section('', open));
    }
    body().replaceChildren(...nodes);
  };
  const cached = historyCache.find((x) => String(x.id) === String(id));
  if (cached) render(cached);
  api('/api/history?limit=200')
    .then((r) => {
      historyCache = r.items || [];
      if (current === cur) render(historyCache.find((x) => String(x.id) === String(id)));
    })
    .catch((e) => {
      if (current === cur) body().replaceChildren(el('div', 'cm-empty', e.message));
    });
}
