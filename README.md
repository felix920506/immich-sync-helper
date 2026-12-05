# Immich Sync Helper

Lightweight Python helper for watching local folders and uploading new or changed
media files to an Immich server.

The project has a shared sync core with two front ends:

- `immich-sync-helper watch` for headless operation.
- `immich-sync-helper gui` for the optional PySide6 desktop UI. The GUI opens a
  separate authentication dialog on startup when credentials are missing or fail
  validation. The GUI can also move matching remote Immich assets for watched
  local files to server-side trash without touching local files.

It runs on macOS, Windows and Linux, and can start syncing automatically when
you log in (see [Start at Login](#start-at-login)).

Uploads prefer image metadata timestamps from JPEG EXIF or PNG text metadata.
If an image timestamp has no timezone offset, it is interpreted in the local
system timezone before being sent to Immich.

## Development

The project requires Python 3.11 or newer and uses `uv` for local dependency
management. Install the runtime dependencies from the repository root:

```sh
uv venv
uv pip install -e .
```

The editable install reads `pyproject.toml` and installs the runtime
dependencies needed by the CLI. To run the optional PySide6 desktop UI, install
the `gui` extra instead:

```sh
uv pip install -e ".[gui]"
```

Run the test suite with:

```sh
uv run python -m unittest
```

## Run Without Installing

If you already have `uv`, run the helper through `uvx` in an ephemeral
environment. This resolves the project and its dependencies into uv's cache for
the command invocation, but it does not install `immich-sync-helper` into your
shell or active Python environment.

From a local checkout:

```sh
uvx --from . immich-sync-helper --help
uvx --from . immich-sync-helper init --watch-path ~/Pictures/Import
uvx --from . immich-sync-helper login --url http://localhost:2283 --api-key "$IMMICH_API_KEY"
uvx --from . immich-sync-helper watch
```

Without cloning the repo first:

```sh
uvx --from git+https://github.com/felix920506/immich-sync-helper.git immich-sync-helper --help
```

To run the optional GUI from a local checkout, include the `gui` extra:

```sh
uvx --from ".[gui]" immich-sync-helper gui
```

## Basic Usage

```sh
immich-sync-helper init --watch-path ~/Pictures/Import
immich-sync-helper login --url http://localhost:2283 --api-key "$IMMICH_API_KEY"
immich-sync-helper watch
```

Server URLs may be entered with or without a scheme. A URL like
`immich.example.com` is treated as `http://immich.example.com`. During setup,
`init --server-url` and `login --url` probe `/api/server/version`, follow
redirects, and save the final reached `/api` URL. Normal sync runs use the saved
URL directly and do not follow redirects.

If you do not have an API key configured, store account credentials instead:

```sh
immich-sync-helper login --url http://localhost:2283 --email you@example.com
```

The password is stored through the system keyring and the direct API backend
uses Immich `/auth/login` to obtain a bearer token at runtime.

## Start at Login

To sync in the background whenever you log in, without keeping the GUI open:

```sh
immich-sync-helper service install     # register and start now
immich-sync-helper service status      # installed? running?
immich-sync-helper service stop        # stop until started again or the next login
immich-sync-helper service start       # start now (also works when not installed)
immich-sync-helper service restart     # e.g. so changed settings take effect
immich-sync-helper service uninstall   # stop and remove
immich-sync-helper service print       # show what would be installed
```

In the GUI, **Settings → Background sync** shows whether it is running and
has the same controls: a **Start at login** switch and **Start**, **Stop** and
**Restart** buttons. While the window itself is syncing, **Continue in
Background** hands the work over to a background sync, and so does closing the
window with uploads still queued, if you choose to. **Run in Background** on
the Overview page starts one without installing anything. Configure a server and at
least one watch folder first; `service install` refuses to register a
background job that would immediately fail. Each platform uses a per-user
mechanism that needs no administrator rights:

| platform | mechanism | restarts if it exits |
| --- | --- | --- |
| macOS | LaunchAgent `~/Library/LaunchAgents/com.immich-sync-helper.agent.plist` | yes |
| Linux | systemd user unit `~/.config/systemd/user/immich-sync-helper.service` | on failure |
| Windows | `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\ImmichSyncHelper` | no |

The job starts at login rather than at boot, because the Immich credentials
live in your login keyring, which is only unlocked inside your session. On
Linux, `loginctl enable-linger $USER` starts user services at boot instead;
credentials then need to come from `IMMICH_SYNC_API_KEY` in the unit's
environment.

### Tray Icon

`service install` (and the GUI's **Start at login**) also puts an icon in the
macOS menu bar or the Windows / Linux system tray, which starts at every login
alongside the background sync. Run it by hand with `immich-sync-helper tray`,
or manage it from the GUI under **Settings → Menu bar icon** (**Tray icon** on
Windows and Linux): show or quit it now, and choose whether it starts at login.
The icon shows what the background sync is doing: blue while uploading, green
when up to date, orange when paused, red when uploads failed, and an outline
when the sync isn't running. Its menu has:

- the current status, e.g. "Uploading 2 of 14" and "3 uploads failed"
- **Pause Syncing / Resume Syncing**; uploads already in progress finish first
- **Start Background Sync**, when it isn't running
- **Retry Failed Uploads**
- **Open Immich Sync Helper…** (the main window) and **Open Immich in Browser**
- **Show Log**
- **Sync in Background at Login** and **Show This Icon at Login** switches
- **Quit Tray Icon**, which hides the icon; the sync itself keeps running

It also shows a notification when uploads fail or the background sync stops
unexpectedly. On Windows and Linux, clicking the icon opens the main window.
There is only ever one main window per configuration: opening it again, from
the tray or by launching the app a second time, brings the existing window to
the front (restoring it if minimized) instead of opening another.
Pass `--no-tray` to `service install` to skip the icon. On GNOME, tray icons
need the *AppIndicator and KStatusNotifierItem Support* extension.

Only one process syncs at a time: the background job, `watch`, `scan` and the
GUI share a lock, and a second one exits with "another Immich Sync Helper
process is already syncing". While the background job runs, the GUI shows its
progress instead of starting its own sync. Edits made in the GUI take effect
the next time the job starts; toggling **Start at login** off and on restarts
it right away. On Windows, uninstalling removes the startup entry but leaves an
already-running helper going until you sign out.

## Large Files

Immich has no resumable upload API: a file is one `POST /api/assets` request, so
a dropped connection means starting over from byte zero. Multi-GB screen
recordings can take hours at typical upstream bandwidth, which is long enough
that a network blip is close to guaranteed. Two settings govern how the helper
copes.

**Retries.** `upload_retries` (default `4`) is how many times a single upload is
re-sent after a transport failure — a reset connection, a timeout, a server that
disconnects mid-body. These retries happen inside one queue attempt, so a
transfer survives blips without burning the queue's own attempt budget. Each
upload logs its duration and throughput, and an aborted one logs how far it got.

**Settling.** A file is never hashed or uploaded while something may still be
writing to it. Before either, the helper requires the file to have been
untouched for a quiet period, and — for recently touched files — confirms via
`lsof` that no other process holds it open for writing.

The quiet period scales with size, because a recorder writes to a large file for
as long as the recording lasts:

```
quiet = min(settle_max_seconds, settle_seconds + settle_seconds_per_gb × size_in_GiB)
```

| setting | default | meaning |
| --- | --- | --- |
| `settle_seconds` | `10` | baseline quiet period for any file |
| `settle_seconds_per_gb` | `30` | extra quiet period per GiB |
| `settle_max_seconds` | `900` | cap on the quiet period |
| `verify_file_closed` | `true` | also check `lsof` for other writers |
| `upload_retries` | `4` | transport retries per upload |

With the defaults a screenshot waits ~10s, an 8 GB recording ~4 minutes, and
anything from 30 GB up waits the 15-minute cap. A file that is not ready yet is
put back in the queue without spending an attempt. If a file changes between
being hashed and being uploaded, it is re-hashed rather than uploaded with a
checksum that no longer matches its contents.

**Retry Failed.** A file that fails five queue attempts is never offered again,
which a long upload can reach on transport failures alone. The GUI's *Retry
Failed* button requeues every failed item and clears its attempt count and
backoff; it is enabled only when something has failed, and works while a sync is
running.

## Desktop App Builds

Prebuilt macOS (`.dmg`), Windows (`.zip`) and Linux (`.tar.gz`) apps are
attached to [GitHub releases](https://github.com/felix920506/immich-sync-helper/releases).
To build them yourself, or to set up macOS signing, see
[`packaging/README.md`](packaging/README.md).

### Opening the macOS app

The macOS app is not signed with an Apple Developer ID, so the first time you
open it macOS says it "cannot be opened because Apple cannot check it for
malicious software" or that it "is damaged and can't be opened". It isn't
damaged: macOS marks every downloaded file with a quarantine flag, and
Gatekeeper refuses unsigned apps that carry it.

1. Open the `.dmg` and drag **Immich Sync Helper** into **Applications**.
2. Remove the quarantine flag in Terminal:

   ```sh
   xattr -dr com.apple.quarantine "/Applications/Immich Sync Helper.app"
   ```

   `-d` deletes the `com.apple.quarantine` attribute and `-r` applies it to
   every file inside the app bundle. Check it worked with
   `xattr -lr "/Applications/Immich Sync Helper.app" | grep quarantine`, which
   should print nothing.
3. Open the app normally.

Without Terminal: try to open the app once, then go to **System Settings →
Privacy & Security**, scroll to *Security*, click **Open Anyway** next to the
message about Immich Sync Helper, and confirm with your password. (On macOS 14
and earlier, right-clicking the app and choosing **Open** also works.)

You only need to do this once per downloaded version. Only remove the
quarantine flag from apps you downloaded from this repository's releases.
Updates installed from inside the app (below) don't need this step again.

### Updates

The app checks this repository's [latest GitHub release](https://github.com/felix920506/immich-sync-helper/releases/latest)
and can install it itself:

- **Main window**: the *Updates* row shows your version. **Check for Updates**
  asks GitHub now; with *Check automatically* on (the default) the window also
  checks each time it opens, and the button turns into **Update to x.y…**
  when there is one.
- **Tray icon**: **Check for Updates…** in the menu. It also checks a minute
  after it starts and then once a day, and shows a notification when a new
  version appears.
- **Terminal**: `immich-sync-helper update` (`--check` only reports,
  `--yes` installs without asking).

Installing downloads the release file for your system, checks it against the
SHA-256 checksum GitHub publishes for it, and makes sure the new version
starts. The new copy then waits for the app to quit, stops the background sync
and tray icon, replaces the installed app in place (same folder, so start-at-login
entries keep working), and starts again whatever was running. If replacing
fails, the old version is put back. Each step is logged to `update.log` in the
log folder.

Self-update needs permission to replace the app's folder: on macOS the app must
be in a folder you can write to (such as Applications, not the disk image), and
on Linux and Windows the unpacked folder must be yours. Otherwise the update
dialog links to the release page to download it by hand. A copy run from
source (`uv run …`) only reports new releases; update it with `git pull`.

To turn off automatic checks, untick *Check automatically* or set
`check_for_updates = false` in `config.toml`.
