# Plugin Canvas Shell

A Plugin can run headlessly, declare a Canvas View, or do both. The existing
plugin registry owns identity, installation, enablement and lifecycle. A view
needs no separate application registration. A view-only plugin can inherit
the default lifecycle methods from `BasePlugin`.

## Register a view

Add this field to a standard plugin.json alongside the usual entry point.

```json
{
  "canvas": {
    "icon": "report",
    "tabs": [
      {"id": "report", "label": "Report"},
      {"id": "decisions", "label": "Decisions"}
    ],
    "actions": [{"id": "generate", "label": "Generate"}]
  }
}
```

For a Python manifest, pass the equivalent keyword to `PluginManifest`.

```python
canvas=CanvasView(
    icon="report",
    tabs=(("report", "Report"), ("decisions", "Decisions")),
    actions=(("generate", "Generate"),),
)
```

Import `CanvasView` from `board.plugins`. A JSON declaration overrides the
Python declaration. Omit both for headless operation. The first tab is the
default. Use stable plugin-style slugs for IDs, unique within each list.
Tabs and actions each have a limit of 16 entries. At least one tab is required.
Actions default to an empty list. Labels are printable text up to 64 characters.
The supported icon names are `grid`, `report`, `storage` and `link`. Unknown
fields, arbitrary URLs and executable fields are rejected in the declaration.

## Read the registry

Authenticated `GET /api/plugins/canvas` returns a snapshot sorted by plugin ID.
Each row in `plugins` contains only `id`, `name` and the normalized `canvas`
object. Only running plugins with views appear. Disabling a plugin removes its
row. The snapshot reads no settings and invokes no plugin callbacks. The full
`GET /api/plugins` inspection response also includes declared views while stopped.

For the example above, a plugin with ID `morning-pr-report` has the intended
deep link `#plugin/morning-pr-report/decisions`. A declared action names an
operation. It grants no permissions. The existing authenticated
`POST /api/plugins/action` endpoint enforces plugin enablement and dispatches
to the plugin's `handle_action` method.

## Layout review

Open the [offline prototype](design/plugin-shell/index.html) locally to try
the simulated report at both widths. See the [comparison](design/plugin-shell/comparison.svg)
or inspect [A](design/plugin-shell/A.svg), [B](design/plugin-shell/B.svg)
and [C](design/plugin-shell/C.svg) separately. Production UI integration
is pending owner selection.
