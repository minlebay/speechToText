#!/usr/bin/env bash
# Собирает .deb-пакет Voice2Text из текущего дерева репозитория.
# Версия берётся из voice2text/__init__.py.
# Использование: scripts/build_deb.sh [каталог-вывода] (по умолчанию dist/)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${1:-$ROOT/dist}"

VERSION="$(sed -n 's/^__version__[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' \
    "$ROOT/voice2text/__init__.py" | head -n 1)"
if [ -z "$VERSION" ]; then
    echo "Не удалось определить версию из voice2text/__init__.py" >&2
    exit 1
fi

if ! command -v dpkg-deb >/dev/null 2>&1; then
    echo "Не найден dpkg-deb (установите пакет dpkg-dev)" >&2
    exit 1
fi

STAGE="$(mktemp -d)"
chmod 0755 "$STAGE"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p \
    "$STAGE/DEBIAN" \
    "$STAGE/usr/local/bin" \
    "$STAGE/usr/share/applications" \
    "$STAGE/usr/share/voice2text/voice2text" \
    "$STAGE/usr/lib/udev/rules.d"

sed "s/@VERSION@/$VERSION/g" \
    "$ROOT/packaging/debian/control.in" > "$STAGE/DEBIAN/control"
install -m 0755 "$ROOT/packaging/debian/postinst" "$STAGE/DEBIAN/postinst"
install -m 0755 "$ROOT/packaging/debian/prerm" "$STAGE/DEBIAN/prerm"

install -m 0755 "$ROOT/packaging/voice2text" "$STAGE/usr/local/bin/voice2text"
install -m 0644 "$ROOT/packaging/voice2text.desktop" \
    "$STAGE/usr/share/applications/voice2text.desktop"
install -m 0644 "$ROOT/packaging/70-voice2text-uinput.rules" \
    "$STAGE/usr/lib/udev/rules.d/70-voice2text-uinput.rules"
install -m 0644 "$ROOT/requirements.txt" \
    "$STAGE/usr/share/voice2text/requirements.txt"
install -m 0644 "$ROOT/requirements-gigaam.txt" \
    "$STAGE/usr/share/voice2text/requirements-gigaam.txt"
install -m 0755 "$ROOT/scripts/install_gigaam.sh" \
    "$STAGE/usr/share/voice2text/install_gigaam.sh"

cp -R "$ROOT/voice2text/." "$STAGE/usr/share/voice2text/voice2text/"
find "$STAGE/usr/share/voice2text/voice2text" -type d -name '__pycache__' -prune -exec rm -rf {} +
find "$STAGE/usr/share/voice2text/voice2text" -type f -name '*.py[co]' -delete
chmod -R u=rwX,go=rX "$STAGE/usr/share/voice2text"

mkdir -p "$OUT_DIR"
DEB_NAME="voice2text_${VERSION}_amd64.deb"
DEB_PATH="$OUT_DIR/$DEB_NAME"
dpkg-deb --build --root-owner-group "$STAGE" "$DEB_PATH" >/dev/null
(
    cd "$OUT_DIR"
    sha256sum "$DEB_NAME" > SHA256SUMS
)

echo "Собран: $DEB_PATH"
