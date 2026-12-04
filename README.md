# 🚀 welcome to the board

hi, i'm the board 🤖 – i run your coding agents side by side, let an orchestrator decide what they may do on their own, and bring you only what really needs you.

> where it stands: a small local tool, one python file to start, no dependencies, runs on `127.0.0.1` only.

---

## 👋 what i do

- 🧵 **threads** – every task is a thread with its own agent (Claude Code or Codex), its own folder and its own chat.
- 🎛️ **one screen** – the list on the right shows who works, who waits for you and who is done; the chat on the left is the thread you picked.
- 🤖 **an orchestrator** – after every answer it decides: continue, approve, ask a reviewer, or pass the question to you. the rules it follows are plain text in `authority.md` and `board-settings.json`.
- 🧾 **threads an agent proposes wait for you** – the orchestrator can suggest a new thread; it starts only when you click start.
- 🔘 **buttons, not homework** – each answer that needs you ends with the actions it proposes. one click sends it.
- 🔐 **permission cards** – when an agent wants to run something that isn't safe by default, you get a card: allow, always allow here, or don't.
- 🔍 **independent reviews** – a fresh agent checks the work for quality or security before you accept it.
- ✅ **only you close a thread** – an agent can say the goal is reached; it's done when you click.

## 🧰 what you need

- **python 3.11+** (standard library only) – built and used on windows; macOS and linux are untested
- at least one agent CLI on your `PATH`, signed in: [`claude`](https://docs.claude.com/en/docs/claude-code) and/or [`codex`](https://github.com/openai/codex)
- `git` (and `gh` if your agents push to GitHub)

## ▶️ start me

```
python -I server.py
```

on windows, `start-board.cmd` does the same (it finds python 3.11+ through `uv`, the `py` launcher or your `PATH`).

there is no sign-in: at every start i open `http://127.0.0.1:7820/` in your browser, and opening the page is all it takes. the page hands your browser a cookie that tells your clicks apart from the agents' api calls, so their messages stay marked as theirs and the threads they propose wait for your start. it keeps websites out (host and origin checks, `SameSite=Strict`), but it is no lock against programs on this pc: anything that can load the page could act as you.

| setting | default | what it does |
|---|---|---|
| `BOARD_PORT` | `7820` | the port i listen on (always `127.0.0.1`) |
| `BOARD_DATA` | `./data` | where threads, chats, logs and uploads live |
| `BOARD_NO_BROWSER` | – | `1`: don't open a browser at start |
| `BOARD_CLAUDE` | `claude` on `PATH` | the `claude` program to run (an `.exe`; `.cmd`/`.bat` scripts are refused) |

on first start i copy `authority.example.md` to `authority.md` and `board-settings.example.json` to `board-settings.json`. those two copies are yours – edit them freely (i read them fresh for every decision); git ignores them.

`board-settings.json` also holds your personal values, all optional:

| key | what it does |
|---|---|
| `agents` | which CLI my own runs use (decider, reviews, new threads): `claude` or `codex` |
| `codex_model` | the model codex threads use (empty: codex's own default) |
| `codex_dirs` | extra folders codex threads may write in |
| `github_owner` | the github organisation new repos go under (empty: agents ask) |
| `protected_setup` | machine setup agents never change, e.g. `the Ubuntu setup` |
| `ledger` | a notes file with the history of all threads, named to the orchestrator |

## 🗂️ where things live

| path | what |
|---|---|
| `server.py` | starts me |
| `board/` | the server: state, runs, decisions, HTTP |
| `index.html`, `static/` | the page |
| `codex_runner.py`, `perm_mcp.py` | glue for the agent CLIs and permission cards |
| `prompts/`, `orchestrator-prompt.md` | what the orchestrator and decision engine are told |
| `data/` | your threads – private, never committed |

## 🛡️ safety notes

- i listen on localhost only and check `Host` and `Origin` on every request. only the signed-in browser counts as you; other programs (the orchestrator's `curl`, your agents) may only send messages and propose threads.
- permission answers go only to the process that asked (it proves itself with a secret it never writes down).
- agents read files freely only inside their own folder; anything that looks like a key or a sign-in (`.env`, `.ssh`, `*.pem`, cli credentials …) always gets a card.
- agents run with **your** account and rights. read the permission rules before you let them loose on anything that matters.
- `data/` holds full transcripts. keep it out of git and out of shared folders.

## 🧪 tests

```
uv run --with pytest python -m pytest tests -q -p no:cacheprovider
uvx ruff check .
uvx mypy
```

## 📄 license

MIT – see [LICENSE](LICENSE).

---

👉 >> start me, write a first task, or pick an action below:
[open an issue](../../issues) · [read authority.example.md](authority.example.md) · [tweak board-settings.example.json](board-settings.example.json)
