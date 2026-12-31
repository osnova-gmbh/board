# My Plugin

A standard Board drop-in plugin. Copy this folder (or run `board plugin init <plugin-id>`) and edit it.

## Files

- `plugin.json`: manifest (id, name, version, entry, tick interval, capabilities, permissions, settings schema).
- `plugin.py`: `MyPlugin(BasePlugin)` with `start`, `stop`, `tick`, `status`, `card` and `handle_action` (`ping`, `status`).
- `tests/test_plugin.py`: pytest file for the manifest, lifecycle, card, action and persistence.

## Customize

Change `id`, `name` and `description` in `plugin.json` (the id is a lowercase slug), then edit `plugin.py`. Keep state in
`ctx.load_data()` / `ctx.save_data()` and emit events with `ctx.emit_event()`. See `docs/plugins.md`.

## Install and use

```bash
board plugin install ./my-plugin
board plugin enable my-plugin
board plugin list
```

Plugins are disabled until enabled. Run actions from the plugin card, or `POST /api/plugins/action` with
`{"id": "my-plugin", "action": "ping", "params": {"note": "hi"}}`. Remove with `board plugin remove my-plugin`.

## Test

```bash
python -m pytest tests
```
