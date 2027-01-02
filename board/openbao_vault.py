"""OpenBao KV v2 as a `fleet_secrets.VaultSource`, the drop-in beside `KeyVaultSource` (`akv://`).

A reference is `openbao://<mount>/<secret-path>[#<field>]` (field defaults to `value`). The source reads
`<addr>/v1/<mount>/data/<secret-path>` with a token it holds only in memory. Auth comes from the environment, never
from the reference: `BAO_TOKEN`, or AppRole (`BAO_ROLE_ID` + `BAO_SECRET_ID`), or a TLS client certificate
(`BAO_CLIENT_CERT` + `BAO_CLIENT_KEY`, login at `auth/cert`). `BAO_ADDR` must be https (plain http only on loopback).
`BAO_CACERT` and `BAO_NAMESPACE` are optional. If the `cogit_secrets` package is installed and its `read_kv2` accepts the keywords
in _HOOK_KWARGS, it does the read (a reader that raises fails closed); otherwise the stdlib client here does. Every failure is a `FleetSecretsError` without a value, and a
secret is never returned unless the field is present, a non-empty string."""
from __future__ import annotations

import http.client
import inspect
import json
import re
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote, urlsplit

from board.fleet_secrets import FleetSecretsError, Secret, SecretNotFound

SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
MOUNT_RE = SEGMENT_RE
TIMEOUT_S = 10.0
TOKEN_SKEW_S = 30.0
MAX_BODY = 1 << 20
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}

# Reads one KV v2 secret: (addr, mount, path, token, namespace, ca_file, client_cert) -> the "data" dict.
Reader = Callable[..., dict[str, Any]]
_HOOK_KWARGS = ("addr", "mount", "path", "token", "namespace", "ca_file", "client_cert")


