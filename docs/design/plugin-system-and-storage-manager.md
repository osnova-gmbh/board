# Board Plugin System & Storage Manager Architecture

*Design & v1 prototype specification for lightweight, toggle-on background plugins in Board.*

## 1. Problem & Goals

Board already has strong, safety-guarded storage and housekeeping primitives (`board/storage.py`, `board/housekeeping.py`, `board/diskjobs.py`, `board/memjobs.py`, `board/cleanup.py`), plus an earlier external-daemon design (`storage-manager-plugin.md`). However, background capabilities currently wire themselves ad-hoc into `board/app.py` (`orch.WATCHES`), `board/web.py`, and `board/runsettings.py` with no shared lifecycle, toggle switch, isolated plugin state, or card surface.

**Goals for Board Plugin System v1:**
1. **Toggle-on by default**: plugins register metadata without starting background work; the user explicitly switches each plugin on/off from the Board page (persisted in `board-settings.json`), with hot `start()` / `stop()` transitions and zero restart required.
2. **Fail-closed authority**: only the authenticated Board page may toggle plugins or trigger destructive actions; agents can never enable plugins or invoke cleanup mutations.
3. **Minimal, zero-dependency core**: standard-library Python `Protocol` + explicit registry (`board/plugins.py`) that integrates cleanly into `orch.WATCHES`, Board's layer contract (`tests/test_layers.py`), and atomic settings persistence.
4. **Reusable storage core boundary**: `board/plugins_builtin/storage_manager.py` delegates to existing `storage.py`/`housekeeping.py`/`diskjobs.py`/`memjobs.py` behind a `StorageBackend` adapter protocol with optional `cogit_storage` import so the core engine can move cleanly into `osnova-gmbh/cogit-library` without rewriting Board's plugin wiring.

---

## 2. Comparative Plugin Architecture Research

### 2.1 Pi Coding Agent (`@earendil-works/pi-coding-agent` v1.6.1)

Inspected from the locally installed `@earendil-works/pi-coding-agent` (`docs/extensions.md`) and Board's existing Pi integration (`board/engines/pi.py`, `board/gates/pi_gate.ts`):

- **Extension model**: Each extension is a TypeScript/JS module exporting a single factory `export default function (pi: ExtensionAPI)` (loaded via `jiti`). It can live as a single file, a subdirectory with `index.ts`, or a `package.json` declaring `pi.extensions`.
- **Deferred resource startup (critical invariant)**: Pi explicitly forbids starting long-lived background resources (processes, sockets, file watchers, timers) inside the factory function because factories run during invocations that never start a session. Resources must start in `session_start` and tear down in an idempotent `session_shutdown` handler.
- **Handler composition taxonomy**: Pi classifies hooks cleanly into *Notification* (observe only), *In-place mutation*, *Chained transformation*, *Gate* (fail-closed interceptor returning `{ block: true, reason }`), and *Actionable boundary*. Board already uses Pi's fail-closed gate pattern in `board/gates/pi_gate.ts` (`pi.on("tool_call", ...)`).
- **UI & state primitives**: Extensions expose lightweight status via `ctx.ui.setStatus(id, text)` and `ctx.ui.setWidget(id, lines)`, interactive prompts via `ctx.ui.confirm/select`, and persistent state via `pi.appendEntry()`.
- **Trust boundary**: Project-local `.pi/extensions` only load after `project_trust` approval; Board's own `pi.py` passes `--no-extensions --no-skills` on one-shot calls and injects only its own runtime gate `-e pi_gate.ts` on thread runs.

**What Board reuses directly from Pi:**
- Strict separation between *registration* (pure metadata, zero I/O) and *lifecycle activation* (`start()` / idempotent `stop()`).
- Fail-closed gate semantics for safety-critical actions (cleanup defaults to `dry_run=True`, user-only endpoints).
- Compact widget/status card projection (`card()` / `status()`).

**What Board intentionally does NOT copy from Pi:**
- Implicit auto-discovery of arbitrary code from project working directories (unsuitable for a local control plane that holds authority over git, Docker, and disk deletion).

### 2.2 Obsidian Plugin System

Inspected from Obsidian's plugin contract (and OSNOVA's existing `cogit-plugin-template/manifest.json`):

