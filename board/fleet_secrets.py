"""Credentials pushed to fleet machines from a vault, never stored on them (docs/fleet-secrets.md).

The controller (where the owner is signed in to the vault) reads each machine's GitHub and engine credentials from
the vault and writes them over SSH on the tailnet into the files the engines read, mode 600. Nothing on the machine
can read the vault. Nothing is written into the repository, a log or the board's database, and no value is ever
printed: a value lives in a `Secret`, whose str() and repr() are a placeholder, and it travels to the machine on
SSH's standard input, never on a command line.

`VaultSource` is the one seam: Azure Key Vault (`az keyvault secret show`) is its first implementation; an OpenBao
issuer can take its place without changing `push()` or the command line."""
from __future__ import annotations

import dataclasses
import json
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from board import config, engines
from datetime import UTC

# A tailnet host name: DNS labels only. Refusing anything else keeps a host from passing as an ssh option ("-o...")
# or from carrying shell text into the remote command.
HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62})(?:\.[a-z0-9](?:[a-z0-9-]{0,62}))*$")
# Key Vault secret names: letters, digits and dashes, 1 to 127.
SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,127}$")
SSH_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
HOME_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")

DEFAULT_NAMES = {"github": "github-token", engines.CLAUDE: "claude-token-{machine}", engines.CODEX: "codex-auth-{machine}"}
SECRETS_ENV = "/etc/board/secrets.env"
DROP_IN = "/etc/systemd/system/board.service.d/fleet-secrets.conf"
TIMER = "board-github-token"
REDACTED = "<secret>"


class FleetSecretsError(Exception):
    """A stop with a message for the owner. The message never holds a secret value."""


class SecretNotFound(FleetSecretsError):
    pass


class Secret:
    """A value that never shows itself: str(), repr() and f-strings give a placeholder; reveal() gives the value."""
    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __str__(self) -> str:
        return REDACTED

    __repr__ = __str__

    def __format__(self, spec: str) -> str:
        return REDACTED


class VaultSource(Protocol):
    """Where credentials come from. get() raises SecretNotFound for a name the vault doesn't have, and
    FleetSecretsError (without the value) for anything else."""
    name: str

    def get(self, secret_name: str) -> Secret: ...


Runner = Callable[..., subprocess.CompletedProcess]


def _run(argv: Sequence[str], *, stdin: bytes | None = None, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), input=stdin, capture_output=True, timeout=timeout, check=False)


def _resolve_az(az: Sequence[str]) -> list[str]:
    """On Windows the bare ``az`` is a ``.cmd`` wrapper that CreateProcess does not find, and ``shutil.which("az")``
    can pick the extensionless POSIX script ahead of it (WinError 193). Prefer az.cmd, then az.bat, az.exe, az.
    Anything else (empty, other platforms, an explicit path or command) is left as given."""
    argv = list(az)
    if sys.platform != "win32" or len(argv) != 1 or argv[0].lower() != "az":
        return argv
    return [shutil.which("az.cmd") or shutil.which("az.bat") or shutil.which("az.exe") or shutil.which("az") or argv[0]]


class KeyVaultSource:
    """Azure Key Vault through the az CLI, with the sign-in already on the controller (the owner's own or a
    controller service principal with `Key Vault Secrets User` on this vault only)."""

    def __init__(self, vault: str, *, az: Sequence[str] = ("az",), runner: Runner = _run) -> None:
        if not re.fullmatch(r"[A-Za-z0-9-]{3,24}", vault or ""):
            raise FleetSecretsError(f"fleet.vault {vault!r} is not a Key Vault name (3 to 24 letters, digits, dashes)")
        self.name = f"Key Vault {vault}"
        self.vault = vault
        self.az = _resolve_az(az)
        self.runner = runner

    def get(self, secret_name: str) -> Secret:
        return self._read(secret_name, active_only=False)

    def get_active(self, secret_name: str) -> Secret:
        return self._read(secret_name, active_only=True)

    def _read(self, secret_name: str, *, active_only: bool) -> Secret:
        if not SECRET_NAME_RE.fullmatch(secret_name):
            raise FleetSecretsError(f"{secret_name!r} is not a Key Vault secret name")
        query = "[value,attributes.enabled,attributes.expires,attributes.notBefore]" if active_only else "value"
        argv = [*self.az, "keyvault", "secret", "show", "--vault-name", self.vault, "--name", secret_name,
                "--query", query, "--output", "json" if active_only else "tsv", "--only-show-errors"]
        try:
            done = self.runner(argv)
        except (OSError, subprocess.SubprocessError) as e:
            raise FleetSecretsError(f"az could not run ({type(e).__name__}): is the Azure CLI installed?") from None
        if done.returncode != 0:
            err = _text(done.stderr)
            if "SecretNotFound" in err or "was not found" in err:
                raise SecretNotFound(f"{secret_name} is not in {self.name}")
            if "az login" in err:
                raise FleetSecretsError("Please run 'az login'")
            raise FleetSecretsError(f"az could not read {secret_name} from {self.name}: exit {done.returncode}")
        value = _text(done.stdout).rstrip("\r\n")
        if active_only:
            from datetime import datetime

            now = datetime.now(UTC)
            try:
                value, enabled, expires, start = json.loads(value)
                if enabled is not True or not isinstance(value, str):
                    raise ValueError
                if expires is not None and datetime.fromisoformat(expires) <= now:
                    raise ValueError
                if start is not None and datetime.fromisoformat(start) > now:
                    raise ValueError
            except (TypeError, ValueError):
                raise FleetSecretsError("invalid or inactive vault secret") from None
        if not value:
            raise FleetSecretsError(f"{secret_name} in {self.name} is empty")
        return Secret(value)


