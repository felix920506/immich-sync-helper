# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for Immich Sync Helper.
#
# Produces one folder containing two executables that share a runtime:
#   * "Immich Sync Helper"  - windowed GUI app (CLI too when given arguments)
#   * "immich-sync-helper"  - console CLI, used by the macOS LaunchAgent and
#                              for terminal use on Windows
# On macOS the folder is wrapped in "Immich Sync Helper.app".
#
# Signing is controlled by environment variables (macOS only):
#   MACOS_CODESIGN_IDENTITY  e.g. "Developer ID Application: Name (TEAMID)".
#                            Unset -> ad-hoc signature (runs locally only).
#   MACOS_ENTITLEMENTS       path to entitlements plist (defaults to ours).
#   APP_VERSION              version string for Info.plist and the update check.
#   GITHUB_REPOSITORY        owner/name the app checks for new releases.
#
# Build: uv run --extra gui --group package pyinstaller packaging/immich-sync-helper.spec

import json
import os
import sys
import tempfile
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).parent
APP_NAME = "Immich Sync Helper"
CLI_NAME = "immich-sync-helper"
BUNDLE_ID = "io.github.felix920506.immich-sync-helper"
VERSION = os.environ.get("APP_VERSION", "0.1.0")

codesign_identity = os.environ.get("MACOS_CODESIGN_IDENTITY") or None
entitlements = os.environ.get("MACOS_ENTITLEMENTS") or str(ROOT / "packaging/macos/entitlements.plist")
if sys.platform != "darwin":
    codesign_identity = None
    entitlements = None

# Baked into the app so it knows its own version and where its updates come
# from (see immich_sync_helper/version.py).
build_info = Path(tempfile.mkdtemp()) / "build_info.json"
build_info.write_text(
    json.dumps(
        {
            "version": VERSION,
            "repository": os.environ.get("GITHUB_REPOSITORY", "felix920506/immich-sync-helper"),
        }
    ),
    encoding="utf-8",
)

hiddenimports = [
    *collect_submodules("keyring.backends"),
    *collect_submodules("watchdog.observers"),
    *collect_submodules("immich_sync_helper"),
]

a = Analysis(
    [str(ROOT / "packaging/entry.py"), str(ROOT / "packaging/cli_entry.py")],
    pathex=[str(ROOT / "src")],
    hiddenimports=hiddenimports,
    datas=[(str(build_info), "immich_sync_helper")],
    excludes=["tkinter", "PySide6.Qt3DCore", "PySide6.QtWebEngineCore", "PySide6.QtQml", "PySide6.QtQuick"],
    noarchive=False,
)
pyz = PYZ(a.pure)

# Analysis gathers both scripts; split them so each EXE runs one.
gui_script = [s for s in a.scripts if s[0] != "cli_entry"]
cli_script = [s for s in a.scripts if s[0] != "entry"]

gui_exe = EXE(
    pyz,
    gui_script,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    console=False,
    argv_emulation=False,
    codesign_identity=codesign_identity,
    entitlements_file=entitlements,
)
cli_exe = EXE(
    pyz,
    cli_script,
    [],
    exclude_binaries=True,
    name=CLI_NAME,
    console=True,
    codesign_identity=codesign_identity,
    entitlements_file=entitlements,
)
coll = COLLECT(gui_exe, cli_exe, a.binaries, a.datas, name=APP_NAME)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name=f"{APP_NAME}.app",
        bundle_identifier=BUNDLE_ID,
        version=VERSION,
        info_plist={
            "CFBundleName": APP_NAME,
            "CFBundleDisplayName": APP_NAME,
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "LSMinimumSystemVersion": "12.0",
            "NSHighResolutionCapable": True,
            # Watched folders commonly live in these locations.
            "NSDesktopFolderUsageDescription": "Immich Sync Helper uploads media from folders you choose to watch.",
            "NSDocumentsFolderUsageDescription": "Immich Sync Helper uploads media from folders you choose to watch.",
            "NSDownloadsFolderUsageDescription": "Immich Sync Helper uploads media from folders you choose to watch.",
            "NSRemovableVolumesUsageDescription": "Immich Sync Helper uploads media from folders you choose to watch.",
        },
    )
