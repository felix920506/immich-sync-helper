# Packaging

Desktop builds are made with [PyInstaller](https://pyinstaller.org) from
`immich-sync-helper.spec`. Each build contains two executables sharing one
runtime:

| executable | purpose |
| --- | --- |
| `Immich Sync Helper` | windowed app; opens the GUI, or acts as the CLI when given arguments |
| `immich-sync-helper` | console CLI; used by the macOS LaunchAgent and for terminal use |

| platform | build script | output |
| --- | --- | --- |
| macOS | `packaging/macos/build.sh` | `dist/Immich-Sync-Helper-<ver>-macos-<arch>.dmg` |
| Linux | `packaging/linux/build.sh` | `dist/Immich-Sync-Helper-<ver>-linux-<arch>.tar.gz` |
| Windows | `packaging/windows/build.ps1` | `dist/Immich-Sync-Helper-<ver>-windows-x64.zip` |

PyInstaller does not cross-compile, so each platform has to be built on that
platform. `.github/workflows/package.yml` does this on every push to `main` and
on pull requests (artifacts are attached to the workflow run), and publishes a
GitHub release when a `v*` tag is pushed:

```sh
git tag v0.2.0 && git push origin v0.2.0
```

## macOS signing and notarization

Unsigned (ad-hoc signed) builds work, but Gatekeeper blocks them on other Macs
until the user clears the quarantine attribute
(`xattr -dr com.apple.quarantine "/Applications/Immich Sync Helper.app"`) or
clicks *Open Anyway* in System Settings → Privacy & Security; see
["Opening the macOS app"](../README.md#opening-the-macos-app). A build that
opens normally needs two things:

1. A **Developer ID Application** certificate. This requires a paid Apple
   Developer Program membership, and only the team's Account Holder can create
   one. Make it in Xcode → Settings → Accounts → Manage Certificates → `+`, or at
   <https://developer.apple.com/account/resources/certificates>. An *Apple
   Development* certificate does **not** work; it is only for running on your
   own registered devices.
2. **Notarization credentials** for `notarytool`.

Run `packaging/macos/check-signing.sh` to see what this Mac has.

### Local signed build

```sh
# once: store notary credentials (app-specific password from account.apple.com)
xcrun notarytool store-credentials immich-notary --apple-id you@example.com --team-id TEAMID

export MACOS_CODESIGN_IDENTITY="Developer ID Application: Your Name (TEAMID)"
export NOTARY_KEYCHAIN_PROFILE=immich-notary
packaging/macos/build.sh
```

### Signed builds on GitHub Actions

Add these repository secrets (Settings → Secrets and variables → Actions). If
the certificate secrets are missing the workflow builds an ad-hoc signed app;
if only the notarization secrets are missing it signs without notarizing.

| secret | value |
| --- | --- |
| `MACOS_CERTIFICATE_P12` | Developer ID cert + private key exported from Keychain Access as `.p12`, then `base64 -i cert.p12 \| pbcopy` |
| `MACOS_CERTIFICATE_PASSWORD` | the password you set when exporting the `.p12` |
| `MACOS_CODESIGN_IDENTITY` | `Developer ID Application: Your Name (TEAMID)` |
| `APPLE_API_KEY_P8` | contents of an App Store Connect API key `AuthKey_XXXX.p8` (Users and Access → Integrations → Team Keys, "Developer" role) |
| `APPLE_API_KEY_ID` | that key's ID |
| `APPLE_API_ISSUER_ID` | the issuer ID shown above the key list |

Using `gh`:

```sh
gh secret set MACOS_CERTIFICATE_P12 < <(base64 -i cert.p12)
gh secret set MACOS_CERTIFICATE_PASSWORD
gh secret set MACOS_CODESIGN_IDENTITY --body "Developer ID Application: Your Name (TEAMID)"
gh secret set APPLE_API_KEY_P8 < AuthKey_XXXX.p8
gh secret set APPLE_API_KEY_ID --body XXXX
gh secret set APPLE_API_ISSUER_ID --body 00000000-0000-0000-0000-000000000000
```

Entitlements for the hardened runtime are in `macos/entitlements.plist`.

## Windows and Linux

Windows builds are unsigned, so SmartScreen warns on first launch; signing
needs a code-signing certificate and a `signtool` step in `windows/build.ps1`.
Linux builds are a self-contained folder; extract the tarball and run
`Immich Sync Helper` inside it. They are built on Ubuntu 22.04 so they run on
distributions with glibc 2.35 or newer.