def _text(b: bytes | str | None) -> str:
    if b is None:
        return ""
    return b if isinstance(b, str) else b.decode("utf-8", "replace")


# ---------------------------------------------------------------- settings


@dataclasses.dataclass(frozen=True)
class FleetSettings:
    vault: str
    ssh_user: str = "root"
    board_user: str = "board"
    board_home: str = ""  # "": the board user's home under /home, as setup-server.sh makes it
    refresh_url: str = ""
    names: dict[str, str] = dataclasses.field(default_factory=lambda: dict(DEFAULT_NAMES))


def fleet_settings(raw: dict[str, Any] | None = None) -> FleetSettings:
    """board-settings.json "fleet". The vault has no default: without it the push stops here."""
    fleet = config.setting("fleet", {}) if raw is None else raw
    if not isinstance(fleet, dict):
        fleet = {}
    vault = str(fleet.get("vault") or "").strip()
    if not vault:
        raise FleetSecretsError(
            'board-settings.json has no "fleet": {"vault": "<Key Vault name>"}. Set the vault that holds the fleet\'s '
            "credentials there; there is no default, so nothing was read or pushed.")
    names = dict(DEFAULT_NAMES)
    names.update({k: str(v) for k, v in (fleet.get("secret_names") or {}).items() if k in DEFAULT_NAMES and v})
    board_user = str(fleet.get("board_user") or "board")
    s = FleetSettings(vault=vault, ssh_user=str(fleet.get("ssh_user") or "root"), board_user=board_user,
                      board_home=str(fleet.get("board_home") or posixpath.join("/home", board_user)).rstrip("/"),
                      refresh_url=str(fleet.get("refresh_url") or "").strip(), names=names)
    for label, v in (("fleet.ssh_user", s.ssh_user), ("fleet.board_user", s.board_user)):
        if not SSH_USER_RE.fullmatch(v):
            raise FleetSecretsError(f"{label} {v!r} is not a user name")
    if not HOME_RE.fullmatch(s.board_home) or ".." in s.board_home:
        raise FleetSecretsError(f"fleet.board_home {s.board_home!r} is not an absolute path")
    if s.refresh_url and not re.fullmatch(r"https?://[A-Za-z0-9.:\[\]-]+(/[A-Za-z0-9._~/-]*)?", s.refresh_url):
        raise FleetSecretsError(f"fleet.refresh_url {s.refresh_url!r} is not a plain http(s) address")
    return s


def check_host(host: str) -> str:
    h = (host or "").strip().lower().rstrip(".")
    if not HOST_RE.fullmatch(h):
        raise FleetSecretsError(f"{host!r} is not a tailnet host name")
    return h


def machine_name(host: str) -> str:
    """The machine's name in the vault: the host's first label (board-3.tail0000.ts.net: board-3)."""
    return check_host(host).split(".", 1)[0]


# ---------------------------------------------------------------- what goes where


@dataclasses.dataclass(frozen=True)
class RemoteFile:
    path: str
    owner: str
    mode: str
    content: bytes
    keep_others: tuple[str, ...] = ()  # an env file: keep its other lines, replace these keys
    what: str = ""


def _one_line(secret: Secret, label: str) -> str:
    v = secret.reveal()
    if any(c in v for c in "\r\n\0") or v != v.strip():
        raise FleetSecretsError(f"{label} holds a line break or spaces at its ends; fix it in the vault")
    return v


