#!/usr/bin/env bash
# Build, sign, package and (optionally) notarize the macOS app.
#
# Output: dist/Immich-Sync-Helper-<version>-macos-<arch>.dmg
#
# Signing (optional):
#   MACOS_CODESIGN_IDENTITY   "Developer ID Application: Name (TEAMID)" or its SHA-1.
#                             Unset -> ad-hoc signed; runs only on this Mac.
#   MACOS_KEYCHAIN            keychain holding the identity (CI uses a temp one).
#
# Notarization (optional, requires a Developer ID identity). Either:
#   NOTARY_KEYCHAIN_PROFILE   profile created with `xcrun notarytool store-credentials`
# or an App Store Connect API key:
#   APPLE_API_KEY_PATH, APPLE_API_KEY_ID, APPLE_API_ISSUER_ID
set -euo pipefail

cd "$(dirname "$0")/../.."
ROOT="$PWD"
APP_NAME="Immich Sync Helper"
VERSION="${APP_VERSION:-$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -1)}"
ARCH="$(uname -m)"
APP="dist/$APP_NAME.app"
DMG="dist/Immich-Sync-Helper-$VERSION-macos-$ARCH.dmg"
IDENTITY="${MACOS_CODESIGN_IDENTITY:-}"
export APP_VERSION="$VERSION"
export MACOS_ENTITLEMENTS="$ROOT/packaging/macos/entitlements.plist"

keychain_args=()
[[ -n "${MACOS_KEYCHAIN:-}" ]] && keychain_args=(--keychain "$MACOS_KEYCHAIN")

echo "==> Building $APP_NAME $VERSION ($ARCH)"
rm -rf build dist
uv run --extra gui --group package pyinstaller --noconfirm --clean packaging/immich-sync-helper.spec

if [[ -n "$IDENTITY" ]]; then
  echo "==> Signing bundle with: $IDENTITY"
  # PyInstaller signs each binary; re-sign the bundle so the seal covers
  # everything with the hardened runtime and a secure timestamp.
  codesign --force --deep --options runtime --timestamp \
    --entitlements "$MACOS_ENTITLEMENTS" ${keychain_args[@]+"${keychain_args[@]}"} \
    --sign "$IDENTITY" "$APP"
else
  echo "==> No MACOS_CODESIGN_IDENTITY: ad-hoc signing (not distributable)"
  codesign --force --deep --sign - "$APP"
fi
codesign --verify --deep --strict "$APP"

echo "==> Smoke test"
"$APP/Contents/MacOS/immich-sync-helper" --help >/dev/null

echo "==> Creating $DMG"
staging="$(mktemp -d)"
cp -R "$APP" "$staging/"
ln -s /Applications "$staging/Applications"
hdiutil create -volname "$APP_NAME" -srcfolder "$staging" -fs HFS+ -format UDZO -ov "$DMG"
rm -rf "$staging"
[[ -n "$IDENTITY" ]] && codesign --force --timestamp ${keychain_args[@]+"${keychain_args[@]}"} --sign "$IDENTITY" "$DMG"

notary_args=()
if [[ -n "${NOTARY_KEYCHAIN_PROFILE:-}" ]]; then
  notary_args=(--keychain-profile "$NOTARY_KEYCHAIN_PROFILE")
elif [[ -n "${APPLE_API_KEY_PATH:-}" && -n "${APPLE_API_KEY_ID:-}" && -n "${APPLE_API_ISSUER_ID:-}" ]]; then
  notary_args=(--key "$APPLE_API_KEY_PATH" --key-id "$APPLE_API_KEY_ID" --issuer "$APPLE_API_ISSUER_ID")
fi

if [[ -n "$IDENTITY" && ${#notary_args[@]} -gt 0 ]]; then
  echo "==> Notarizing (this can take several minutes)"
  xcrun notarytool submit "$DMG" "${notary_args[@]}" --wait
  xcrun stapler staple "$DMG"
  spctl --assess --type open --context context:primary-signature --verbose=2 "$DMG"
else
  echo "==> Skipping notarization (needs a signing identity and notary credentials)"
fi

echo "==> Done: $DMG"
