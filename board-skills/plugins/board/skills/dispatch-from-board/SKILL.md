---
name: dispatch-from-board
description: Dispatch cloud work threads through a remote or local Board instance, verify /api/update and /api/engines, acquire the board_session cookie, inspect /api/state, and send follow-ups via /api/send. Use when asked to "dispatch", "dispatch from board", "dispatch through board", or "send to board".
---

# Dispatch from Board

Use this skill when the user asks to **dispatch**, **dispatch from board**,
**dispatch through board**, or **send to board** (for example starting a cloud
coding or research thread, checking thread status, or sending a follow-up).

## 1. Discover the target Board URL (remote first, then local)

Always prefer a configured remote Board before falling back to localhost:

1. **Remote Board**:
   - Check the `BOARD_URL` environment variable (strip any trailing `/`).
   - Otherwise check a remote config JSON file (`BOARD_REMOTE_CONFIG`,
     `~/.config/board/remote.json`, or `~/.board/remote.json`) for a `"url"` or
     `"board_url"` field (and optional `"headers"` / `"token"` if configured).
2. **Local Board** (when no remote Board is configured):
   - Check `BOARD_PORT`, then read `data/runtime/port` (or
     `$BOARD_DATA/runtime/port`) if present and numeric, otherwise default to
     `7820`.
   - Use `http://127.0.0.1:<port>`.

## 2. Authenticate the supervisor and verify readiness

Use a distinct relay credential for every assistant. Configure `BOARD_RELAY_VIA`
and its `BOARD_RELAY_DRIVER_KEY` from `scripts/relay.py driver-key <via>` on
the Board host. Keep the key private. The cookie below is for reads only.
Never use a mobile user token for dispatch. A remote gateway must forward
signed requests to Board on loopback and handle its own gateway credentials.

1. Request `GET <base_url>/` with a cookie jar so Board's `303` redirect sets
   the `board_session_<port>` cookie (`HttpOnly; SameSite=Strict`).
   - Note: Board refuses to issue the session cookie (`403`) to processes
     descended from a running Board agent (`board/peers.py`). An external user
     or assistant session acquires `board_session_<port>` directly; if you are
     already running inside a Board agent, check whether you are `ORCH` or use
     only permitted agent endpoints.
2. Call `GET <base_url>/api/update` to confirm Board is healthy and inspect the
   running revision.
3. Call `GET <base_url>/api/engines` to see the default engine, which engines
   are available (`missing` empty/falsy), and offered models (such as Codex's
   account catalog). When dispatching with `cloud: true`, pick an available
   cloud-capable engine (`claude`, `codex`, or `antigravity`); do not blindly
   pass an unsupported default such as `pi` or a missing default engine.

## 3. Dispatch a cloud thread (`POST /api/threads/new`)

Dispatch directly with `POST <base_url>/api/threads/new` — this bypasses slow
synchronous ORCH routing and creates the worker thread immediately.

Default to **`cloud: true`** (using an available cloud-capable engine: `claude`,
`codex`, or `antigravity`) unless the task explicitly requires local PC access.

Send `POST <base_url>/api/threads/new` with:

- Headers:
  - `Origin: <base_url>` (required on every `POST`; Board rejects mismatches)
  - `Content-Type: application/json`
  - Signed `X-Board-Relay` header for the exact body and path
