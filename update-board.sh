#!/bin/sh
# Safely updates this checkout from its upstream branch and restarts the board (linux and macOS).
#   ./update-board.sh [--non-interactive] [--check] [--wait-timeout SECONDS]
# BOARD_PORT (7820) and BOARD_DATA (./data) work as for start-board.sh. The branch is the checkout's own upstream (main or staging).
# Steps: refuse a dirty tree, wait until no thread has a live run (read from BOARD_DATA/board.db), fetch, fast-forward only,
# py_compile + node --check, restart, wait for /api/health (rolled back to the old commit and restarted when it fails),
# confirm the threads that were active are still there. BOARD_UPDATE_HEALTH_TRIES: health checks, 2 s apart (90).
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
export BOARD_DATA="$DATA" BOARD_PORT="$PORT"
unset UV_PROJECT_ENVIRONMENT

finish() {
    code=$1
    if [ "$NONINTERACTIVE" != 1 ] && [ -t 0 ]; then printf 'Press Enter to close. '; read -r _ || true; fi
    exit "$code"
}
fail() { echo "update-board: $*" >&2; finish 1; }
say() { echo "update-board: $*"; }

PY=
if [ -x .venv/bin/python ]; then PY=.venv/bin/python
elif command -v uv >/dev/null 2>&1; then PY=$(uv python find 3.11 2>/dev/null); fi
if [ -z "$PY" ]; then
    for p in python3 python; do
        if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then PY=$p; break; fi
    done
fi
[ -n "$PY" ] || fail "python 3.11 or newer is needed"
command -v git >/dev/null 2>&1 || fail "git is not installed"

control() {
    BOARD_CANARY=1 "$PY" -I -c 'import sys; sys.path.insert(0,sys.argv.pop(1)); from board.selfupdate import updater_cli; updater_cli()' "$HERE" "$@"
}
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
IDENTITY=$(control probe "$OLD") || fail "cannot verify Board identity or persistence on port $PORT"
if [ "$IDENTITY" = stopped ]; then UP=0; else UP=1; fi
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

# 4. Validate before stopping. Recheck the exact process even after a long wait.
if [ "$UP" = 1 ] && [ "$OLD" = "$NEW" ]; then say "nothing new; the board keeps running"; finish 0; fi
command -v uv >/dev/null 2>&1 || fail "uv is required to install locked dependencies"
WANT=$(echo "$NEW" | cut -c1-7)
PREV=$(echo "$OLD" | cut -c1-7)
if [ "$OLD" != "$NEW" ]; then
    control prepare "$NEW" || fail "validation failed on $WANT; rolled back to $PREV, board left as it was"
fi
if [ "$UP" = 1 ]; then
    IDS=$(active) || fail "board.db became unreadable"
    [ -z "$IDS" ] || BEFORE=$IDS
fi
control stop "$OLD" "$IDENTITY" || fail "could not confirm a durable stop; checkout unchanged"

# 5. Only accept or stop a Board from this launch. Never signal a port owner.
HEALTH_TRIES=${BOARD_UPDATE_HEALTH_TRIES:-90}
case "$HEALTH_TRIES" in ''|*[!0-9]*) HEALTH_TRIES=90 ;; esac
start_board() {
    uv sync --locked --quiet || return 1
    PY=.venv/bin/python
    TOKEN=$("$PY" -I -c 'import secrets; print(secrets.token_hex(16))') || return 1
    mkdir -p "$DATA/logs" || return 1
    BOARD_UPDATE_LAUNCH="$TOKEN" BOARD_NO_BROWSER=1 nohup sh ./start-board.sh </dev/null >>"$DATA/logs/update-board.log" 2>&1 &
    CHILD=$!
    for _ in $(seq 1 "$HEALTH_TRIES"); do
        sleep 2
        kill -0 "$CHILD" 2>/dev/null || return 1
        control healthy "$1" "$TOKEN" && return 0
    done
    control cleanup "$1" "$TOKEN" || fail "cannot verify failed launch; refusing rollback"
    for _ in $(seq 1 10); do
        kill -0 "$CHILD" 2>/dev/null || return 1
        sleep 1
    done
    fail "failed launch is still running; refusing rollback"
}

# 6. Restore the old revision, its environment and a verified running Board.
if ! git merge --ff-only --quiet "$NEW" || ! start_board "$NEW"; then
    [ "$OLD" != "$NEW" ] || fail "health check failed on $WANT (see $DATA/logs)"
    CURRENT=$(git rev-parse HEAD)
    if [ "$CURRENT" = "$NEW" ]; then
        git reset --keep "$OLD" || fail "rollback to $PREV failed"
    elif [ "$CURRENT" != "$OLD" ]; then
        fail "checkout changed unexpectedly; refusing rollback"
    fi
    start_board "$OLD" || fail "health check failed on $WANT; rolled back to $PREV, but it is not healthy either (see $DATA/logs)"
    fail "health check failed on $WANT; rolled back to $PREV and the board runs there again (see $DATA/logs)"
fi
say "board healthy on port $PORT at $WANT"

# 7. previously active threads: each must still exist, and one that was running must run again (agent process alive)
if [ -n "$BEFORE" ]; then
    LIST=$(echo "$BEFORE" | paste -sd, -)
    # the board brings cut-off threads back a few at a time (board/app.py RELAUNCH_PER_ROUND, RELAUNCH_GAP): allow for that
    N=$(echo "$BEFORE" | wc -l)
    for _ in $(seq 1 $(( (60 + 10 * N) / 3 ))); do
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
