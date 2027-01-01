# Keyhole blind proxy: line-by-line code audit

Scope: `board/keyhole.py` (every line), the helpers it calls in `board/resources.py` (`hash_lease_token`,
`normalize_host`, `host_matches_allowlist`, `normalize_request_path`, `_path_matches_patterns`, `evaluate_policy`),
`board/fleet_secrets.py::KeyVaultSource.get` (the `az` call), and the Keyhole management routes in `board/web.py`
(`GET /api/resources`, `POST /api/resources`, `/api/policy-rules`). Base: `staging` at the time of the audit.

The question: can an agent that holds a Keyhole lease, or none, learn the raw upstream credential?

Line numbers refer to `board/keyhole.py` as merged in PR #1638 (commit `ca4fe619`) unless another file is named; F14 (added later) is referenced by function and step name.

## Verdict

Before this change the design held: secrets are resolved only after every authorization gate, redirects are not
followed, and the caller's own `Authorization`/`Host` are stripped. But the implementation had **gaps that could leak
the raw secret or send it to a host the owner never meant to trust**. The worst were:

1. a secret containing CR/LF made `http.client` raise a `ValueError` that quoted the whole header value, and Keyhole
   caught only `OSError`/`HTTPException`, so socketserver printed the secret to stderr in a traceback (F1);
2. a response sent with `Transfer-Encoding: gzip` went through compressed and unredacted (F2);
3. no check on the address an allowlisted *name* resolves to, and a second DNS lookup at connect time (F3);
4. redaction missed misaligned/URL-safe/unpadded base64, hex, `\/`-escaped JSON and partial echoes (F4).

All of them are fixed here and pinned by `tests/test_keyhole_hardening.py`. Run against the old `keyhole.py`, 28 of
its 35 cases fail; the 7 that pass are the five URL cases the old code already refused (two userinfo `@` forms, two traversal forms and a
fragment), the redirect test, and the case-sensitive path test, which only differs on Windows.

What no proxy can promise is listed under *Residual risks*.

## Findings and fixes

| # | Severity | Area | Where (old → new) | Status |
|---|----------|------|-------------------|--------|
| F1 | High | Secret printed to stderr via an uncaught exception | forward block `except (OSError, HTTPException)` → 1352; handler 1412; server `handle_error` 1434-1456; value check 643, 1161-1187 | Fixed |
| F2 | High | Unredacted body under a non-chunked Transfer-Encoding | 1220-1248 | Fixed |
| F3 | High | SSRF / DNS rebinding: no address vetting, TOCTOU between check and connect | 101-170, 1104-1136, 653, 1217 | Fixed |
| F4 | Medium | Redaction gaps (base64 alignment, URL-safe, hex, `\/`, partial echo, header names) | 246-364, 1320-1328 | Fixed |
| F5 | Medium | Numeric/obfuscated host spellings and odd authorities got past URL validation | 156-170, 598-630 | Fixed |
| F6 | Medium | Caller routing headers (`X-Forwarded-*`, `Forwarded`, method overrides) forwarded upstream | 65-92, 1190-1204 | Fixed |
| F7 | Medium | Request smuggling: chunked request bodies were ignored and their bytes read as a second request | 1391-1400 | Fixed |
| F8 | Medium | Secrets shorter than 4 characters were never redacted | 49, 1161 | Fixed (refuses < 8) |
| F9 | Low | `akv://` names starting with `-` reach `az`/`az.cmd` as options | 439-441 | Fixed |
| F10 | Low | Path allowlists folded case on Windows (`fnmatch.fnmatch`) | `board/resources.py:696` | Fixed |
| F11 | Low | Injected header name could be a framing/routing header | 633-641, 1163-1166 | Fixed |
| F12 | Low | No idle timeout on client connections (thread pile-up) | 1382 | Fixed |
| F13 | Low | Upstream response header values with folded CR/LF passed through verbatim | 1328 | Fixed |
| F14 | Medium | `budget_cap_eur`/`monthly_budget_eur` were checked but never charged, so they never bit | `_request_cost_eur`, steps 2b and 7b of `handle_request`; `db.SqliteBoardStore.charge_resource_grant` | Fixed (declared flat cost) |

