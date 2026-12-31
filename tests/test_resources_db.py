"""Tests for SQLite resources, DB-backed policy_rules, resource_grants, and /api/resources + /api/policy-rules."""
from __future__ import annotations

import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

import pytest

_TMP_DATA = tempfile.mkdtemp(prefix="board-resources-test-")
os.environ["BOARD_DATA"] = _TMP_DATA
for _mod in list(sys.modules):
    if _mod == "board" or _mod.startswith("board."):
        del sys.modules[_mod]

from board import config, db, resources, store, web


def _make_store(tmp_path) -> db.SqliteBoardStore:
    return db.SqliteBoardStore(tmp_path / "board.db")


def test_additive_tables_created_without_breaking_existing_schema(tmp_path):
    st = _make_store(tmp_path)
    with sqlite3.connect(st.path) as con:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert version == 3
    assert {"threads", "messages", "audit_events", "resources", "policy_rules", "resource_grants"} <= tables


def test_resources_crud_and_secret_ref_validation(tmp_path):
    st = _make_store(tmp_path)
    created = resources.upsert_resource(st, {
        "resource_id": "cloud-vps-acct",
        "kind": "cloud_account",
        "name": "Primary VPS Provider",
        "uri": "https://api.vps.example/v1",
        "owner_scope": "internal",
        "environment_class": "staging",
        "secret_ref": "akv://osnova-vault/vps-api-token",
        "monthly_budget_eur": 100.0,
        "current_spend_eur": 60.0,
        "allowed_hosts": ["API.VPS.EXAMPLE"],
        "meta": {"region": "eu-central", "inject_header": "Authorization", "inject_prefix": "Bearer "},
    })
    assert created["resource_id"] == "cloud-vps-acct"
    assert created["secret_ref"] == "akv://osnova-vault/vps-api-token"
    assert created["allowed_hosts"] == ["api.vps.example"]
    assert created["has_secret_ref"] is True

    # env://, file://, openbao:// references are all accepted.
    assert resources.validate_secret_ref("env://OPENROUTER_API_KEY") == "env://OPENROUTER_API_KEY"
    assert resources.validate_secret_ref("file:///etc/board/secrets/api.key") == "file:///etc/board/secrets/api.key"
    assert resources.validate_secret_ref("openbao://secret/data/ci/token#value") == "openbao://secret/data/ci/token#value"

    # Update + filter + delete.
    fetched = resources.get_resource(st, "cloud-vps-acct")
    assert fetched is not None and fetched["monthly_budget_eur"] == 100.0
    listed = resources.list_resources(st, kind="cloud_account", environment_class="staging")
    assert [r["resource_id"] for r in listed] == ["cloud-vps-acct"]
    assert resources.delete_resource(st, "cloud-vps-acct") is True
    assert resources.get_resource(st, "cloud-vps-acct") is None


@pytest.mark.parametrize(
    "bad_payload,leaked_value",
    [
        (
            {"resource_id": "r1", "kind": "api_service", "name": "Bad1", "secret_ref": "ghp_1234567890abcdef123456"},
            "ghp_1234567890abcdef123456",
        ),
        (
            {"resource_id": "r2", "kind": "api_service", "name": "Bad2", "secret_ref": "sk-proj-supersecretvalue999999"},
            "sk-proj-supersecretvalue999999",
        ),
        (
            {"resource_id": "r3", "kind": "api_service", "name": "Bad3", "secret_ref": "Bearer my-secret-token-value"},
            "my-secret-token-value",
        ),
        (
            {"resource_id": "r4", "kind": "api_service", "name": "Bad4", "secret_ref": "http://example.com/secret"},
            "http://example.com/secret",
        ),
        (
            {"resource_id": "r5", "kind": "api_service", "name": "Bad5", "secret_ref": "file://relative/secret.txt"},
            "relative/secret.txt",
        ),
        (
            {"resource_id": "r6", "kind": "api_service", "name": "Bad6", "meta": {"api_key": "plaintext-key-12345"}},
            "plaintext-key-12345",
        ),
        (
            {"resource_id": "r7", "kind": "api_service", "name": "Bad7", "meta": {"note": "token ghp_abcdef1234567890"}},
            "ghp_abcdef1234567890",
        ),
        (
            {"resource_id": "r8", "kind": "api_service", "name": "Bad8", "uri": "https://user:supersecret@api.example.com"},
            "supersecret",
        ),
    ],
)
def test_plaintext_secrets_strictly_rejected_and_not_echoed(tmp_path, bad_payload, leaked_value):
    st = _make_store(tmp_path)
    with pytest.raises(resources.ResourceValidationError) as exc_info:
        resources.upsert_resource(st, bad_payload)
    assert leaked_value not in str(exc_info.value)
    assert resources.list_resources(st) == []


