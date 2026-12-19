#!/usr/bin/env bash
set -euo pipefail

# Script CLI avulso (independente dos presets em presets.yaml).
# Por padrão utiliza a sessão 'ia' (sobrescreva com COLAB_SESSION).
SESSION_NAME="${COLAB_SESSION:-ia}"
SSH_HOST="${COLAB_SSH_HOST:-colab-ia}"
SSH_CONFIG="$HOME/.ssh/config"

echo "[1/4] Verificando uv..."
if ! command -v uv >/dev/null 2>&1; then
  echo "uv não encontrado. Instalando via pip (--break-system-packages)..."
  pip install --user --break-system-packages uv
  export PATH="$HOME/.local/bin:$PATH"
fi

echo "[2/4] Instalando/atualizando google-colab-cli com keyrings.alt..."
uv tool install --with keyrings.alt google-colab-cli

COLAB_BIN="$(command -v colab || echo "$HOME/.local/bin/colab")"
if [ ! -x "$COLAB_BIN" ]; then
  echo "Erro: binário 'colab' não encontrado no PATH nem em $HOME/.local/bin/colab."
  exit 1
fi

echo "[3/4] Verificando chave SSH..."
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
if [ ! -f "$HOME/.ssh/id_ed25519" ] && [ ! -f "$HOME/.ssh/id_ecdsa" ]; then
  echo "Nenhuma chave ed25519/ecdsa encontrada. Gerando ~/.ssh/id_ed25519..."
  ssh-keygen -t ed25519 -N "" -f "$HOME/.ssh/id_ed25519"
fi

IDENTITY_FILE="$HOME/.ssh/id_ed25519"
if [ ! -f "$IDENTITY_FILE" ] && [ -f "$HOME/.ssh/id_ecdsa" ]; then
  IDENTITY_FILE="$HOME/.ssh/id_ecdsa"
fi

echo "[4/4] Configurando host '$SSH_HOST' em $SSH_CONFIG..."
touch "$SSH_CONFIG"
chmod 600 "$SSH_CONFIG"

if grep -qE "^Host[[:space:]]+${SSH_HOST}([[:space:]]|\$)" "$SSH_CONFIG"; then
  echo "Host '$SSH_HOST' já existe em $SSH_CONFIG. Nenhuma alteração feita."
else
  cat >> "$SSH_CONFIG" <<EOF

Host ${SSH_HOST}
    User root
    IdentityFile ${IDENTITY_FILE}
    ProxyCommand ${COLAB_BIN} ssh --proxy-mode -s ${SESSION_NAME}
    StrictHostKeyChecking no
    UserKnownHostsFile /dev/null
    ServerAliveInterval 30
EOF
  echo "Host '$SSH_HOST' adicionado em $SSH_CONFIG."
fi

echo ""
echo "Setup concluído! Testando autenticação/saldo do Colab:"
"$COLAB_BIN" usage
