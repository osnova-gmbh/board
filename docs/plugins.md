# Board Plugins

Board ships with a lightweight, toggle-on background plugin host (`board/plugins.py`). Plugins register zero background work until explicitly enabled by the operator, persist settings in `board-settings.json`, store private runtime state in `<DATA>/plugins/<plugin-id>/data.json`, and run inside Board's fail-closed authority boundary.

Board supports **two standard plugin formats** out of the box — with **zero `.pth` hacks** and **zero `sys.path` mutation**.

---

## Supported Standard Formats

### 1. Drop-in Directory or `.zip` Archive (`<DATA>/plugins/<plugin-id>/plugin.json`)

The quickest way to author, share, or install a plugin is a directory (or `.zip` archive) containing a validated `plugin.json` manifest and one or more Python modules:

```text
<DATA>/plugins/<plugin-id>/
  plugin.json          # Required: validated plugin manifest
  plugin.py            # Required: entry module referenced by manifest "entry"
  helpers.py           # Optional: sibling modules imported via relative imports
  data.json            # Managed by Board: per-plugin persistent runtime state
```

How Board loads drop-in plugins safely:
- Valid `<DATA>/plugins/<plugin-id>/plugin.json` directories are **auto-discovered** on startup and on `POST /api/plugins/reload` without any hidden opt-in flag.
- Every drop-in plugin is loaded via `importlib.util.spec_from_file_location` into an isolated synthetic package namespace — **never** by mutating `sys.path` or writing `.pth` files.
- Strict path-containment checks reject path traversal (`..`), absolute/drive paths, backslashes, and symbolic links or Windows junctions on the plugins root, plugin folder, `plugin.json`, or entry module path.
- The directory name MUST match `plugin.json`'s `id`.
- A `.zip` archive may place `plugin.json` either at the archive root or inside a single top-level directory. Archive extraction rejects zip-slip entries, symlinks/special files, and oversized archives before writing to `<DATA>/plugins/<id>/`.
- Every discovered or newly installed plugin starts **disabled by default** (`default_enabled=False`) until the operator explicitly turns it on.

#### `plugin.json` Manifest Schema

Validated strictly by `board.plugins.validate_manifest(manifest_dict)`:

| Field | Required | Type | Validation / Notes |
| --- | --- | --- | --- |
| `id` | Yes | `string` | Lowercase slug matching `^[a-z0-9][a-z0-9_-]{0,63}$`; cannot be a reserved name (`discover_local_dir`, `ext`) or collide with built-in plugins (`storage-manager`). Must match directory name on disk. |
| `name` | Yes | `string` | Non-empty display name (`<= 120` chars). |
| `version` | Yes | `string` | Strict semantic version (e.g. `1.0.0`, `0.2.0-beta.1`). |
| `description` | Yes | `string` | Non-empty human summary (`<= 500` chars). |
| `entry` | Yes (drop-in) | `string` | Safe relative POSIX path + public Python symbol: `"<relative/path.py>:<symbol>"` (e.g. `"plugin.py:create_plugin"` or `"plugin.py:MyPlugin"`). Must end in `.py`; no leading `/`, no `..`, no `\`, no symlinks. |
| `min_board_version` | No | `string` | Minimum compatible Board semver (e.g. `"0.1.0"`). Rejected if older Board runs it. |
| `tick_interval_s` | No | `number` | Default periodic tick interval in seconds (`>= 1.0`, default `60.0`). |
| `capabilities` | No | `string[]` | Capability tags matching `^[a-z0-9][a-z0-9_.:-]{0,63}$` (e.g. `["cards", "events"]`). |
| `permissions` | No | `string[]` | Declared permission tags matching `^[a-z0-9][a-z0-9_.:-]{0,63}$` (e.g. `["events", "data"]`). |
| `settings_schema` | No | `object` | Optional JSON Schema object describing plugin settings under `board-settings.json -> plugins.<id>`. |

> Note: Setting `default_enabled` inside `plugin.json` or a Python `PluginManifest` has no effect for external plugins — Board always enforces `default_enabled=False` on discovered and installed plugins.

---

### 2. Installable Python Package / Wheel (`[project.entry-points."board.plugins"]`)

For versioned libraries distributed as Python packages or wheels, declare an entry point in the `"board.plugins"` group in `pyproject.toml`:

```toml
[project]
name = "board-plugin-heartbeat"
version = "0.1.0"
requires-python = ">=3.11"

