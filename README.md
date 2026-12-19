# colab-manager

Serviço standalone com Painel Web, API HTTP/WebSocket e scripts CLI para transformar runtimes do **Google Colab** (via [`google-colab-cli`](https://github.com/googlecolab/google-colab-cli)) em servidores **Ollama / OpenAI-compatible** ou ambientes **SSH** acessíveis localmente por túnel seguro — com auto-stop por inatividade, keep-alive configurável, terminal PTY no navegador e histórico de consumo em SQLite.

```text
Aplicação Cliente (Python / Agentes / OpenCode / curl / SDKs OpenAI)
   └── http://localhost:11434/v1  (ou porta definida no preset)
          ▲
          │  Túnel SSH (colab ssh --proxy-mode) + Proxy TCP com touch()
          ▼
VM Google Colab (GPU T4 / L4 / G4 / A100 / H100 / CPU)
   └── Ollama (127.0.0.1:11434) ou Shell SSH
```

---

## 1. Painel Web (`http://localhost:8090`)

Interface escura e direta (`app/web/static/`), sem build e sem dependência de CDN para estilo (só o `xterm.js` do terminal). Navegação por controle segmentado no desktop e barra inferior no celular. Respeita `prefers-reduced-motion`.

* **Início:**
  * Sessões em destaque. Cada sessão mostra o estado, **o endereço da API com um botão "Copiar"**, tempo ligada, consumo até agora e o auto-stop restante.
  * Enquanto inicia, uma **barra de progresso em 4 etapas** (VM, preparo, túnel, modelo) mostra a etapa atual. Se falhar, aparece uma **dica em português** do que fazer, com "Tentar novamente".
  * Ações principais à vista (**Abrir terminal**, **Encerrar**, com confirmação). Auto-stop, keep-alive e o registro técnico ficam em "Ajustes e registro".
  * Abaixo, os ambientes para iniciar com **consumo estimado por hora** (média do seu histórico por GPU) e o saldo restante no ritmo atual no cabeçalho.
* **Ambientes:** lista simples com Editar, Excluir e Iniciar. O formulário tem o essencial (nome, GPU, modelo) e uma seção **Avançado** recolhida; o identificador é gerado a partir do nome. O editor de YAML continua disponível (`Ctrl/⌘+S` para salvar).
* **Histórico:** resumo (units totais, sessões listadas, tempo somado), filtros por ambiente, GPU e motivo, tabela e exportação em CSV.
* **API:** um exemplo por vez (Python, curl ou variáveis de ambiente) com "Copiar", e a referência dos 24 endpoints recolhida.
* **Terminal web (`xterm.js`):** atalhos rápidos (`nvidia-smi`, `ollama ps`, `ollama list`, log do Ollama, `df -h`, `clear`), reconectar, forçar nova conexão e maximizar.

---

## 2. Dois Planos de Autenticação

O `colab-manager` separa explicitamente **quem pode controlar o gerenciador** de **como o gerenciador se autentica no Google Colab**:

### Plano 1: Acesso ao `colab-manager` (Painel Web e API)

1. **Painel Web (acesso humano):**
   * Sessão mantida via **cookie `HttpOnly` assinado com HMAC** (`COLAB_SESSION_SECRET`, expiração configurável via `COLAB_SESSION_TTL_SEC`, padrão `86400`s).
   * Pode autenticar informando uma chave de API válida no login do painel ou via **Google OAuth2 opcional** (`COLAB_GOOGLE_CLIENT_ID`, `COLAB_GOOGLE_CLIENT_SECRET`, `COLAB_GOOGLE_REDIRECT_URI`).
   * **Política *fail-closed* no Google OAuth2:** `COLAB_ALLOWED_EMAILS` é **obrigatório** quando o login Google estiver habilitado — se estiver vazio ou o e-mail não estiver verificado/listado, o login retorna `403 Forbidden`.
   * **Configuração rápida no Google Cloud Console (opcional):**
     1. Em *APIs & Services → Credentials*, crie um *OAuth 2.0 Client ID* do tipo **Web application**.
     2. Adicione em *Authorized redirect URIs*: `http://localhost:8090/api/auth/google/callback` (ou o domínio/porta correspondente em produção).
     3. Preencha `COLAB_GOOGLE_CLIENT_ID`, `COLAB_GOOGLE_CLIENT_SECRET`, `COLAB_GOOGLE_REDIRECT_URI` e `COLAB_ALLOWED_EMAILS=seu@email.com` no `.env`.
2. **Clientes externos e automações (API HTTP / WebSocket):**
   * Autenticação via header `Authorization: Bearer <chave>` ou `X-API-Key: <chave>`.
   * Suporta a chave simples retrocompatível (`COLAB_MANAGER_API_KEY`) e **múltiplas chaves nomeadas** (`COLAB_MANAGER_API_KEYS="app1:troque-por-chave-1,app2:troque-por-chave-2"`), permitindo identificar e isolar cada aplicação consumidora.
   * Se nenhuma chave nem OAuth2 estiver configurado, o servidor opera em modo aberto para uso estritamente local.

### Plano 2: Acesso ao Google Colab (`google-colab-cli`)

* Configurado por `COLAB_AUTH_MODE`:
  * `oauth2` (padrão): utiliza a sessão salva pelo `google-colab-cli` (`~/.config/colab-cli` + `python_keyring`).
  * `adc`: utiliza Google Application Default Credentials (`~/.config/gcloud`).
* O painel monitora automaticamente a validade/expiração do token do Colab e expõe o status e ações de verificação no endpoint **`/api/colab/auth`**.

---

## 3. Quickstart, Configuração (`.env`), Docker & Desenvolvimento Local

### Passo 1 — Pré-requisitos e autenticação inicial no Google Colab

Antes de subir o container (ou o servidor local), o host precisa ter uma chave SSH e as credenciais do `google-colab-cli` configuradas:

```bash
./setup.sh
```

O script instala `uv` e `google-colab-cli` (com `keyrings.alt`), garante `~/.ssh/id_ed25519` e executa `colab usage` para concluir o login inicial do Google Colab (salvando as credenciais em `~/.config/colab-cli` e `~/.local/share/python_keyring`, que são montados no container).

### Passo 2 — Variáveis de ambiente (`.env`)

Copie `.env.example` para `.env` e preencha apenas o necessário:

```bash
cp .env.example .env
```

Consulte [`.env.example`](.env.example) para a lista completa de variáveis (`COLAB_MANAGER_API_KEY`, `COLAB_MANAGER_API_KEYS`, `COLAB_SESSION_SECRET`, `COLAB_SESSION_TTL_SEC`, `COLAB_AUTH_MODE`, `COLAB_GOOGLE_*`, `COLAB_ALLOWED_EMAILS`, `COLAB_PUBLIC_HOST`, `COLAB_PROXY_HOST`, `COLAB_PRESETS_PATH`, `COLAB_DB_PATH`, `COLAB_BIN`/`COLAB_CLI_BIN`).

> **Nota de segurança (`COLAB_PROXY_HOST` e Auth):** o `.env.example` já vem com `COLAB_MANAGER_API_KEYS` e `COLAB_SESSION_SECRET` comentados (subindo em modo local aberto ao copiar para `.env`) e `COLAB_PROXY_HOST=127.0.0.1`, evitando expor o túnel Ollama sem autenticação na rede local ao usar `network_mode: host`. Para Docker Swarm ou redes overlay (ex.: `lab_lab_net`), defina `COLAB_PROXY_HOST=0.0.0.0` (e ative chaves de API/OAuth2).

### Passo 3 — Subir com Docker Compose

O `docker-compose.yml` usa `network_mode: host`, carrega `.env` automaticamente quando existir (`required: false`) e monta os volumes de configuração e persistência:

1. `${HOME}/.config/colab-cli:/root/.config/colab-cli`
2. `${HOME}/.local/share/python_keyring:/root/.local/share/python_keyring`
3. `${HOME}/.ssh:/root/.ssh:ro`
4. `./presets.yaml:/app/presets.yaml`
5. `./data:/app/data`

```bash
docker compose up -d --build
curl -fsS http://127.0.0.1:8090/healthz
```

### Troubleshooting: Renovação de token do Google Colab

Quando o banner do painel (ou `GET /api/colab/auth`) indicar token expirado ou ausente:

* **Modo `oauth2` (padrão):** execute `colab usage` no host para reautenticar no navegador e clique em **Reverificar** no painel (ou chame `GET /api/colab/auth?refresh=true`). Se precisar trocar de conta, use **Limpar credenciais Colab** no painel (`POST /api/colab/auth/logout`) antes de rodar `colab usage`.
* **Modo `adc`:** execute `gcloud auth application-default login --scopes=https://www.googleapis.com/auth/colaboratory` no host, defina `COLAB_AUTH_MODE=adc` no `.env` e descomente o volume `${HOME}/.config/gcloud:/root/.config/gcloud:ro` no `docker-compose.yml`.

### Hot-reload local

Com Docker Compose:

```bash
cp docker-compose.override.yml.example docker-compose.override.yml
docker compose up --build
```

Ou diretamente no host com Python 3.12+:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
uvicorn app.main:app --host 0.0.0.0 --port 8090 --reload
```

---

## 4. Presets YAML (`presets.yaml`)

O repositório vem com 3 presets genéricos prontos para uso:

| Preset ID | GPU | Porta Local → Remota | Uso |
| :--- | :--- | :--- | :--- |
| `ollama-l4-batch` | `L4` | `11434 → 11434` | Inferência em lote via Ollama (`idle_timeout_min: 10`, `max_runtime_min: 180`, `keep_alive: true`) |
| `ollama-t4-interactive` | `T4` | `11435 → 11434` | Desenvolvimento interativo e agentes (`idle_timeout_min: 30`, `max_runtime_min: 240`, `keep_alive: true`) |
| `cpu-shell` | `none` | `0 → 0` (sem túnel) | Terminal remoto SSH em CPU pura (`idle_timeout_min: 30`, `max_runtime_min: 120`, `keep_alive: false`) |

Campos suportados por cada entrada em `presets:` (validados por `PresetConfig` em `app/core/config.py`):

| Campo | Descrição |
| :--- | :--- |
| `name` | Nome amigável exibido no painel |
| `description` | Descrição curta do ambiente |
| `session` | Nome da sessão no `google-colab-cli` (`^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$`) |
| `gpu` | `T4`, `L4`, `G4`, `A100`, `H100` ou `none` (CPU) |
| `high_mem` | `true` \| `false` |
| `idle_timeout_min` | Minutos sem atividade real (tráfego TCP no proxy / chamadas API `health` ou `touch`) antes do auto-stop (`0` = desativado). Funciona de forma independente do `keep_alive`. |
| `max_runtime_min` | Limite máximo absoluto de execução em minutos (`0` = sem limite) |
| `keep_alive` | `true` \| `false` (envia pings periódicos para evitar que o Colab desconecte a VM por ociosidade do notebook, sem resetar o contador de `idle_timeout_min`) |
| `keep_alive_interval_min` | Intervalo do ping em minutos quando `keep_alive: true` |
| `local_port` | Porta local exposta no host (`0` desabilita túnel TCP) |
| `remote_port` | Porta dentro da VM do Colab (`0` desabilita túnel TCP) |
| `ollama_model` | Modelo Ollama para baixar e pré-carregar (opcional) |
| `ollama_context_length` | Janela de contexto do Ollama (padrão: `32768`, mínimo: `2048`) |
| `bootstrap_script` | Script bash customizado rodado na VM ao subir (opcional) |
| `ready_timeout_sec` | Timeout em segundos aguardando provisionamento e healthcheck (padrão: `420`) |

---

## 5. API HTTP & Exemplos de Integração

Principais rotas expostas por `app.main:app`:

* `GET /healthz` / `GET /api/health` — healthcheck público
* `GET /api/auth/status` — estado de autenticação da sessão atual (público)
* `POST /api/auth/login` / `POST /api/auth/logout` — login por API Key via cookie `HttpOnly` e encerramento de sessão
* `GET /api/auth/google/login` / `GET /api/auth/google/callback` — fluxo opcional de login via Google OAuth2
* `GET /api/colab/auth?refresh=false` — status e expiração da autenticação do Google Colab
* `POST /api/colab/auth/logout` — limpa credenciais locais do `google-colab-cli`
* `GET /api/overview?refresh=false` — saldo, taxa `/hr`, `colab_auth` e sessões ativas
* `GET /api/events` — stream SSE em tempo real
* `GET /api/presets` / `GET /api/presets/{preset_id}` / `PUT /api/presets` / `POST /api/presets/{preset_id}` / `DELETE /api/presets/{preset_id}`
* `POST /api/presets/{preset_id}/start?wait=true&timeout_sec=600` — sobe o preset e aguarda até `ready` (retorna `reused` quando reutiliza sessão ativa)
* `GET /api/sessions` / `GET /api/sessions/{session_name}` — lista ou detalha sessões ativas
* `GET /api/sessions/{session_name}/health` — healthcheck sob demanda do serviço remoto
* `POST /api/sessions/{session_name}/stop` — encerra túnel e VM no Colab
* `POST /api/sessions/{session_name}/keepalive` — `{"enabled": true|false}`
* `POST /api/sessions/{session_name}/idle-timeout` — `{"minutes": 30}`
* `POST /api/sessions/{session_name}/touch` — reseta o timer de inatividade
* `GET /api/history?limit=30` — histórico de sessões
* `WS /ws/terminal/{session_name}?force=false` — terminal PTY interativo

### Exemplo em Python (`httpx` + `with OpenAI(...) as client:`)

```python
import os

import httpx
from openai import OpenAI

MANAGER_URL = os.environ.get("COLAB_MANAGER_URL", "http://127.0.0.1:8090")
API_KEY = os.environ.get("COLAB_MANAGER_API_KEY", "")
HEADERS = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}

session_name = None

try:
    with httpx.Client(timeout=660.0, headers=HEADERS) as http:
        resp = http.post(
            f"{MANAGER_URL}/api/presets/ollama-l4-batch/start",
            params={"wait": "true", "timeout_sec": 600},
        )
        resp.raise_for_status()
        session = resp.json()
        session_name = session["session_name"]
        local_port = session.get("local_port", 11434)

    with OpenAI(base_url=f"http://127.0.0.1:{local_port}/v1", api_key="ollama") as client:
        completion = client.chat.completions.create(
            model="qwen3:14b",
            messages=[{"role": "user", "content": "Resuma em 3 tópicos os dados fornecidos."}],
        )
        print(completion.choices[0].message.content)
finally:
    if session_name:
        with httpx.Client(timeout=30.0, headers=HEADERS) as http:
            http.post(f"{MANAGER_URL}/api/sessions/{session_name}/stop")
```

### Exemplo com `curl`

```bash
# Subir preset aguardando ficar pronto (wait=true)
curl -fsS -X POST \
  -H "Authorization: Bearer ${COLAB_MANAGER_API_KEY}" \
  "http://127.0.0.1:8090/api/presets/ollama-t4-interactive/start?wait=true&timeout_sec=480"

# Testar endpoint OpenAI-compatible exposto pelo túnel local
curl -fsS http://127.0.0.1:11435/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"qwen2.5-coder:7b","messages":[{"role":"user","content":"Olá!"}]}'

# Encerrar sessão ao concluir
curl -fsS -X POST \
  -H "Authorization: Bearer ${COLAB_MANAGER_API_KEY}" \
  "http://127.0.0.1:8090/api/sessions/t4-interactive/stop"
```

---

## 6. Scripts CLI incluídos

> Os scripts abaixo são utilitários CLI **avulsos** (independentes dos presets do `presets.yaml`) e operam por padrão sobre a sessão `COLAB_SESSION=ia`.

| Script | O que faz |
| :--- | :--- |
| `./setup.sh` | Instala `uv`, `google-colab-cli` (com `keyrings.alt`), garante chave SSH (`~/.ssh/id_ed25519`), configura `~/.ssh/config` e valida o login (`colab usage`). |
| `./up.sh` | Sobe uma sessão avulsa no Colab (padrão `--gpu T4`), instala Ollama, baixa o modelo e abre o túnel em `localhost:11434`. |
| `./status.sh` | Mostra sessões ativas, saldo/consumo de Compute Units e testa `http://localhost:11434/api/tags`. |
| `./down.sh` | Encerra a sessão no Colab (`colab stop`). |

---

## 7. CI/CD, Release Please & GHCR

O repositório conta com três workflows em `.github/workflows/`:

* **`ci.yml`**: executa em `push` para `main` e `pull_request` com Python 3.12 (`pip install -e ".[dev]"`, `ruff check .`, `ruff format --check .` e `pytest -q`).
* **`release-please.yml`**: usa `googleapis/release-please-action@v4` (`release-type: python`) para gerar PRs de release, atualizar versão em `pyproject.toml` e criar tags `v*`.
* **`docker-publish.yml`**: em tags `v*` e `workflow_dispatch`, compila imagem multi-arch (`linux/amd64`, `linux/arm64`) e publica em `ghcr.io/thalesgmartins/colab-manager`.