- **Static manifest (`manifest.json`)**: Declarative JSON metadata (`id`, `name`, `version`, `minAppVersion`, `description`, `author`) read before any plugin code executes.
- **Zero-ceremony toggle lifecycle**: A single `Plugin` subclass with `onload()` and `onunload()`. Toggling a plugin on/off in Settings immediately invokes `onload()` or `onunload()` without restarting the application; registered intervals/listeners are cleaned up automatically on unload.
- **Per-plugin state (`data.json`)**: Built-in `this.loadData()` and `this.saveData(data)` read/write a dedicated `data.json` inside the plugin's own folder, keeping plugin telemetry and preferences completely isolated from the host's core database.

**What Board borrows directly from Obsidian:**
- Static `PluginManifest` (`id`, `name`, `version`, `description`, `default_enabled`, `tick_interval_s`, `capabilities`).
- Hot toggle on/off (`POST /api/plugins/toggle` -> immediate `start()` / `stop()`).
- Isolated per-plugin `data.json` (`<DATA>/plugins/<plugin-id>/data.json`) exposed through `PluginContext.load_data()` / `save_data()`.

### 2.3 Python Plugin Systems (`pluggy`, `importlib.metadata` Entry Points, Lightweight Registry)

| Dimension | `pluggy` (`hookspec`/`hookimpl`) | `importlib.metadata` Entry Points | Lightweight Protocol + Registry (Board v1) |
|---|---|---|---|
| **Primary strength** | Multi-plugin hook chains, wrappers, argument validation (`pytest`, `tox`) | Standard Python wheel discovery (`[project.entry-points]`) | Explicit, zero-dependency, trivial to audit and hot-toggle |
| **External dependencies** | Adds `pluggy` runtime dependency | Stdlib only | Stdlib only |
| **Hot toggle (`start`/`stop`/`tick`)** | Requires custom wrapper around `PluginManager` | Discovery only; no lifecycle manager | First-class (`start`, `stop`, `tick`, `status`, `card`) |
| **Security / explicit activation** | Explicit `pm.register()` or entry-point scan | Scans all installed wheels unless allowlisted | Built-in allowlist + explicit user toggle in `board-settings.json` |
| **Fit for Board** | Overkill for v1 (Board plugins are independent background services, not a nested test-hook pipeline) | Good v2 mechanism for allowlisted `cogit-library` wheels | **Best fit for v1**: ~250 LOC, zero deps, aligns with Board's simplicity |

### 2.4 Synthesis: Board Plugin System v1 Design

Board v1 combines:
1. **Obsidian's UX & state model**: `PluginManifest`, hot toggle on/off persisted in `board-settings.json`, isolated `<DATA>/plugins/<id>/data.json`.
2. **Pi's runtime hygiene**: deferred startup (no I/O at import/register time), idempotent `stop()`, fail-closed authority, lightweight status/card primitives.
3. **Python explicitness**: stdlib `Protocol` (`BoardPlugin`), explicit `PluginRegistry`, and a future-proof opt-in entry-point / HTTP sidecar seam (v2) only for explicitly allowlisted plugins.

---

## 3. Repository Ownership: `osnova-gmbh/cogit-library` vs `board/plugins/`

Inspected `osnova-gmbh/cogit-library` (`README.md`, `docs/architecture.md`, and its 19 existing packages under `packages/`, including `cogit-tool-core`, `cogit-tool-filesystem`, `cogit-tool-execution`, `cogit-tool-shell`, `cogit-tool-memory`, `cogit-tool-browser`, and `cogit-search`).

### How `cogit-library` Defines Capability Packages

From `cogit-library/docs/architecture.md`:
- A **capability package** is an independently versioned Python wheel containing deterministic functions, connectors, or services.
- **Allowed dependencies**: stdlib, third-party provider SDKs, and optionally `cogit-agent-sdk` for model-facing tool adapters.
- **Forbidden dependencies**: `cogit-runtime`, AgentDB, tenant storage, or resident-agent packages.
- **Explicit composition**: *"Package installation never activates behavior implicitly. A deployment repository explicitly imports and configures its selected agent distribution and tools."*

### Options Comparison

