#!/bin/sh
# Safely updates this checkout from its upstream branch and restarts the board (linux and macOS).
#   ./update-board.sh [--non-interactive] [--check] [--wait-timeout SECONDS]
# BOARD_PORT (7820) and BOARD_DATA (./data) work as for start-board.sh. The branch is the checkout's own upstream (main or staging).
# Steps: refuse a dirty tree, wait until no thread has a live run (read from BOARD_DATA/board.db), fetch, fast-forward only,
# py_compile + node --check, restart gracefully (the board saves its state itself), wait for /api/health, confirm the threads that were active are still there.
# --check changes nothing: it reports tree, upstream, active runs and whether an update is waiting.
# Without --non-interactive it pauses before closing, so a double-click window stays readable.
cd "$(dirname "$0")" || exit 1
HERE=$(pwd)
NONINTERACTIVE=0; CHECK=0; WAIT_TIMEOUT=${BOARD_UPDATE_WAIT:-10800}
while [ $# -gt 0 ]; do
    case "$1" in
        --non-interactive) NONINTERACTIVE=1 ;;
        --check) CHECK=1 ;;
        --wait-timeout) shift; WAIT_TIMEOUT=${1:-}; ;;
        *) echo "unknown option: $1" >&2; exit 64 ;;
    esac
    shift
done
case "$WAIT_TIMEOUT" in ''|*[!0-9]*) echo "--wait-timeout wants a number of seconds" >&2; exit 64 ;; esac
PORT=${BOARD_PORT:-7820}
DATA=${BOARD_DATA:-$HERE/data}
export BOARD_DATA="$DATA"

finish() {
    code=$1
    if [ "$NONINTERACTIVE" != 1 ] && [ -t 0 ]; then printf 'Press Enter to close. '; read -r _ || true; fi
    exit "$code"
}
fail() { echo "update-board: $*" >&2; finish 1; }
say() { echo "update-board: $*"; }

PY=
if command -v uv >/dev/null 2>&1; then PY=$(uv python find 3.11 2>/dev/null); fi
if [ -z "$PY" ]; then
    for p in python3 python; do
        if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then PY=$p; break; fi
    done
fi
[ -n "$PY" ] || fail "python 3.11 or newer is needed"
command -v git >/dev/null 2>&1 || fail "git is not installed"