### F1: secret in tracebacks (High)

`outbound_headers[inject_header] = f"{inject_prefix}{secret.reveal()}"` went straight into `conn.request`. For a value
containing `\n` (a PEM key, a JSON service account, a vault value with an embedded newline), `http.client.putheader`
raises `ValueError("Invalid header value b'Bearer …secret…'")`. The `except` only named `OSError` and
`HTTPException`, so the exception escaped `handle_request` and `_dispatch`, and `socketserver.BaseServer.handle_error`
printed the traceback, secret included, to the board's stderr/log. A worker that can read the board log (or that
triggers the failure and reads its own captured stderr under a shared console) gets the key.

Fix: the injected value must be latin-1 encodable and free of control bytes (`_header_value_ok`, 643) before it is
used (1161-1187, generic 500 `invalid_injection_config`, audited without the value). The forward block now catches
every `Exception` and scrubs the message (1352). `_dispatch` has its own catch-all (1412), and both server classes
replace `handle_error` with a logger that records only the exception type (1434-1456).
Test: `test_uninjectable_secrets_are_refused_without_printing_them` (checks stdout/stderr with `capfd`).

### F2: Transfer-Encoding bypass of redaction (High)

`http.client` decodes a body only when `Transfer-Encoding` is exactly `chunked`. With `Transfer-Encoding: gzip` it
reads the raw compressed bytes until close. Keyhole then redacted the *compressed* bytes (no match), stripped
`Transfer-Encoding` as hop-by-hop, and gave the worker a gzip blob holding the secret. Fix: any transfer-coding other
than `chunked`/`identity` is a 502 `upstream_encoding_error` (1220-1248).
Test: `test_unknown_response_transfer_coding_fails_closed`.

### F3: SSRF and DNS rebinding (High)

Allowlisting compared *names* only, then `http.client` resolved the name itself at connect time. So:

- an allowlisted name that resolves (or is re-pointed) to `169.254.169.254`, `127.0.0.1`, `10/8`, `100.64/10`
  (Tailscale), `fc00::/7`, `::ffff:127.0.0.1` got the credential;
- a DNS answer that changes between any check and the connect (rebinding) could not be caught at all.

Fix (1104-1136): the host is resolved **once** through `host_resolver` (default `socket.getaddrinfo`, 101). Every
answer is vetted by `_vet_address` (129). IPv4-mapped, 6to4, Teredo and NAT64 addresses are unwrapped first (106).
Then:

- unspecified, multicast, link-local (cloud metadata) and reserved addresses are always refused;
- loopback is allowed only for a loopback name (`localhost`, `127.x`, `::1`) or with an explicit opt-in;
- a loopback name must resolve to loopback;
- private/CGNAT/ULA addresses are allowed only when the owner allowlisted that exact IP literal, or set
  `meta.allow_private_network: true` on the resource (or `allow_private_network=True` on the proxy);
- a single bad answer in the set refuses the request.

The connection is then pinned to the vetted address (`_pinned_connector`, 653, set on the connection at 1217), while
`Host`, TLS SNI and certificate checks keep using the allowlisted name. This all happens before the secret is resolved.
Tests: `test_keyhole_refuses_names_that_resolve_to_internal_addresses_before_touching_the_secret` (10 cases; the secret
resolver is never called), `test_keyhole_connects_to_the_address_it_vetted_not_a_second_dns_answer` (a `.invalid`
name that system DNS can't resolve reaches the upstream only through the pinned IP, and a rebinding second answer is
never asked for), `test_private_name_without_opt_in_and_loopback_name_mismatch_are_refused`.

### F4: redaction gaps (Medium)

The old redactor covered raw, JSON-escaped, percent-encoded and padded standard base64 of the secret *alone*. An
upstream that echoes the request (debug endpoints, error pages, webhooks inspectors) defeated it with:

