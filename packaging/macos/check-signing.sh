#!/usr/bin/env bash
# Report whether this Mac can produce a signed, notarized build.
set -uo pipefail

ok() { printf '  \033[32m✓\033[0m %s\n' "$1"; }
bad() { printf '  \033[31m✗\033[0m %s\n' "$1"; status=1; }
info() { printf '    %s\n' "$1"; }
status=0

echo "Xcode tools"
if xcrun --find codesign >/dev/null 2>&1; then ok "codesign"; else bad "codesign missing (xcode-select --install)"; fi
if xcrun --find notarytool >/dev/null 2>&1; then ok "notarytool"; else bad "notarytool missing (needs Xcode 13+)"; fi
xcrun --find stapler >/dev/null 2>&1 && ok "stapler" || bad "stapler missing"

echo "Signing identities"
identities="$(security find-identity -v -p codesigning 2>/dev/null)"
devid="$(grep '"Developer ID Application:' <<<"$identities" || true)"
if [[ -n "$devid" ]]; then
  ok "Developer ID Application certificate found:"
  info "$(sed 's/^ *[0-9]*) //' <<<"$devid")"
  info "Use: export MACOS_CODESIGN_IDENTITY=\"$(sed -n 's/.*"\(Developer ID Application:.*\)".*/\1/p' <<<"$devid" | head -1)\""
else
  bad "No 'Developer ID Application' certificate (required to distribute outside the App Store)"
  other="$(grep -E '"(Apple Development|Mac Developer|Apple Distribution|3rd Party Mac Developer)' <<<"$identities" || true)"
  [[ -n "$other" ]] && info "Found only: $(sed 's/^ *[0-9]*) [0-9A-F]* //' <<<"$other" | tr '\n' ' ')" \
    && info "These cannot sign apps for distribution; Gatekeeper will reject them."
  info "Create one at https://developer.apple.com/account/resources/certificates (Account Holder role,"
  info "paid Apple Developer Program), or in Xcode > Settings > Accounts > Manage Certificates."
fi

echo "Notarization credentials"
profile="${NOTARY_KEYCHAIN_PROFILE:-immich-notary}"
if xcrun notarytool history --keychain-profile "$profile" >/dev/null 2>&1; then
  ok "keychain profile '$profile' works"
else
  bad "no working notarytool keychain profile '$profile'"
  info "xcrun notarytool store-credentials $profile --apple-id <id> --team-id <TEAMID>"
  info "(uses an app-specific password from https://account.apple.com)"
fi

exit $status
