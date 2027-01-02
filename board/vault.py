"""Secret values and vault access shared by credential consumers without loading provisioning."""
from __future__ import annotations

from collections.abc import Callable, Sequence
import re
import shutil
import subprocess
import sys
from typing import Protocol

# Key Vault secret names: letters, digits and dashes, 1 to 127.
SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,127}$")
REDACTED = "<secret>"


class VaultError(Exception):
    """A stop with a message for the owner. The message never holds a secret value."""


class SecretNotFound(VaultError):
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
    VaultError (without the value) for anything else."""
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
            raise VaultError(f"fleet.vault {vault!r} is not a Key Vault name (3 to 24 letters, digits, dashes)")
        self.name = f"Key Vault {vault}"
        self.vault = vault
        self.az = _resolve_az(az)
        self.runner = runner

    def get(self, secret_name: str) -> Secret:
        if not SECRET_NAME_RE.fullmatch(secret_name):
            raise VaultError(f"{secret_name!r} is not a Key Vault secret name")
        argv = [*self.az, "keyvault", "secret", "show", "--vault-name", self.vault, "--name", secret_name,
                "--query", "value", "--output", "tsv", "--only-show-errors"]
        try:
            done = self.runner(argv)
        except (OSError, subprocess.SubprocessError) as e:
            raise VaultError(f"az could not run ({type(e).__name__}): is the Azure CLI installed?") from None
        if done.returncode != 0:
            err = _text(done.stderr)
            if "SecretNotFound" in err or "was not found" in err:
                raise SecretNotFound(f"{secret_name} is not in {self.name}")
            # az's error text names the problem (no sign-in, no access), never a secret's value
            hint = err.strip().splitlines()[-1][:300] if err.strip() else f"exit {done.returncode}"
            raise VaultError(f"az could not read {secret_name} from {self.name}: {hint}")
        value = _text(done.stdout).rstrip("\r\n")
        if not value:
            raise VaultError(f"{secret_name} in {self.name} is empty")
        return Secret(value)


def _text(b: bytes | str | None) -> str:
    if b is None:
        return ""
    return b if isinstance(b, str) else b.decode("utf-8", "replace")