class OpenBaoVaultSource:
    """Reads KV v2 secrets from one mount. `get("<path>[#<field>]")` matches `VaultSource.get`."""

    def __init__(self, mount: str, *, addr: str, token: str = "", role_id: str = "", secret_id: str = "",
                 client_cert: str = "", client_key: str = "", ca_file: str = "", namespace: str = "",
                 timeout: float = TIMEOUT_S, reader: Reader | None = None) -> None:
        if not MOUNT_RE.fullmatch(mount or "") or mount in (".", ".."):
            raise FleetSecretsError(f"{mount!r} is not an OpenBao mount name")
        u = urlsplit(addr or "")
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.path not in ("", "/") \
                or u.query or u.fragment:
            raise FleetSecretsError("BAO_ADDR must be a plain http(s) address such as https://bao.example:8200")
        if u.scheme == "http" and u.hostname not in _LOOPBACK:
            raise FleetSecretsError("BAO_ADDR must use https (plain http is allowed on loopback only)")
        if bool(role_id) != bool(secret_id):
            raise FleetSecretsError("OpenBao AppRole needs both BAO_ROLE_ID and BAO_SECRET_ID")
        if bool(client_cert) != bool(client_key):
            raise FleetSecretsError("OpenBao cert auth needs both BAO_CLIENT_CERT and BAO_CLIENT_KEY")
        if not (token or role_id or client_cert):
            raise FleetSecretsError("OpenBao has no credentials: set BAO_TOKEN, AppRole or a client certificate")
        self.name = f"OpenBao {u.hostname}/{mount}"
        self.mount = mount
        self._u = u
        self._tls = u.scheme == "https"
        self._token = token
        self._role = (role_id, secret_id)
        self._cert = (client_cert, client_key)
        self._ca = ca_file
        self._ns = namespace
        self._timeout = timeout
        self._reader = reader
        self._lock = threading.Lock()
        self._login_token = ""
        self._expires = 0.0

    @classmethod
    def from_env(cls, mount: str, environ: Mapping[str, str], **kw: Any) -> OpenBaoVaultSource:
        e = {k: str(environ.get(k) or "").strip() for k in (
            "BAO_ADDR", "BAO_TOKEN", "BAO_ROLE_ID", "BAO_SECRET_ID", "BAO_CLIENT_CERT", "BAO_CLIENT_KEY",
            "BAO_CACERT", "BAO_NAMESPACE")}
        return cls(mount, addr=e["BAO_ADDR"], token=e["BAO_TOKEN"], role_id=e["BAO_ROLE_ID"],
                   secret_id=e["BAO_SECRET_ID"], client_cert=e["BAO_CLIENT_CERT"], client_key=e["BAO_CLIENT_KEY"],
                   ca_file=e["BAO_CACERT"], namespace=e["BAO_NAMESPACE"], **kw)

    # ------------------------------------------------------------ http (no lock held across network I/O)

    def _context(self) -> ssl.SSLContext | None:
        if not self._tls:
            return None
        try:
            ctx = ssl.create_default_context(cafile=self._ca or None)
            if self._cert[0]:
                ctx.load_cert_chain(self._cert[0], self._cert[1])
        except (OSError, ssl.SSLError) as e:
            raise FleetSecretsError(f"OpenBao TLS material could not be loaded ({type(e).__name__})") from None
        return ctx

    def _request(self, method: str, path: str, *, token: str = "", body: dict[str, Any] | None = None) -> Any:
        headers = {"Accept": "application/json"}
        if token:
            headers["X-Vault-Token"] = token
        if self._ns:
            headers["X-Vault-Namespace"] = self._ns
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        host, port = self._u.hostname or "", self._u.port
        try:
            ctx = self._context()
            conn = (http.client.HTTPSConnection(host, port, timeout=self._timeout, context=ctx) if ctx
                    else http.client.HTTPConnection(host, port, timeout=self._timeout))
            try:
                conn.request(method, path, body=payload, headers=headers)  # redirects are never followed
                resp = conn.getresponse()
                raw = resp.read(MAX_BODY + 1)
                status = resp.status
            finally:
                conn.close()
        except FleetSecretsError:
            raise
        except (OSError, http.client.HTTPException, ssl.SSLError) as e:
            raise FleetSecretsError(f"{self.name} is not reachable ({type(e).__name__})") from None
        if status == 404:
            raise SecretNotFound("not found")
        if status in (401, 403):
            raise FleetSecretsError(f"{self.name} refused the credentials (HTTP {status})")
        if status != 200 or len(raw) > MAX_BODY:
            raise FleetSecretsError(f"{self.name} answered HTTP {status}")
        try:
            return json.loads(raw)
        except ValueError:
            raise FleetSecretsError(f"{self.name} sent a reply that is not JSON") from None

    def _auth_token(self) -> str:
        if self._token:
            return self._token
        now = time.monotonic()
        with self._lock:
            if self._login_token and now < self._expires:
                return self._login_token
        if self._role[0]:
            out = self._request("POST", "/v1/auth/approle/login",
                                body={"role_id": self._role[0], "secret_id": self._role[1]})
        else:
            out = self._request("POST", "/v1/auth/cert/login", body={})
        auth = out.get("auth") if isinstance(out, dict) else None
        if not isinstance(auth, dict):
            raise FleetSecretsError(f"{self.name} login gave no token")
        tok = auth.get("client_token")
        if not isinstance(tok, str) or not tok:
            raise FleetSecretsError(f"{self.name} login gave no token")
        try:
            lease = float(auth.get("lease_duration") or 0)
        except (TypeError, ValueError):
            lease = 0.0
        with self._lock:
            self._login_token = tok
            self._expires = time.monotonic() + max(0.0, lease - TOKEN_SKEW_S)
        return tok

    # ------------------------------------------------------------ VaultSource

    def get(self, secret_name: str) -> Secret:
        path, sep, field = (secret_name or "").partition("#")
        field = field if sep else "value"
        parts = path.split("/")
        if not path or not all(SEGMENT_RE.fullmatch(p) and p not in (".", "..") for p in parts) \
                or not SEGMENT_RE.fullmatch(field):
            raise FleetSecretsError(f"{secret_name!r} is not an OpenBao secret path")
        try:
            data = self._read(path)
        except SecretNotFound:
            raise SecretNotFound(f"{path} is not in {self.name}") from None
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            raise FleetSecretsError(f"field {field!r} of {path} in {self.name} is missing or empty")
        return Secret(value.strip())

    def _hook(self) -> Reader | None:
        """`cogit_secrets.read_kv2` when that package is installed and the function accepts exactly the keywords
        this module passes; anything else (no package, no function, another signature) is the stdlib client."""
        if self._reader is not None:
            return self._reader
        try:
            import cogit_secrets  # type: ignore[import-not-found]
            fn = getattr(cogit_secrets, "read_kv2", None)
            if not callable(fn):
                return None
            inspect.signature(fn).bind(**dict.fromkeys(_HOOK_KWARGS))
        except Exception:  # ImportError, a broken package, an unreadable or different signature
            return None
        return fn  # type: ignore[no-any-return]

    def _read(self, path: str) -> dict[str, Any]:
        data: Any
        reader = self._hook()
        if reader is not None:
            try:
                data = reader(addr=f"{self._u.scheme}://{self._u.netloc}", mount=self.mount, path=path,
                              token=self._auth_token(), namespace=self._ns, ca_file=self._ca,
                              client_cert=self._cert)
            except (FleetSecretsError, SecretNotFound):
                raise
            except Exception as e:
                raise FleetSecretsError(f"{self.name} read failed ({type(e).__name__})") from None
        else:
            url = f"/v1/{quote(self.mount)}/data/{'/'.join(quote(p) for p in path.split('/'))}"
            out = self._request("GET", url, token=self._auth_token())
            inner = out.get("data") if isinstance(out, dict) else None
            data = inner.get("data") if isinstance(inner, dict) else None
        if not isinstance(data, dict):
            raise FleetSecretsError(f"{self.name} sent no KV v2 data for {path}")
        return data
