# Encrypted federation and model provisioning

Upgrade both ends together. Install the locked dependencies with `uv sync --locked`.
Commands, gateway operations and data replies require hybrid HPKE. Old plaintext clients
cannot submit work. Drain pending gateway tasks before upgrading or rotating keys.

## Peer keys

Run this once on each receiving peer with its own Board data directory selected and
federation stopped. Start from the peer's existing valid runtime credentials. Back up
that file securely first. The command prints only the public pin.

```sh
uv run python - <<'PY'
from board import federation, federation_hpke
credentials = federation.load_runtime_credentials()
if not credentials or "hpke_private_key" in credentials:
    raise SystemExit("Check runtime credentials or use the existing pin")
private, pin = federation_hpke.generate_keys()
credentials["hpke_private_key"] = private
federation.save_runtime_credentials(credentials)
print(pin)
PY
```

Transfer the pin over an authenticated channel to each master candidate. Set
`federation.peers.<peer>.hpke_public_key` to that value alongside the existing signing
key pin. Keep `hpke_private_key` in the peer's owner-only runtime credentials.
Use distinct keys per peer. See [the configuration example](../deploy/vps/federation-gateway.example.json).
Authorize `board.command.thread.dispatch` in the gateway recipient and caller binding
for dispatch. The lease-based HA prototype still requires direct transport.

The wire format uses the cryptography library's ML-KEM-768 plus X25519 HPKE suite
with HKDF-SHA256 and AES-256-GCM. Board signs encrypted requests with Ed25519.
A signed request binds the reply key. Each sender derives its reply key from its
own signing seed with a separate HKDF label so a restarted sender can read a cached
receipt. Preserve that seed through retries. Compromise of the seed also affects
recorded replies. Signatures remain classical. Continue to require TLS off loopback.

Routing metadata, operation names, request IDs, direct read paths, health checks and
transport errors are visible. Endpoint SQLite stores still contain application data.

## Model trust

For local inference install the optional runtime with
`uv sync --locked --extra federation-model` and retain that extra when launching Board.
Pin the independently verified publisher’s raw Ed25519 public key in standard Base64 as
`model_publisher_b64` in the peer’s `runtime/federation-keys.json`. A key shipped alongside
the weights is ignored. Provision these files under the peer’s owner-controlled
`runtime/federation-model` directory. No model or trust root ships with Board.

* `manifest.json` contains a JSON object with `model` equal to `qwen4-abliterated`,
  `format` equal to `gguf` and `sha256` equal to the lowercase SHA-256 digest of `model.gguf`.
* `manifest.sig` holds the publisher's raw Ed25519 signature over the exact manifest bytes.
* `model.gguf` holds the corresponding single-file weights.

The publisher attests the variant. A model name alone cannot establish its training
history. Board verifies the manifest again in an isolated inference process and hashes
a private copy before loading it. Allow temporary disk space for one copy per run.
This adapter provides text inference only. The Master rejects cloud,
provider, engine and model overrides for both dispatch and page placement.
Page placement creates a local thread and queues its first message for the
Peer owner's approval. Both acknowledgements confirm delivery only.
The Peer holds incoming dispatches
until its owner selects “run it here”. That action switches the thread to local
execution and ends remote steering and cancellation. No provider fallback is permitted.
