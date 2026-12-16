#!/usr/bin/env bash
set -euo pipefail

LOCAL_PORT="${OLLAMA_LOCAL_PORT:-11434}"

echo "=== Sessões Colab ==="
colab status || true
echo ""
echo "=== Consumo / Saldo ==="
colab usage || true
echo ""
echo "=== Túnel Local (localhost:${LOCAL_PORT}) ==="
if curl -fsS "http://localhost:${LOCAL_PORT}/api/tags" >/dev/null 2>&1; then
  echo "Ollama respondendo em http://localhost:${LOCAL_PORT}:"
  curl -fsS "http://localhost:${LOCAL_PORT}/api/tags"
  echo ""
else
  echo "Túnel não está respondendo em http://localhost:${LOCAL_PORT}."
fi