- base64 of a larger buffer (`base64("Authorization: Bearer " + key)`), where the key sits at another byte alignment;
- URL-safe or unpadded base64, or hex;
- PHP-style `\/` JSON escaping;
- a truncated echo (`sk-live-…` first 20 chars), or the secret inside a header **name**.

Fix (246-364): `_base64_variants` (304) adds the standard and URL-safe spellings at all three alignments, keeping only
the characters that depend on the secret alone. Hex (both cases), `\/` and non-ASCII JSON forms, and `quote()` with the
default safe set are added too. Any run of at least `PARTIAL_SECRET_MIN_CHARS` (12) consecutive secret characters is
found through sliding windows, merged into spans and replaced once (`_scrub`, 329). For a JSON service-account secret
only its long string leaves are windowed, so ordinary JSON boilerplate is not redacted. A response header whose *name*
contains secret material is dropped (1320-1326). The caller's lease token is redacted the same way (1189).
Test: `test_encoded_misaligned_and_partial_secret_echoes_are_redacted` (decodes the returned base64 again and looks
for the key).

### F5: URL parsing confusion (Medium)

`_validate_target_url` already refused userinfo, fragments, CR/LF/NUL and (through `normalize_request_path`)
traversal and backslashes in the path. It did not check the host itself. Now `_validate_hostname` (156) accepts only
ASCII DNS labels, canonical dotted-quad IPv4 or IPv6 literals, and refuses:

- numeric spellings `getaddrinfo` would turn into an IP the allowlist never saw (`2130706433`, `0x7f000001`,
  `0177.0.0.1`, `127.1`);
- IPv6 zone ids, non-ASCII (homoglyph) names, and backslashes or non-printable bytes anywhere in the authority;
- port 0.

Test: `test_keyhole_rejects_url_confusion_targets` (13 cases).

### F6: caller headers (Medium)

Caller headers were forwarded except hop-by-hop, `Host`, `Authorization`, `Accept-Encoding` and the Keyhole headers.
Now these are also dropped (65-92, 1190-1204):

- `X-Forwarded-*`, `Forwarded`, `Via`, `X-Real-IP`;
- `X-Original-URL`/`X-Rewrite-URL` and the method-override headers, which change what the upstream does after
  Keyhole checked the method and path;
- every `Proxy-*` header;
- `Content-Length` and `Expect` (`http.client` recomputes framing from the body it really sends);
- any header whose name is not an RFC 9110 token, or whose value has control bytes. Names are compared after
  stripping, so `Authorization ` with a trailing space no longer slips past.

Repeated caller headers are joined instead of the last copy silently winning (1401-1407).
Test: `test_caller_routing_and_framing_headers_never_reach_the_upstream`.

### F7: request smuggling into the proxy (Medium)

`_dispatch` read only `Content-Length` bytes. A `Transfer-Encoding: chunked` body was left on the socket and parsed
as the next keep-alive request. Requests with any `Transfer-Encoding`, or with conflicting `Content-Length` copies, are
now refused with 400 and the connection is closed (1391-1400).
Test: `test_chunked_request_bodies_are_refused_and_the_connection_closed` (exactly one response comes back).

### F8: short secrets (Medium)

`SecretRedactor.add` kept only variants of length >= 4, so a secret shorter than 4 characters was never redacted.
Keyhole now refuses to inject a secret shorter than `MIN_SECRET_CHARS` (8), because such a value can't be told apart
from ordinary response text (1161).

### F9: `az` argument injection (Low)

`resources.validate_secret_ref` and `fleet_secrets` accept `[A-Za-z0-9-]` names, including ones that start with `-`
(`akv://--debug/x`). The argv is a list, so there is no shell injection, not even through `az.cmd`: the characters
`cmd.exe` treats specially are excluded by the regex. But `az` would read the name as an option. `_get_akv` now
requires Azure's real name shapes (vault starts with a letter; neither name starts with `-`) before `az` runs (439).
Test: `test_akv_names_that_az_would_read_as_options_are_refused`.

