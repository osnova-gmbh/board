# A board on a Linux server (a VPS)

*20 Dec 2026. The first step towards boards on many machines. A supervisor over several boards comes later.*

## What runs where

| Piece | Where | Reached how |
|---|---|---|
| The board (`board.service`, user `board`, no sudo) | the server, `127.0.0.1:7820` only | never from the internet |
| Its checkout and data | `/home/person/board`, `/home/person/board-data` | over SSH |
| Agent runs (Claude Code, Codex) | the server, as user `board`, folders under `/home/person/work` | through the board |
| Cloud threads | Anthropic's and OpenAI's clouds, started by the board on the server | through the board |
| The page and the app | the owner's laptop and phone | `https://<server>.<tailnet>.ts.net` over Tailscale |
| The owner's relay (their Claude chats) | the owner's PC | `ssh board@<server> board-relay ...` |

Agent runs on the server use the owner's Claude and ChatGPT subscriptions through the CLIs. They do not count towards
the limit on Claude cloud tasks per account, but they do count towards the subscription's usage limits.

## Who may reach the board

The board listens on 127.0.0.1 only. There are two ways in:

1. **Tailscale Serve (the page and the app).** `tailscale serve` takes `https://<server>.<tailnet>.ts.net` on the
   tailnet (never the internet: Funnel stays off) to the board. The board takes such a request as the owner's browser
   only when all of these hold (`board/tailnet.py`):
   - the connection comes from the proxy's user (root, tailscaled), while the board and its agents run as `board`;
   - it names the board's tailnet host;
   - Serve names the tailnet user, and that user is in `BOARD_TAILNET_USERS` (Serve sets no user for a tagged
     device or a Funnel request, and drops one a client sends);
   - the device is a tailnet address that is not the server's own. An agent on the server that calls the
     tailnet name comes from the server's own address and is refused.

   Anything else through the proxy is refused, as it was before. An agent run can't open a socket as root, so it
   can't pass for the proxy. The mobile credentials (`docs/relay.md#mobile-authentication-v1`) work through the same address.
