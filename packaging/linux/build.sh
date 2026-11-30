#!/usr/bin/env bash
# Build the Linux app and package it as a tarball.
# Output: dist/Immich-Sync-Helper-<version>-linux-<arch>.tar.gz
set -euo pipefail

cd "$(dirname "$0")/../.."
APP_NAME="Immich Sync Helper"
VERSION="${APP_VERSION:-$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -1)}"
ARCH="$(uname -m)"
OUT="Immich-Sync-Helper-$VERSION-linux-$ARCH"
export APP_VERSION="$VERSION"

rm -rf build dist
uv run --extra gui --group package pyinstaller --noconfirm --clean packaging/immich-sync-helper.spec
"dist/$APP_NAME/immich-sync-helper" --help >/dev/null

mv "dist/$APP_NAME" "dist/$OUT"
cp packaging/linux/immich-sync-helper.desktop "dist/$OUT/"
tar -C dist -czf "dist/$OUT.tar.gz" "$OUT"
echo "Done: dist/$OUT.tar.gz"
