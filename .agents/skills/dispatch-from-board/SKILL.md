---
name: dispatch-from-board
description: Dispatch work to a local or remote Board instance directly via HTTP API when the user asks to dispatch, dispatch from board, dispatch through board, or send to board.
---

# Dispatch from Board

Use this skill whenever the user asks to **dispatch**, **dispatch from board**,
**dispatch through board**, or **send to board** — from any repository or
assistant session. Prefer direct HTTP dispatch to `POST /api/threads/new` over
routing through `ORCH` so new threads start immediately without waiting on a
slow synchronous orchestrator turn.

## 1. Board discovery

Resolve the target Board URL in this order:

1. **Remote Board first:** Check the `BOARD_URL` environment variable (or a
   configured remote Board URL in `~/.config/board/remote.json` /
   `~/.board/remote.json`, e.g. `{"url": "https://..."}`). Strip any trailing
   slash.
2. **Local Board fallback:** When no remote Board is configured, resolve the
   local port by checking:
   - `BOARD_PORT` env var,
   - `data/runtime/port` (under `BOARD_DATA` or the Board repository's `data/`),
   - default port `7820` -> `http://127.0.0.1:7820`.
3. **Verify liveness and capabilities** before dispatching:
   - `GET /api/update` confirms the server is alive and returns the running
     revision and update status.
   - `GET /api/engines` returns `{"default": "...", "engines": [...]}` with each
     engine's availability (`missing`) and supported `models` catalog (for
     example Codex's account-supported model list).

## 2. Authentication

- **Local Board (`http://127.0.0.1:<port>`):**
  - Acquire the `board_session_<port>` cookie by sending `GET /` with an
    `http.cookiejar.CookieJar` (Board responds with `303` and
    `Set-Cookie: board_session_<port>=...; HttpOnly; SameSite=Strict`).
  - Include `Origin: <BOARD_URL>` and `Content-Type: application/json` on every
    `POST` request. (Board checks `Host`, `Origin`, and the session cookie.)
  - When invoking Board via a signed local relay instead of the browser session
    cookie, `scripts/relay.py` signs requests with `X-Board-Relay` (derived from
    `BOARD_RELAY_DRIVER_KEY` or `data/runtime/relay-key`) alongside `Origin` and
    `Content-Type: application/json`.
  - Note: Board refuses session cookies and relay signatures from processes
    spawned by an active Board agent run (`board/peers.py`); use this flow from
    the user's assistant session or external driver.
- **Remote Board (`BOARD_URL` / remote config):**
  - Pass the configured bearer or driver auth header (for example
    `Authorization: Bearer <BOARD_TOKEN>` or the configured driver header such
    as `X-Board-Relay` / custom header from remote config) together with
    `Origin: <BOARD_URL>` and `Content-Type: application/json` on every `POST`.
  - Never echo, log, or commit tokens or driver keys.

## 3. Direct API dispatch (`POST /api/threads/new`)

Send a JSON body directly to `POST /api/threads/new` (bypasses slow synchronous
`ORCH` turns and creates + launches the thread immediately, or queues it when
`start_when` is set):

| Field | Required | Description |
| --- | --- | --- |
| `title` | recommended | Short thread title (stored up to 80 chars). |
| `goal` | recommended | Clear, observable definition of done. |
| `cwd` | yes (local path) | Existing working folder on the Board host (no UNC/network paths). |
| `first_message` | **yes** | Full, self-contained task prompt for the worker agent. |
| `engine` | optional | `codex`, `antigravity`, `claude`, or `pi` (defaults to Board's default from `GET /api/engines`). |
| `model` | optional | Engine model slug (`pi_model` also accepted when `engine == "pi"`). |
| `cloud` | recommended | **Default to `true`** (`codex` or `antigravity`) unless the task explicitly needs local PC access. When `false`, optionally pass `local_why`. |
| `cloud_model` | optional | Cloud model slug for the chosen cloud engine (`[A-Za-z0-9._:/-]{1,120}` for Codex/Antigravity). |
| `size` | recommended | Triage size: `small`, `medium`, `large`, or `hierarchical`. Always pass explicitly so Board does not fall back to estimation. |
| `research` | optional | Set `research: true` for read-only research, audit, or review threads so Board tracks its digest and recommended follow-up actions. |
| `start_when` | optional | List of conditions for sequential/deferred chains (up to 10; all must hold). Examples below. Optional `otherwise`: `"ask"` (default) or `"discard"`. |

Supported `start_when` conditions:

- `{"thread": "T123", "is": "done"}` (or `"goal_reached"` / `"answered"`)
- `{"pr": "owner/repo#N", "is": "merged"}` (or `"green"`, `"closed"`, `"failed"`)
- `{"run": "owner/repo/<run_id>"}` (or full GitHub Actions run URL)
- `{"at": "2026-12-15T09:00"}` (local time on Board host, or ISO-8601 with zone)
- `{"user_message": "T123", "contains": "..."}` (also works with `"ORCH"`)

### Prompt authoring rules

1. **Default to `cloud: true`:** Run threads in the cloud on `codex` or
   `antigravity` unless the task explicitly requires local PC files, desktop
   apps, hardware, or local-only secrets.
2. **Write self-contained prompts:** Include target repository (`owner/repo`),
   base branch (`origin/main`), exact scope/files, constraints, and acceptance
   criteria so a fresh cloud VM can execute without missing local context.
3. **Require real live verification:** Require real behavioral checks (linters,
   typecheckers, real HTTP/disk/browser/CLI tests — never mock-only sign-offs).
4. **End every code-change prompt with the landing contract:** Instruct the
   worker to push its branch, open a PR, wait in the foreground for all CI
   checks to pass green, never call `gh pr merge`, and end its report with:

   ```text
   MERGE REQUEST: <owner>/<repo>#<pr> <40-char-sha>
   ```

## 4. Status inspection and follow-ups

- **Inspect progress and results:** `GET /api/state` returns the live board
  state (all threads, `status`, `run`, `done`, `left`, `needs`, `now`,
  `startWhen`, cloud metadata, and recent messages). Use
  `GET /api/messages?thread=<TID>` when full message history is needed.
- **Send follow-up turns:** `POST /api/send` with:

  ```json
  {"thread": "<TID>", "text": "...", "by": "you"}
  ```

  Include the same auth (cookie or bearer/driver header), `Origin: <BOARD_URL>`,
  and `Content-Type: application/json`.

## 5. Stdlib-only Python client snippet

Works identically on Windows PowerShell and Linux with zero third-party
dependencies and avoids shell-quoting issues (run via `python dispatch.py` or
pipe into `python -`):

```python
import http.cookiejar
import json
import os
import pathlib
import urllib.request


def discover_board() -> tuple[str, dict[str, str]]:
    """Resolve remote BOARD_URL/config first, then local data/runtime/port or 127.0.0.1:7820."""
    remote_url = os.environ.get("BOARD_URL", "").strip().rstrip("/")
    headers: dict[str, str] = {}
    if not remote_url:
        for cfg_path in (
            pathlib.Path.home() / ".config" / "board" / "remote.json",
            pathlib.Path.home() / ".board" / "remote.json",
        ):
            if cfg_path.is_file():
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                remote_url = str(cfg.get("url") or "").strip().rstrip("/")
                if cfg.get("token"):
                    headers["Authorization"] = f"Bearer {cfg['token']}"
                if isinstance(cfg.get("headers"), dict):
                    headers.update({str(k): str(v) for k, v in cfg["headers"].items()})
                if remote_url:
                    break
    if remote_url:
        token = os.environ.get("BOARD_TOKEN", "").strip()
        if token and "Authorization" not in headers:
            headers["Authorization"] = f"Bearer {token}"
        driver_hdr = os.environ.get("BOARD_DRIVER_AUTH", "").strip()
        if driver_hdr and "X-Board-Relay" not in headers:
            headers["X-Board-Relay"] = driver_hdr
        return remote_url, headers

    port = os.environ.get("BOARD_PORT", "").strip()
    if not port:
        data_dir = pathlib.Path(os.environ.get("BOARD_DATA") or "data")
        port_file = data_dir / "runtime" / "port"
        if port_file.is_file():
            port = port_file.read_text(encoding="utf-8").strip()
    return f"http://127.0.0.1:{port or '7820'}", headers


class BoardClient:
    def __init__(self, base_url: str | None = None, auth_headers: dict[str, str] | None = None) -> None:
        discovered_url, discovered_headers = discover_board()
        self.base_url = (base_url or discovered_url).rstrip("/")
        self.auth_headers = {**discovered_headers, **(auth_headers or {})}
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        if not self.auth_headers:
            # Local Board: acquire board_session_<port> cookie via GET /
            self.opener.open(urllib.request.Request(f"{self.base_url}/", method="GET"), timeout=15).read()

    def get(self, path: str) -> dict:
        req = urllib.request.Request(f"{self.base_url}{path}", headers=self.auth_headers, method="GET")
        with self.opener.open(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def post(self, path: str, payload: dict) -> dict:
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Origin": self.base_url,
            "Content-Type": "application/json",
            **self.auth_headers,
        }
        req = urllib.request.Request(f"{self.base_url}{path}", data=body, headers=headers, method="POST")
        with self.opener.open(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))


if __name__ == "__main__":
    client = BoardClient()
    update_info = client.get("/api/update")
    engines_info = client.get("/api/engines")

    created = client.post("/api/threads/new", {
        "title": "Add widget validation",
        "goal": "Validate widget payloads and pass CI",
        "cwd": "/path/to/repo",
        "engine": "codex",
        "cloud": True,
        "cloud_model": "gpt-6.3-astra",
        "size": "medium",
        "first_message": (
            "In owner/repo (branch from origin/main), add widget payload validation with unit "
            "and real HTTP tests. Run ruff, mypy, and pytest, push your branch, open a PR, "
            "wait for CI checks to pass green, and end with:\n"
            "MERGE REQUEST: owner/repo#<pr> <40-char-sha>"
        ),
    })
    tid = created["thread"]

    # Optional deferred follow-up thread in a chain:
    # client.post("/api/threads/new", {
    #     "title": "Verify widget release",
    #     "goal": "Run post-merge verification",
    #     "cwd": "/path/to/repo",
    #     "engine": "antigravity",
    #     "cloud": True,
    #     "size": "small",
    #     "research": True,
    #     "start_when": [{"thread": tid, "is": "done"}],
    #     "first_message": "Verify the merged widget validation end to end and report findings.",
    # })

    state = client.get("/api/state")
    thread_state = state["threads"][tid]
    client.post("/api/send", {"thread": tid, "text": "Also cover empty payloads.", "by": "you"})
```

## 6. Global availability across repositories

This skill lives in `osnova-gmbh/board` under `.agents/skills/dispatch-from-board/SKILL.md`.
To make `dispatch-from-board` available automatically to every coding agent
across all repositories on the machine:

- Run your machine's `update-skills` sync command (if configured to sync Board's
  `.agents/skills/`), **or**
- Copy `.agents/skills/dispatch-from-board` (or all of Board's `.agents/skills/`)
  into `~/.agents/skills/` (and `~/.codex/skills/` if Codex reads from there, or
  list Board's `.agents/skills` in `BOARD_SKILL_ROOTS`).
