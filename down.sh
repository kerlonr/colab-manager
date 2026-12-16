#!/usr/bin/env bash
set -euo pipefail

SESSION_NAME="${COLAB_SESSION:-ia}"

while [ $# -gt 0 ]; do
  case "$1" in
    -s|--session) SESSION_NAME="$2"; shift 2 ;;
    -h|--help)
      echo "Uso: ./down.sh [-s|--session NOME]"
      exit 0
      ;;
    *) echo "Opção desconhecida: $1"; exit 1 ;;
  esac
done

echo "Encerrando sessão '$SESSION_NAME' no Google Colab..."
colab stop -s "$SESSION_NAME" || true
echo ""
colab usage
