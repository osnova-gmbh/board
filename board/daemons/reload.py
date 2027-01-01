"""Zero-downtime board-server reload on Linux: systemd socket activation and draining in-flight HTTP requests.

With board-server.socket (deploy/linux/daemons/) systemd owns the listening socket on 127.0.0.1:7820 and hands it
to board-server.service as fd 3 (the sd_listen_fds protocol). A restarted server adopts the same socket, so
connections arriving while it restarts queue in the kernel backlog instead of being refused. Before the old process
closes, RequestDrainTracker lets it wait, bounded, for the requests it is still answering.

Pure stdlib and importable on every platform: on Windows systemd_listen_fd always answers None.
"""
from collections.abc import Mapping, MutableMapping
import os
import socket
import sys
import threading

SD_LISTEN_FDS_START = 3
LISTEN_ENV = ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES")
DEFAULT_DRAIN_S = 5.0


def systemd_listen_fd(env: Mapping[str, str] | None = None, *, pid: int | None = None,
                      clear_env: bool = True) -> int | None:
    """The first socket systemd passed to this process (fd 3), or None when the process was not socket-activated,
    the variables were meant for another process (LISTEN_PID), or on Windows. With clear_env and os.environ, the
    LISTEN_* variables are removed so agents and restarts started from here never take them for their own."""
    source: Mapping[str, str] = os.environ if env is None else env
    found: int | None = None
    if sys.platform != "win32":
        want_pid = os.getpid() if pid is None else pid
        try:
            count = int(source.get("LISTEN_FDS", "0"))
        except ValueError:
            count = 0
        if source.get("LISTEN_PID", "").strip() == str(want_pid) and count >= 1:
            found = SD_LISTEN_FDS_START
    if clear_env and env is None:
        _strip_listen_env(os.environ)
    return found


def _strip_listen_env(environ: MutableMapping[str, str]) -> None:
    for key in LISTEN_ENV:
        environ.pop(key, None)


def adopt_listen_socket(fd: int) -> socket.socket:
    """The listening socket behind fd, marked non-inheritable so spawned agents never hold the board's port."""
    os.set_inheritable(fd, False)
    sock = socket.socket(fileno=fd)
    sock.setblocking(True)
    return sock


class RequestDrainTracker:
    """Counts the HTTP requests being answered. begin_drain marks that no new ones should start; wait_drained blocks
    until the count reaches zero or the timeout passes."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._count = 0
        self._draining = False

    def enter(self) -> None:
        with self._cond:
            self._count += 1

    def exit(self) -> None:
        with self._cond:
            self._count = max(0, self._count - 1)
            if self._count == 0:
                self._cond.notify_all()

    def begin_drain(self) -> None:
        with self._cond:
            self._draining = True

    @property
    def draining(self) -> bool:
        with self._cond:
            return self._draining

    def in_flight(self) -> int:
        with self._cond:
            return self._count

    def wait_drained(self, timeout_s: float) -> bool:
        """True when no request is in flight (at once when idle), False when timeout_s passed first."""
        with self._cond:
            return self._cond.wait_for(lambda: self._count == 0, timeout=max(0.0, timeout_s))


def reload_grace_seconds(env: Mapping[str, str] | None = None) -> float:
    """BOARD_RELOAD_DRAIN_S: how long a reloading server waits for in-flight requests (default 5 s, never negative)."""
    raw = (os.environ if env is None else env).get("BOARD_RELOAD_DRAIN_S", "")
    try:
        value = float(raw) if raw.strip() else DEFAULT_DRAIN_S
    except ValueError:
        value = DEFAULT_DRAIN_S
    if value != value:      # NaN
        value = DEFAULT_DRAIN_S
    return max(0.0, value)