health() { "$PY" -I -c '
import json,sys,urllib.request
try:
    r=urllib.request.urlopen("http://127.0.0.1:%s/api/health"%sys.argv[1],timeout=3)
    d=json.load(r); sys.exit(0 if r.status==200 and d.get("ok") else 1)
except Exception: sys.exit(1)' "$PORT"; }
running_sha() { "$PY" -I -c '
import json,sys,urllib.request
print(json.load(urllib.request.urlopen("http://127.0.0.1:%s/api/health"%sys.argv[1],timeout=3)).get("running",""))' "$PORT" 2>/dev/null; }
port_owner() {
    if command -v lsof >/dev/null 2>&1; then lsof -t -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | sort -u
    elif command -v ss >/dev/null 2>&1; then ss -ltnp "sport = :$PORT" 2>/dev/null | sed -n 's/.*pid=\([0-9]*\).*/\1/p' | sort -u; fi
}
restart_request() { "$PY" -I -c '
import sys,urllib.request
try:
    req=urllib.request.Request("http://127.0.0.1:%s/api/restart"%sys.argv[1],data=b"{}",method="POST",headers={"Content-Type":"application/json","Origin":"http://127.0.0.1:%s"%sys.argv[1]})
    sys.exit(0 if urllib.request.urlopen(req,timeout=10).status==200 else 1)
except Exception: sys.exit(1)' "$PORT"; }
active() { "$PY" -I scripts/running_threads.py --data "$DATA"; }   # exit 2 = database unreadable

# 1. the checkout
[ -z "$(git status --porcelain --untracked-files=no)" ] || fail "the working tree has uncommitted changes; commit or stash them first"
UPSTREAM=$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null) || fail "this branch has no upstream"
BRANCH=$(git rev-parse --abbrev-ref HEAD)
say "branch $BRANCH, upstream $UPSTREAM, port $PORT, data $DATA"
REMOTE=${UPSTREAM%%/*}
git fetch --quiet "$REMOTE" || fail "git fetch failed"
OLD=$(git rev-parse HEAD); NEW=$(git rev-parse '@{u}')
git merge-base --is-ancestor "$OLD" "$NEW" || { [ "$OLD" = "$NEW" ] || fail "cannot fast-forward $BRANCH to $UPSTREAM (local commits or diverged history)"; }
if [ "$OLD" = "$NEW" ]; then say "already up to date at $(echo "$OLD" | cut -c1-7)"; else say "update waiting: $(echo "$OLD" | cut -c1-7) -> $(echo "$NEW" | cut -c1-7)"; fi

# 2. what is running
if health; then UP=1; else UP=0; fi
IDS=$(active); RC=$?
if [ $RC -ne 0 ]; then
    if [ "$UP" = 1 ]; then fail "the board is running but $DATA/board.db is unreadable; not touching it"; fi
    IDS=
fi
say "board $([ "$UP" = 1 ] && echo running || echo stopped); active threads: ${IDS:-none}"
if [ "$CHECK" = 1 ]; then say "check only: nothing changed"; finish 0; fi

# 3. wait for quiet (a new run can start while we wait, so look again right before stopping)
DEADLINE=$(( $(date +%s) + WAIT_TIMEOUT ))
while [ "$UP" = 1 ] && [ -n "$IDS" ]; do
    [ "$(date +%s)" -lt "$DEADLINE" ] || fail "runs still going after ${WAIT_TIMEOUT}s: $IDS"
    say "waiting for runs to finish: $IDS"
    sleep 10
    IDS=$(active) || fail "board.db became unreadable"
done
BEFORE=$IDS

# 4. fast-forward, validate, roll back if broken
if [ "$OLD" != "$NEW" ]; then
    git merge --ff-only --quiet '@{u}' || fail "fast-forward failed"
    BAD=
    "$PY" -I -m compileall -q -x '(tests|node_modules|\.git)' server.py board >/dev/null 2>&1 || BAD="python files do not compile"
    if [ -z "$BAD" ]; then
        if command -v node >/dev/null 2>&1; then node --check static/board.js >/dev/null 2>&1 || BAD="static/board.js fails node --check"
        else say "node not found: skipping the board.js syntax check"; fi
    fi
    if [ -n "$BAD" ]; then
        git reset --keep "$OLD" >/dev/null 2>&1
        fail "$BAD in $(echo "$NEW" | cut -c1-7); rolled back to $(echo "$OLD" | cut -c1-7), board left as it was"
    fi
    say "updated to $(git rev-parse --short HEAD), syntax checks passed"
fi

# 5. restart
if [ "$UP" = 1 ]; then
    if [ "$OLD" = "$NEW" ]; then say "nothing new; the board keeps running"; finish 0; fi
    IDS=$(active) || fail "board.db became unreadable"
    [ -z "$IDS" ] || { BEFORE=$IDS; say "a run started meanwhile ($IDS); the board resumes it after the restart"; }
    # ask the board to restart itself: it saves its state, starts the new process and re-attaches the agents. Only when it
    # does not answer (an old board, a stuck one) is the process that owns the port stopped by hand, SIGTERM then SIGKILL.
    if restart_request; then
        say "the board is restarting itself (state saved first)"
    else
        say "the board did not accept a restart request; stopping it by process id"
        PIDS=$(port_owner)
        [ -n "$PIDS" ] || fail "cannot find the process listening on port $PORT; restart the board by hand"
        kill $PIDS 2>/dev/null
        for _ in $(seq 1 30); do [ -z "$(port_owner)" ] && break; sleep 1; done
        [ -z "$(port_owner)" ] || { kill -9 $(port_owner) 2>/dev/null; sleep 2; }
        [ -z "$(port_owner)" ] || fail "port $PORT is still in use after stopping the server; not starting a second one"
        mkdir -p "$DATA/logs"
        BOARD_NO_BROWSER=1 nohup sh ./start-board.sh >>"$DATA/logs/update-board.log" 2>&1 &
    fi
else
    mkdir -p "$DATA/logs"
    BOARD_NO_BROWSER=1 nohup sh ./start-board.sh >>"$DATA/logs/update-board.log" 2>&1 &
fi

# 6. health
WANT=$(git rev-parse HEAD | cut -c1-7)
for _ in $(seq 1 90); do
    sleep 2
    if health && [ "$(running_sha)" = "$WANT" ]; then OK=1; break; fi
done
[ "${OK:-0}" = 1 ] || fail "the board did not report health on commit $WANT within 3 minutes (see $DATA/logs)"
say "board healthy on port $PORT at $WANT"

# 7. previously active threads: each must still exist, and one that was running must run again (agent process alive)
if [ -n "$BEFORE" ]; then
    LIST=$(echo "$BEFORE" | paste -sd, -)
    for _ in $(seq 1 30); do
        STATES=$("$PY" -I scripts/running_threads.py --data "$DATA" --states "$LIST") || fail "board.db unreadable after the restart"
        echo "$STATES" | grep -q '=running-dead$' || break
        sleep 3
    done
    for tid in $(echo "$BEFORE"); do
        echo "$STATES" | grep -q "^$tid=" || fail "thread $tid is missing after the restart"
        ! echo "$STATES" | grep -q "^$tid=running-dead$" || fail "thread $tid says running but its agent process is gone after the restart"
    done
    say "threads that were active, now: $(echo "$STATES" | tr '\n' ' ')"
fi
say "done"
finish 0
