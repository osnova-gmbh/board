# Board on Azure Container Apps

`main.bicep` deploys one board replica into an existing resource group: a user-assigned managed identity, a storage
account with an Azure Files share mounted at `/data` (`BOARD_DATA`), a Log Analytics workspace, a Container Apps
environment and the app. No secret is in the template. The storage key is read by the platform during the deployment,
and the Tailscale auth key (tailscale mode) is a Key Vault reference that the managed identity resolves.

## Deploy

```sh
az login
BOARD_IMAGE=<registry>/<image>:<tag> deploy/azure-container-apps/deploy.sh
```

PowerShell: `$env:BOARD_IMAGE='<registry>/<image>:<tag>'; deploy\azure-container-apps\deploy.ps1`.

The scripts deploy into the resource group named by `BOARD_RESOURCE_GROUP` (default `board`); the group's location is
used, and `Microsoft.App` must be registered. Optional environment: `BOARD_KEY_VAULT`, `BOARD_TS_SECRET_URL`,
`BOARD_TAILNET_HOST`, `BOARD_TAILNET_USERS`. Extra arguments are passed as Bicep parameters, for example
`./deploy.sh ingressMode=external`. `main.bicepparam.example` lists every value with placeholders.

The repository ships no container image: build one from this repository that starts `server.py` and push it to a
registry the environment can pull from.

## Secrets (`akv://`)

The identity gets `Key Vault Secrets User` on the vault named by `keyVaultName` and its client id is exported as
`AZURE_CLIENT_ID`, so `akv://<vault>/<secret>` references (`board/keyhole.py`, `board/fleet_secrets.py`) resolve
through the managed identity. Leave `keyVaultName` empty to grant nothing.

## Ingress

| `ingressMode` | What is opened |
| --- | --- |
| `tailscale` (default) | No Container Apps ingress. A Tailscale sidecar joins the tailnet with the auth key from Key Vault (`tailscaleAuthKeySecretUrl`) and runs `tailscale serve` to the board; set `tailnetHost` and `tailnetUsers` as in `docs/vps.md`. |
| `external` | HTTPS ingress on the app's `*.azurecontainerapps.io` name, to port 8080 of the relay. |

The board listens on `127.0.0.1` only and refuses any Host header other than its own loopback name unless the request
comes through the tailnet proxy. `external` therefore exposes a reachable endpoint but the board page answers only to
requests whose Host the board accepts; use `tailscale` for the browser.

## Health probes

The board has no `/healthz`; `GET /api/health` is its health route (`healthPath` parameter). Startup, readiness and
liveness probes run on the `relay` container (`0.0.0.0:8080` forwarded to the board), because the platform cannot reach
a loopback listener. They send `Host: 127.0.0.1:7820`.

## State and scale

The app runs exactly one replica (`minReplicas` = `maxReplicas` = 1): the board locks its data folder, so a second
replica would refuse to start. Revisions are single-active.

## Tests

`uv run pytest tests/test_azure_container_apps_deploy.py` checks the template structure, the scripts' syntax and that
no secret, subscription or personal identifier is in the package. It does not contact Azure.
