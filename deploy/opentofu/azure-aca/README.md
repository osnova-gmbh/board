# Private board-4 peer

This OpenTofu root uses the existing Container Apps module with its own state.
The resource group must be `board` in `germanywestcentral`. The app prefix
is `board4` for storage naming. The federation ID and requested tailnet
hostname are `board-4`. No public ingress or page relay is deployed.

## Verify from the repository root

```sh
uv sync
# If chromium is absent from PATH
uv run playwright install chromium
uv run python -I scripts/verify_federation_e2e.py
```

Select individual checks with repeated `--only federation`, `--only container`
or `--only agent-box`. A failed check exits nonzero after the remaining checks.
The first starts a disposable Master and two peers with fresh signing keys,
SQLite databases and bounded arithmetic workers. Chromium drives the page API.
The workers demonstrate actual steering and cancellation without paid engines.
The second builds the checkout, starts a fresh container and creates a thread
through the loopback published port. Set `BOARD_BUILD_CA` to a trusted PEM
bundle if the build uses a private HTTPS proxy. For persistent local use,
set `BOARD_MOBILE_BEARER_TOKEN` in the shell and run `docker compose up -d --build`.

## Provision

Use a private state backend or an encrypted working directory. Plans and state
contain the storage key. Register the required resource providers, including
Microsoft.App, and use an account allowed to assign roles. Use a dedicated
RBAC vault in the group because the identity gets Secrets User on that vault.
Enable tailnet HTTPS, reserve the hostname, and use a reusable, ephemeral,
tagged enrollment key in the vault. Limit inbound TCP 443 to the Master.
The sidecar has ephemeral state. Confirm its actual DNS name after replacement.

```sh
az login
export ARM_SUBSCRIPTION_ID="$(az account show --query id -o tsv)"
az group show -n board --query location
# Push the tested linux/amd64 image to a registry accessible by the app.
export TF_VAR_board_image='registry.example/board@sha256:REPLACE_WITH_DIGEST'
export TF_VAR_key_vault_name='REPLACE_WITH_VAULT'
export TF_VAR_tailscale_authkey_secret_id="https://$TF_VAR_key_vault_name.vault.azure.net/secrets/REPLACE_WITH_NAME"
cd deploy/opentofu/azure-aca
tofu init
tofu validate
tofu plan -out=board.tfplan
# Review resources and identity grants before provisioning.
tofu apply board.tfplan
```

## Pair once

For a fresh deployment the web process starts independently of federation.
Use the private `board-data` share on the account from `tofu output -raw storage_account`.
Stop the app before editing its files. Back up existing files and merge the
following keys, preserving all other settings. Keep one writer. Verify that
UID 10001 can write the mount and that SQLite locking, restart and persistence
work on the share before assigning production work.

Generate each pair **on its own trusted host**, from a checkout with `uv sync`.
Replace the issuer with `board-4` on the peer. Keep the seed local. Transfer
only the printed ID and public key over an authenticated channel.

```sh
cd "$(git rev-parse --show-toplevel)"
umask 077
uv run python - <<'PY'
from pathlib import Path
from board.federation_crypto import generate_keypair
kid, seed, public = generate_keypair(issuer="board-1")
with (Path.home() / "private-seed").open("x") as f:
    f.write(seed)
print(kid, public)
PY
```

Delete ~/private-seed once stored.
Keep both runtime files owner-only. Never put seeds in settings or tfvars.

In the peer's `/data/board-settings.json` merge

```json
{"federation":{"mode":"node","board_id":"board-4","remote_host":"127.0.0.1","remote_port":7830,
 "trusted_keys":[{"key_id":"MASTER_KID","issuer_board":"board-1","public_key_b64":"MASTER_PUBLIC","role":"master"}]}}
```

In `/data/runtime/federation-keys.json` set `{"node_private_key_b64":"PEER_SEED"}`.
On board-1 merge the following in its settings, using the actual Serve name.

```json
{"federation":{"mode":"master","board_id":"board-1","peers":{"board-4":{
 "url":"https://board-4.example.ts.net","key_id":"MASTER_KID","peer_public_key_b64":"PEER_PUBLIC"}}}}
```

In the Master's data directory merge
`{"peers":{"board-4":{"private_key_b64":"MASTER_SEED"}}}` into
`runtime/federation-keys.json`. Restart both. Serve forwards HTTPS to
the signed listener on 7830. An unsigned GET of `/remote/v1/health` must
return 401. Confirm signed polling in the Master's fleet view, then send
an approved task from the page and verify its peer status. A green app
probe alone establishes no pairing or engine credentials.

## Reach the local RTX 5090 from a VPS Board

Run the OpenAI-compatible server on agent-box loopback port 8000, require
an API key and enable MagicDNS and HTTPS. On agent-box run
`tailscale serve --bg http://127.0.0.1:8000`. Allow TCP 443 only from the
Board VPS identities. Join each VPS to that tailnet, then run these commands
as the Board service user in its network namespace.

```sh
export AGENT_BOX_URL=https://agent-box.example.ts.net/v1
# Replace the DNS suffix. Supply AGENT_BOX_KEY from the service secret store.
# Optionally set AGENT_BOX_MODEL to an exact advertised ID.
uv run python -I scripts/verify_federation_e2e.py --only agent-box
```

The check reports the Tailscale ping separately, lists models and times a
short chat completion. The default HTTP address assumes a private tailnet
listener on agent-box:8000. Prefer the Serve URL above. Configure the
Board-launched OpenAI-compatible client with the same base URL, key and
model (for SDK clients, OPENAI_BASE_URL and OPENAI_API_KEY). AGENT_BOX_*
is probe configuration only. A successful probe proves service-network
access, not model selection by a running engine or GPU placement. The
userspace ingress sidecar does not route outbound requests from other
containers. An ACA client needs separate private egress.
