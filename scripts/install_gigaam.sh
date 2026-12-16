#!/usr/bin/env bash
# Ставит локальный движок GigaAM в виртуальное окружение Voice2Text.
# Использование: scripts/install_gigaam.sh [путь-к-venv] [requirements-gigaam.txt]
# По умолчанию — /usr/share/voice2text/venv (окружение из .deb).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${1:-/usr/share/voice2text/venv}"
REQ="${2:-$ROOT/requirements-gigaam.txt}"
# Зафиксированный коммит github.com/salute-developers/GigaAM (PyPI-пакета нет).
GIGAAM_REF="323ca6982c2238f9a7dd728e769dce09e1bcb908"
GIGAAM_URL="https://github.com/salute-developers/GigaAM/archive/${GIGAAM_REF}.zip"
PIP="$VENV/bin/pip"

if [ ! -x "$PIP" ]; then
    echo "Не найден pip в $VENV" >&2
    exit 1
fi

if ! "$VENV/bin/python" -c 'import torch, torchaudio' >/dev/null 2>&1; then
    echo "Установка PyTorch (CPU)..."
    "$PIP" install --quiet --index-url https://download.pytorch.org/whl/cpu torch torchaudio
fi

echo "Установка зависимостей GigaAM..."
"$PIP" install --quiet -r "$REQ"
"$PIP" install --quiet --no-deps --force-reinstall "gigaam @ $GIGAAM_URL"

"$VENV/bin/python" -c 'import gigaam' >/dev/null
echo "GigaAM установлен (модели скачаются в ~/.cache/gigaam при первом распознавании)."