def _env_quote(v: str) -> str:
    # systemd EnvironmentFile: double quotes, with \ and " escaped
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def gh_hosts(token: Secret, user: str) -> bytes:
    """~/.config/gh/hosts.yml: gh (and git through `gh auth setup-git`) reads the token from here, so a fresh token
    takes effect without a restart of the board."""
    t = _one_line(token, "the GitHub token")
    return (f"github.com:\n    git_protocol: https\n    users:\n        {user}:\n            oauth_token: {json.dumps(t)}\n"
            f"    user: {user}\n    oauth_token: {json.dumps(t)}\n").encode()


def github_files(s: FleetSettings, token: Secret) -> list[RemoteFile]:
    return [RemoteFile(f"{s.board_home}/.config/gh/hosts.yml", s.board_user, "600", gh_hosts(token, s.board_user),
                       what="GitHub token for gh and git")]


def plan(source: VaultSource, s: FleetSettings, host: str) -> tuple[list[RemoteFile], list[str]]:
    """The files for one machine, read from the vault. Returns (files, notes); notes never hold values."""
    machine = machine_name(host)
    names = {k: v.replace("{machine}", machine) for k, v in s.names.items()}
    notes: list[str] = []
    files = github_files(s, source.get(names["github"]))
    claude = _one_line(source.get(names[engines.CLAUDE]), names[engines.CLAUDE])
    files.append(RemoteFile(SECRETS_ENV, "root", "600", f"CLAUDE_CODE_OAUTH_TOKEN={_env_quote(claude)}\n".encode(),
                            keep_others=("CLAUDE_CODE_OAUTH_TOKEN",), what="Claude token (board.service environment)"))
    files.append(RemoteFile(DROP_IN, "root", "644",
                            f"# Written by scripts/fleet_secrets.py: the engine tokens pushed from the vault\n"
                            f"[Service]\nEnvironmentFile=-{SECRETS_ENV}\n".encode(), what="board.service reads secrets.env"))
    try:
        codex = source.get(names[engines.CODEX]).reveal()
    except SecretNotFound:
        notes.append(f"{names[engines.CODEX]} is not in {source.name}: Codex keeps its own device sign-in on {machine}")
    else:
        try:
            json.loads(codex)
        except ValueError:
            raise FleetSecretsError(f"{names[engines.CODEX]} is not a Codex auth.json (not JSON)") from None
        files.append(RemoteFile(f"{s.board_home}/.codex/auth.json", s.board_user, "600", codex.encode(),
                                what="Codex sign-in (this machine's own copy)"))
    return files, notes


def timer_files(s: FleetSettings, host: str) -> list[RemoteFile]:
    """The machine's timer that asks the controller for a fresh GitHub token before the hour ends. The machine holds
    no credential for this: the controller answers over the tailnet and knows the caller by its tailnet identity."""
    script = f"""#!/bin/sh
# Written by scripts/fleet_secrets.py: fetch a fresh GitHub token from the fleet controller (docs/fleet-secrets.md).
# The token goes to gh's hosts.yml only (mode 600); nothing is printed.
set -eu
umask 077
d={shlex.quote(s.board_home)}/.config/gh
mkdir -p "$d"
t=$(mktemp "$d/.token.XXXXXX")
trap 'rm -f "$t"' EXIT
curl -fsS --max-time 30 {shlex.quote(s.refresh_url.rstrip('/') + '/github-token?host=' + host)} -o "$t"
tok=$(head -n 1 "$t")
[ -n "$tok" ] || {{ echo "the controller sent no token"; exit 1; }}
cat > "$t" <<EOF
github.com:
    git_protocol: https
    users:
        {s.board_user}:
            oauth_token: "$tok"
    user: {s.board_user}
    oauth_token: "$tok"
EOF
chmod 600 "$t"
mv -f "$t" "$d/hosts.yml"
trap - EXIT
echo "GitHub token refreshed"
"""
    service = (f"[Unit]\nDescription=Board: fresh GitHub token from the fleet controller\nAfter=network-online.target\n\n"
               f"[Service]\nType=oneshot\nUser={s.board_user}\nExecStart=/usr/local/sbin/{TIMER}-refresh\n")
    timer = ("[Unit]\nDescription=Board: GitHub token before the hour ends\n\n[Timer]\nOnBootSec=5min\n"
             "OnUnitActiveSec=45min\nRandomizedDelaySec=2min\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n")
    return [RemoteFile(f"/usr/local/sbin/{TIMER}-refresh", "root", "755", script.encode(), what="token refresh script"),
            RemoteFile(f"/etc/systemd/system/{TIMER}.service", "root", "644", service.encode(), what="refresh service"),
            RemoteFile(f"/etc/systemd/system/{TIMER}.timer", "root", "644", timer.encode(), what="refresh timer")]


