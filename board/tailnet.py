"""The owner's laptop and phone, reaching a board on a server through Tailscale Serve (docs/vps.md).

The board listens on 127.0.0.1 only, and a request that comes through a proxy on that address is the proxy's: the
operating system names the proxy as the caller, never the browser behind it. So a reverse proxy normally gets
nothing (board/peers.py can't see past it, and the board refuses whom it can't name). This module makes one exception
on Linux, and only when the owner switches it on:

- tailscaled (root) proxies the request: the client's end of the connection belongs to the proxy's user id (0 by
  default), and the board runs as a different user. An agent run of this board runs as the board's user and can't
  open a socket as root, so it can't pass for the proxy;
- the request names the board's tailnet host (`BOARD_TAILNET_HOST`, e.g. board-1.tail1234.ts.net);
- Tailscale Serve says which tailnet user sent it (`Tailscale-User-Login`, which it sets and strips from what the
  client sent; it sets none for a tagged device or a Funnel request), and that user is in `BOARD_TAILNET_USERS`;
- the device it came from (`X-Forwarded-For`, which Serve also sets) is a tailnet address that is not this server's
  own: an agent on the server that calls the board's tailnet name would come from the server's own address.

Such a request counts as the owner's browser (or, with a mobile credential, the app): the same as a click on
127.0.0.1. Anything else that comes from the proxy is still refused as before. Not done: no wall against root on the
server, or against a board run as root (then everything passes as the proxy, so the check is off)."""
import ipaddress
import os
import pathlib
import socket
import sys
from typing import Any

TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def host() -> str:
    """The board's tailnet name, lower case, or "" when this is off."""
    return (os.environ.get("BOARD_TAILNET_HOST") or "").strip().lower().rstrip(".")


def users() -> set[str]:
    return {u.strip().lower() for u in (os.environ.get("BOARD_TAILNET_USERS") or "").split(",") if u.strip()}


def proxy_uid() -> int:
    try:
        return int(os.environ.get("BOARD_TAILNET_PROXY_UID") or 0)
    except ValueError:
        return -1


def enabled() -> bool:
    return sys.platform.startswith("linux") and bool(host()) and bool(users())


def origin() -> str:
    return f"https://{host()}" if enabled() else ""


def socket_uid(client_port: int, server_port: int) -> int | None:
    """The user id that owns the client's end of a 127.0.0.1 connection to server_port (Linux, /proc/net/tcp), or
    None when there is no such connection."""
    try:
        lines = pathlib.Path("/proc/net/tcp").read_text().splitlines()[1:]
    except OSError:
        return None
    for ln in lines:
        f = ln.split()
        if len(f) > 7 and f[3] == "01" and f[1] == f"0100007F:{client_port:04X}" and f[2] == f"0100007F:{server_port:04X}":
            try:
                return int(f[7])
            except ValueError:
                return None
    return None


def is_local(ip: str) -> bool:
    """True when this machine holds the address (it can bind it)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return True
    fam = socket.AF_INET6 if addr.version == 6 else socket.AF_INET
    try:
        with socket.socket(fam, socket.SOCK_DGRAM) as s:
            s.bind((ip, 0))
        return True
    except OSError:
        return False


def _one(headers: Any, name: str) -> str:
    got = headers.get_all(name, []) if hasattr(headers, "get_all") else [v for k, v in headers.items() if k.lower() == name.lower()]
    return got[0].strip() if len(got) == 1 else ""


def device(headers: Any, client: Any, server_port: int) -> str:
    """"tailnet:<login>" when this request is the owner's, through Tailscale Serve, as the module's text says; else ""."""
    if sys.platform == "win32" or not enabled() or not isinstance(client, tuple) or len(client) < 2:
        return ""
    if (_one(headers, "Host").lower().removesuffix(":443")) != host():
        return ""
    if str(client[0]) not in ("127.0.0.1", "::ffff:127.0.0.1"):
        return ""
    uid = proxy_uid()
    if uid < 0 or os.geteuid() == uid or socket_uid(int(client[1]), int(server_port)) != uid:
        return ""
    login = _one(headers, "Tailscale-User-Login").lower()
    if not login or login not in users():
        return ""
    src = _one(headers, "X-Forwarded-For")
    try:
        addr = ipaddress.ip_address(src)
    except ValueError:
        return ""
    if addr not in (TAILNET_V4 if addr.version == 4 else TAILNET_V6) or is_local(src):
        return ""
    return "tailnet:" + login