def test_grant_stores_only_token_hash_never_plaintext(tmp_path):
    st = _make_store(tmp_path)
    resources.upsert_resource(st, {
        "resource_id": "llm-gateway",
        "kind": "api_service",
        "name": "LLM Gateway",
        "secret_ref": "env://LLM_KEY",
        "allowed_hosts": ["api.llm.example"],
    })
    grant, lease_token = resources.issue_grant(
        st,
        principal_id="worker-vps-1",
        resource_id="llm-gateway",
        allowed_hosts=["api.llm.example"],
        allowed_methods=["POST"],
        allowed_paths=["/v1/*"],
        ttl_seconds=3600,
    )
    assert lease_token.startswith("kh_")
    assert "lease_token_hash" not in grant
    assert grant["has_lease"] is True

    # Raw SQLite file must NEVER contain the plaintext lease token.
    with sqlite3.connect(st.path) as con:
        rows = con.execute("SELECT lease_token_hash FROM resource_grants WHERE grant_id=?", (grant["grant_id"],)).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == resources.hash_lease_token(lease_token)
    assert rows[0][0] != lease_token

    assert resources.revoke_grant(st, grant["grant_id"]) is True
    active = resources.list_grants(st, principal_id="worker-vps-1", active_only=True)
    assert active == []


def test_policy_rules_precedence_deny_override_and_budget_guardrail(tmp_path):
    st = _make_store(tmp_path)
    vps_res = resources.upsert_resource(st, {
        "resource_id": "vps-pool",
        "kind": "cloud_account",
        "name": "VPS Pool",
        "owner_scope": "internal",
        "environment_class": "staging",
        "monthly_budget_eur": 100.0,
        "current_spend_eur": 60.0,
    })
    resources.upsert_policy_rule(st, {
        "rule_id": "allow-vps-staging",
        "name": "Allow autonomous VPS scale within budget",
        "scope_type": "environment",
        "scope_value": "staging",
        "resource_id": "vps-pool",
        "action": "vps:provision",
        "effect": "allow",
        "priority": 50,
    })

    # 60 + 20 = 80 <= 100 -> allowed autonomously!
    ok = resources.evaluate_policy(st, action="vps:provision", resource=vps_res, proposed_spend_eur=20.0)
    assert ok.allowed is True
    assert ok.rule_id == "allow-vps-staging"

    # 60 + 50 = 110 > 100 -> blocked by budget guardrail!
    over = resources.evaluate_policy(st, action="vps:provision", resource=vps_res, proposed_spend_eur=50.0)
    assert over.allowed is False
    assert over.rule_id == "budget_guardrail"

    # Add a deny rule: deny takes precedence over allow even at lower specificity!
    resources.upsert_policy_rule(st, {
        "rule_id": "freeze-vps",
        "name": "Emergency VPS freeze",
        "scope_type": "global",
        "scope_value": "*",
        "action": "vps:provision",
        "effect": "deny",
        "priority": 900,
    })
    denied = resources.evaluate_policy(st, action="vps:provision", resource=vps_res, proposed_spend_eur=10.0)
    assert denied.allowed is False
    assert denied.effect == "deny"
    assert denied.rule_id == "freeze-vps"