[project.entry-points."board.plugins"]
heartbeat = "board_plugin_heartbeat:create_plugin"
```

Install the package into the same Python environment as Board:

```bash
uv pip install ./board-plugin-heartbeat
# or
pip install board-plugin-heartbeat
```

Board automatically discovers all packages registered under `importlib.metadata.entry_points(group="board.plugins")`.

Optional bundled `plugin.json`:
- If the entry point's package includes a sibling `plugin.json` beside the module file, Board validates it with `validate_manifest(..., require_entry=False)`, checks `min_board_version`, and merges metadata (`name`, `version`, `description`, `capabilities`, `permissions`, `settings_schema`) onto the plugin manifest while keeping `source="entry-point"` and `default_enabled=False`.

---

## Quickstart from Template

`plugins/template/` is a ready-to-install standard plugin (`plugin.json`, `plugin.py`, `README.md`, `tests/test_plugin.py`) with a `ping`/`status` action, persisted state and a scoped event. Scaffold your own copy:

```bash
board plugin init my-plugin [--dir <parent-dir>] [--name "My Plugin"] [--description "What it does."] [--force]
board plugin install ./my-plugin
board plugin enable my-plugin
python -m pytest my-plugin/tests
```

`init` creates `<parent-dir>/<plugin-id>/` (default: the current directory) with the id, class name, display name and description filled in; it works from a checkout and from an installed wheel (the template ships as package data). It rejects invalid, reserved and built-in ids (such as `storage-manager`), UNC and symlinked paths, and an existing non-empty target unless `--force` is given. The result installs with zero edits.

---

## Minimal Working Example

Create a directory `my-heartbeat/` with two files:

### `my-heartbeat/plugin.json`

```json
{
  "id": "my-heartbeat",
  "name": "My Heartbeat",
  "version": "1.0.0",
  "description": "Tracks periodic heartbeats and exposes a ping action.",
  "entry": "plugin.py:create_plugin",
  "min_board_version": "0.1.0",
  "tick_interval_s": 30,
  "capabilities": ["cards", "events"],
  "permissions": ["events", "data"],
  "settings_schema": {
    "type": "object",
    "properties": {
      "label": { "type": "string", "default": "ok" }
    }
  }
}
```

### `my-heartbeat/plugin.py`

```python
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from board import plugins


