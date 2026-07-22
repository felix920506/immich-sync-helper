# Immich Sync Helper

Lightweight Python helper for watching local folders and uploading new or changed
media files to an Immich server.

The project has a shared sync core with two front ends:

- `immich-sync-helper watch` for headless operation.
- `immich-sync-helper gui` for the optional PySide6 desktop UI. The GUI opens a
  separate authentication dialog on startup when credentials are missing or fail
  validation. The GUI can also move matching remote Immich assets for watched
  local files to server-side trash without touching local files.

The first target is macOS. The service integration is isolated behind a
LaunchAgent manager so other platforms can be added without changing the sync
engine.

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

For headless macOS startup:

```sh
immich-sync-helper service install
```