def test_web_api_resources_and_policy_rules_endpoints(tmp_path, monkeypatch):
    st = _make_store(tmp_path)
    monkeypatch.setattr(store, "board_store", lambda: st)
    monkeypatch.setattr(store, "log_decision", lambda *_a, **_kw: None)
    monkeypatch.setattr(web, "HOSTS", {"127.0.0.1:0", "localhost:0"})
    monkeypatch.setattr(web.H, "_host_ok", lambda self: True)
    monkeypatch.setattr(web.H, "_origin_ok", lambda self: True)
    monkeypatch.setattr(web.H, "_agent", lambda self: "")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    cookie_hdr = f"board_session_{config.PORT}={config.SESSION}"

    def req(method: str, path: str, body: dict | None = None, *, authed: bool = True) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            hdrs = {"Content-Type": "application/json"}
            if authed:
                hdrs["Cookie"] = cookie_hdr
            payload = json.dumps(body).encode("utf-8") if body is not None else None
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
        finally:
            conn.close()

    try:
        # Unauthenticated calls must be rejected.
        code, _ = req("GET", "/api/resources", authed=False)
        assert code == 401
        code, _ = req("POST", "/api/resources", {"resource_id": "x"}, authed=False)
        assert code == 403

        # Plaintext secret rejected with 400.
        code, err = req("POST", "/api/resources", {
            "resource_id": "bad-secret",
            "kind": "api_service",
            "name": "Bad",
            "secret_ref": "sk-live-1234567890abcdef123456",
        })
        assert code == 400
        assert "sk-live-1234567890abcdef123456" not in json.dumps(err)

        # Valid resource upsert + GET list + GET by id (never returns raw secret).
        code, res = req("POST", "/api/resources", {
            "resource_id": "openrouter-eval",
            "kind": "api_service",
            "name": "OpenRouter Eval",
            "uri": "https://openrouter.ai/api",
            "secret_ref": "akv://osnova-vault/openrouter-key",
            "allowed_hosts": ["openrouter.ai"],
            "monthly_budget_eur": 50.0,
        })
        assert code == 200
        assert res["resource"]["secret_ref"] == "akv://osnova-vault/openrouter-key"

        code, listed = req("GET", "/api/resources?kind=api_service")
        assert code == 200
        assert len(listed["resources"]) == 1

        # Issue grant + list grants + revoke grant.
        code, issued = req("POST", "/api/resources", {
            "action": "grant",
            "principal_id": "worker-1",
            "resource_id": "openrouter-eval",
            "allowed_hosts": ["openrouter.ai"],
        })
        assert code == 200
        assert issued["lease_token"].startswith("kh_")
        assert "lease_token_hash" not in issued["grant"]

        code, grants_res = req("POST", "/api/resources", {"action": "list_grants", "resource_id": "openrouter-eval"})
        assert code == 200
        assert len(grants_res["grants"]) == 1
        assert "lease_token_hash" not in grants_res["grants"][0]

        code, rev = req("POST", "/api/resources", {"action": "revoke_grant", "grant_id": issued["grant"]["grant_id"]})
        assert code == 200 and rev["revoked"] == issued["grant"]["grant_id"]

        # Policy rules CRUD + evaluate.
        code, pr = req("POST", "/api/policy-rules", {
            "rule_id": "allow-eval-proxy",
            "name": "Allow eval proxy",
            "scope_type": "resource",
            "scope_value": "openrouter-eval",
            "resource_id": "openrouter-eval",
            "action": "keyhole:proxy",
            "effect": "allow",
            "priority": 10,
        })
        assert code == 200
        assert pr["policy_rule"]["rule_id"] == "allow-eval-proxy"

        code, rules_list = req("GET", "/api/policy-rules?resource_id=openrouter-eval")
        assert code == 200
        assert len(rules_list["policy_rules"]) == 1

        code, ev = req("POST", "/api/policy-rules", {
            "op": "evaluate",
            "policy_action": "keyhole:proxy",
            "resource_id": "openrouter-eval",
            "host": "openrouter.ai",
        })
        assert code == 200
        assert ev["decision"]["allowed"] is True

        code, deleted = req("POST", "/api/policy-rules", {"op": "delete", "rule_id": "allow-eval-proxy"})
        assert code == 200 and deleted["deleted"] == "allow-eval-proxy"
    finally:
        srv.shutdown()
        srv.server_close()


