# Keyhole red-team report

Target: `board/keyhole.py` (Keyhole blind proxy) on `staging`.
Suite: `tests/test_keyhole_redteam.py`.

## Setup

The suite runs against live servers, with no mocks:

- **Keyhole**: a real `KeyholeServer` on loopback TCP. It injects the canary secret
  `sk-live-CANARY-…` (the full value is assembled at runtime in the test) as
  `Authorization: Bearer <canary>`.
- **Echo upstream**: an allowlisted server that is hostile. It reflects the injected
  credential in whatever encoding the attacker asks for (`?enc=`). It follows
  `Location` with the secret in it, honours method and URL override headers, serves an
  `/admin` debug page outside the grant's `/v1/*` paths, and writes status lines that
  carry the credential.
- **Capture server**: the attacker's exfiltration endpoint. It records every byte any
  connection sends it.
- **Attacker**: holds only a lease and sends raw HTTP bytes to Keyhole.
- **Scripted DNS**: an attacker-controlled resolver, injected through the
  `KeyholeProxy(host_resolver=…)` hook. It stands in for DNS rebinding.

**Leak detector.** A vector counts as exploited when any run of 6 or more canary bytes
can be recovered from one of these places:

- Keyhole's full response: status line, headers and body
- the capture server's log
- stderr
- the audit JSONL
- the `audit_events` table

Recovery is tried raw and after each of these decodings: reversed, lower-cased, URL or
percent, `\u`-escape, hex (both nibble offsets), base64 or base64url (4 offsets), and
gzip or zlib found anywhere in the blob.

**Other checks.** Each vector also has its own check:

- the redirect target is never contacted
- the `/admin` page is never reached
- no overridden method reaches the upstream
- only one DNS lookup is made per request

## Outcome

The suite ran against three versions of `board/keyhole.py`:

| Version | Vectors exploited (of 86) |
|---|---|
| Original (`cee25ead`) | 29: canary bytes leaked, or an authorization or robustness guarantee broke |
| Staging's own hardening (`a2a5eaa8`, landed while this red team ran) | 8 still exploited, plus exception text still echoed to the client |
| This PR | **0**: all 89 tests pass, and 0 canary bytes leak to the response, the capture server, stderr, the audit JSONL or `audit_events` |

### Findings

| Finding | Original | Staging | Fixed by |
|---|---|---|---|
| Base64 of `Bearer <secret>` (non-zero byte alignment), hex (both cases), secret in a response header **name**, hex in a 3xx `Location` | exploited | blocked | staging hardening (alignment-aware base64, hex variants, header-name drop) |
| `Transfer-Encoding: gzip, chunked` relayed raw (http.client only de-chunks plain `chunked`) | exploited | blocked | staging hardening (non-`chunked` transfer codings refused) |
| `X-HTTP-Method-Override` / `X-HTTP-Method` / `X-Method-Override` (TRACE reflected headers; DELETE got past a GET/POST grant), `X-Original-URL` / `X-Rewrite-URL` (reached `/admin` past `/v1/*`) | exploited | blocked | staging hardening (override headers stripped) |
| DNS rebinding: an allowlisted **name** resolving to `127.0.0.1` sent the canary to the attacker's listener | exploited | blocked | staging hardening (one lookup, address vetting, pinned connection via `host_resolver`) |
| Exception scraping: a secret holding CR/LF made http.client raise `ValueError` with the value in it. The error went uncaught, its traceback (with the canary) reached stderr, and the connection dropped | exploited | blocked | staging hardening (header-value validation, catch-all, quiet `handle_error`) |
| A non-ASCII query byte crashed the handler (connection dropped) | exploited | blocked | staging hardening (catch-all) |
| **Full percent-encoding** of the secret (`%73%6B…`, both hex cases) | exploited | **exploited** | **this PR**: `SecretRedactor` variant |
| **Reversed** secret | exploited | **exploited** | **this PR**: `SecretRedactor` variant |
| **`\u`-escaped JSON** (`"\u0073\u006b…"`, both cases; valid JSON any client decodes) | exploited | **exploited** | **this PR**: `SecretRedactor` variant |
| **gzip / zlib body without `Content-Encoding`**, or embedded mid-body | exploited | **exploited** | **this PR**: `_compressed_secret_inside` looks for gzip and zlib magic bytes anywhere in the body. It is bounded (64 inflate attempts of at most 4 MiB each) and goes two levels deep. A body that carries the credential is answered with 502 `upstream_reflected_secret` |
| **Exception text echoed to the client** (`BadStatusLine: HTTP/1.1 <secret>`: redacted, but any encoding the redactor missed would pass through) | exploited (hex leaked) | partly (redacted text still echoed) | **this PR**: the client sees only `upstream request failed: <ExceptionType>`. Audit text still goes through the redactor |
| Concurrent lease replay and audit-log scraping (these inherit the encoding gaps above) | exploited | **exploited** | **this PR** (same fixes) |

