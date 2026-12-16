# colab-local-ai

Scripts para transformar uma GPU do **Google Colab** (via [`google-colab-cli`](https://github.com/googlecolab/google-colab-cli)) em um servidor **Ollama** acessível localmente em `http://localhost:11434` através de um túnel SSH seguro — ideal para rodar agentes e testes locais sem gastar a cota do seu plano principal.

```text
Sua Máquina (Agentes / IDE / SDK)
   └── http://localhost:11434/v1
          ▲
          │  Túnel SSH (colab ssh --proxy-mode)
          ▼
VM Google Colab (GPU T4/L4/A100)
   └── Ollama (127.0.0.1:11434)
```

---

## 0. Painel Web + API (Docker)

Você pode gerenciar suas sessões do Colab por uma interface web em **`http://localhost:8090`** com presets configuráveis em [`presets.yaml`](presets.yaml), auto-stop por inatividade, keep-alive opcional e histórico de consumo em SQLite:

```bash
# Subir o painel em container (usa seu login salvo do colab-cli e chaves SSH)
docker compose up -d --build

# Abrir no navegador:
# http://localhost:8090
```

**Recursos do painel:**
* **Presets em YAML (`presets.yaml`):** defina GPUs, modelos Ollama, portas, `idle_timeout_min`, `keep_alive` e scripts customizados — editável inclusive pela própria interface web.
* **Auto-stop real por inatividade:** todo tráfego que passa pela porta local (ex.: `localhost:11434`) reseta o timer de inatividade automaticamente; se ficar `X` minutos sem uso, a VM é encerrada sozinha.
* **Keep-alive:** toggle por sessão para manter a VM ativa enviando pings periódicos quando você não quer que ela caia.
* **API HTTP para automações (ex.: Midas):**
  * `GET /api/overview?refresh=true` — saldo, taxa `/hr` e sessões ativas
  * `POST /api/presets/{preset_id}/start` — sobe um preset (ex.: `midas-batch-l4`)
  * `POST /api/sessions/{session_name}/stop` — encerra a sessão
  * `POST /api/sessions/{session_name}/keepalive` — `{"enabled": true|false}`
  * `POST /api/sessions/{session_name}/touch` — reseta o timer de inatividade

---

## 1. Scripts incluídos (CLI)

| Script | O que faz |
| :--- | :--- |
| `./setup.sh` | Instala `uv`, `google-colab-cli` (com `keyrings.alt`), garante chave SSH (`~/.ssh/id_ed25519`), configura o host `colab-ia` em `~/.ssh/config` e valida o login (`colab usage`). |
| `./up.sh` | Sobe a sessão `ia` no Colab (padrão `--gpu T4`), instala `zstd` + Ollama na VM, inicia `ollama serve`, baixa o modelo (padrão `qwen2.5-coder:7b`) e abre o túnel em `localhost:11434`. |
| `./status.sh` | Mostra sessões ativas, saldo/consumo de Compute Units e testa se `http://localhost:11434/api/tags` está respondendo. |
| `./down.sh` | Encerra a sessão no Colab (`colab stop`) e exibe o consumo zerado (`0.00/hr`). **Sempre rode ao terminar para não gastar créditos à toa!** |

### Uso rápido

```bash
# 1. Primeira vez (configuração local + login Google)
./setup.sh

# 2. Subir GPU + Ollama + Túnel (fica aberto no terminal)
./up.sh

# Opções úteis do up.sh:
./up.sh --gpu L4 --model qwen2.5-coder:14b   # GPU maior (24 GB VRAM) e modelo 14B
./up.sh --no-pull                             # Não baixa modelo (apenas sobe servidor + túnel)
./up.sh --no-tunnel                           # Sobe servidor sem travar o terminal no túnel

# 3. Em outro terminal, checar status
./status.sh

# 4. Quando terminar de usar (IMPORTANTE!)
./down.sh
```

> **Dica de economia:** Na Tesla T4 (15 GB VRAM), o consumo observado é de ~`1.32 compute units/hr`. Modelos de 7B a 14B quantizados (`qwen2.5-coder:7b`, `qwen2.5-coder:14b`, `llama3.1:8b`, `qwen3:8b`) cabem com folga.

---

## 2. Como configurar nas suas ferramentas

Com o `./up.sh` rodando, você tem dois endpoints locais disponíveis:
* **OpenAI-compatible:** `http://localhost:11434/v1` (API Key: qualquer texto, ex.: `ollama`)
* **Ollama nativo:** `http://localhost:11434`

---

### A) Google Antigravity (`agy`, SDK e MCP)

O comando `agy` no terminal utiliza os modelos gerenciados da sua conta Google. Para usar o modelo do Colab dentro do ecossistema Antigravity sem gastar sua cota principal, há duas formas principais:

#### 1. Via Antigravity Python SDK (`LocalOpenAIAgentConfig`)
O SDK Python do Antigravity suporta endpoints OpenAI-compatíveis locais diretamente:

```python
import asyncio
from google_antigravity import Agent, LocalOpenAIAgentConfig, policy

async def main():
    config = LocalOpenAIAgentConfig(
        base_url="http://localhost:11434/v1",
        model="qwen2.5-coder:7b",
        workspaces=["/caminho/do/seu/projeto"],
        policies=[policy.allow_all()],
    ).lightweight()

    async with Agent(config) as agent:
        response = await agent.chat("Analise este repositório e sugira melhorias.")
        async for token in response:
            print(token, end="", flush=True)

asyncio.run(main())
```

#### 2. Via servidor MCP no `agy`
Se quiser que o `agy` delegue subtarefas (ex.: resumos, geração de rascunhos, triagem) para o modelo local do Colab, você pode registrar um servidor MCP que converse com `http://localhost:11434`:

```bash
agy mcp add ollama-colab -- <comando-do-seu-servidor-mcp>
```

---

### B) Maestri

No **Maestri**, cada nó no canvas roda um terminal de agente (como OpenCode, Claude Code ou scripts/harnesses próprios). Para fazer um nó usar o Ollama do Colab em vez de uma API paga:

1. Abra o terminal do nó desejado no canvas do Maestri.
2. Exporte as variáveis de ambiente apontando para o túnel local antes de iniciar o agente:
   ```bash
   export OPENAI_BASE_URL="http://localhost:11434/v1"
   export OPENAI_API_KEY="ollama"
   export OPENAI_MODEL="qwen2.5-coder:7b"
   ```
   *(Se o seu harness usar `OLLAMA_HOST`, exporte também: `export OLLAMA_HOST="http://localhost:11434"`).*
3. Inicie o agente dentro desse nó. Se quiser conectar vários nós, cada nó apontando para `localhost:11434` compartilhará o mesmo servidor Ollama na GPU do Colab.

---

### C) Outras ferramentas e frameworks

#### 1. OpenCode
No arquivo de configuração do OpenCode (`~/.config/opencode/opencode.json` ou `opencode.json` no projeto), configure um provider OpenAI-compatible ou Ollama:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "ollama-colab": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Ollama (Colab GPU)",
      "options": {
        "baseURL": "http://localhost:11434/v1",
        "apiKey": "ollama"
      },
      "models": {
        "qwen2.5-coder:7b": {
          "name": "Qwen 2.5 Coder 7B (Colab T4)"
        }
      }
    }
  }
}
```

#### 2. VS Code (Continue / Cline / Roo Code)
* **Provider:** `Ollama` (ou `OpenAI Compatible`)
* **Base URL / API Base:** `http://localhost:11434` (para provider Ollama) ou `http://localhost:11434/v1` (para OpenAI Compatible)
* **Model:** `qwen2.5-coder:7b`
* **API Key:** `ollama`

#### 3. Python (`openai` SDK / LangChain / CrewAI)
```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:11434/v1",
    api_key="ollama",
)

resp = client.chat.completions.create(
    model="qwen2.5-coder:7b",
    messages=[{"role": "user", "content": "Olá!"}],
)
print(resp.choices[0].message.content)
```

#### 4. Teste rápido via `curl`
```bash
curl http://localhost:11434/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "qwen2.5-coder:7b",
    "messages": [{"role": "user", "content": "Responda apenas: OK"}]
  }'
```
