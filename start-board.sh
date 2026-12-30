#!/bin/sh
# Starts the board on http://127.0.0.1:7820 and opens it in your browser (macOS and linux).
# Python 3.11+: prefer the project's synchronized environment, then uv, then PATH.
# The server opens the browser itself (open on macOS, xdg-open and friends on linux); BOARD_NO_BROWSER=1 skips that.
# BOARD_PORT and BOARD_DATA work as on windows.
cd "$(dirname "$0")" || exit 1

# deterministic installs: exactly what uv.lock pins (a stale lock fails loudly here instead of drifting)
if [ -f uv.lock ] && command -v uv >/dev/null 2>&1; then
    uv sync --locked >/dev/null || echo "uv sync --locked failed: run it by hand and read why (is uv.lock out of date?)." >&2
fi

PY=
if [ -x .venv/bin/python ] && .venv/bin/python -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    PY=.venv/bin/python
elif command -v uv >/dev/null 2>&1; then
    PY=$(uv python find 3.11 2>/dev/null)
fi
if [ -z "$PY" ]; then
    for p in python3 python; do
        if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
            PY=$p
            break
        fi
    done
fi
if [ -z "$PY" ]; then
    echo "the board needs python 3.11 or newer: install it (or uv, then: uv python install 3.11) and start again." >&2
    exit 1
fi
if [ "$(uname -s)" = "Linux" ] && [ "${BOARD_NO_BROWSER:-}" != "1" ] && ! command -v xdg-open >/dev/null 2>&1; then
    echo "xdg-open isn't installed, so your browser may not open by itself: open http://127.0.0.1:${BOARD_PORT:-7820}/" >&2
fi

exec "$PY" -I server.py
