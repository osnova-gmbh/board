# Board on Azure Container Apps

The OpenTofu configuration (`versions.tf`, `variables.tf`, `main.tf`, `outputs.tf`) deploys one board replica into an existing resource group: a user-assigned managed identity, a storage
account with an Azure Files share mounted at `/data` (`BOARD_DATA`), a Log Analytics workspace, a Container Apps
environment and the app. No secret is in the template. The Tailscale auth key (tailscale mode) is a Key Vault reference that the managed identity resolves. The storage
account key is passed to the Container Apps environment by the provider and therefore lives in the OpenTofu state: keep
the state private (use an encrypted remote backend for anything shared).

## Deploy

Use OpenTofu 1.10 or later. Set `ARM_SUBSCRIPTION_ID` and `BOARD_KEY_VAULT` for both modes.
For the default private mode, also supply `BOARD_TS_SECRET_ID` (a versionless secret URL in that vault),
`BOARD_TAILNET_HOST` (the node’s full DNS name) and `BOARD_TAILNET_USERS` (allowed logins).
Use an available node name. The sidecar requests its first DNS label and uses the same socket for containerboot and Serve.
If Serve fails 30 times, the sidecar exits so the platform can restart it. Each attempt has a five-second timeout.
Protect saved plans like state, including the scripts’ `board.tfplan`.

```sh
az login
BOARD_IMAGE='<registry>/<image>:<tag>' deploy/azure-container-apps/deploy.sh
```

PowerShell: `$env:BOARD_IMAGE='<registry>/<image>:<tag>'; deploy\azure-container-apps\deploy.ps1`.

The scripts run `tofu init`, `tofu plan -out` and `tofu apply` on that plan. They deploy into the existing resource
group named by `BOARD_RESOURCE_GROUP` (default `board`), use the group's location, and need `Microsoft.App` registered
and permission to assign roles. Extra arguments go to `tofu plan`. For external ingress, set
`TF_VAR_mobile_bearer_secret_id` to the versionless bearer secret URL and pass
`-var ingress_mode=external` to the shell script. `terraform.tfvars.example` lists every value with placeholders; copy it to
`terraform.tfvars` to use `tofu plan` directly.

The repository ships no container image: build one from this repository that starts `server.py` and push it to a
registry the environment can pull from.

## Secrets (`akv://`)

The identity gets `Key Vault Secrets User` on the vault named by `key_vault_name` and its client id is exported as
`AZURE_CLIENT_ID`, so `akv://<vault>/<secret>` references (`board/keyhole.py`, `board/fleet_secrets.py`) resolve
through the managed identity. The Dockerfile installs the locked `managed-identity` extra.
`BOARD_MANAGED_VAULT` selects `board/managed_vault.py` for Board secret references. It accepts only the configured
vault and requires the platform identity endpoint and header. It never falls back to a controller CLI sign-in.
The separate fleet provisioning CLI still uses its own sign-in. Use a dedicated RBAC-enabled vault because the grant covers every secret in it.

## Runtime scope

The supplied image controls model selection and federation. The repository image accepts per-thread model
choices and signs federation messages with Ed25519. This deployment does not enforce a particular model
or provide post-quantum hybrid end-to-end encryption. Do not rely on ingress TLS or signed messages for that guarantee.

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

Ingress must never forward public traffic through a loopback proxy. Board treats local peers as trusted.

## Health probes

`GET /healthz` is answered by the `health` container (`healthz.py`, run with the board image's `python3`, port 8081). It
asks the board's `/api/health` on `127.0.0.1:7820` (with that Host header) and returns 200 only when the board answers
200, otherwise 503. The startup, readiness and liveness probes are declared on the `board` container and call port 8081
of the replica's shared network (`health_path`), because the platform cannot reach the board's loopback listener. A
failing liveness probe therefore restarts the board, and the readiness probe takes the replica out of rotation while the
board is down.

## State and scale

The app runs exactly one replica (`min_replicas` = `max_replicas` = 1): the board locks its data folder, so a second
replica would refuse to start. Revisions are single-active. The share mounts with UID 10001 from the repository Dockerfile, owner-only directories and files.

## Tests

`uv run pytest tests/test_azure_container_apps_deploy.py` checks the HCL structure, `tofu fmt` and (with the CLI installed) `tofu validate` and `tofu test` (`tests/manifest.tftest.hcl`: both ingress modes planned against a mocked
provider), runs `healthz.py` against a real board process, the scripts' syntax, and that no secret, subscription or
personal identifier is in the package. Set `BOARD_TOFU_PLUGIN_DIR` to a local provider mirror where the registry is
unreachable. It does not contact Azure.

## Not yet run

`tofu plan` and `tofu apply` have not been run against a live subscription (they need Azure credentials and a board
image); only `tofu fmt`, `tofu validate` and `tofu test` (mocked provider) have. `deploy.ps1` has not been run on Windows.
