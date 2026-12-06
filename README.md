# django-orm-lsp

A domain-specific language server for **Django ORM dynamic relations**: reverse-relation completions, step-by-step `__` lookup paths, hover info and go-to-definition.

General-purpose Python language servers (Pyright and friends) cannot see relations that are declared across models — the default `<model>_set` accessors, explicit `related_name` / `related_query_name`, the reverse side of `OneToOneField`, `ManyToManyField` back-references, or the hop-by-hop resolution of `filter(a__b__c)`. This server fills exactly that gap and runs alongside your existing Python LSP without interference.

- **Dot completion** `author.`: reverse accessors (default `_set` / `related_name`), forward fields, `pk`, model methods
- **`__` path completion** `filter(author__name__<cursor>)`: next-hop fields and lookup operators (`exact`, `icontains`, `year`, `isnull`, …) resolved along the relation graph
- **Hover**: relation direction, source model and field, `related_query_name`, definition location
- **Go to definition**: jumps to the field that declares the relation
- **Live refresh**: rebuilds the index when `models.py` (or a `models/` package) is saved

**Zero third-party dependencies** — the LSP framing protocol is implemented with the Python standard library only. Model metadata comes from **static AST parsing**: it never runs `django.setup()` and never touches the database, so Django does not even have to be importable by the interpreter running the server.

## Install

```bash
pip install django-orm-lsp          # from PyPI
# or straight from this repository:
pip install git+https://github.com/DUO-1080/django-orm-lsp
```

Requires Python >= 3.8. After installation the project venv has a `django-orm-lsp` executable and `python -m django_orm_lsp` works.

## Editor integration

### OpenIDEA (recommended)

Install the `zenon.django-orm-lsp` plugin (community marketplace; source in `openidea-django-orm/`) and run the **Django: Configure ORM LSP** command — it detects `manage.py` and the project venv and writes the configuration for you. Manual setup:

```toml
# <project>/.openidea/settings.toml
[languageServers.django-orm-lsp]
enabled = true
languages = ["python"]
command = "venv/bin/django-orm-lsp"   # or "venv/bin/python"
args = ["--stdio"]                    # with python: ["-m", "django_orm_lsp", "--stdio"]
rootMarkers = ["manage.py"]
features = ["completion", "hover", "definition"]
```

### Other editors (Neovim / VS Code / Emacs)

Any stdio-LSP client works:

```bash
django-orm-lsp --stdio --root /path/to/django/project
```

Neovim example:

```lua
vim.lsp.start({
  name = 'django-orm-lsp',
  cmd = { 'django-orm-lsp', '--stdio' },
  root_dir = vim.fs.root(0, { 'manage.py' }),
})
```

## How it works

```
django_orm_lsp/
├── __main__.py   # entry point: python -m django_orm_lsp [--stdio] [--root PATH]
├── server.py     # stdio LSP: framing protocol, completion / hover / definition dispatch
├── collector.py  # static AST scan: models / fields / reverse relations / properties / methods
├── graph.py      # relation graph: ModelNode, FieldDef, ReverseRel, __ stepping, lookup operators
└── infer.py      # expression -> model inference: assignments / annotations / self / call chains
```

On startup the server scans every `models.py` in the project and builds a model relation graph. It answers ORM-relation queries only — no diagnostics, formatting or other general features — so it coexists cleanly with basedpyright / pyright / ruff.

## Tests

```bash
python3 tests/test_graph.py   # relation-graph unit tests (synthetic fixture project)
python3 tests/e2e_lsp.py      # end-to-end assertions against a real server process
```

## Known limitations

- **Static analysis**: dynamic model construction is only recognized where it is declared directly — fields inherited from `abstract=True` bases are not merged into children; multi-table inheritance (`parent_link`), `swappable` / `AUTH_USER_MODEL` are not resolved.
- **Conservative inference**: only common patterns are recognized (local assignments / `for` targets, parameter annotations, `self`, `X.objects.<chain>()`, model-method returns). When unsure, it stays silent.
- Reverse accessors are resolved on the declaring side only; `related_name='+'` disables the reverse accessor per Django semantics.
- The index is rebuilt in full on save (140+ models in ~0.15 s); no per-file incremental updates.

## License

MIT. `openidea-django-orm/vendor/openidea-plugin` bundles the [OpenIDEA](https://github.com/l0ng-ai/openidea) plugin SDK (Apache-2.0).