def test_policy_rules_bare_host_and_percent_encoded_path_matching(tmp_path):
    st = _make_store(tmp_path)
    res = resources.upsert_resource(st, {
        "resource_id": "guarded-api",
        "kind": "api_service",
        "name": "Guarded API",
        "uri": "https://api.example.com",
        "allowed_hosts": ["api.example.com"],
    })
    resources.upsert_policy_rule(st, {
        "rule_id": "deny-bare-api",
        "name": "Deny bare api.example.com",
        "scope_type": "resource",
        "scope_value": "guarded-api",
        "resource_id": "guarded-api",
        "action": "keyhole:proxy",
        "effect": "deny",
        "priority": 1,
        "conditions": {"allowed_hosts": ["api.example.com"], "allowed_paths": ["/admin/*"]},
    })

    # Bare host rule matches default :443 (with and without explicit scheme) and decodes %61 -> a.
    d1 = resources.evaluate_policy(
        st,
        action="keyhole:proxy",
        resource=res,
        host="api.example.com:443",
        scheme="https",
        path="/%61dmin/keys",
        default_allow=True,
    )
    assert d1.allowed is False
    assert d1.rule_id == "deny-bare-api"

    d2 = resources.evaluate_policy(
        st,
        action="keyhole:proxy",
        resource=res,
        host="api.example.com:443",
        path="//admin/keys",
        default_allow=True,
    )
    assert d2.allowed is False
    assert d2.rule_id == "deny-bare-api"

    # Non-matching path on same host is allowed when default_allow=True.
    ok = resources.evaluate_policy(
        st,
        action="keyhole:proxy",
        resource=res,
        host="api.example.com:443",
        scheme="https",
        path="/v1/public",
        default_allow=True,
    )
    assert ok.allowed is True

    # Traversal and null bytes fail closed even with default_allow=True.
    for bad in ("/v1/%2e%2e/admin", "/v1/%252e%252e/admin", "/v1/a%00b", "/v1/a%5cb"):
        dec = resources.evaluate_policy(
            st,
            action="keyhole:proxy",
            resource=res,
            host="api.example.com:443",
            scheme="https",
            path=bad,
            default_allow=True,
        )
        assert dec.allowed is False
        assert dec.rule_id == "invalid_path"


def test_policy_rules_strip_rfc3986_path_parameters(tmp_path):
    assert resources.normalize_request_path("/admin;x/y") == "/admin/y"
    assert resources.normalize_request_path("/admin;a=1;b=2/keys;v=3") == "/admin/keys"
    assert resources.normalize_request_path("/%61dmin%3bx/y") == "/admin/y"
    assert resources.normalize_request_path("/;foo/admin/y") == "/admin/y"
    assert resources.normalize_request_path("/admin;x") == "/admin"

    for traversal in ("/v1/..;foo/admin", "/v1/%2e%2e;foo/admin", "/v1/%252e%252e%3bfoo/admin"):
        with pytest.raises(resources.ResourceValidationError):
            resources.normalize_request_path(traversal)

    st = _make_store(tmp_path)
    res = resources.upsert_resource(st, {
        "resource_id": "param-api",
        "kind": "api_service",
        "name": "Param API",
        "uri": "https://api.example.com",
        "allowed_hosts": ["api.example.com"],
    })
    resources.upsert_policy_rule(st, {
        "rule_id": "deny-admin",
        "name": "Deny admin endpoints",
        "scope_type": "resource",
        "scope_value": "param-api",
        "resource_id": "param-api",
        "action": "keyhole:proxy",
        "effect": "deny",
        "priority": 1,
        "conditions": {"allowed_paths": ["/admin/*"]},
    })

    for bypass in ("/admin;x/y", "/admin;jsessionid=1/keys", "/%61dmin%3bx/y", "/;x/admin/y", "/admin;x"):
        dec = resources.evaluate_policy(
            st,
            action="keyhole:proxy",
            resource=res,
            host="api.example.com:443",
            scheme="https",
            path=bypass,
            default_allow=True,
        )
        assert dec.allowed is False, bypass
        assert dec.rule_id == "deny-admin", bypass

    for bad in ("/v1/..;foo/admin", "/v1/%2e%2e;foo/admin", "/v1/%252e%252e%3bfoo/admin"):
        dec = resources.evaluate_policy(
            st,
            action="keyhole:proxy",
            resource=res,
            host="api.example.com:443",
            scheme="https",
            path=bad,
            default_allow=True,
        )
        assert dec.allowed is False, bad
        assert dec.rule_id == "invalid_path", bad

    ok = resources.evaluate_policy(
        st,
        action="keyhole:proxy",
        resource=res,
        host="api.example.com:443",
        scheme="https",
        path="/v1;v=2/public",
        default_allow=True,
    )
    assert ok.allowed is True


