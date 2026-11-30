# Build the Windows app and package it as a zip.
# Output: dist\Immich-Sync-Helper-<version>-windows-x64.zip
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..\..")

$AppName = "Immich Sync Helper"
$Version = $env:APP_VERSION
if (-not $Version) {
    $Version = (Select-String -Path pyproject.toml -Pattern '^version = "(.*)"').Matches[0].Groups[1].Value
}
$env:APP_VERSION = $Version
$Out = "Immich-Sync-Helper-$Version-windows-x64"

Remove-Item -Recurse -Force build, dist -ErrorAction SilentlyContinue
uv run --extra gui --group package pyinstaller --noconfirm --clean packaging/immich-sync-helper.spec
if ($LASTEXITCODE -ne 0) { throw "pyinstaller failed" }

& "dist\$AppName\immich-sync-helper.exe" --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw "smoke test failed" }

Rename-Item "dist\$AppName" $Out
Compress-Archive -Path "dist\$Out" -DestinationPath "dist\$Out.zip"
Write-Host "Done: dist\$Out.zip"
