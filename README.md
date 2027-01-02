# board.app — run coding agents side by side

give each task a folder, an agent and a chat. see which tasks need a decision. pick up any thread where you left off.

![desktop board with a chat beside the threads that need a decision](docs/01_desktop_1440_main.png)

| view | what you can do | where it happens |
| --- | --- | --- |
| threads | send a task, steer a running agent or reopen a conversation | [engine adapters](docs/engines.md) |
| decisions | inspect a proposed action and allow or deny it | [permission rules](board/fence.py) |
| review | send a patch to a fresh reader before accepting it | [supervisor](docs/supervisor-doctrine.md) |
| fleet | see available capacity and send work to another board | [peer dispatch](docs/federation-dispatch.md) |

<img src="docs/04_mobile_390_stats.png" width="260" align="right" alt="mobile stats showing card wait time and engine usage">

### follow a task

open **new thread**. choose a folder and a signed-in engine. send the goal and the checks that prove it’s done.

open **needs you** to resolve a blocked step. read the proposed action in context. the thread keeps your answer with the conversation.

open **stats** to see how long work waited for approval and which engines used tokens. both screenshots use sample threads from the [browser test](tests/browser/test_ui_e2e.py).

<br clear="right">

---

## ▶️ start me

from the repository root with git, python 3.11+ and uv installed, run

```
uv sync
uv run python -I server.py
```

open http://127.0.0.1:7820/. keep the listener private. sign in to an [engine](docs/engines.md) on your path before sending work.

[server.py](server.py) starts [board/app.py](board/app.py). sync builds the package in `.venv` and installs `pydantic`, `cryptography` and `agent-engines` from the lockfile. browser assets ship in [static/](static/).

| variable | default | override |
| --- | --- | --- |
| `BOARD_DATA` | `./data` | separate directory for each instance’s private chats, logs and uploads |
| `BOARD_PORT` | `7820` | free loopback port |
| `BOARD_NO_BROWSER` | unset | set to `1` for headless startup |
| `BOARD_POLICY` | `./policy.json` | path to a separate permission policy |

### review risk categories

a security review runs once per thread, at the end, only when the change touches `authority`, `outside-text`, `artifact-integrity`, `confidential-data`, `secrets`, `network` or `deletion`. see [board/reviewgate.py](board/reviewgate.py).

### dispatch across boards

enable master mode on the sender and node mode on the receiver. configure peer trust using the [dispatch guide](docs/federation-dispatch.md). keep private keys in the credential store.

from the signed-in board browser, send this body to `POST /api/federation/dispatch` after a successful mirror poll.

```json
{"request_id":"readme-check-1","peer":"auto","text":"Check the README links and report broken targets."}
```

retry a timeout with the same body and id. give each new task a fresh id. conflicting reuse returns 409. read the result at `GET /api/federation/peers/{peer}/threads` using the selected peer’s name.

### build a plugin

choose an unused lowercase slug. scaffold and test it from the root.

```sh
uv run board plugin init sample-card
uv run pytest sample-card/tests/test_plugin.py
```

declare permissions in `plugin.json`. implement actions in `plugin.py`. use the [template](plugins/template/README.md) for lifecycle and persistence examples.

## 🧪 tests

```
uv sync
uv run pytest -q tests/test_readme_install.py
```

for ui changes, install chromium and inspect the captures in `uat-artifacts/`. set `BOARD_CHROMIUM` to an existing chromium executable to skip the install.

```sh
uv run playwright install chromium
uv run pytest -q tests/browser/test_ui_e2e.py::test_board
```

### patch → staging

use the assigned feature branch based on `staging`. keep main and staging in separate worktrees per [AGENTS.md](AGENTS.md). run affected tests and stage only the intended files before checking the patch.

```sh
git config core.hooksPath .githooks
git diff --cached --check
uv run python -I scripts/pre_pr_check.py
```

a thread whose change touches a risk category gets one security review before it is accepted as done ([review gate](board/reviewgate.py)): `authority`, `outside-text`, `artifact-integrity`, `confidential-data`, `secrets`, `network`, `deletion`.

commit and push the feature branch. open one pull request against `staging` with commands and results. reserve `main` for promotion. see the [merge queue](docs/merge-queue.md).