def write_command(f: RemoteFile, owner_group: str) -> str:
    """The remote shell command that writes one file from standard input: a temporary file next to it, mode and owner
    set before it takes the real name, so the value is never readable by anyone else, even for a moment. An env file
    keeps its other lines. Only paths are on the command line; the value is on stdin."""
    p = shlex.quote(f.path)
    d = shlex.quote(f.path.rsplit("/", 1)[0] or "/")
    keep = ""
    if f.keep_others:
        pattern = shlex.quote("^(" + "|".join(re.escape(k) for k in f.keep_others) + ")=")
        keep = f"if [ -f {p} ]; then grep -v -E {pattern} {p} || true; fi; "
    return (f"set -eu; umask 077; mkdir -p {d}; t=$(mktemp {d}/.fleet.XXXXXX); trap 'rm -f \"$t\"' EXIT; "
            f"{{ {keep}cat; }} > \"$t\"; chmod {f.mode} \"$t\"; chown {owner_group} \"$t\"; mv -f \"$t\" {p}; trap - EXIT")


# ---------------------------------------------------------------- push


class Redactor:
    """Takes out every value read from the vault (and, for a JSON value, each string in it) before any text reaches
    the screen. Wraps the source, so whatever push() reads is known to it."""

    def __init__(self, source: VaultSource) -> None:
        self.source = source
        self.name = source.name
        self.values: list[str] = []

    def get(self, secret_name: str) -> Secret:
        secret = self.source.get(secret_name)
        v = secret.reveal()
        found = [v, json.dumps(v)[1:-1]]
        try:
            found += _strings(json.loads(v))
        except ValueError:
            pass
        self.values = sorted({x for x in [*self.values, *found] if len(x) >= 4}, key=len, reverse=True)
        return secret

    def __call__(self, text: str) -> str:
        for v in self.values:
            text = text.replace(v, REDACTED)
        return text


def _strings(o: Any) -> list[str]:
    if isinstance(o, str):
        return [o]
    if isinstance(o, dict):
        return [s for v in o.values() for s in _strings(v)]
    if isinstance(o, list):
        return [s for v in o for s in _strings(v)]
    return []


@dataclasses.dataclass
class PushResult:
    host: str
    lines: list[str]
    ok: bool


def push(source: VaultSource, s: FleetSettings, host: str, *, ssh: Sequence[str] = ("ssh",), runner: Runner = _run,
         github_only: bool = False, say: Callable[[str], None] = print) -> PushResult:
    """Read one machine's credentials from the vault and write them to it over SSH. Everything said goes through
    say(), redacted; a failure stops this host with a message and no value."""
    host = check_host(host)
    redact = Redactor(source)
    source = redact
    if github_only:
        names = {k: v.replace("{machine}", machine_name(host)) for k, v in s.names.items()}
        files, notes = github_files(s, source.get(names["github"])), list[str]()
    else:
        files, notes = plan(source, s, host)
    lines: list[str] = []

    def tell(line: str) -> None:
        line = redact(f"{host}: {line}")
        lines.append(line)
        say(line)

    base = [*ssh, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-l", s.ssh_user, "--", host]
    if not github_only and s.refresh_url:
        files += timer_files(s, host)
    for f in files:
        group = s.board_user if f.owner == s.board_user else "root"
        cmd = write_command(f, f"{f.owner}:{group}")
        try:
            done = runner([*base, cmd], stdin=f.content)
        except (OSError, subprocess.SubprocessError) as e:
            tell(f"ssh could not run ({type(e).__name__})")
            return PushResult(host, lines, False)
        if done.returncode != 0:
            err = _text(done.stderr).strip().splitlines()
            tell(f"could not write {f.path} (ssh exit {done.returncode}): {err[-1][:300] if err else 'no message'}")
            return PushResult(host, lines, False)
        tell(f"wrote {f.path}, mode {f.mode} ({f.what})")
    after = []
    if not github_only:
        after.append("systemctl daemon-reload")
        if s.refresh_url:
            after.append(f"systemctl enable --now {TIMER}.timer")
    if after:
        done = runner([*base, "set -eu; " + "; ".join(after)], stdin=b"")
        if done.returncode != 0:
            err = _text(done.stderr).strip().splitlines()
            tell(f"systemctl failed (exit {done.returncode}): {err[-1][:300] if err else 'no message'}")
            return PushResult(host, lines, False)
    for n in notes:
        tell(n)
    if not github_only:
        tell(f"GitHub refresh timer {'on (' + TIMER + '.timer, every 45 min)' if s.refresh_url else 'off: no fleet.refresh_url; refresh from the controller with `fleet_secrets.py refresh`'}")
        tell("restart the board when it is idle for the Claude token to take effect")
    return PushResult(host, lines, True)
