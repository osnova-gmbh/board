# Board on Azure Container Apps

The OpenTofu configuration (`versions.tf`, `variables.tf`, `main.tf`, `outputs.tf`) deploys one board replica into an existing resource group: a user-assigned managed identity, a storage
account with an Azure Files share mounted at `/data` (`BOARD_DATA`), a Log Analytics workspace, a Container Apps
environment and the app. No secret is in the template. The Tailscale auth key (tailscale mode) is a Key Vault reference that the managed identity resolves. The storage
account key is passed to the Container Apps environment by the provider and therefore lives in the OpenTofu state: keep
the state private (use an encrypted remote backend for anything shared).

## Deploy

```sh
az login
BOARD_IMAGE=<registry>/<image>:<tag> deploy/azure-container-apps/deploy.sh
```

PowerShell: `$env:BOARD_IMAGE='<registry>/<image>:<tag>'; deploy\azure-container-apps\deploy.ps1`.

The scripts run `tofu init`, `tofu plan -out` and `tofu apply` on that plan. They deploy into the existing resource
group named by `BOARD_RESOURCE_GROUP` (default `board`), use the group's location, and need `Microsoft.App` registered
and the subscription chosen through `az account set` or `ARM_SUBSCRIPTION_ID`. Optional environment: `BOARD_KEY_VAULT`,
`BOARD_TS_SECRET_ID`, `BOARD_TAILNET_HOST`, `BOARD_TAILNET_USERS`. Extra arguments go to `tofu plan`, for example
`./deploy.sh -var ingress_mode=external`. `terraform.tfvars.example` lists every value with placeholders; copy it to
`terraform.tfvars` to use `tofu plan` directly. OpenTofu 1.9 or later is needed: the variable validations refer to
other variables, which 1.8 and older refuse to parse.

Build the image from the repository's `Dockerfile` (`docker build -t <registry>/<image>:<tag> .`) and push it to a
registry the environment can pull from. It runs rootless as `board` (UID 10001) with the code in `/app` owned by root,
so the board cannot change its own code; the share is mounted with `uid=10001,dir_mode=0700,file_mode=0600`, so the
board owns `/data` and no other user in the replica can read it.

## Secrets

The two ingress secrets (the Tailscale auth key, the mobile bearer) are Container Apps Key Vault references: the
platform reads them with the user-assigned identity, which gets `Key Vault Secrets User` on the vault named by
`key_vault_name`. That name is required, because both ingress modes read their secret from it, and the secret URLs
must name that vault. The grant covers the whole vault: use one dedicated to this board.

`akv://<vault>/<secret>` references inside the board (`board/keyhole.py`) do **not** resolve in this image: they
call the Azure CLI (`board/fleet_secrets.py`, `az keyvault secret show`), which the image does not install, so each
one fails closed with `SecretResolutionError` ("is the Azure CLI installed?") and reveals nothing. The client id is
exported as `AZURE_CLIENT_ID` for a managed-identity resolver; until the board has one, put values the board needs
at runtime in `env://` or `file://` references on the `/data` share instead.

## Runtime scope

This recipe deploys whatever image `board_image` names; it does not pin or attest a model, and the repository image
lets each thread choose its engine and model. Federation requests are signed with Ed25519 and travel inside the
tailnet's WireGuard tunnel (and TLS from `tailscale serve`); there is no post-quantum hybrid end-to-end encryption.

## Ingress

| `ingress_mode` | What is opened |
| --- | --- |
| `tailscale` (default) | No Container Apps ingress. A Tailscale sidecar joins the tailnet with the auth key from Key Vault (`tailscale_authkey_secret_id`) and runs `tailscale serve` to the board; set `tailnet_host` and `tailnet_users` as in `docs/vps.md`. |
| `external` | HTTPS ingress on the app's `*.azurecontainerapps.io` name, straight to the board's port 7820. Needs `mobile_bearer_secret_id`. |

In `tailscale` mode the board listens on `127.0.0.1` only (`BOARD_BIND_HOST`) and `tailscale serve` is its one caller.
In `external` mode it listens on every interface: the platform's ingress connects from another address, so the board
treats every request as an outside peer and asks for the mobile credentials (`BOARD_MOBILE_BEARER_TOKEN`, read from
the Key Vault secret `mobile_bearer_secret_id` through the managed identity; `key_vault_name` must name that vault).
Without that secret the plan stops: the board would refuse every caller.

There is no relay to `127.0.0.1`. The board trusts a loopback caller that sends its local Host header and hands it
the owner's sign-in cookie, so forwarding outside traffic to the loopback listener would let anyone who can forge the
Host header in. `tests/test_azure_container_apps_deploy.py` shows this against a real board process.

## Federation (Master and nodes)

Set `federation_node = true` (tailscale mode only) to let a Master on the tailnet reach this board as a node. The
board's signed federation listener (`board/federation_http.py`) then goes to `127.0.0.1:7822` (`BOARD_REMOTE_HOST`,
`BOARD_REMOTE_PORT`), and the Tailscale sidecar publishes it with `tailscale serve --https=8443`, so the Master's peer
URL is `https://<tailnet_host>:8443`. The listener is never on the public ingress, and `external` mode refuses
`federation_node`.

The listener starts only when the board's own settings say so. The first start copies the example settings, whose
`federation.mode` is `off`, and that setting wins over `BOARD_FEDERATION_ENABLED`. So switch Settings to `node`, or set
`federation` in `/data/board-settings.json`: `mode: node`, `board_id`, and the Master's key under `trusted_keys`
(role `master`). The node's signing key goes in `/data/runtime/federation-keys.json` (`node_private_key_b64`), on the
share and outside the template. Every request must carry the Master's Ed25519 signature for this `board_id`:
unsigned requests, unknown keys and signatures for another board get 401.

## Health probes

`GET /healthz` is answered by the `health` container (`healthz.py`, run with the board image's `python3`, port 8081). It
asks the board's `/api/health` on `127.0.0.1:7820` (with that Host header) and returns 200 only when the board answers
200, otherwise 503. The startup, readiness and liveness probes are declared on the `board` container and call port 8081
of the replica's shared network (`health_path`), because the platform cannot reach the board's loopback listener. A
failing liveness probe therefore restarts the board, and the readiness probe takes the replica out of rotation while the
board is down.

## State and scale

The app runs exactly one replica (`min_replicas` = `max_replicas` = 1): the board locks its data folder, so a second
replica would refuse to start. Revisions are single-active.

## Tests

`uv run pytest tests/test_azure_container_apps_deploy.py` checks the HCL structure, `tofu fmt` and (when the provider can be
installed) `tofu validate` and `tofu test` (`tests/manifest.tftest.hcl`: both ingress modes planned against a mocked
provider), runs `healthz.py` against a real board process, the scripts' syntax, and that no secret, subscription or
personal identifier is in the package. Set `BOARD_TOFU_PLUGIN_DIR` to a local provider mirror where the registry is
unreachable. It does not contact Azure.

## Not yet run

`tofu plan` and `tofu apply` have not been run against a live subscription (they need Azure credentials and a board
image); only `tofu fmt`, `tofu validate` and `tofu test` (mocked provider) have. `deploy.ps1` has not been run on Windows.