| Option | Pros | Cons |
|---|---|---|
| **A. Live entirely in `board/plugins_builtin/`** | Zero cross-repo coordination; direct access to `board.store`, `board.cleanup`, `board.housekeeping`; ships immediately in one PR. | Other Cogit VPSs, resident agents, and `cogit-runtime` hosts cannot reuse disk-pressure sampling, growth tracking, or safe cache/Docker cleanup without copy-pasting or depending on `board`. |
| **B. Core capability package `cogit-storage` in `osnova-gmbh/cogit-library` + thin Board plugin in `board/plugins_builtin/storage_manager.py`** | Matches `cogit-library`'s exact capability-package architecture (deterministic service, zero `cogit-runtime` dependency, optional `cogit-agent-sdk` read-only tool wrappers). Reusable across Board, Cogit VPS hosts, and resident agents. Keeps Board-specific state (`store.state`, ORCH events, approval cards, active-thread holds) cleanly inside `board`. | Requires a small stable adapter protocol between Board and `cogit-storage`; extracting `board/storage.py` + `board/memjobs.py` + `board/diskjobs.py` needs careful decoupling of `store.state` into an injected `active_holds` callback. |
| **C. Standalone repo `osnova-gmbh/storage-manager` (Windows HTML/Node/NTFS daemon from `storage-manager-plugin.md`)** | Good home for the existing Windows-specific 7,275-line `storage-manager.html` / NTFS USN journal daemon and its HTTP v1 API. | Adds a separate Node/PowerShell sidecar process, lockfile, and auth token for basic cross-platform Linux/Windows VPS storage hygiene that Board already handles natively in Python. |

### Recommendation: Hybrid Path (Option B with v1 Adapter Boundary + Optional Option C Sidecar)

1. **Core engine -> `packages/cogit-storage` in `osnova-gmbh/cogit-library`**:
   - Owns host-agnostic, deterministic storage primitives: volume free-space sampling, growth-rate calculation (1 h / 24 h deltas, fast-drop detection), bounded directory scanning, credential/symlink/reparse-point safety guards, cache/worktree/Docker-leftover cleanup executors, and optional read-only `cogit-agent-sdk` tool wrappers.
   - Accepts an injected `HoldProvider` (`active_paths()`, `active_session_ids()`, `protected_tokens()`) instead of importing `board.store`.
2. **Board plugin adapter -> `board/plugins_builtin/storage_manager.py` in `osnova-gmbh/board`**:
   - Owns Board-specific integration: `BoardPlugin` manifest/lifecycle, toggle state, `data.json` persistence, ORCH `events.record_event(...)` emission, UI status/action card, and wiring Board's live threads/locks into the backend.
   - Uses a clean `StorageBackend` protocol and optional `cogit_storage` import (`resolve_storage_backend()`): when `cogit_storage` is installed in the Python environment, Board delegates to it seamlessly; otherwise it falls back to `BoardStorageBackend` (delegating to `board.storage`, `board.housekeeping`, `board.diskjobs`, and `board.memjobs` with zero duplicated logic).
3. **Optional Windows NTFS USN sidecar (v2)**:
   - If deep Windows NTFS USN journal tailing or `docker_data.vhdx` compaction from `storage-manager-plugin.md` is needed on a desktop host, it can plug into `StorageBackend` as an opt-in HTTP v1 backend (`HttpStorageBackend`) without changing `board/plugins.py`, `/api/plugins`, or the UI card contract.

### `StorageBackend` Interface Boundary

```python
class StorageBackend(Protocol):
    backend_name: str  # "cogit_storage" | "board_builtin"

    def disk_pressure(
        self,
        paths: Iterable[pathlib.Path] | None = None,
        *,
        policy: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]: ...

    def inventory(
        self,
        *,
        categories: Iterable[str] | None = None,
        pressure_override: str | None = None,
        policy_override: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]: ...

    def prune(
        self,
        *,
        dry_run: bool = True,
        categories: Iterable[str] | None = None,
        pressure_override: str | None = None,
        policy_override: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]: ...

    def pressure_watch_tick(
        self,
        now: float | None = None,
        *,
        force: bool = False,
        paths: Iterable[pathlib.Path] | None = None,
        policy_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def housekeeping_view(self, data: pathlib.Path | None = None) -> dict[str, Any]: ...
    def housekeeping_run(self, name: str, *, dry: bool = True) -> dict[str, Any]: ...
    def housekeeping_jobs(self) -> tuple[str, ...]: ...
```

---

## 4. Board Plugin System v1 Specification

