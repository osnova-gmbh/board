#!/usr/bin/env bash
# Sets up a fresh Ubuntu 24.04 server to run a board as a systemd service (docs/vps.md). Run it as root on the server;
# Stage the reviewed deployment bundle under /root/board-deploy as described in docs/vps.md before every update.
#   BOARD_COMMIT=<full 40-character commit> bash /root/board-deploy/setup-server.sh
# BOARD_COMMIT installs exactly that commit (a detached checkout, verified afterwards). Without it, BOARD_BRANCH (default
# main) is followed as before: only for a machine that is not a fleet machine.
# What it does: system packages (git, gh, Node 22, Tailscale, Azure CLI, build tools), a `board` user without
# sudo, uv, Claude Code, Codex and Antigravity for that user, the board's checkout in the board user's home, ~/board, its
# data in ~/board-data, the board.service unit, and the board-relay command. It signs nothing in: the owner signs in to
# Tailscale, GitHub, Claude, Codex, Antigravity and Azure afterwards (docs/vps.md, "Sign-ins"). The machine never holds
# the VPS provider's API token: no provider CLI is installed, and one left by an earlier setup is removed.
set -euo pipefail

BOARD_REPO=${BOARD_REPO:-https://github.com/osnova-gmbh/board.git}
BOARD_BRANCH=${BOARD_BRANCH:-main}
BOARD_COMMIT=${BOARD_COMMIT:-}
U=board
D=/root/board-deploy

if [ -n "$BOARD_COMMIT" ] && ! [[ $BOARD_COMMIT =~ ^[0-9a-f]{40}$ ]]; then
    echo "BOARD_COMMIT must be a full 40-character commit hash" >&2; exit 1
fi
[[ $BOARD_BRANCH =~ ^[A-Za-z0-9._/-]+$ ]] || { echo "BOARD_BRANCH holds a character a branch name does not" >&2; exit 1; }
[ "$(id -u)" = 0 ] || { echo "run this as root" >&2; exit 1; }
# Only consume files from the administrator's verified bundle, even after the board checkout changes.
cd "$D"
for file in . setup-server.sh enable-tailnet.sh board.service board-relay; do
    mode=$(stat -c %a "$file")
    [[ ! -L "$file" && $(stat -c %u "$file") == 0 ]] && (( (8#$mode & 022) == 0 )) ||
        { echo "unsafe deployment file: $file" >&2; exit 1; }
done
cd /
. /etc/os-release
[ "${VERSION_CODENAME:-}" = noble ] || echo "warning: made for Ubuntu 24.04 (noble), this is ${PRETTY_NAME:-unknown}" >&2

export DEBIAN_FRONTEND=noninteractive
step() { printf '\n== %s\n' "$*"; }

step "system packages"
apt-get update -q
apt-get install -y -q ca-certificates curl gnupg git jq build-essential python3 python3-venv ripgrep tmux unzip \
    unattended-upgrades fail2ban
install -d -m 0755 /etc/apt/keyrings
# GitHub CLI, Node.js 22, Tailscale and the Azure CLI from their own apt repositories (signed keys, no piped scripts)
curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /etc/apt/keyrings/githubcli.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli.gpg] https://cli.github.com/packages stable main" \
    > /etc/apt/sources.list.d/github-cli.list
curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor --yes -o /etc/apt/keyrings/nodesource.gpg
echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" \
    > /etc/apt/sources.list.d/nodesource.list
curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/${VERSION_CODENAME:-noble}.noarmor.gpg" -o /etc/apt/keyrings/tailscale.gpg
echo "deb [signed-by=/etc/apt/keyrings/tailscale.gpg] https://pkgs.tailscale.com/stable/ubuntu ${VERSION_CODENAME:-noble} main" \
    > /etc/apt/sources.list.d/tailscale.list
curl -fsSL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor --yes -o /etc/apt/keyrings/microsoft.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/microsoft.gpg] https://packages.microsoft.com/repos/azure-cli/ ${VERSION_CODENAME:-noble} main" \
    > /etc/apt/sources.list.d/azure-cli.list
apt-get update -q
apt-get install -y -q gh nodejs tailscale azure-cli
systemctl enable --now tailscaled
# a fleet machine never holds the provider's API token: no provider CLI or token helper is installed here
# security updates install themselves, but the server never reboots by itself: a reboot would cut agent runs off
# mid-flight. When one is needed (/var/run/reboot-required), the owner reboots it between runs (docs/vps.md).
# Written on every run, so a repeat install also replaces an older file that turned automatic reboots on.
cat > /etc/apt/apt.conf.d/52board-unattended <<'EOF'
Unattended-Upgrade::Automatic-Reboot "false";
Unattended-Upgrade::Automatic-Reboot-WithUsers "false";
EOF

step "swap on machines without swap"
if [ -z "$(swapon --show=NAME --noheadings)" ]; then
    if [ -e /swapfile ] || [ -L /swapfile ]; then
        # Reuse completed swap after interrupted setup; never format an unknown existing file.
        [ ! -L /swapfile ] && [ -f /swapfile ] && [ "$(stat -c %s /swapfile)" = 4294967296 ] &&
            [ "$(blkid -p -s TYPE -o value /swapfile)" = swap ] ||
            { echo "existing /swapfile is not a 4 GB swap area; left untouched" >&2; exit 1; }
    else
        available=$(df -PB1 / | awk 'NR==2 {print $4}')
        [ "$available" -ge 5368709120 ] || { echo "need 5 GB free disk to create swap" >&2; exit 1; }
        install -m 0600 /dev/null /swapfile
        fallocate -l 4G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=4096 status=none
        mkswap /swapfile
    fi
    chmod 0600 /swapfile
    if ! awk '$1 == "/swapfile" {found=1} END {exit !found}' /etc/fstab; then
        printf '/swapfile none swap sw 0 0\n' >> /etc/fstab
    fi
    printf 'vm.swappiness=10\n' > /etc/sysctl.d/90-board-swap.conf
    sysctl -p /etc/sysctl.d/90-board-swap.conf
    swapon /swapfile
fi

step "SSH: keys only"
cat > /etc/ssh/sshd_config.d/10-board.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
EOF
systemctl reload ssh || systemctl reload sshd || true

step "the board's user ($U, no sudo)"
id "$U" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$U"
# Only the unprivileged user writes below its home, including on repeat installs.
BH=$(getent passwd "$U" | cut -d: -f6)
sudo -u "$U" -H install -d -m 0700 "$BH"/{.ssh,board-data,work}
if [ -s /root/.ssh/authorized_keys ]; then
    sudo -u "$U" -H sh -c 'umask 077; cat > "$HOME/.ssh/authorized_keys" && chmod 600 "$HOME/.ssh/authorized_keys"' < /root/.ssh/authorized_keys
fi
# the board's agents need more open files and processes than the default allows
cat > /etc/security/limits.d/90-board.conf <<EOF
$U soft nofile 65536
$U hard nofile 65536
EOF

as_board() { sudo -u "$U" -H bash -lc "$1"; }

step "uv, Claude Code, Codex and Antigravity for $U"
as_board 'grep -q npm-global ~/.profile || printf "%s\n" "export PATH=\"\$HOME/.local/bin:\$HOME/.npm-global/bin:\$PATH\"" >> ~/.profile'
as_board 'command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh'
as_board 'npm config set prefix ~/.npm-global && npm install -g --no-fund --no-audit @anthropic-ai/claude-code@latest @openai/codex@latest'
# Antigravity's own installer (antigravity.google) puts agy in ~/.local/bin
as_board 'command -v agy >/dev/null || curl -fsSL https://antigravity.google/cli/install.sh | bash'
as_board 'for c in claude codex agy az gh; do printf "%s: " "$c"; command -v "$c" || echo missing; done'
as_board 'git config --global user.name >/dev/null || git config --global user.name "Board on $(hostname)"'
as_board 'git config --global user.email >/dev/null || git config --global user.email "board@$(hostname).invalid"'

step "the board's checkout (${BOARD_COMMIT:-$BOARD_BRANCH})"
# an existing checkout moves to BOARD_BRANCH and takes GitHub's newer commits; a branch GitHub doesn't have yet (one
# brought over as a git bundle) stays as it is
if [ -n "$BOARD_COMMIT" ]; then
    # exactly the reviewed commit: fetched by its hash, checked out detached, and compared afterwards
    as_board "set -e; [ -d ~/board/.git ] || git clone -q --no-checkout $BOARD_REPO ~/board; cd ~/board; git fetch -q origin $BOARD_COMMIT; git checkout -q --detach $BOARD_COMMIT; [ \"\$(git rev-parse HEAD)\" = $BOARD_COMMIT ] || { echo 'checkout is not $BOARD_COMMIT' >&2; exit 1; }; git log --oneline -1"
else
    as_board "set -e; if [ -d ~/board/.git ]; then cd ~/board; git fetch -q origin || echo 'warning: no fetch from origin'; git checkout -q $BOARD_BRANCH; if git rev-parse -q --verify origin/$BOARD_BRANCH >/dev/null; then git merge -q --ff-only origin/$BOARD_BRANCH; else echo 'note: origin has no $BOARD_BRANCH: the local branch stays'; fi; else git clone -q --branch $BOARD_BRANCH $BOARD_REPO ~/board; fi; git -C ~/board log --oneline -1"
fi
as_board 'cd ~/board && uv sync --no-dev -q && .venv/bin/python -c "import pydantic, cryptography; print(\"python ok\")"'

step "service and relay command"
install -d -m 0755 /etc/board
[ -f /etc/board/board.env ] || printf '# BOARD_TAILNET_HOST and BOARD_TAILNET_USERS: written by deploy/linux/enable-tailnet.sh\n' > /etc/board/board.env
sed "s|@BOARD_HOME@|$BH|g" "$D/board.service" > /etc/systemd/system/board.service
chmod 0644 /etc/systemd/system/board.service
install -m 0755 "$D/board-relay" /usr/local/bin/board-relay
systemctl daemon-reload
systemctl enable board >/dev/null
systemctl restart board

for _ in $(seq 1 30); do
    curl -fsS -H "Host: 127.0.0.1:7820" http://127.0.0.1:7820/api/health >/dev/null 2>&1 && break
    sleep 1
done
if curl -fsS -H "Host: 127.0.0.1:7820" http://127.0.0.1:7820/api/health; then
    echo
    echo "board is up on 127.0.0.1:7820 (systemctl status board; journalctl -u board)"
else
    echo "board did not answer: journalctl -u board -n 80" >&2
    exit 1
fi
cat <<EOF

Next (docs/vps.md):
  1. tailscale up                 only when cloud-init has not joined the tailnet already (docs/vps.md)
  2. bash /root/board-deploy/enable-tailnet.sh     page and app at https://<server>.<tailnet>.ts.net
  3. as $U: gh, claude, codex, agy and az sign-ins (docs/vps.md: the owner signs in; nobody else sees the codes)
EOF
