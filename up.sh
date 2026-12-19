#!/usr/bin/env bash
set -euo pipefail

# Script CLI avulso (independente dos presets em presets.yaml).
# Por padrão utiliza a sessão 'ia' (sobrescreva com COLAB_SESSION ou -s/--session).
SESSION_NAME="${COLAB_SESSION:-ia}"
SSH_HOST="${COLAB_SSH_HOST:-colab-ia}"
GPU_TYPE="${COLAB_GPU:-T4}"
MODEL_NAME="${OLLAMA_MODEL:-qwen2.5-coder:7b}"
LOCAL_PORT="${OLLAMA_LOCAL_PORT:-11434}"
OPEN_TUNNEL=1
SKIP_PULL=0

usage() {
  cat <<EOF
Uso: ./up.sh [opções]

Opções:
  -s, --session NOME   Nome da sessão no Colab (padrão: $SESSION_NAME)
  -g, --gpu TIPO       GPU do Colab: T4, L4, G4, A100, H100 (padrão: $GPU_TYPE)
  -m, --model MODELO   Modelo do Ollama para baixar (padrão: $MODEL_NAME)
  -p, --port PORTA     Porta local para o túnel SSH (padrão: $LOCAL_PORT)
      --no-pull        Não faz 'ollama pull' (apenas sobe o servidor)
      --no-tunnel      Não abre o túnel SSH ao final
  -h, --help           Mostra esta ajuda
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    -s|--session) SESSION_NAME="$2"; shift 2 ;;
    -g|--gpu) GPU_TYPE="$2"; shift 2 ;;
    -m|--model) MODEL_NAME="$2"; shift 2 ;;
    -p|--port) LOCAL_PORT="$2"; shift 2 ;;
    --no-pull) SKIP_PULL=1; shift ;;
    --no-tunnel) OPEN_TUNNEL=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Opção desconhecida: $1"; usage; exit 1 ;;
  esac
done

echo "[1/4] Verificando sessão '$SESSION_NAME' (GPU: $GPU_TYPE)..."
if ! colab status -s "$SESSION_NAME" >/dev/null 2>&1; then
  colab new -s "$SESSION_NAME" --gpu "$GPU_TYPE"
else
  echo "Sessão '$SESSION_NAME' já está ativa."
fi

echo "[2/4] Instalando dependências e iniciando Ollama na VM..."
ssh "$SSH_HOST" 'bash -s' <<'EOF'
set -euo pipefail
if ! command -v ollama >/dev/null 2>&1; then
  apt-get update -qq
  apt-get install -y -qq zstd
  curl -fsSL https://ollama.com/install.sh | sh
fi
if ! pgrep -x ollama >/dev/null 2>&1; then
  OLLAMA_CONTEXT_LENGTH="${OLLAMA_CONTEXT_LENGTH:-16384}" \
  OLLAMA_KEEP_ALIVE="${OLLAMA_KEEP_ALIVE:--1}" \
  setsid ollama serve >/tmp/ollama.log 2>&1 </dev/null &
  sleep 3
fi
ollama --version
EOF

if [ "$SKIP_PULL" -eq 0 ]; then
  echo "[3/4] Baixando e pré-carregando modelo '$MODEL_NAME' na GPU..."
  ssh "$SSH_HOST" "ollama pull '$MODEL_NAME' && curl -fsS http://127.0.0.1:11434/v1/chat/completions -H 'Content-Type: application/json' -d '{\"model\":\"${MODEL_NAME}\",\"messages\":[{\"role\":\"user\",\"content\":\"OK\"}],\"max_tokens\":1}' >/dev/null"
else
  echo "[3/4] Pulando download de modelo (--no-pull)."
fi

echo "[4/4] Resumo de consumo atual:"
colab usage

if [ "$OPEN_TUNNEL" -eq 1 ]; then
  echo ""
  echo "Abrindo túnel SSH em http://localhost:${LOCAL_PORT} -> ${SSH_HOST}:11434"
  echo "Pressione Ctrl+C para fechar o túnel (lembre de rodar ./down.sh ao terminar!)."
  exec ssh -N -L "${LOCAL_PORT}:localhost:11434" "$SSH_HOST"
fi
