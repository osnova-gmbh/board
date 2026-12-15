# Working on Board

Claude, Codex, Antigravity and Pi should follow these rules.

- Start at `server.py`. Keep new application modules flat in `board/`. Only introduce subpackages when explicitly specified. Browser assets live in `static/`, agent instructions in `prompts/`.
- Keep the UI minimal. Never add unrequested chrome, buttons or banners. Exercise real interactions with Playwright in `tests/browser/`. Performance and scale assertions belong in `tests/browser/test_ui_e2e.py`.
- Any PR adding a new tab or major view MUST add a `capture(...)` call in `tests/browser/test_ui_e2e.py`.
- Test observable behavior through HTTP, disk, browser or real function calls. Isolate test state with a temporary `BOARD_DATA`. Avoid source greps and mocking the entire flow. Never silently skip a failure.
- Release `store.lock` before subprocess or network I/O. Use `["git", *config.GIT_SAFE, ...]` for Git commands. Keep review engines read-only. Sanitize untrusted external text with `board/fence.py` before it enters prompts.
- See [merge queue setup and red-main recovery](docs/merge-queue.md) before changing how PRs land.
- Run these checks locally before pushing. Install Playwright and its Chromium browser for the browser suite.

```sh
ruff check .
mypy
node --check static/board.js
python -I scripts/check_encoding.py
BOARD_POLICY=strict python -I tests/test_signals_telemetry_review_wave5b.py
pytest tests --ignore=tests/browser -q -p no:cacheprovider
pytest tests/browser/ -vs
```