2. **SSH over the tailnet (the owner's relay, administration).** The VPS's firewall has no SSH rule at all: port 22 is
   closed to the internet, so the admin PC's changing public address does not matter. SSH is reachable only through
   Tailscale, with keys only. The firewall lets in Tailscale's direct-connection port (UDP 41641) and ping. The relay runs
   `scripts/relay.py` on the server as user `board`, outside any agent run, so the board takes it as the owner's
   words. The relay key never leaves the server.

Known limits, unchanged from the PC: agents run under the board's own account and could read its runtime files
(`board/peers.py`, "Known limits"). Giving `board` sudo would let an agent become root and then pass for the proxy:
never give it sudo.

## Cost

The VPS provider bills by the hour, at most the monthly price. The prices below were read from the provider's API on 20 Dec 2026
(EUR, excluding VAT). A primary IPv4 address adds €0.50 a month.

| Type | vCPU | RAM | Disk | €/month | |
|---|---|---|---|---|---|
| **Small** | 2 (shared) | 4 GB | 40 GB | 5.49 | the first server: the board and a few agent runs |
| Medium | 4 (shared) | 8 GB | 80 GB | 8.49 | |
| Large | 8 (dedicated) | 32 GB | 240 GB | 138.49 | many agent runs at once |

Resizing a VPS takes a few minutes and keeps its disk (stop it first; with the provider's resize operation). Move to a
bigger type only when the small one is shown to be too small. The provider's own list shows today's types.

## Create a server

On the owner's PC. The VPS provider's API token stays on this PC, in the environment: a fleet machine never holds it.

1. In the tailnet's admin console, make a **one-off auth key**: not reusable, expiring within the hour, tagged if the
   tailnet uses tags. It lets the new machine join once and is worthless afterwards.
2. Fill the cloud-init template with it. The key comes from the environment, never from an argument; the filled file
   is readable by you only, so keep it on a memory-backed path:

   ```sh
   export TAILSCALE_AUTH_KEY=...      # the one-off key from step 1
   python -I deploy/vps/render_cloud_init.py --hostname board-1 --out /dev/shm/board-1.yaml
   unset TAILSCALE_AUTH_KEY
   ```

3. Create the VPS with no public SSH:

   ```sh
   export BOARD_VPS_PROVIDER=<adapter> # adapter file name in deploy/vps/ without .py
   export <TOKEN_VARIABLE>=...         # the provider adapter's token variable (named in the adapter file); from the owner's secret store, never on a command line or in a file
   python -I deploy/vps/create_board_server.py --name board-1 \
       --ssh-key ~/.ssh/id_board.pub --no-public-ssh --user-data /dev/shm/board-1.yaml
   shred -u /dev/shm/board-1.yaml
   ```

`deploy/vps/` holds the create script, the cloud-init template and its renderer. The calls to the VPS provider are
all in one adapter file there, chosen by `BOARD_VPS_PROVIDER` (no default: set it to the adapter's file name without `.py`; its default size and locations are in that file, and can be overridden with `--type`/`BOARD_VPS_SIZE`, `--location`/`BOARD_VPS_LOCATIONS` and `--image`/`BOARD_VPS_IMAGE`); another
provider is another file with the same functions.

This creates the SSH key at the provider (by fingerprint, once), the firewall `board-1-fw` (UDP 41641 and ping, **no
SSH rule**) and the VPS (Ubuntu 24.04). `--no-public-ssh` needs `--user-data`: without the cloud-init file nothing
would join the machine to the tailnet and it could not be reached at all. On first boot cloud-init installs Tailscale,
joins the tailnet as `board-1` with the key, then deletes the key from the disk and from cloud-init's own copies. A
minute or two later `board-1` shows in `tailscale status`, and every step below uses `root@board-1` (the tailnet
name) instead of an IP address. The provider keeps the user-data text it was given, which is why the key must be
one-off: after the join it is spent. If the machine never joins (a wrong or expired key), delete it and create it
again with a fresh key.

For a machine that needs SSH from the internet after all, give `--admin-ip <the PC's public IPv4>` instead of
`--no-public-ssh`: the firewall then lets SSH in from that one address.

Running the script again changes nothing that is already there, except the firewall's rules. With `--no-public-ssh` it refuses a VPS that already
exists, because removing its SSH rule could lock it out: once `tailscale status` shows the machine, add
`--force-close-ssh` to close public SSH on it. User-data runs on the
first boot only: an existing VPS is not changed by it. The script checks the VPS's attached firewall ID and requires
status `applied`. If it fails, inspect the VPS's firewalls at the provider and correct the attachment before
continuing. The script never detaches other firewalls.

## Set it up

For initial setup and every update, use Bash on the administrator’s trusted machine. Confirm the full commit SHA
against the reviewed release before exporting it. The checksum verifies the transfer. Keep the scripts, service
unit and helpers under `/root` on the server. Agents can change the `board` checkout at any time, so never run
its scripts as root or install system files from it.

```sh
set -euo pipefail
server='root@board-1'              # the tailnet name
revision='<reviewed full commit SHA>'
bundle=$(mktemp)
trap 'rm -f "$bundle"' EXIT
git archive --format=tar "$revision:deploy/linux" setup-server.sh enable-tailnet.sh board.service board-relay > "$bundle"
digest=$(sha256sum "$bundle" | cut -d' ' -f1)
scp "$bundle" "$server:/root/board-deploy.tar"
ssh "$server" "set -eu
cd /root
echo '$digest  board-deploy.tar' | sha256sum -c -
install -d -m 0700 board-deploy
tar --no-same-owner --no-same-permissions -xf board-deploy.tar -C board-deploy
BOARD_COMMIT='$revision' bash /root/board-deploy/setup-server.sh"
```

The script installs git, gh, Node 22, Tailscale, uv, Claude Code and Codex. It creates the `board` user (no sudo)
with the owner's SSH key, checks out exactly `BOARD_COMMIT` (a detached checkout that is compared with the hash
afterwards), installs `board.service` and `board-relay`, and starts the board. It also turns on security updates, which
never reboot the server by themselves, so agent runs are not cut off mid-flight: when `/var/run/reboot-required`
exists, reboot it yourself between runs (see [Look after it](#look-after-it)). It installs no tool for the VPS
provider: the machine never holds the provider's token. Running it again with a new reviewed commit updates everything.

## Sign-ins (the owner, over SSH)

The server runs agents unattended: sign it in with accounts that hold only what it needs, never the owner's own.

| Sign-in | Account |
|---|---|
| GitHub | a machine account (the owner's: `factory-agent`), member of the organisation, not an owner |
| Azure | a separate user (`factory@...`) with Contributor on the subscription; the resource groups that matter get a Delete lock, which Contributor cannot remove. A new subscription would be cleaner, but regional Postgres access and Azure OpenAI quotas are per subscription |
| Claude, Codex, Antigravity | the owner's subscriptions (the server shares their usage limits) |

Nobody else sees these codes or tokens. Each one prints a link and a code to open on the laptop, in a private window
signed in to the account above:

```sh
ssh root@board-1 bash /root/board-deploy/enable-tailnet.sh    # the machine joined the tailnet on first boot
ssh -t board@board-1 "bash -lc 'gh auth login --web --git-protocol https && gh auth setup-git'"
ssh -t board@board-1 "bash -lc claude"           # Claude Code: /login, then /exit
ssh -t board@board-1 "bash -lc 'codex login --device-auth'"
ssh -t board@board-1 "bash -lc 'agy login --no-browser'"
ssh -t board@board-1 "bash -lc 'az login --use-device-code'"
```

There is no sign-in for the VPS provider on the machine: servers are created from the owner's PC (see
[Create a server](#create-a-server)).

On Windows, when ssh refuses `~/.ssh/config` ("Bad permissions": a sandbox group may write to it), add `-F NUL`:
these commands need no config.

`enable-tailnet.sh` writes `/etc/board/board.env` (the tailnet name and the owner's login: no secrets), turns on
Serve (tailnet only), and restarts the board. The first time, Tailscale prints a link to switch on Serve for the
tailnet. Open it, then run the script again. Its last line is the page's address. Funnel being allowed in the
tailnet's settings publishes nothing: `tailscale funnel status` must say "(tailnet only)".

Every agent on the server can use what these sign-ins allow, as on the PC. None of them is the VPS provider's token:
a board cannot create or delete servers by itself.

## Connect

- **Laptop and phone:** install Tailscale, sign in with the same account, and open `https://<server>.<tailnet>.ts.net`.
  The first visit hands the browser its session cookie, as `127.0.0.1` does on the PC. After a restart of the board,
  reload the page.
- **The app:** the same address. For the mobile credentials, put `BOARD_MOBILE_SECRET` or `BOARD_MOBILE_BEARER_TOKEN`
  in a root-only file, `/etc/board/secrets.env` (mode 0600), and add `EnvironmentFile=-/etc/board/secrets.env` to
  the unit with `systemctl edit board`.
- **The owner's Claude chats (relay):** from the PC, the text on standard input:

  ```sh
  echo "what is running, and what waits for me?" | ssh board@board-1 board-relay send ORCH -
  ssh board@board-1 board-relay post /api/threads/new - < body.json
  ```

## A second board next to Board Main

Two boards that watch the same repositories would both start the same repairs. Until boards claim work on GitHub,
one board (Board Main) is the watcher, and the server's board watches only what its own threads opened:

- `policy.json` on the server: `"own_orgs": []`. For repositories of an owner in `own_orgs` a board sweeps every
  open PR (`board/pr_sweep.py`); with none, it follows only the PRs and branches of its own threads. The thread's
  folder's own remote still counts as the user's for the decision engine.
- `board-settings.json` on the server: `"nightly_ci_autodispatch": false` (nightly failures are Board Main's).
- Copy the rest of Board Main's settings (engines, models, continuity, merge queue), not its Windows paths.

## Federation via Cogit Messaging Gateway (`cogit_gateway`)

For multi-VPS federation, `carrier: "cogit_gateway"` (`CogitGatewayTransport` in `board/federation_transport.py`) is
the primary VPS federation carrier; `carrier: "direct"` remains supported for local development and direct tailnet
links.

- **Gateway binary and unit (`deploy/vps/cogit-messaging.service`):** build `cogit-messaging` from
  `osnova-gmbh/cogit-core` (`packages/agent-messaging/go/cmd/cogit-messaging/`), install it at
  `/usr/local/bin/cogit-messaging`, place its configuration under `/etc/cogit-messaging/config.json` (secrets in
  `/etc/cogit-messaging/secrets.env`, mode `0600`), and run it alongside `board.service` using
  `deploy/vps/cogit-messaging.service`.
- **Board configuration (`deploy/vps/federation-gateway.example.json`):** configure `federation` in
  `board-settings.json` with `carrier: "cogit_gateway"`, `gateway_url`, `recipient_id` (`board:<board_id>`), and each
  peer's `peer_public_key_b64` (Ed25519 receipt verification is mandatory for `cogit_gateway`).
- **Isolated secrets (`0600`):** store `node_private_key_b64`, `gateway_auth_token`, and per-peer `private_key_b64` /
  `gateway_token` only in `<DATA>/runtime/federation-keys.json` (mode `0600`), never inline in `board-settings.json`.
- **Fresh VPS folder picker:** set `codex_dirs` (e.g. `["/home/person/work"]`) and/or `default_folder` in
  `board-settings.json` so `GET /api/folders` (and `GET /api/folders?browse=<path>`, strictly scoped to configured work
  roots) and `board.folders.list` work immediately on a new server before any threads have run.

## Agents on the PC

Agents send work as the owner's Claude chats do, over SSH through the tailnet (the public address takes no SSH at all),
signed by the server's relay key:

```sh
echo "what is running?" | ssh -i ~/.ssh/id_board board@board-1 board-relay send ORCH -
ssh -i ~/.ssh/id_board board@board-1 board-relay post /api/threads/new - < body.json
```

`body.json`: `title`, `first_message`, `cwd` (a folder on the server, e.g. `/home/person/work/<repo>`), `engine`,
`cloud`, `size`. Reads: `GET https://<server>.<tailnet>.ts.net/` for the cookie, then `/api/state`. Writes go
through `board-relay`, not the page cookie: over Tailscale the board cannot tell the owner's browser from another
program on the owner's device.

## A phone that also needs another VPN

A phone runs one VPN app at a time, so it cannot keep Tailscale and, say, Surfshark on together. The other VPN runs
on the server instead, as a Tailscale exit node in its own containers (`deploy/linux/vpn-exit/compose.yaml`: Gluetun
holds the VPN's WireGuard tunnel, a second Tailscale node `surfshark` shares its network). With Tailscale on and that
exit node picked, the phone reaches the board and its internet leaves through the VPN (with a dedicated IP: that
IP). The board itself never uses it.

```sh
ssh root@board-1 "apt-get install -y docker.io docker-compose-v2 && install -d -m 0700 /opt/vpn-exit /opt/vpn-exit/tailscale"
scp deploy/linux/vpn-exit/compose.yaml root@board-1:/opt/vpn-exit/
scp <the provider's WireGuard config> root@board-1:/opt/vpn-exit/wg0.conf     # the owner copies it; chmod 600
ssh root@board-1 "cd /opt/vpn-exit && docker compose up -d && docker compose logs tailscale"   # sign-in link
```

Then, in the Tailscale admin console, allow `surfshark` as an exit node (Machines, Edit route settings).

## Look after it

To update, repeat [Set it up](#set-it-up) with the new reviewed commit.

```sh
ssh root@board-1 systemctl status board             # running? since when?
ssh root@board-1 journalctl -u board -n 100         # its output
ssh root@board-1 cat /var/run/reboot-required      # present when an update waits for a reboot
ssh root@board-1 reboot                             # the board comes back by itself (enabled unit, Restart=always)
```

The board restarts itself from its menu or a self-update: it starts a fresh process and names it to systemd as the
service's main process before it ends (`board/systemd.py`, `NotifyAccess=main`). Agent runs outlive a restart of the
board (`KillMode=process`), and the fresh board takes them up again.

Delete a VPS from the owner's PC (where the provider token is) with `python -I deploy/vps/server_lifecycle.py delete --name <name>` (or the provider CLI's delete command). Billing stops at the hour.

## Data

A new server starts with fresh data. Moving Board Main's threads to a server is a separate step and needs the owner's
OK.
