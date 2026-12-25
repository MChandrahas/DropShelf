#!/bin/bash
# Builds dropshelf_<version>_all.deb in the repository root.
set -euo pipefail
cd "$(dirname "$0")/.."

VERSION=$(sed -n 's/^Version: //p' packaging/control)
BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT
chmod 755 "$BUILD"

install -Dm644 packaging/control "$BUILD/DEBIAN/control"
install -Dm755 main.py "$BUILD/usr/bin/dropshelf"
install -Dm644 gui/dropshelf.desktop "$BUILD/usr/share/applications/dropshelf.desktop"
install -Dm644 gui/dropshelf.png "$BUILD/usr/share/icons/hicolor/512x512/apps/dropshelf.png"

dpkg-deb --root-owner-group --build "$BUILD" "dropshelf_${VERSION}_all.deb"
