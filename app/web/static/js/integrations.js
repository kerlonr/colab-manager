// Integrations & API tab: dynamic preset selector and copyable code/command snippets.

import { state, setText, copyText, updateSegThumb } from './state.js';

const DESCRIPTIONS = {
  python: {
    llm: 'Sobe o ambiente, conversa com o modelo pela API compatível com OpenAI e encerra a sessão no final.',
    plain: 'Sobe o ambiente, espera ficar pronto e encerra a sessão no final.',
  },
  curl: {
    llm: 'Sobe o ambiente, testa o modelo e encerra a sessão pelo terminal.',
    plain: 'Sobe o ambiente, consulta o estado e encerra a sessão pelo terminal.',
  },
  env: {
    llm: 'Aponte seus clientes e agentes para o túnel local.',
    plain: 'Conecte ao terminal da VM por SSH ou WebSocket.',
  },
};

let activeSnippet = 'python';
let hasLlm = true;

function applySnippetTab() {
  for (const pane of document.querySelectorAll('[data-snippet-pane]')) {
    pane.classList.toggle('hidden', pane.dataset.snippetPane !== activeSnippet);
  }
  const tabs = document.getElementById('snippet-tabs');
  if (tabs) {
    for (const btn of tabs.querySelectorAll('[data-snippet]')) {
      btn.dataset.active = btn.dataset.snippet === activeSnippet ? 'true' : 'false';
    }
    updateSegThumb(tabs);
  }
  const kind = hasLlm ? 'llm' : 'plain';
  setText('snippet-desc', DESCRIPTIONS[activeSnippet][kind]);
  const envTab = document.querySelector('[data-snippet="env"]');
  if (envTab) envTab.textContent = hasLlm ? 'Variáveis' : 'SSH';
}

/** Switch the visible snippet (python | curl | env). */
export function setSnippetTab(name) {
  activeSnippet = name;
  applySnippetTab();
}

/** Copy the currently visible snippet. */
export function copyActiveSnippet() {
  const pane = document.getElementById(`snippet-${activeSnippet}`);
  if (pane) copyText(pane.textContent || '', 'código');
}

/** Populate the preset selector dropdown and refresh rendered snippets. */
export function populateIntegrationsPresetSelect() {
  const select = document.getElementById('integrations-preset-select');
  const baseInput = document.getElementById('integrations-base-url');
  if (baseInput && !baseInput.value) {
    baseInput.value = window.location.origin;
  }
  if (!select) return;

  const prev = select.value;
  const ids = Object.keys(state.presetsCache);
  if (ids.length === 0) {
    const opt = document.createElement('option');
    opt.value = '';
    opt.textContent = '(nenhum ambiente configurado)';
    select.replaceChildren(opt);
  } else {
    select.replaceChildren(
      ...ids.map((id) => {
        const opt = document.createElement('option');
        opt.value = id;
        opt.textContent = `${state.presetsCache[id].name || id} · ${state.presetsCache[id].gpu}`;
        return opt;
      })
    );
    if (prev && ids.includes(prev)) {
      select.value = prev;
    } else {
      select.value = ids[0];
    }
  }
  renderIntegrationSnippets();
}

