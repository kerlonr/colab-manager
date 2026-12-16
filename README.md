# colab-manager (v0.1.0)

Gerenciador Web, API HTTP e conjunto de scripts para transformar uma GPU do **Google Colab** (via [`google-colab-cli`](https://github.com/googlecolab/google-colab-cli)) em um servidor **Ollama / OpenAI-compatible** acessível localmente através de túnel SSH seguro — com auto-stop por inatividade, keep-alive, terminal PTY no navegador e histórico de consumo em SQLite.

```text
Sua Máquina (Midas / Maestri / OpenCode / SDKs)
   └── http://localhost:11434/v1
          ▲
          │  Túnel SSH (colab ssh --proxy-mode) + Proxy TCP com touch()
          ▼
VM Google Colab (GPU T4 / L4 / G4 / A100 / H100 / CPU)
   └── Ollama (127.0.0.1:11434)
```

---

## 1. Painel Web (`http://localhost:8090`)

A interface web (`app/web/static/`) oferece 4 abas:

* **Dashboard:**
  * KPIs em tempo real (saldo de Compute Units, taxa `/hr`, sessões ativas e gasto acumulado no histórico).
  * Indicador SSE ao vivo (`#sse-pill`) com atualização granular sem flicker (preserva seleção e scroll dos logs, além de não sobrescrever `<select>` em foco).
  * **Stepper visual de 5 etapas** (`1. VM Colab` → `2. Bootstrap` → `3. Túnel` → `4. Healthcheck` → `5. Pronto`), destacando `failed_stage` em vermelho em caso de erro.
  * Controles por sessão: **Terminal Web (`xterm.js`)** com `Ctrl+Shift+C`/`Ctrl+Shift+V`, maximizar, atalhos rápidos (`nvidia-smi`, `ollama ps`, `ollama list`, `tail -n 40 /tmp/ollama.log`, `df -h /content`, `clear`), `Reconectar` e `Reconectar (--force)`, ajuste de auto-stop, toggle de keep-alive e encerramento.
* **Presets:**
  * Editor visual completo (GPUs `L4`, `T4`, `G4`, `A100`, `H100`, `none`, `local_port`/`remote_port` separados, `keep_alive_interval_min`, `max_runtime_min`, validação de slug).
  * Editor YAML direto (`presets.yaml`) com indicador de alterações não salvas, erro inline HTTP 400 e atalho `Ctrl+S` para salvar.
* **Histórico:**
  * Tabela persistida em SQLite (`data/manager.db`) com duração, taxa/hr, unidades estimadas e motivo de encerramento.
* **Integrações & API:**
  * Seletor de preset com snippets prontos para copiar para **Midas** (`POST /api/presets/{id}/start?wait=true`), **Maestri / OpenCode** e **`curl`**, além da tabela completa de endpoints.
* **Autenticação opcional:**
  * Se `COLAB_MANAGER_API_KEY` estiver configurada no servidor e a API responder `401`, a interface solicita a chave e a armazena em `localStorage`.

---

## 2. Docker & Desenvolvimento Local

### Produção / Uso padrão (GHCR ou build local)

```bash
# Subir usando a imagem publicada ou build local (usa login salvo do colab-cli e chaves SSH)
docker compose up -d --build

# Healthcheck e painel:
curl -fsS http://127.0.0.1:8090/healthz
# http://localhost:8090
```

O `docker-compose.yml` utiliza `network_mode: host` e monta 5 volumes essenciais:
1. `${HOME}/.config/colab-cli:/root/.config/colab-cli`
2. `${HOME}/.local/share/python_keyring:/root/.local/share/python_keyring`
3. `${HOME}/.ssh:/root/.ssh:ro`
4. `./presets.yaml:/app/presets.yaml`
5. `./data:/app/data`

### Hot-reload local

Para desenvolver com `--reload` sem rebuildar a imagem a cada alteração:

```bash
cp docker-compose.override.yml.example docker-compose.override.yml
docker compose up --build
```

Ou rodando diretamente no host com Python 3.12+:

```bash
pip install -e ".[dev]"
uvicorn app.main:app --host 0.0.0.0 --port 8090 --reload
```

---

## 3. Presets YAML (`presets.yaml`)

Cada entrada em `presets:` suporta:

| Campo | Descrição |
| :--- | :--- |
| `name` | Nome amigável exibido no painel |
| `description` | Descrição curta do ambiente |
| `session` | Nome da sessão no `google-colab-cli` (ex.: `ia`, `midas`) |
| `gpu` | `T4`, `L4`, `G4`, `A100`, `H100` ou `none` (CPU) |
| `high_mem` | `true` \| `false` |
| `idle_timeout_min` | Minutos sem atividade antes do auto-stop (`0` = desativado) |
| `keep_alive` | `true` \| `false` (envia pings periódicos e desativa auto-stop por inatividade) |
| `keep_alive_interval_min` | Intervalo do ping em minutos quando `keep_alive: true` |
| `max_runtime_min` | Limite máximo absoluto de execução em minutos (`0` = sem limite) |
| `local_port` | Porta local exposta no host (ex.: `11434`) |
| `remote_port` | Porta dentro da VM do Colab (ex.: `11434`) |
| `ollama_model` | Modelo Ollama para baixar e pré-carregar (opcional) |
| `ollama_context_length` | Janela de contexto do Ollama (padrão: `32768`) |
| `bootstrap_script` | Script bash customizado rodado na VM ao subir (opcional) |

---

## 4. API HTTP para Midas (`?wait=true`) e Automações

Principais rotas expostas por `app.main:app`:

* `GET /healthz` — healthcheck
* `GET /api/overview?refresh=false` — saldo, taxa `/hr` e sessões ativas
* `GET /api/events` — stream SSE em tempo real
* `GET /api/presets` / `PUT /api/presets` / `POST /api/presets/{preset_id}` / `DELETE /api/presets/{preset_id}`
* `POST /api/presets/{preset_id}/start?wait=true&timeout_sec=600` — sobe o preset e aguarda até `ready` (ideal para jobs batch)
* `POST /api/sessions/{session_name}/stop` — encerra túnel e VM no Colab
* `POST /api/sessions/{session_name}/keepalive` — `{"enabled": true|false}`
* `POST /api/sessions/{session_name}/idle-timeout` — `{"minutes": 30}`
* `POST /api/sessions/{session_name}/touch` — reseta o timer de inatividade
* `GET /api/history?limit=30` — histórico de sessões
* `WS /ws/terminal/{session_name}?force=false` — terminal PTY interativo

### Exemplo para o Midas (Python `httpx` + OpenAI SDK)

```python
import httpx
from openai import OpenAI

MANAGER_URL = "http://localhost:8090"
session_name = "midas"

try:
    with httpx.Client(timeout=660.0) as http:
        resp = http.post(
            f"{MANAGER_URL}/api/presets/midas-batch-l4/start",
            params={"wait": "true", "timeout_sec": 600},
        )
        resp.raise_for_status()
        session = resp.json()
        session_name = session["session_name"]
        local_port = session.get("local_port", 11434)

    client = OpenAI(base_url=f"http://localhost:{local_port}/v1", api_key="ollama")
    completion = client.chat.completions.create(
        model="qwen3:14b",
        messages=[{"role": "user", "content": "Resuma o Fato Relevante anexado."}],
    )
    print(completion.choices[0].message.content)
finally:
    with httpx.Client(timeout=30.0) as http:
        http.post(f"{MANAGER_URL}/api/sessions/{session_name}/stop")
```

---

## 5. CI/CD, Release Please & GHCR

O repositório conta com três workflows em `.github/workflows/`:

* **`ci.yml`**: executa em `push` para `main` e `pull_request` com Python 3.12 (`pip install -e ".[dev]"`, `ruff check .`, `ruff format --check .` e `pytest -q`).
* **`release-please.yml`**: usa `googleapis/release-please-action@v4` (`release-type: python`) para gerar PRs de release, atualizar versão em `pyproject.toml` e criar tags `v*`.
* **`docker-publish.yml`**: em tags `v*` e `workflow_dispatch`, compila imagem multi-arch (`linux/amd64`, `linux/arm64`) e publica em `ghcr.io/thalesgmartins/colab-manager` com tags semânticas (`{{version}}`, `{{major}}.{{minor}}` e `latest` em releases estáveis).

---

## 6. Scripts CLI incluídos

| Script | O que faz |
| :--- | :--- |
| `./setup.sh` | Instala `uv`, `google-colab-cli` (com `keyrings.alt`), garante chave SSH (`~/.ssh/id_ed25519`), configura `~/.ssh/config` e valida o login (`colab usage`). |
| `./up.sh` | Sobe a sessão `ia` no Colab (padrão `--gpu T4`), instala Ollama, baixa o modelo e abre o túnel em `localhost:11434`. |
| `./status.sh` | Mostra sessões ativas, saldo/consumo de Compute Units e testa `http://localhost:11434/api/tags`. |
| `./down.sh` | Encerra a sessão no Colab (`colab stop`). |

---

## 7. Integração com Maestri / OpenCode / SDKs

Com um preset Ollama ativo em `localhost:11434`:

```bash
export OPENAI_BASE_URL="http://localhost:11434/v1"
export OPENAI_API_KEY="ollama"
export OPENAI_MODEL="qwen3-coder:30b"
export OLLAMA_HOST="http://localhost:11434"
```
