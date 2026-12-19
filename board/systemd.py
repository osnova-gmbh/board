"""Telling systemd which process is the board, when the board runs as a service (deploy/linux/board.service).

The board restarts itself by starting a fresh process and ending its own (runs._restart_board). Under systemd the
ending would count as the service's end: systemd would stop the unit and, by default, end the fresh board with it.
So, before it ends, the old board names the new process as the service's main process (sd_notify "MAINPID=",
allowed by NotifyAccess=main in the unit). Without $NOTIFY_SOCKET (not under systemd, or on Windows) this does
nothing."""
import os
import socket


def notify(text: str) -> bool:
    """Send one sd_notify message; True when it was sent."""
    path = os.environ.get("NOTIFY_SOCKET") or ""
    if not path or not hasattr(socket, "AF_UNIX") or path[0] not in "/@":
        return False
    addr = "\0" + path[1:] if path[0] == "@" else path              # "@": an abstract socket
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:   # type: ignore[attr-defined,unused-ignore]
            s.connect(addr)
            s.sendall(text.encode())
        return True
    except OSError:
        return False


def hand_over(pid: int) -> bool:
    """The process `pid` is the board from now on (a restart)."""
    return notify(f"MAINPID={int(pid)}")