### 4.1 Module & Layer Placement

- `board/plugins.py` — **Layer: `orchestration`** (rank 2 in `tests/test_layers.py`). May import `core` (`config`, `store`, `cleanup`), `authority`, `engines`, and `orchestration` (`events`), and is imported downward by `surface` (`board/web.py`, `board/app.py`).
- `board/plugins_builtin/` — Built-in plugin implementations (`storage_manager.py`). Must never import from `surface` (`web`, `app`, `payload`, `runsettings`). Enforced in `tests/test_layers.py`.

### 4.2 Lifecycle & Persistence

1. **Registration**: `ensure_builtins_registered()` registers `StorageManagerPlugin` with zero filesystem or subprocess I/O.
2. **Enable/Disable persistence**: Stored in `board-settings.json` under:
   ```json
   "plugins": {
     "storage-manager": {
       "enabled": false
     }
   }
   ```
   Toggling via `POST /api/plugins/toggle` atomically updates `board-settings.json` (preserving unrelated keys and refusing to overwrite unreadable JSON) and immediately invokes `start(ctx)` or `stop(ctx)`.
3. **Plugin data persistence**: Stored per plugin at `<DATA>/plugins/<plugin-id>/data.json` via atomic write (`tempfile.mkstemp` + `os.replace`). For `storage-manager`, this stores a bounded free-space ring buffer (capped so it stays a few KB, avoiding the 71.6 MB `state.json` bloat documented in `storage-manager-plugin.md`).
4. **Periodic execution**: `plugins.tick()` is registered on `orch.WATCHES`. It reconciles manual edits to `board-settings.json`, skips disabled plugins and test boards, respects `BOARD_PLUGINS=0`, enforces each plugin's `tick_interval_s`, and catches exceptions per plugin so a failing plugin never disrupts Board's watch loop.

### 4.3 HTTP Endpoints & Security Boundaries

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /api/plugins` (optional `?id=<plugin_id>`) | Session cookie (same as `/api/storage`) | Lists registered plugins (manifest, enabled, running, lastTickAt, lastError, status), active cards, and summary counts. Read-only. |
| `POST /api/plugins/toggle` | Page-only (never in `AGENT_PATHS` / `RELAY_ACTIONS`) | `{"id": "storage-manager", "enabled": true\|false}`. Atomically persists toggle and runs `start()` or `stop()`. |
| `POST /api/plugins/action` | Page-only (never in `AGENT_PATHS` / `RELAY_ACTIONS`) | `{"id": "storage-manager", "action": "...", "params": {...}}`. Runs explicit user-triggered plugin actions (`sample`, `inventory`, `cleanup` defaulting to `dry_run=True`, `housekeeping_view`, `housekeeping_run` defaulting to `dry=True`). |

### 4.4 Growth-Over-Size Watch in Storage Manager v1

Addressing the key operational insight from `storage-manager-plugin.md` (*"the disk did not fill because something was big; it filled because things grew fast"*):
- Every 60 s tick (when enabled), `StorageManagerPlugin` records `(ts, minFreeBytes, level)` via cheap `statfs` (`disk_pressure()`), with zero directory walk.
- Computes rolling `change1hBytes` and `change24hBytes` deltas from the bounded ring buffer.
- Emits a rate-limited `now`-level ORCH event (`plugin:storage-manager:fast-drop`) when free space drops faster than `drop_1h_gb` (default 5 GB / 1 h) or `drop_24h_gb` (default 15 GB / 24 h), alongside delegating threshold-based pressure checks to `storage.pressure_watch_tick()`.

### 4.5 Follow-Up Phases (Post-v1)

- **Phase 2 (`cogit-library` extraction)**: Publish `packages/cogit-storage` in `osnova-gmbh/cogit-library` implementing `StorageBackend` + `HoldProvider`; Board picks it up automatically via `resolve_storage_backend()`.
- **Phase 3 (Board UI & Standing Rules)**: Render plugin cards in a dedicated `STORAGE` / Plugins drawer row with one-click toggle switches and class-level standing approval cards (`always / this time / not now / never`).
- **Phase 4 (Optional External Plugins)**: Opt-in allowlist in `board-settings.json` for `importlib.metadata` entry points (`board.plugins`) or localhost HTTP v1 sidecar daemons (`storage-manager.html --service`).