- JSON payload, a typed brief: `title`, `first_message`, `engine`, `size` and
  `cloud` are required; a missing, unknown or wrong-typed field gets a 400 that
  names it.
  - `first_message` (required): complete, self-contained task prompt. Require
    real live verification (observable HTTP, disk, CLI, or browser checks rather
    than mock-only sign-off). For code-change tasks, instruct the worker to run
    required checks, push its branch, open a PR, wait for CI checks to pass
    green, and end with `MERGE REQUEST: <owner>/<repo>#<pr> <40-char-sha>` on
    its own line.
  - `title` (required): short thread title.
  - `goal` (optional): concise success summary (inferred if omitted).
  - `cwd` (optional with signed relay; defaults to Board's default folder):
    existing folder path on the Board host when targeting a specific repo.
  - `cloud` (required): `true` (run in the cloud; supported on `claude`, `codex`,
    `antigravity`) unless the task requires local PC access: then `false` with
    `local_why`. Board refuses `true` for work the cloud can't do and says why.
  - `engine` (required): `"claude"`, `"codex"`, `"antigravity"` or `"pi"` (select an
    installed cloud-capable engine for cloud work).
  - `size` (required): `"small"`, `"medium"`, `"large"`, or `"hierarchical"`. For
    Claude it picks the model: small and medium Sonnet, large and hierarchical Opus.
  - `model`: optional model identifier for that engine (or `cloud_model` for a
    cloud-specific override). Haiku (`"haiku"`) is enough for really small work with
    nothing to get wrong (a status text, a label, a one-line doc fix); it is never
    picked by size.
  - `effort`: optional `"low"`, `"medium"`, `"high"`, `"xhigh"` or `"max"`; by
    default it follows the model (Opus medium, Sonnet high, Haiku high).
  - `ultracode`: optional boolean, only when the brief asks for it.
  - `speed`: optional `"normal"` or `"fast"` (Claude's fast mode on local runs).
    An engine without ultracode or fast mode runs without it; the decision log says so.
  - `research`: optional boolean (`true` for research/report/review threads so
    Board extracts a digest and recommended follow-up actions).
  - `start_when`: optional list of conditions for deferred dispatch, e.g.:
    - `[{"thread": "T42", "is": "done"}]` (`"done"`, `"goal_reached"`, or `"answered"`)
    - `[{"pr": "owner/repo#12", "is": "merged"}]` (`"merged"`, `"green"`, `"closed"`, or `"failed"`)
    - `[{"run": "owner/repo/123456"}]`
    - `[{"at": "2026-12-15T09:00"}]`
    - `[{"user_message": "ORCH", "contains": "go"}]`
    - Optional `"otherwise": "ask"` (default) or `"discard"`.
  - `repos`: optional list of extra GitHub repositories for the cloud session.

Board returns `{"ok": true, "thread": "T...", "where": "cloud", ...}` (plus
`"waiting": ...` if `start_when` was supplied).

## 4. Check status and send follow-ups

- **Status**: `GET <base_url>/api/state` returns the live page state including
  each thread's `status`, `run`, `cloud`, `done`, `needs`, and `waiting` fields.
- **Follow-up**: `POST <base_url>/api/send` with `Origin: <base_url>`,
  `Content-Type: application/json`, a fresh relay signature, and payload
  `{"thread": "T123", "text": "Your follow-up instructions"}`.

## 5. Cross-platform stdlib-only Python helper (Windows & Linux)

Use Python's standard library so the exact same code runs identically on
Windows (PowerShell/cmd) and Linux/macOS without shell-quoting issues:

```python
import hashlib
import hmac
import secrets
import time
import http.cookiejar
import json
import os
import pathlib
from typing import Any
import urllib.parse
import urllib.request

CLOUD_ENGINES: tuple[str, ...] = ("claude", "codex", "antigravity")


def discover_board_url(repo_root: pathlib.Path | None = None) -> tuple[str, dict[str, str]]:
    """Return (base_url, extra_headers). Checks remote Board config first, then local Board."""
    env_url = os.environ.get("BOARD_URL", "").strip().rstrip("/")
    if env_url:
        headers: dict[str, str] = {}
        token = os.environ.get("BOARD_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return env_url, headers

    candidates: list[pathlib.Path] = []
    if os.environ.get("BOARD_REMOTE_CONFIG"):
        candidates.append(pathlib.Path(os.environ["BOARD_REMOTE_CONFIG"]))
    home = pathlib.Path.home()
    candidates += [home / ".config" / "board" / "remote.json", home / ".board" / "remote.json"]
    for path in candidates:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            url = str(data.get("url") or data.get("board_url") or "").strip().rstrip("/")
            if url:
                headers = dict(data.get("headers") or {})
                if data.get("token") and "Authorization" not in headers:
                    headers["Authorization"] = f"Bearer {data['token']}"
                return url, headers

    port = os.environ.get("BOARD_PORT", "").strip()
    if not port:
        roots = [repo_root or pathlib.Path.cwd()]
        if os.environ.get("BOARD_DATA"):
            roots.insert(0, pathlib.Path(os.environ["BOARD_DATA"]))
        for root in roots:
            for port_file in (root / "runtime" / "port", root / "data" / "runtime" / "port"):
                if port_file.is_file():
                    raw = port_file.read_text(encoding="utf-8").strip()
                    if raw.isdigit():
                        port = raw
                        break
            if port:
                break
    return f"http://127.0.0.1:{port or '7820'}", {}


def open_board_session(
    base_url: str,
    extra_headers: dict[str, str] | None = None,
) -> tuple[urllib.request.OpenerDirector, str]:
    """Acquire board_session_<port> via GET / and return an opener carrying the cookie jar."""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    req = urllib.request.Request(f"{base_url}/", headers=dict(extra_headers or {}))
    with opener.open(req, timeout=15) as resp:
        resp.read()
    parsed = urllib.parse.urlparse(base_url)
    expected_cookie = f"board_session_{parsed.port or (443 if parsed.scheme == 'https' else 80)}"
    cookies = {c.name: c.value for c in jar}
    return opener, cookies.get(expected_cookie) or ""


def api_get(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    path: str,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    req = urllib.request.Request(f"{base_url}{path}", headers=dict(extra_headers or {}))
    with opener.open(req, timeout=30) as resp:
        data: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
        return data


def api_post(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    path: str,
    payload: dict[str, Any],
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    headers = {
        "Content-Type": "application/json",
        "Origin": base_url,
        **(extra_headers or {}),
    }
    data = json.dumps(payload).encode("utf-8")
    via = os.environ["BOARD_RELAY_VIA"]
    key = os.environ["BOARD_RELAY_DRIVER_KEY"]
    stamp, nonce = str(int(time.time())), secrets.token_hex(8)
    signed = "\n".join(["v1", via, stamp, nonce, "POST", path, hashlib.sha256(data).hexdigest()])
    mac = hmac.new(key.encode(), signed.encode(), hashlib.sha256).hexdigest()
    headers["X-Board-Relay"] = f"v1.{via}.{stamp}.{nonce}.{mac}"
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method="POST")
    opener = urllib.request.build_opener()  # never send the page cookie on writes
    with opener.open(req, timeout=30) as resp:
        body: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
        return body


def pick_cloud_engine(engines_payload: dict[str, Any]) -> str:
    """Choose an available cloud-capable engine, preferring Board's default when supported and installed."""
    rows: dict[str, dict[str, Any]] = {}
    for row in engines_payload.get("engines") or []:
        if isinstance(row, dict):
            name = str(row.get("name") or "").strip().lower()
            if name:
                rows[name] = row
    default = str(engines_payload.get("default") or "").strip().lower()
    if default in CLOUD_ENGINES and default in rows and not rows[default].get("missing"):
        return default
    for candidate in CLOUD_ENGINES:
        row = rows.get(candidate)
        if row is not None and not row.get("missing"):
            return candidate
    if not rows and default in CLOUD_ENGINES:
        return default
    raise RuntimeError(
        f"No available cloud-capable engine (default={default!r}, supported={CLOUD_ENGINES})"
    )


if __name__ == "__main__":
    base_url, extra = discover_board_url()
    opener, cookie = open_board_session(base_url, extra)

    update = api_get(opener, base_url, "/api/update", extra)
    engines = api_get(opener, base_url, "/api/engines", extra)
    engine = pick_cloud_engine(engines)
    print("Board:", base_url, "cookie:", bool(cookie), "engine:", engine, "update:", update.get("running"))

    # Dispatch a cloud thread directly (bypassing synchronous ORCH)
    created = api_post(
        opener,
        base_url,
        "/api/threads/new",
        {
            "title": "Example cloud task",
            "first_message": (
                "Inspect the failing test, fix it, run real live verification and pytest, "
                "open a PR, wait for green CI, and end with "
                "MERGE REQUEST: <owner>/<repo>#<pr> <40-char-sha>."
            ),
            "cloud": True,
            "engine": engine,
            # "model": "gpt-6.1-sol",            # optional: engine-specific model
            "size": "medium",
            # "research": False,                 # optional: True for research/report threads
            # "start_when": [{"pr": "owner/repo#42", "is": "merged"}],  # optional deferred start
        },
        extra,
    )
    tid = created["thread"]
    print("Dispatched:", tid, created)

    # Poll status
    state = api_get(opener, base_url, "/api/state", extra)
    threads = state.get("threads", {})
    info = threads.get(tid) if isinstance(threads, dict) else next((t for t in threads if t.get("id") == tid), None)
    print("Status:", info)

    # Send a follow-up message
    # api_post(opener, base_url, "/api/send", {"thread": tid, "text": "Also add a regression test."}, extra)
```

## 6. Global availability across repositories

To make `dispatch-from-board` available to coding agents across all repositories
on a machine, install the marketplace package globally (for example with `-g`
via the universal Skills CLI, a host plugin marketplace, or `update-skills`) and
start a new agent session so the host reloads skills. See
[board-skills/README.md](../../../../README.md) for host-specific installation
and reload steps.

For multi-wave recovery execution, coordinate with
[execute-board-recovery](../execute-board-recovery/SKILL.md).
