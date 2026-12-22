# A board on a Linux server (Hetzner Cloud)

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
   can't pass for the proxy. The mobile credentials (`docs/mobile-auth-contract.md`) work through the same address.
2. **SSH (the owner's relay, administration).** The Hetzner firewall lets SSH in from the admin's address only, with
   keys only. It also lets in Tailscale's direct-connection port (UDP 41641) and ping. The relay runs
   `scripts/relay.py` on the server as user `board`, outside any agent run, so the board takes it as the owner's
   words. The relay key never leaves the server.

Known limits, unchanged from the PC: agents run under the board's own account and could read its runtime files
(`board/peers.py`, "Known limits"). Giving `board` sudo would let an agent become root and then pass for the proxy:
never give it sudo.

## Cost

Hetzner bills by the hour, at most the monthly price. The prices below were read from Hetzner's API on 20 Dec 2026
(EUR, Germany and Finland, excluding VAT). A primary IPv4 address adds €0.50 a month.

| Type | vCPU | RAM | Disk | €/month | |
|---|---|---|---|---|---|
| **CX23** | 2 (shared) | 4 GB | 40 GB | 5.49 | the first server: the board and a few agent runs |
| CX33 | 4 (shared) | 8 GB | 80 GB | 8.49 | |
| CCX33 | 8 (dedicated) | 32 GB | 240 GB | 138.49 | many agent runs at once |

`hcloud server change-type <name> <type>` resizes a server in a few minutes and keeps its disk (stop it first). Move to
a bigger type only when the small one is shown to be too small. Run `hcloud server-type list` for today's types.

## Create a server

On the owner's PC, with the Hetzner API token only in the environment:

```sh
export HCLOUD_TOKEN=...            # from the owner's secret store; never on a command line or in a file here
python -I deploy/hetzner/create_board_server.py --name board-1 --type cx23 --location fsn1,nbg1 \
    --ssh-key ~/.ssh/id_board.pub --admin-ip <the PC's public IPv4>
```

This creates the SSH key in Hetzner (by fingerprint, once), the firewall `board-1-fw` and the server (Ubuntu 24.04).
Running it again changes nothing that is already there, except the firewall's rules (a new admin address).
The script checks the server’s attached firewall ID and requires status `applied`. If it fails, inspect the server’s
firewalls in Hetzner and correct the attachment before continuing. The script never detaches other firewalls.

## Set it up

For initial setup and every update, use Bash on the administrator’s trusted machine. Confirm the full commit SHA
against the reviewed release before exporting it. The checksum verifies the transfer. Keep the scripts, service
unit and helpers under `/root` on the server. Agents can change the `board` checkout at any time, so never run
its scripts as root or install system files from it.

```sh
set -euo pipefail
server='root@<ip>'
revision='<reviewed full commit SHA>'
bundle=$(mktemp)
trap 'rm -f "$bundle"' EXIT
git archive --format=tar "$revision:deploy/linux" setup-server.sh enable-tailnet.sh board.service board-relay hcloud-use-token > "$bundle"
digest=$(sha256sum "$bundle" | cut -d' ' -f1)
scp "$bundle" "$server:/root/board-deploy.tar"
ssh "$server" "set -eu
cd /root
echo '$digest  board-deploy.tar' | sha256sum -c -
install -d -m 0700 board-deploy
tar --no-same-owner --no-same-permissions -xf board-deploy.tar -C board-deploy
BOARD_BRANCH=main bash /root/board-deploy/setup-server.sh"
```

The script installs git, gh, Node 22, Tailscale, uv, Claude Code and Codex. It creates the `board` user (no sudo)
with the owner's SSH key, checks out the board, installs `board.service` and `board-relay`, and starts the board. It
also turns on security updates, which reboot the server at 04:00 when one needs it. Running it again updates
everything.

## Sign-ins (the owner, over SSH)

The server runs agents unattended: sign it in with accounts that hold only what it needs, never the owner's own.

| Sign-in | Account |
|---|---|
| GitHub | a machine account (the owner's: `factory-agent`), member of the organisation, not an owner |
| Azure | a separate user (`factory@...`) with Contributor on the subscription; the resource groups that matter get a Delete lock, which Contributor cannot remove. A new subscription would be cleaner, but region access (Postgres in Germany West Central) and Azure OpenAI quotas are per subscription |
| Hetzner | an API token (Read & Write) of a project that holds only boards (`boards`), never one with other servers |
| Claude, Codex, Antigravity | the owner's subscriptions (the server shares their usage limits) |

Nobody else sees these codes or tokens. Each one prints a link and a code to open on the laptop, in a private window
signed in to the account above:

```sh
ssh root@<ip> tailscale up --hostname=board-1    # signs the server in to the owner's tailnet
ssh root@<ip> bash /root/board-deploy/enable-tailnet.sh
ssh -t board@<ip> "bash -lc 'gh auth login --web --git-protocol https && gh auth setup-git'"
ssh -t board@<ip> "bash -lc claude"              # Claude Code: /login, then /exit
ssh -t board@<ip> "bash -lc 'codex login --device-auth'"
ssh -t board@<ip> "bash -lc 'agy login --no-browser'"
ssh -t board@<ip> "bash -lc 'az login --use-device-code'"
```

The Hetzner token goes from the PC's clipboard straight to hcloud (copy it in the Hetzner console, then, in
PowerShell):

```powershell
Get-Clipboard | ssh -i ~/.ssh/id_board board@<ip> hcloud-use-token boards
```

On Windows, when ssh refuses `~/.ssh/config` ("Bad permissions": a sandbox group may write to it), add `-F NUL`:
these commands need no config.

`enable-tailnet.sh` writes `/etc/board/board.env` (the tailnet name and the owner's login: no secrets), turns on
Serve (tailnet only), and restarts the board. The first time, Tailscale prints a link to switch on Serve for the
tailnet. Open it, then run the script again. Its last line is the page's address. Funnel being allowed in the
tailnet's settings publishes nothing: `tailscale funnel status` must say "(tailnet only)".

Every agent on the server can use what these sign-ins allow, as on the PC. The Hetzner token is what lets a board make
more servers when it needs them: `deploy/hetzner/create_board_server.py` on the board's server uses hcloud's active
context.

## Connect

- **Laptop and phone:** install Tailscale, sign in with the same account, and open `https://<server>.<tailnet>.ts.net`.
  The first visit hands the browser its session cookie, as `127.0.0.1` does on the PC. After a restart of the board,
  reload the page.
- **The app:** the same address. For the mobile credentials, put `BOARD_MOBILE_SECRET` or `BOARD_MOBILE_BEARER_TOKEN`
  in a root-only file, `/etc/board/secrets.env` (mode 0600), and add `EnvironmentFile=-/etc/board/secrets.env` to
  the unit with `systemctl edit board`.
- **The owner's Claude chats (relay):** from the PC, the text on standard input:

  ```sh
  echo "what is running, and what waits for me?" | ssh board@<ip> board-relay send ORCH -
  ssh board@<ip> board-relay post /api/threads/new - < body.json
  ```

## A second board next to Board Main

Two boards that watch the same repositories would both start the same repairs. Until boards claim work on GitHub,
one board (Board Main) is the watcher, and the server's board watches only what its own threads opened:

- `policy.json` on the server: `"own_orgs": []`. For repositories of an owner in `own_orgs` a board sweeps every
  open PR (`board/pr_sweep.py`); with none, it follows only the PRs and branches of its own threads. The thread's
  folder's own remote still counts as the user's for the decision engine.
- `board-settings.json` on the server: `"nightly_ci_autodispatch": false` (nightly failures are Board Main's).
- Copy the rest of Board Main's settings (engines, models, continuity, merge queue), not its Windows paths.

## Agents on the PC

Agents send work as the owner's Claude chats do, over SSH through the tailnet (the public address takes SSH from the
admin address only), signed by the server's relay key:

```sh
echo "what is running?" | ssh -i ~/.ssh/id_board board@<tailnet IP> board-relay send ORCH -
ssh -i ~/.ssh/id_board board@<tailnet IP> board-relay post /api/threads/new - < body.json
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
ssh root@<ip> "apt-get install -y docker.io docker-compose-v2 && install -d -m 0700 /opt/vpn-exit /opt/vpn-exit/tailscale"
scp deploy/linux/vpn-exit/compose.yaml root@<ip>:/opt/vpn-exit/
scp <the provider's WireGuard config> root@<ip>:/opt/vpn-exit/wg0.conf     # the owner copies it; chmod 600
ssh root@<ip> "cd /opt/vpn-exit && docker compose up -d && docker compose logs tailscale"   # sign-in link
```

Then, in the Tailscale admin console, allow `surfshark` as an exit node (Machines, Edit route settings).

## Look after it

To update, repeat [Set it up](#set-it-up) with the new reviewed commit.

```sh
ssh root@<ip> systemctl status board             # running? since when?
ssh root@<ip> journalctl -u board -n 100         # its output
ssh root@<ip> reboot                             # the board comes back by itself (enabled unit, Restart=always)
```

The board restarts itself from its menu or a self-update: it starts a fresh process and names it to systemd as the
service's main process before it ends (`board/systemd.py`, `NotifyAccess=main`). Agent runs outlive a restart of the
board (`KillMode=process`), and the fresh board takes them up again.

Delete a server with `hcloud server delete <name>`. Billing stops at the hour.

## Data

A new server starts with fresh data. Moving Board Main's threads to a server is a separate step and needs the owner's
OK.