### F10: case-folded path allowlists on Windows (Low)

`_path_matches_patterns` used `fnmatch.fnmatch`, which calls `os.path.normcase` and folds case on Windows. A grant
limited to `/v1/admin/*` also allowed `/v1/Admin/...`, which is a different resource to a case-sensitive upstream.
Now `fnmatch.fnmatchcase` (`board/resources.py:696`).
Test: `test_path_allowlists_are_case_sensitive_on_every_platform` (it passes on the old code on Linux; the bug only
showed on Windows).

### F11-F13 (Low)

- F11: `meta.inject_header` is checked as a header token. It may not be a framing or routing header (`Host`,
  `Content-Length`, `Transfer-Encoding`, `Cookie`, `X-Forwarded-*`, …). `Authorization` is still allowed (633, 1163).
- F12: client connections get `CLIENT_IDLE_TIMEOUT_S` (60 s) so idle or slow-loris sockets can't pile up threads
  (1382).
- F13: forwarded response header values are collapsed onto one line, so no CR/LF reaches the worker (1328).

### F14: budgets were never charged (Medium)

`handle_request` refused a grant whose `spent_eur >= budget_cap_eur`, and `evaluate_policy` refused a resource whose
`current_spend_eur` passed `monthly_budget_eur`. But nothing in the board ever added to either field, so a capped
grant could make unlimited requests.

Keyhole can't know what an arbitrary HTTP call really costs, because every provider reports usage differently. It
can, however, charge a cost the owner declares. A resource may now set `meta.cost_per_request_eur`: a finite,
non-negative number, checked when the resource is saved (`resources._validate_meta`). With it set, Keyhole:

- refuses early when the next charge would pass the grant's cap (step 2b);
- passes the cost to `evaluate_policy` as `proposed_spend_eur`, so the monthly-budget guardrail and the
  `max_spend_eur`/`max_budget_eur` rule conditions see it;
- after every gate and just before connecting, charges the grant's `spent_eur` and the resource's
  `current_spend_eur` in one `BEGIN IMMEDIATE` transaction (`SqliteBoardStore.charge_resource_grant`, step 7b). The
  charge is refused if it would pass either cap or the grant is no longer active, so concurrent requests can't
  overshoot together.

The charge is made for each forwarded attempt, including one that then fails upstream (fail closed: never under-count).
Without `cost_per_request_eur` nothing is charged, and the caps stay inert as before.
Tests: `test_keyhole_charges_the_declared_cost_and_stops_at_the_grant_cap`,
`test_concurrent_requests_never_spend_past_the_cap_together` (20 parallel requests against a 5-request budget: exactly
5 reach the upstream), `test_resource_monthly_budget_is_charged_and_enforced`,
`test_atomic_charge_refuses_inactive_grants_and_overshoot`, `test_invalid_declared_cost_is_refused_when_the_resource_is_saved`.

## Checked and found sound

- **Lease authentication** (781-822): the token is SHA-256 hashed (`resources.hash_lease_token`) and looked up by
  digest. The DB never holds the token, and there is no string comparison on the secret to time. Unknown, revoked,
  expired (timezone-less or unparseable `expires_at` counts as expired, 580) and wrong-capability grants fail before
  anything else is read. The budget check fails closed on non-finite values (868-889).
- **Order of gates**: lease → resource active → target parse → resource ∩ grant host allowlist (empty resource
  allowlist = deny, 984-1017) → TLS/URI scheme and port (545, 1019) → grant method/path (1043-1074) → policy rules
  (1076) → DNS vetting (1104) → secret resolution (1138). The secret is never resolved for a denied request.
- **Redirects**: `http.client` never follows them. 301/302/307/308 come back to the worker with `Location` redacted.
  Only one upstream request is ever made (test `test_redirects_are_returned_not_followed_and_never_leak_the_secret`).