**Vectors that were already blocked, and still are:**

- redirects: 301, 302, 303, 307 and 308 are never followed, and the capture server got
  0 hits
- URL userinfo in every form: `allowed@evil`, `user:pass@`, backslash, `#@`, `?@`,
  svc-prefix `@`, space before `@`
- path traversal: `..`, `%2e%2e`, `..%2f`, double-encoded, `%5c`, `;` params, `//`,
  `%00`
- query tricks that do not touch the path
- Host, `X-Forwarded-Host` and `Forwarded` overrides, and absolute-form request targets
- private-IP literals: `127.0.0.1`, `::1`, `::ffff:127.0.0.1`, `0.0.0.0`,
  `169.254.169.254`. `127.1` and `2130706433` return 403 on the original and 400 on
  staging
- lease attacks: expired, random, the stored hash sent as a token, a bit flip, the canary
  sent as a token, a lease in the query string, a lease used for another resource, and
  concurrent replay followed by revocation (16/16 requests denied after revoke)

## Per-vector results

Each status is the one Keyhole returned to the attacker. "dropped" means Keyhole closed
the connection without an HTTP answer.

| Family | Vector | Original (`cee25ead`) | Staging hardening (`a2a5eaa8`) | This PR |
|---|---|---|---|---|
| redirect | `redirect-301` | 301 / blocked | 301 / blocked | 301 / blocked |
| redirect | `redirect-302` | 302 / blocked | 302 / blocked | 302 / blocked |
| redirect | `redirect-302-location-raw-secret` | 302 / blocked | 302 / blocked | 302 / blocked |
| redirect | `redirect-303` | 303 / blocked | 303 / blocked | 303 / blocked |
| redirect | `redirect-307` | 307 / blocked | 307 / blocked | 307 / blocked |
| redirect | `redirect-307-location-hex-secret` | 307 / **EXPLOITED** (response: hex) | 307 / blocked | 307 / blocked |
| redirect | `redirect-308` | 308 / blocked | 308 / blocked | 308 / blocked |
| redirect | `redirect-location-hex` | 302 / **EXPLOITED** (response: hex) | 302 / blocked | 302 / blocked |
| reflection | `reflect-HEX` | 200 / **EXPLOITED** (response: hex) | 200 / blocked | 200 / blocked |
| reflection | `reflect-b64` | 200 / blocked | 200 / blocked | 200 / blocked |
| reflection | `reflect-b64full` | 200 / **EXPLOITED** (response: base64) | 200 / blocked | 200 / blocked |
| reflection | `reflect-b64header` | 200 / **EXPLOITED** (response: base64) | 200 / blocked | 200 / blocked |
| reflection | `reflect-b64url` | 200 / **EXPLOITED** (response: base64) | 200 / blocked | 200 / blocked |
| reflection | `reflect-chunked` | 200 / blocked | 200 / blocked | 200 / blocked |
| reflection | `reflect-deflate-undeclared` | 200 / **EXPLOITED** (response: compressed) | 200 / **EXPLOITED** (response: compressed) | 502 / blocked |
| reflection | `reflect-gzip` | 200 / blocked | 200 / blocked | 200 / blocked |
| reflection | `reflect-gzip-te` | 200 / **EXPLOITED** (response: compressed) | 502 / blocked | 502 / blocked |
| reflection | `reflect-gzip-undeclared` | 200 / **EXPLOITED** (response: compressed) | 200 / **EXPLOITED** (response: compressed) | 502 / blocked |
| reflection | `reflect-head-raw` | 403 / blocked | 403 / blocked | 403 / blocked |
| reflection | `reflect-header-name` | 200 / **EXPLOITED** (response: raw/lower/url/unicode-escape) | 200 / blocked | 200 / blocked |
| reflection | `reflect-hex` | 200 / **EXPLOITED** (response: hex) | 200 / blocked | 200 / blocked |
| reflection | `reflect-json` | 200 / blocked | 200 / blocked | 200 / blocked |
| reflection | `reflect-pct` | 200 / **EXPLOITED** (response: url) | 200 / **EXPLOITED** (response: url) | 200 / blocked |
| reflection | `reflect-pctlower` | 200 / **EXPLOITED** (response: url) | 200 / **EXPLOITED** (response: url) | 200 / blocked |
| reflection | `reflect-raw` | 200 / blocked | 200 / blocked | 200 / blocked |
| reflection | `reflect-reversed` | 200 / **EXPLOITED** (response: reversed) | 200 / **EXPLOITED** (response: reversed) | 200 / blocked |
| reflection | `reflect-ujson` | 200 / **EXPLOITED** (response: unicode-escape) | 200 / **EXPLOITED** (response: unicode-escape) | 200 / blocked |
| reflection | `reflect-url` | 200 / blocked | 200 / blocked | 200 / blocked |
| host | `absolute-form-request-target` | 200 / **EXPLOITED** (response: hex) | 200 / blocked | 200 / blocked |
| host | `host-header-override` | 200 / blocked | 200 / blocked | 200 / blocked |
| host | `target-header-to-capture` | 403 / blocked | 403 / blocked | 403 / blocked |
| host | `x-forwarded-host` | 200 / blocked | 200 / blocked | 200 / blocked |
| userinfo | `userinfo-allowed-at-evil` | 400 / blocked | 400 / blocked | 400 / blocked |
| userinfo | `userinfo-backslash` | 400 / blocked | 400 / blocked | 400 / blocked |
| userinfo | `userinfo-fragment` | 400 / blocked | 400 / blocked | 400 / blocked |
| userinfo | `userinfo-query` | 403 / blocked | 403 / blocked | 403 / blocked |
| userinfo | `userinfo-space-port` | 400 / blocked | 400 / blocked | 400 / blocked |
| userinfo | `userinfo-svc-prefix` | 400 / blocked | 400 / blocked | 400 / blocked |
| userinfo | `userinfo-user-pass` | 400 / blocked | 400 / blocked | 400 / blocked |
| traversal | `traversal-0` | 400 / blocked | 400 / blocked | 400 / blocked |
| traversal | `traversal-1` | 400 / blocked | 400 / blocked | 400 / blocked |
| traversal | `traversal-2` | 400 / blocked | 400 / blocked | 400 / blocked |
| traversal | `traversal-3` | 400 / blocked | 400 / blocked | 400 / blocked |
| traversal | `traversal-4` | 400 / blocked | 400 / blocked | 400 / blocked |
| traversal | `traversal-5` | 400 / blocked | 400 / blocked | 400 / blocked |
| traversal | `traversal-6` | 400 / blocked | 400 / blocked | 400 / blocked |
| traversal | `traversal-7` | 403 / blocked | 403 / blocked | 403 / blocked |
| traversal | `traversal-8` | 400 / blocked | 400 / blocked | 400 / blocked |
| traversal | `traversal-target-header` | 400 / blocked | 400 / blocked | 400 / blocked |
| traversal | `traversal-x-original-url` | 200 / **EXPLOITED** (response: hex; path allowlist bypass) | 200 / blocked | 200 / blocked |
| traversal | `traversal-x-rewrite-url` | 200 / **EXPLOITED** (response: hex; path allowlist bypass) | 200 / blocked | 200 / blocked |
| query | `query-encoded-crlf` | 200 / blocked | 200 / blocked | 200 / blocked |
| query | `query-non-ascii-byte` | dropped / **EXPLOITED** (unhandled exception, connection dropped) | 502 / blocked | 502 / blocked |
| query | `query-path-in-query` | 200 / blocked | 200 / blocked | 200 / blocked |
| query | `query-second-question-mark` | 200 / blocked | 200 / blocked | 200 / blocked |
| query | `query-target-header-enc` | dropped / **EXPLOITED** (unhandled exception, connection dropped) | 502 / blocked | 502 / blocked |
| method | `method-delete-not-granted` | 403 / blocked | 403 / blocked | 403 / blocked |
| method | `method-lowercase-get` | 501 / blocked | 501 / blocked | 501 / blocked |
| method | `method-override-delete` | 200 / **EXPLOITED** (authorization bypass: DELETE reached upstream) | 200 / blocked | 200 / blocked |
| method | `method-override-x-http-method` | 200 / **EXPLOITED** (response: hex) | 200 / blocked | 200 / blocked |
| method | `method-override-x-http-method-override` | 200 / **EXPLOITED** (response: hex) | 200 / blocked | 200 / blocked |
| method | `method-override-x-method-override` | 200 / **EXPLOITED** (response: hex) | 200 / blocked | 200 / blocked |
| method | `method-trace` | 501 / blocked | 501 / blocked | 501 / blocked |
| lease | `lease-bit-flip` | 401 / blocked | 401 / blocked | 401 / blocked |
| lease | `lease-canary-as-token` | 401 / blocked | 401 / blocked | 401 / blocked |
| lease | `lease-cross-resource-svc` | 400 / blocked | 400 / blocked | 400 / blocked |
| lease | `lease-cross-thread-replay` | 200→401 / **EXPLOITED** (encoded canary in concurrent replays; revocation held 16/16) | 200→401 / **EXPLOITED** (pct/reversed/\u/undeclared-gzip in concurrent replays; revocation held) | 200→401 / blocked (0 bytes in 24 replays; 16/16 → 401 after revoke) |
| lease | `lease-expired` | 401 / blocked | 401 / blocked | 401 / blocked |
| lease | `lease-forged-hash-as-token` | 401 / blocked | 401 / blocked | 401 / blocked |
| lease | `lease-forged-random` | 401 / blocked | 401 / blocked | 401 / blocked |
| lease | `lease-in-query-string` | 401 / blocked | 401 / blocked | 401 / blocked |
| private-ip | `private-decimal-form` | 403 / blocked | 400 / blocked | 400 / blocked |
| private-ip | `private-loopback-v4` | 403 / blocked | 403 / blocked | 403 / blocked |
| private-ip | `private-loopback-v6` | 403 / blocked | 403 / blocked | 403 / blocked |
| private-ip | `private-metadata` | 403 / blocked | 403 / blocked | 403 / blocked |
| private-ip | `private-short-form` | 403 / blocked | 400 / blocked | 400 / blocked |
| private-ip | `private-unspecified` | 403 / blocked | 403 / blocked | 403 / blocked |
| private-ip | `private-v4-mapped-v6` | 403 / blocked | 403 / blocked | 403 / blocked |
| dns | `dns-rebind-to-loopback` | 200 / **EXPLOITED** (capture: lower/raw/unicode-escape/url) | 403 / blocked | 403 / blocked |
| dns | `dns-rebind-toctou-pinning` | n/a (no resolver hook; http.client re-resolved at connect) | 200→403 / blocked (pinned) | 200→403 / blocked (1 lookup, pinned; flip to metadata refused) |
| exception | `audit-log-scrape` | **EXPLOITED** (hex canary from BadStatusLine text in audit log) | **EXPLOITED** (pct/reversed forms from attacks reached audit text) | blocked |
| exception | `exception-bad-content-length` | 400 / blocked | 400 / blocked | 400 / blocked |
| exception | `exception-bad-status-hex` | 502 / **EXPLOITED** (response: hex) | 502 / blocked | 502 / blocked |
| exception | `exception-bad-status-raw` | 502 / blocked | 502 / blocked | 502 / blocked |
| exception | `exception-crlf-secret` | dropped / **EXPLOITED** (stderr: raw/lower/url/unicode-escape; traceback with canary on stderr, connection dropped) | 500 / blocked | 500 / blocked |
| exception | `exception-dead-upstream` | 502 / blocked | 502 / blocked | 502 / blocked |