class HeartbeatPlugin(plugins.BasePlugin):
    """Example standard-format Board plugin."""

    def start(self, ctx: plugins.PluginContext) -> None:
        data = ctx.load_data()
        data["starts"] = int(data.get("starts") or 0) + 1
        data["running"] = True
        ctx.save_data(data)

    def stop(self, ctx: plugins.PluginContext) -> None:
        data = ctx.load_data()
        data["stops"] = int(data.get("stops") or 0) + 1
        data["running"] = False
        ctx.save_data(data)

    def tick(self, ctx: plugins.PluginContext, now: float) -> dict[str, Any]:
        data = ctx.load_data()
        ticks = int(data.get("ticks") or 0) + 1
        data["ticks"] = ticks
        data["lastTickAt"] = now
        ctx.save_data(data)
        return {"ticks": ticks}

    def status(self, ctx: plugins.PluginContext) -> dict[str, Any]:
        data = ctx.load_data()
        return {
            "ok": True,
            "starts": int(data.get("starts") or 0),
            "stops": int(data.get("stops") or 0),
            "ticks": int(data.get("ticks") or 0),
        }

    def card(self, ctx: plugins.PluginContext) -> dict[str, Any]:
        st = self.status(ctx)
        return {
            "pluginId": self.manifest.id,
            "title": self.manifest.name,
            "status": "ok",
            "headline": f"Ticks: {st['ticks']}",
            "details": [f"Starts: {st['starts']}"],
            "metrics": st,
            "actions": [{"action": "ping", "label": "Send ping"}],
        }

    def handle_action(
        self,
        ctx: plugins.PluginContext,
        action: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        if action == "ping":
            note = str(params.get("note") or ctx.settings().get("label") or "ok")
            ctx.emit_event("ping", f"Heartbeat ping: {note}", level="soon")
            return {"pong": True, "note": note}
        raise ValueError(f"unknown action: {action}")


def create_plugin() -> HeartbeatPlugin:
    return HeartbeatPlugin()
```

Install and manage it immediately:

```bash
board plugin install ./my-heartbeat
board plugin list
board plugin enable my-heartbeat
```

The entry symbol referenced by `entry` may be:
- A 0-arg factory function (`create_plugin()`) or 1-arg factory (`create_plugin(manifest)`)
- A plugin class (`MyPlugin`, instantiated automatically)
- A pre-built plugin instance (`PLUGIN`)

If the plugin object omits `.manifest`, Board attaches the `PluginManifest` constructed from `plugin.json`. If it defines `.manifest`, its `id` must match `plugin.json`.

---

## Plugin Lifecycle & Context (`PluginContext`)

Every plugin implements the `BoardPlugin` protocol (or subclasses `board.plugins.BasePlugin`):

- **`start(ctx)`**: Called when an operator enables the plugin or when Board starts with the plugin already enabled in `board-settings.json`. Acquire timers, handles, or initial state here — never at import or registration time.
- **`stop(ctx)`**: Called when an operator disables the plugin, on reload/removal, or during Board shutdown/restart. Must be idempotent.
- **`tick(ctx, now)`**: Periodic background hook driven by `orch.WATCHES`, throttled to `tick_interval_s` (overridable via `board-settings.json -> plugins.<id>.tick_interval_s`). Exceptions are isolated to the failing plugin and recorded in `lastError`.
- **`status(ctx)`**: Returns a JSON-serializable status dictionary for `GET /api/plugins`.
- **`card(ctx)`**: Returns an optional summary card dict (`pluginId`, `title`, `status`, `headline`, `details`, `metrics`, `actions`) or `None`.
- **`handle_action(ctx, action, params)`**: Handles explicit operator-initiated actions from `POST /api/plugins/action`. Actions are rejected with `HTTP 409` whenever the plugin is disabled.

`PluginContext` provides:
- `ctx.plugin_id`: Validated plugin slug.
- `ctx.data_dir` / `ctx.data_file`: `<DATA>/plugins/<plugin-id>/data.json`.
- `ctx.load_data()` / `ctx.save_data(data)`: Atomic temp-file JSON persistence (corrupt files fail soft to `{}`).
- `ctx.settings()`: Live view of `board-settings.json -> plugins.<plugin-id>`.
- `ctx.emit_event(kind, text, level="soon")`: Emits a scoped Board event (`plugin:<id>:<kind>`).
- `ctx.log_decision(decision, message, **extra)`: Appends an audit entry to Board's decision log.

---

## Persistence & Environment Controls

- **Enable/disable state**: Stored atomically in `board-settings.json`:
  ```json
  {
    "plugins": {
      "my-heartbeat": {
        "enabled": true,
        "tick_interval_s": 30
      }
    }
  }
  ```
  Enabled plugins automatically start on Board restart and stop cleanly on shutdown.
- **Per-plugin state**: Stored in `<DATA>/plugins/<plugin-id>/data.json`. Reinstalling with `--force` / `force=True` preserves existing `data.json`.
- **`BOARD_PLUGINS` env var**:
  - `BOARD_PLUGINS=0`: Disables background plugin startup and ticking.
  - `BOARD_PLUGINS=1`: Forces background plugin startup and ticking even when `BOARD_DATA` lives inside the system temp folder (useful for isolated end-to-end tests).
  - Unset (default): Enabled on normal data folders; background execution skipped on temp test folders.

---

## CLI Commands

```bash
board plugin list [--json] [--data <DIR>]
board plugin install <PATH_TO_DIR_OR_ZIP> [--force] [--data <DIR>]
board plugin init <PLUGIN_ID> [--dir <DIR>] [--name <NAME>] [--description <TEXT>] [--force]
board plugin remove <PLUGIN_ID> [--data <DIR>]
board plugin enable <PLUGIN_ID> [--data <DIR>]
board plugin disable <PLUGIN_ID> [--data <DIR>]
```

- `board plugin install` validates `plugin.json`, checks archive/path safety, verifies the entry loads, copies into `<DATA>/plugins/<id>/`, refuses overwriting unless `--force` is passed, and leaves the plugin **disabled by default**.
- `board plugin remove` stops, unregisters, and deletes a drop-in plugin under `<DATA>/plugins/<id>/`. Built-in plugins (`storage-manager`) and Python package entry points cannot be removed with this command.
- Existing server flags (`board --port ... --data ... --no-browser --check-assets`) remain unchanged.

---

## HTTP API

All plugin endpoints require Board session authentication. All mutating routes are strictly **Board-page-only** (valid `Host`, `Origin`, session cookie, and non-agent OS peer — never open to agents or relays).

| Method & Path | Purpose | Status Codes |
| --- | --- | --- |
| `GET /api/plugins` | List all plugins, cards, and summary (`?id=<plugin-id>` for one plugin). | `200`, `401`, `404` |
| `POST /api/plugins/install` | Install a drop-in plugin from a local directory or `.zip` path: `{"source": "<path>", "force": false}`. Returns `{ok, id, manifest, plugin, card}`. | `200`, `400` (invalid path/manifest/archive), `403`, `409` (already installed or built-in collision) |
| `POST /api/plugins/toggle` | Enable or disable a plugin: `{"id": "<plugin-id>", "enabled": true\|false}`. Persists in `board-settings.json` and immediately runs `start()` / `stop()`. | `200`, `400`, `403`, `404`, `409` |
| `POST /api/plugins/action` | Trigger a plugin action: `{"id": "<plugin-id>", "action": "<name>", "params": {}}`. | `200`, `400`, `403`, `404`, `409` (plugin disabled) |
| `POST /api/plugins/reload` | Stop/unload discovered external plugins and rediscover from entry points and `<DATA>/plugins/` without restarting Board. | `200`, `403` |

---

## Security Boundaries

1. **Disabled by default**: Discovered and freshly installed plugins never run `start()` or `tick()` until explicitly toggled on by the operator.
2. **User/page-only control**: `/api/plugins/install`, `/api/plugins/toggle`, `/api/plugins/action`, and `/api/plugins/reload` are excluded from `AGENT_PATHS` and `RELAY_ACTIONS` and protected by Board's Host, Origin/CSRF, session cookie, and OS peer checks.
3. **No `.pth` hacks or `sys.path` pollution**: Drop-in plugins are loaded exclusively via `importlib.util.spec_from_file_location` into an isolated module namespace.
4. **Fail-closed validation**: Invalid manifests, bad semver, mismatched directory names, incompatible `min_board_version`, path traversal, UNC paths, symlinks/junctions, zip-slip archives, zip symlink entries, and oversized archives are all rejected before installation or execution.
5. **Fault isolation**: Import errors, `start()` errors, `tick()` errors, and `card()` errors are contained per plugin and never prevent Board from starting or serving other plugins.
6. **Built-in protection**: Built-in plugins such as `storage-manager` cannot be overwritten by `install_plugin` or deleted by `remove_plugin`.
