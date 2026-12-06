# Django ORM LSP — OpenIDEA plugin

A small WASM plugin that wires [`django-orm-lsp`](../README.md) into OpenIDEA projects.

The plugin **cannot register a language server** (the plugin API has no such capability), so it does the setup and control instead:

- **Django: Configure ORM LSP** — detects `manage.py` and the interpreter in `.venv` / `venv` / `env` / `.env`, then merges `[languageServers.django-orm-lsp]` into the project's `.openidea/settings.toml` (the previous file is backed up as `settings.toml.bak`). Zero configuration: it prefers the `django-orm-lsp` executable installed by pip inside the venv, otherwise it uses `python -m django_orm_lsp`.
- **Django: Refresh ORM index** — asks the running LSP to rebuild its index via the custom method `django-orm-lsp/refresh` (with a clear warning when the server is not running; it never fails silently).
- **Django: Show ORM LSP status** — project, interpreter, configuration and index stats.
- A `Django ORM` status-bar item; clicking it shows the status.

## Build

```bash
cd openidea-django-orm
rustup target add wasm32-wasip2
./build.sh            # -> dist/plugin.wasm
./link.sh             # register in $OPENIDEA_PLUGINS_DIR/links.json
```

Then in OpenIDEA: **Settings › Plugins › Reload**. On first load it asks for:

| Capability | Why |
|---|---|
| `project.read` | read `manage.py`, `settings.toml`, probe the venv |
| `project.write` | write `.openidea/settings.toml` and its `.bak` |
| `lsp:django-orm-lsp` | call `django-orm-lsp/status` / `django-orm-lsp/refresh` (trusted projects only) |

## Usage

1. Install the server into the project interpreter: `pip install django-orm-lsp` (or `pip install git+https://github.com/DUO-1080/django-orm-lsp`).
2. Open a Django project and run **Django: Configure ORM LSP**.
3. Reload the plugin or reopen the project; opening a Python file now gives relation completions.
4. Saving `models.py` rebuilds the index automatically; **Django: Refresh ORM index** forces it.

Generated configuration example:

```toml
[languageServers.django-orm-lsp]
enabled = true
languages = ["python"]
command = "/path/to/project/.venv/bin/python"
args = ["-m", "django_orm_lsp", "--stdio"]
rootMarkers = ["manage.py"]
features = ["completion", "hover", "definition"]
# Source-checkout development mode (no pip install needed): set command to the
# interpreter and uncomment:
# env = { PYTHONPATH = "/absolute/path/to/this-repo" }
```

## Development

```bash
cargo test            # logic tests against the SDK's MockHost
./build.sh
```

- `vendor/openidea-plugin/` is the upstream OpenIDEA plugin SDK (Apache-2.0, see its `LICENSE`), vendored for offline builds.
- After changing plugin logic, `./build.sh` and Reload in the IDE (linked plugins are read from this folder).

## Publishing (community marketplace)

See upstream [l0ng-ai/openidea-plugins](https://github.com/l0ng-ai/openidea-plugins): `keygen` → attach the `.oiplugin` to a release of this repository → PR `publishers/<id>.toml` and `plugins/<id>.<name>.toml`.

Use **`./pack.sh`** for release builds: it compiles inside a temp directory with a temp `CARGO_HOME`, so `dist/plugin.wasm` never embeds build-machine paths (e.g. `/home/...`), and it verifies that itself. `--key <keyfile> --publisher <id>` also signs the `.oiplugin` package and prints its SHA-256.

## Known limitations

- The plugin cannot start or register the LSP; it writes configuration and tells you to reload.
- The `lsp:` capability requires a trusted project.
- Writing settings is a text-level merge: only the `[languageServers.django-orm-lsp]` table is replaced, everything else is preserved verbatim.