/** Render contextual Python, access/env, and curl snippets for the selected preset. */
export function renderIntegrationSnippets() {
  const select = document.getElementById('integrations-preset-select');
  const baseInput = document.getElementById('integrations-base-url');
  const firstPresetId = Object.keys(state.presetsCache)[0] || '';
  const presetId = (select && select.value) || firstPresetId || 'meu-preset';
  const baseUrl = ((baseInput && baseInput.value) || window.location.origin).replace(/\/+$/, '');
  const wsBaseUrl = baseUrl.replace(/^https:/i, 'wss:').replace(/^http:/i, 'ws:');
  const cachedPreset = state.presetsCache[presetId];
  const preset = cachedPreset || {
    session: 'ia',
    local_port: 11434,
    ollama_model: 'qwen3:14b',
  };

  const port = Number(preset.local_port || 0);
  const model = String(preset.ollama_model || '').trim();
  const sessionName = preset.session || presetId || 'ia';
  const hasTunnelOllama = port > 0 && Boolean(model);

  if (hasTunnelOllama) {

    const pythonCode = `import os
import httpx
from openai import OpenAI

MANAGER_URL = "${baseUrl}"
PRESET_ID = "${presetId}"
API_KEY = os.environ.get("COLAB_MANAGER_API_KEY", "")
HEADERS = {"X-API-Key": API_KEY} if API_KEY else {}

session_name = "${sessionName}"
try:
    with httpx.Client(timeout=660.0) as http:
        resp = http.post(
            f"{MANAGER_URL}/api/presets/{PRESET_ID}/start",
            params={"wait": "true", "timeout_sec": 600},
            headers=HEADERS,
        )
        resp.raise_for_status()
        session = resp.json()
        session_name = session["session_name"]
        openai_base_url = session.get("openai_base_url") or f"http://localhost:{session.get('local_port', ${port})}/v1"

    os.environ.setdefault("OPENAI_API_KEY", "ollama")
    with OpenAI(base_url=openai_base_url) as client:
        completion = client.chat.completions.create(
            model="${model}",
            messages=[{"role": "user", "content": "Responda apenas: OK"}],
        )
        print(completion.choices[0].message.content)
finally:
    with httpx.Client(timeout=30.0) as http:
        http.post(
            f"{MANAGER_URL}/api/sessions/{session_name}/stop",
            headers=HEADERS,
        )`;

    const envCode = `# Variáveis de ambiente para clientes OpenAI-compatible e agentes locais
export OPENAI_BASE_URL="http://localhost:${port}/v1"
export OPENAI_API_KEY="ollama"
export OPENAI_MODEL="${model}"
export OLLAMA_HOST="http://localhost:${port}"
export COLAB_MANAGER_API_KEY="sua-api-key-aqui"

# Subir o preset antes de iniciar os clientes (opcional via API)
curl -sf -X POST "${baseUrl}/api/presets/${presetId}/start?wait=true" \\
  -H "X-API-Key: $COLAB_MANAGER_API_KEY"`;

    const curlCode = `# 1. Subir preset e aguardar estar pronto (ready)
curl -sS -X POST "${baseUrl}/api/presets/${presetId}/start?wait=true" \\
  -H "X-API-Key: $COLAB_MANAGER_API_KEY" | jq .

# 2. Testar endpoint OpenAI-compatible no túnel local
curl -sS "http://localhost:${port}/v1/chat/completions" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "${model}",
    "messages": [{"role": "user", "content": "Responda apenas: OK"}]
  }'

# 3. Encerrar sessão ao concluir
curl -sS -X POST "${baseUrl}/api/sessions/${sessionName}/stop" \\
  -H "X-API-Key: $COLAB_MANAGER_API_KEY"`;

    setText('snippet-python', pythonCode);
    setText('snippet-env', envCode);
    setText('snippet-curl', curlCode);
    hasLlm = true;
    applySnippetTab();
    return;
  }

  const pythonCode = `import os
import httpx

MANAGER_URL = "${baseUrl}"
PRESET_ID = "${presetId}"
API_KEY = os.environ.get("COLAB_MANAGER_API_KEY", "")
HEADERS = {"X-API-Key": API_KEY} if API_KEY else {}

session_name = "${sessionName}"
try:
    with httpx.Client(timeout=660.0) as http:
        resp = http.post(
            f"{MANAGER_URL}/api/presets/{PRESET_ID}/start",
            params={"wait": "true", "timeout_sec": 600},
            headers=HEADERS,
        )
        resp.raise_for_status()
        session = resp.json()
        session_name = session["session_name"]
        print("Sessão pronta:", session_name, "GPU:", session.get("gpu"))
finally:
    with httpx.Client(timeout=30.0) as http:
        http.post(
            f"{MANAGER_URL}/api/sessions/{session_name}/stop",
            headers=HEADERS,
        )`;

  const tunnelLine = port > 0 ? `\n# Túnel TCP local configurado na porta ${port}\n` : '\n';
  const envCode = `# Chave de API para controlar sessões via HTTP
export COLAB_MANAGER_API_KEY="sua-api-key-aqui"

# Conectar via CLI SSH interativo (após subir o preset)
colab ssh -s ${sessionName}

# Conectar ao terminal WebSocket PTY (protocolo JSON: input / resize)
# ${wsBaseUrl}/ws/terminal/${sessionName}?force=false${tunnelLine}`;

  const curlCode = `# 1. Subir preset e aguardar estar pronto (ready)
curl -sS -X POST "${baseUrl}/api/presets/${presetId}/start?wait=true" \\
  -H "X-API-Key: $COLAB_MANAGER_API_KEY" | jq .

# 2. Consultar estado e logs da sessão
curl -sS "${baseUrl}/api/sessions/${sessionName}" \\
  -H "X-API-Key: $COLAB_MANAGER_API_KEY" | jq .

# 3. Acesso interativo ao terminal
# WebSocket PTY: ${wsBaseUrl}/ws/terminal/${sessionName}?force=false
# CLI SSH:       colab ssh -s ${sessionName}

# 4. Encerrar sessão ao concluir
curl -sS -X POST "${baseUrl}/api/sessions/${sessionName}/stop" \\
  -H "X-API-Key: $COLAB_MANAGER_API_KEY"`;

  setText('snippet-python', pythonCode);
  setText('snippet-env', envCode.trimEnd());
  setText('snippet-curl', curlCode);
  hasLlm = false;
  applySnippetTab();
}
