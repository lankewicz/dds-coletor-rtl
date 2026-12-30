#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT_DIR="$(dirname "$APP_DIR")"
PYTHON_BIN="${COLETA_UNICA_PYTHON:-}"

if [[ -z "$PYTHON_BIN" ]]; then
  for candidate in "$PROJECT_DIR/.venv-3.14/bin/python" "$PROJECT_DIR/.venv/bin/python" "$PROJECT_DIR/venv/bin/python"; do
    if [[ -x "$candidate" ]]; then
      PYTHON_BIN="$candidate"
      break
    fi
  done
fi

if [[ -z "$PYTHON_BIN" ]]; then
  echo 'Ambiente Python não encontrado. Configure COLETA_UNICA_PYTHON ou siga ORANGE_PI.md.' >&2
  exit 1
fi

export PYTHONUNBUFFERED=1
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUTF8=1
cd -- "$APP_DIR"
exec "$PYTHON_BIN" -m coleta_unica "$@"
