"""OpenBaoVaultSource and the keyhole `openbao://` scheme, against a real loopback HTTP server that speaks KV v2,
AppRole login and cert login. No real OpenBao is reached."""
import json
import os
import pathlib
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

# keyhole opens the board's database on import: give this file a data folder of its own, as the other keyhole tests' workers do
os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-openbao-test-")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import fleet_secrets as fs
from board import keyhole
from board.openbao_vault import OpenBaoVaultSource

TOKEN = "s.FAKEbaoTOKENvalue0123456789"
LOGIN_TOKEN = "s.FAKEloginTOKENvalue9876543210"
SECRET = "sk-FAKEupstreamKEY-abcdefghijklmnop"


class Bao:
    def __init__(self):
        self.logins = 0
        self.seen = []
        self.lease = 3600
        self.status_override = None
        self.data = {"apps/upstream": {"value": SECRET, "other": "x", "empty": "  ", "num": 5}}
        bao = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, obj):
                body = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                bao.seen.append(("POST", self.path, dict(self.headers)))
                if self.path == "/v1/auth/approle/login" and body == {"role_id": "rid", "secret_id": "sid"}:
                    bao.logins += 1
                    return self._send(200, {"auth": {"client_token": LOGIN_TOKEN, "lease_duration": bao.lease}})
                if self.path == "/v1/auth/cert/login":
                    bao.logins += 1
                    return self._send(200, {"auth": {"client_token": LOGIN_TOKEN, "lease_duration": bao.lease}})
                self._send(403, {"errors": ["denied"]})

            def do_GET(self):
                bao.seen.append(("GET", self.path, dict(self.headers)))
                if bao.status_override:
                    return self._send(bao.status_override, {"errors": [SECRET]})
                if self.headers.get("X-Vault-Token") not in (TOKEN, LOGIN_TOKEN):
                    return self._send(403, {"errors": ["permission denied"]})
                prefix = "/v1/kv/data/"
                if not self.path.startswith(prefix) or self.path[len(prefix):] not in bao.data:
                    return self._send(404, {"errors": []})
                self._send(200, {"data": {"data": bao.data[self.path[len(prefix):]], "metadata": {}}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.addr = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def bao():
    b = Bao()
    yield b
    b.stop()


def test_token_reads_kv2_field(bao):
    src = OpenBaoVaultSource("kv", addr=bao.addr, token=TOKEN)
    assert src.get("apps/upstream").reveal() == SECRET
    assert src.get("apps/upstream#other").reveal() == "x"
    assert str(src.get("apps/upstream")) == fs.REDACTED


def test_approle_logs_in_once_and_reuses_token(bao):
    src = OpenBaoVaultSource("kv", addr=bao.addr, role_id="rid", secret_id="sid", namespace="team")
    for _ in range(3):
        assert src.get("apps/upstream").reveal() == SECRET
    assert bao.logins == 1
    assert all(h.get("X-Vault-Namespace") == "team" for _, _, h in bao.seen)


def test_approle_relogs_in_after_lease_expires(bao):
    bao.lease = 0
    src = OpenBaoVaultSource("kv", addr=bao.addr, role_id="rid", secret_id="sid")
    src.get("apps/upstream")
    src.get("apps/upstream")
    assert bao.logins == 2


def test_wrong_approle_secret_fails_closed_without_leaking(bao):
    src = OpenBaoVaultSource("kv", addr=bao.addr, role_id="rid", secret_id="WRONG-sid")
    with pytest.raises(fs.FleetSecretsError) as e:
        src.get("apps/upstream")
    assert "WRONG-sid" not in str(e.value) and "rid" not in str(e.value).split("HTTP")[0].replace("OpenBao", "")


def test_bad_token_is_refused(bao):
    with pytest.raises(fs.FleetSecretsError, match="refused"):
        OpenBaoVaultSource("kv", addr=bao.addr, token="nope").get("apps/upstream")


def test_missing_secret_is_secret_not_found(bao):
    with pytest.raises(fs.SecretNotFound):
        OpenBaoVaultSource("kv", addr=bao.addr, token=TOKEN).get("apps/absent")


@pytest.mark.parametrize("name", ["apps/upstream#missing", "apps/upstream#empty", "apps/upstream#num"])
def test_missing_empty_or_non_string_field_fails_closed(bao, name):
    with pytest.raises(fs.FleetSecretsError, match="missing or empty"):
        OpenBaoVaultSource("kv", addr=bao.addr, token=TOKEN).get(name)


@pytest.mark.parametrize("name", ["", "../etc", "a/../b", "a//b", "a b", "a#b#c", "a/b#", "/abs", "a\\b", "a%2e%2e/b"])
def test_bad_paths_never_reach_the_network(bao, name):
    src = OpenBaoVaultSource("kv", addr=bao.addr, token=TOKEN)
    with pytest.raises(fs.FleetSecretsError):
        src.get(name)
    assert bao.seen == []


def test_server_error_does_not_echo_body(bao):
    bao.status_override = 500
    with pytest.raises(fs.FleetSecretsError) as e:
        OpenBaoVaultSource("kv", addr=bao.addr, token=TOKEN).get("apps/upstream")
    assert SECRET not in str(e.value) and "500" in str(e.value)


def test_unreachable_server_fails_closed_fast():
    with pytest.raises(fs.FleetSecretsError, match="not reachable"):
        OpenBaoVaultSource("kv", addr="http://127.0.0.1:9", token=TOKEN, timeout=2).get("a/b")


@pytest.mark.parametrize("kw", [
    dict(addr="http://bao.example:8200", token="t"),          # plain http off loopback
    dict(addr="ftp://bao.example", token="t"),
    dict(addr="https://user:pw@bao.example", token="t"),
    dict(addr="https://bao.example/v1", token="t"),
    dict(addr="", token="t"),
    dict(addr="https://bao.example"),                          # no credentials
    dict(addr="https://bao.example", role_id="r"),             # half an AppRole
    dict(addr="https://bao.example", client_cert="c.pem"),     # half a cert pair
])
def test_bad_config_is_refused(kw):
    with pytest.raises(fs.FleetSecretsError):
        OpenBaoVaultSource("kv", **kw)


@pytest.mark.parametrize("mount", ["", "..", "a/b", "a b"])
def test_bad_mount_is_refused(mount):
    with pytest.raises(fs.FleetSecretsError):
        OpenBaoVaultSource(mount, addr="https://bao.example", token="t")


def test_missing_cert_files_fail_closed():
    src = OpenBaoVaultSource("kv", addr="https://127.0.0.1:9", client_cert="/nonexistent/c.pem",
                             client_key="/nonexistent/k.pem")
    with pytest.raises(fs.FleetSecretsError, match="TLS material"):
        src.get("a/b")


def test_cogit_secrets_reader_is_used_when_given(bao):
    calls = []

    def reader(**kw):
        calls.append(kw)
        return {"value": "from-cogit"}

    src = OpenBaoVaultSource("kv", addr=bao.addr, token=TOKEN, reader=reader)
    assert src.get("apps/upstream").reveal() == "from-cogit"
    assert calls[0]["mount"] == "kv" and calls[0]["path"] == "apps/upstream" and bao.seen == []


def _fake_cogit(monkeypatch, **attrs):
    import types
    mod = types.ModuleType("cogit_secrets")
    for k, v in attrs.items():
        setattr(mod, k, v)
    monkeypatch.setitem(sys.modules, "cogit_secrets", mod)


def test_installed_cogit_secrets_with_matching_signature_is_used(bao, monkeypatch):
    def read_kv2(*, addr, mount, path, token, namespace, ca_file, client_cert):
        return {"value": "via-cogit"}

    _fake_cogit(monkeypatch, read_kv2=read_kv2)
    assert OpenBaoVaultSource("kv", addr=bao.addr, token=TOKEN).get("apps/upstream").reveal() == "via-cogit"
    assert bao.seen == []


@pytest.mark.parametrize("attrs", ["missing", "not-callable", "other-signature"])
def test_unusable_cogit_secrets_falls_back_to_stdlib(bao, monkeypatch, attrs):
    if attrs == "missing":
        _fake_cogit(monkeypatch)
    elif attrs == "not-callable":
        _fake_cogit(monkeypatch, read_kv2="nope")
    else:
        _fake_cogit(monkeypatch, read_kv2=lambda secret_id: {"value": "wrong"})
    assert OpenBaoVaultSource("kv", addr=bao.addr, token=TOKEN).get("apps/upstream").reveal() == SECRET
    assert len(bao.seen) == 1


def test_broken_cogit_secrets_package_falls_back_to_stdlib(bao, monkeypatch):
    monkeypatch.setitem(sys.modules, "cogit_secrets", None)  # import raises ImportError
    assert OpenBaoVaultSource("kv", addr=bao.addr, token=TOKEN).get("apps/upstream").reveal() == SECRET


def test_cogit_secrets_failure_is_redacted_not_retried_blindly(bao, monkeypatch):
    def read_kv2(**kw):
        raise RuntimeError(SECRET)

    _fake_cogit(monkeypatch, read_kv2=read_kv2)
    with pytest.raises(fs.FleetSecretsError) as e:
        OpenBaoVaultSource("kv", addr=bao.addr, token=TOKEN).get("apps/upstream")
    assert SECRET not in str(e.value) and bao.seen == []


@pytest.mark.parametrize("error", [RuntimeError, fs.FleetSecretsError, fs.SecretNotFound])
def test_reader_exception_is_redacted(bao, error):
    def reader(**kw):
        raise error(SECRET)

    with pytest.raises(fs.FleetSecretsError) as e:
        OpenBaoVaultSource("kv", addr=bao.addr, token=TOKEN, reader=reader).get("a/b")
    assert SECRET not in str(e.value)


def test_concurrent_gets_share_one_login(bao):
    src = OpenBaoVaultSource("kv", addr=bao.addr, role_id="rid", secret_id="sid")
    src.get("apps/upstream")
    out, errs = [], []

    def run():
        try:
            out.append(src.get("apps/upstream").reveal())
        except Exception as e:  # pragma: no cover
            errs.append(e)

    ts = [threading.Thread(target=run) for _ in range(16)]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert not errs and out == [SECRET] * 16 and bao.logins == 1


def test_keyhole_resolves_openbao_and_caches(bao):
    env = {"BAO_ADDR": bao.addr, "BAO_TOKEN": TOKEN}
    r = keyhole.SecretResolver(environ=env)
    assert r.resolve("openbao://kv/apps/upstream#value").reveal() == SECRET
    assert r.resolve("openbao://kv/apps/upstream#value").reveal() == SECRET
    assert len([s for s in bao.seen if s[0] == "GET"]) == 1


def test_keyhole_openbao_fails_closed_without_config_and_on_error(bao):
    with pytest.raises(keyhole.SecretResolutionError, match="BAO_ADDR"):
        keyhole.SecretResolver(environ={}).resolve("openbao://kv/apps/upstream")
    bao.status_override = 500
    r = keyhole.SecretResolver(environ={"BAO_ADDR": bao.addr, "BAO_TOKEN": TOKEN})
    with pytest.raises(keyhole.SecretResolutionError) as e:
        r.resolve("openbao://kv/apps/upstream")
    assert SECRET not in str(e.value) and TOKEN not in str(e.value)


def test_keyhole_selects_openbao_fields_and_redacts_resolved_values(bao):
    bao.data["apps/upstream"]["other"] = "synthetic-secondary-value"
    resolver = keyhole.SecretResolver(environ={"BAO_ADDR": bao.addr, "BAO_TOKEN": TOKEN})
    for suffix, expected in (("", SECRET), ("#other", "synthetic-secondary-value"), ("#value", SECRET)):
        resolved = resolver.resolve(f"openbao://kv/apps/upstream{suffix}")
        assert resolved.reveal() == expected
        assert str(resolved) == fs.REDACTED
        redactor = keyhole.SecretRedactor(resolved)
        assert redactor.scrub_bytes(f"before {expected} after".encode()) == (b"before <secret> after", 1)
    assert {path for method, path, _ in bao.seen if method == "GET"} == {"/v1/kv/data/apps/upstream"}


def test_keyhole_akv_is_still_the_default_for_akv_refs():
    got = []

    class V:
        def __init__(self, name):
            self.name = name

        def get(self, n):
            got.append((self.name, n))
            return fs.Secret(f"synthetic-{self.name}")

    r = keyhole.SecretResolver(vault_factory=V, openbao_factory=lambda m: pytest.fail("unexpected mount"))
    for vault in ("first-vault", "second-vault"):
        resolved = r.resolve(f"akv://{vault}/my-secret")
        assert resolved.reveal() == f"synthetic-{vault}"
        assert str(resolved) == fs.REDACTED
        redactor = keyhole.SecretRedactor(resolved)
        assert redactor.scrub_text(f"value=synthetic-{vault}") == ("value=<secret>", 1)
    assert got == [("first-vault", "my-secret"), ("second-vault", "my-secret")]