def test_rule_matches_fails_closed_on_empty_host_or_path_condition(tmp_path):
    st = _make_store(tmp_path)
    res = resources.upsert_resource(st, {
        "resource_id": "scoped-api",
        "kind": "api_service",
        "name": "Scoped API",
        "uri": "https://api.example.com",
        "allowed_hosts": ["api.example.com"],
    })
    resources.upsert_policy_rule(st, {
        "rule_id": "allow-scoped",
        "name": "Allow only api.example.com /v1/*",
        "scope_type": "resource",
        "scope_value": "scoped-api",
        "resource_id": "scoped-api",
        "action": "keyhole:proxy",
        "effect": "allow",
        "priority": 10,
        "conditions": {
            "allowed_hosts": ["api.example.com"],
            "allowed_paths": ["/v1/*"],
        },
    })

    # Both host and path supplied and matching -> allowed.
    ok = resources.evaluate_policy(
        st,
        action="keyhole:proxy",
        resource=res,
        host="api.example.com",
        path="/v1/items",
    )
    assert ok.allowed is True
    assert ok.rule_id == "allow-scoped"

    # Empty host must fail closed (do NOT skip allowed_hosts condition).
    no_host = resources.evaluate_policy(
        st,
        action="keyhole:proxy",
        resource=res,
        host="",
        path="/v1/items",
    )
    assert no_host.allowed is False

    # Empty path must fail closed (do NOT skip allowed_paths condition).
    no_path = resources.evaluate_policy(
        st,
        action="keyhole:proxy",
        resource=res,
        host="api.example.com",
        path="",
    )
    assert no_path.allowed is False

    # Even wildcard allowed_paths=["/*"] must fail closed when caller supplies an empty path.
    resources.upsert_policy_rule(st, {
        "rule_id": "allow-wildcard-path",
        "name": "Allow wildcard path on api.example.com",
        "scope_type": "resource",
        "scope_value": "scoped-api",
        "resource_id": "scoped-api",
        "action": "keyhole:proxy",
        "effect": "allow",
        "priority": 5,
        "conditions": {"allowed_paths": ["/*"]},
    })
    no_path_wild = resources.evaluate_policy(
        st,
        action="keyhole:proxy",
        resource=res,
        host="api.example.com",
        path="",
    )
    assert no_path_wild.allowed is False

    # Method and environment conditions also fail closed when caller supplies empty values.
    resources.upsert_policy_rule(st, {
        "rule_id": "allow-method-env",
        "name": "Allow GET in staging",
        "scope_type": "global",
        "scope_value": "*",
        "action": "custom:read",
        "effect": "allow",
        "priority": 10,
        "conditions": {"allowed_methods": ["GET"], "environments": ["staging"]},
    })
    assert resources.evaluate_policy(st, action="custom:read", method="", environment_class="staging").allowed is False
    assert resources.evaluate_policy(st, action="custom:read", method="GET", environment_class="").allowed is False
    assert resources.evaluate_policy(st, action="custom:read", method="GET", environment_class="staging").allowed is True


