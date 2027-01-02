# Plugin Host v2: `board/plugins/`

Everything about Board plugins lives in one package and is loaded lazily.

| Module | What it does |
| --- | --- |
| `board/plugins/__init__.py` | A lazy facade. `import board.plugins` imports nothing else. Host names resolve on first access, and writes or patches go through to the live host. |
| `board/plugins/host.py` | The plugin contract, the thread-safe `PluginRegistry`, discovery, install and lifecycle. It was `board/plugins.py`. |
| `board/plugins/registry.py` | `LazyPlugin`: a registry entry that holds a static manifest. It imports the plugin once, on first use, and stays thread-safe. |
| `board/plugins/event_bus.py` | Typed, non-blocking pub/sub with bounded per-subscriber queues and backpressure. The host publishes `plugin.*` lifecycle events here. |
| `board/plugins/routes.py` | Declarative HTTP routes. It serves `/api/plugins*` and plugin-declared `/api/plugin/<id>/*` routes. |
| `board/plugins/cli.py` | A dynamic CLI built from `describe()` specs. Run it with `scripts/board_cli.py` or `board ops`. |
| `board/plugins/cogit.py` | The `cogit.plugins` ingress bridge. It was `board/cogit_plugins.py`. |
| `board/plugins/builtin/` | The built-in plugins and their static manifests and specs. It was `board/plugins_builtin/`. |

These compatibility shims stay in place: `board.cogit_plugins`, `board.plugins_builtin` and
`board.plugins_builtin.<module>`. Each one is the same module object as the module's new home.

## When a plugin is loaded

- At startup, Board imports only `board.plugins` and `board.plugins.routes`. It imports no host and no plugin.
- Registering the built-ins reads their manifests and imports none of their modules.
- The first start (when the plugin is enabled), view, action, webhook, route or CLI run imports that one plugin.
  A disabled plugin that nobody looks at is never imported.

## Plugin routes

A plugin can declare `routes()` and return specs: `{"method", "path", "handler", "page_only", "summary"}`.
Board mounts them under `/api/plugin/<id>/` the first time a request reaches that namespace.
These routes answer only while the plugin is enabled.
Core `/api/*` paths cannot be shadowed. `GET /api/plugins/routes` lists every mounted route.

## Dynamic CLI

```sh
uv run python -I scripts/board_cli.py --help                   # list providers (nothing is loaded)
uv run python -I scripts/board_cli.py storage-manager --help   # list one provider's operations, from its spec
uv run python -I scripts/board_cli.py --json board plugins     # JSON output, for the Supervisor
uv run python -I scripts/board_cli.py describe                 # the whole catalogue as JSON
```

To add CLI commands to a plugin, give it a `describe()` method that returns
`{"name", "summary", "operations": [{"name", "summary", "readOnly", "params": [{"name", "type", "required", "default", "choices", "help"}]}]}`.
Each operation runs as the plugin action of the same name.