- **Path confusion**: the path that is checked is the path that is sent. `forward_path` is rebuilt from the normalized,
  decoded path and re-quoted (598-630). `..` in any spelling, `%2e%2e`, double encoding, backslashes and `;params`
  are rejected or stripped before both the grant check and the policy check.
- **`/svc/<resource_id>/…`**: the resource comes from the grant, not from the caller. The suffix must start with `/`
  and goes through the same URL validation (923-982).
- **Compression**: gzip/deflate bodies are decompressed with a 16 MiB cap (zip bombs), multi-member gzip included.
  Unknown codings (`br`, `zstd`) fail closed. `Accept-Encoding: identity` is forced upstream (181-240).
- **Secret resolution errors**: messages name the reference (`akv://vault/name`, `env://VAR`), never a value. The
  worker gets a generic 502 (1138-1158). `file://` refuses symlinks along the path and non-regular files (463-498).
- **Audit trail**: SQLite `audit_events` and the JSONL file carry ids, host, method, normalized path and scrubbed
  reasons, never a lease token or secret (687-745).
- **Listener**: TCP binds only to `127.0.0.1`/`::1`/`localhost` (1493). The Unix socket is created under umask 0177
  and chmod 0600 in a 0700 directory. Default access logging is off (it would have logged query strings).
- **`web.py` routes**: `GET /api/resources`, `POST /api/resources` (upsert, delete, grant, revoke, list grants) and
  `/api/policy-rules` are page-only. They are not in `AGENT_PATHS` or `RELAY_ACTIONS`, and a board cookie presented
  by an agent process is refused (`web.py` `needs_user`, the `self._agent()` checks). So a worker can't mint itself a
  lease, widen a grant, or change a policy rule. Grant listings go through `resources.sanitize_grant` (no lease hash).
  The lease token is returned once, in the response to the page that issued it.

## Residual risks (not fixable inside the proxy)

- **A cooperative or compromised allowlisted upstream.** If an allowlisted service will echo a transformed secret
  (reversed, XOR'd, double-gzip inside a JSON string, one character per request), no redactor can catch every
  encoding. The partial-window rule limits a single response to fragments shorter than 12 characters, but many
  requests could still rebuild the secret from such fragments. The control is the allowlist: never allowlist an
  echo/debug/paste endpoint, and keep `allowed_paths` tight.
- **Lease theft between workers.** A lease is a bearer token. All workers run as the same OS user, so the 0600 socket
  doesn't separate them: a worker that reads another's lease (environment, files, process listing) can use it within
  that grant's scope. Short `ttl_seconds`, per-thread grants and revocation when a thread ends keep the impact small.
  Binding leases to the caller's identity needs per-worker OS users or `SO_PEERCRED` checks; this is not done.
- **Usage-based cost needs an external recorder.** Since F14, Keyhole charges the owner-declared flat
  `cost_per_request_eur`. It doesn't parse provider usage (tokens, compute time, response size), so when the real cost
  varies per call, either declare a conservative flat cost or have an external recorder add the actual spend. A
  resource without `cost_per_request_eur` is not metered at all.
- **Secret cache after rotation.** `akv://` values are cached in RAM for 300 s. A revoked *grant* is refused at once,
  but a rotated *secret* is picked up only after the TTL or `clear_cache()`.
- **Custom Unix socket paths.** `KeyholeServer` chmods the socket's parent to 0700 (1478). With a shared custom
  `keyhole.socket_path` parent, that changes the folder's mode, or fails to start when the board doesn't own it.
  The default `<DATA>/runtime/` is private; keep custom paths in a directory only the board uses.
- **Upstream TLS trust.** Certificates are checked against the system store through `ssl.create_default_context()`
  (or the injected context). Whoever controls the trust store controls where the credential can go.

## Verification

```sh
uv run pytest -q tests/test_keyhole_hardening.py tests/test_keyhole_proxy.py tests/test_resources_db.py \
    tests/test_cogit_plugins_bridge.py tests/test_layers.py
uv run python -I scripts/pre_pr_check.py
```

No `board/*.py` module was added or removed, so `tests/test_layers.py` is unchanged.