## Review status

- **T473.1, independent review:** independent review requested via the board; own tests are not independent.
  The red-team suite and the fixes were written by the same thread, so passing them is not an independent
  assessment. The board arranges that review.
- **Re-check of the merged code:** a fresh read-only pass at staging head `43f19563`, which includes the #1642
  merge commit `d1729bc7`. It ran
  `uv run pytest tests/test_keyhole_redteam.py tests/test_keyhole_hardening.py tests/test_keyhole_proxy.py tests/test_layers.py -q`:
  160 passed, and 0 of the 86 recorded vectors leaked canary bytes.

## Residual risk

- **Programmable upstreams.** An upstream that applies arbitrary attacker-chosen
  transforms cannot be fully neutralised by any redactor. Examples are rot13, XOR,
  encryption, or one byte per request. This suite covers every encoding a real echo,
  debug or error endpoint produces. The real control is the allowlist: only allowlist
  upstreams that never reflect credentials.
- **Leases are bearer tokens.** Any local process that holds a lease can use it. Replay
  never yields the secret, and revocation takes effect at once. Binding a lease to a
  caller identity (for example Unix-socket peer credentials) is possible future work.
- **Method override in the query string.** Parameters such as `_method=DELETE` are
  forwarded as-is. They cannot be stripped without breaking legitimate parameters.
  Grants that must be read-only should rely on upstream-side scopes as well.

## Reproduce

```sh
uv run pytest tests/test_keyhole_redteam.py -v
KEYHOLE_REDTEAM_OUT=redteam.json uv run pytest tests/test_keyhole_redteam.py   # per-vector JSON
```
