#!/usr/bin/env bash
# Opens the board to the owner's own devices through Tailscale Serve (board/tailnet.py, docs/vps.md). Run as root on
# the server after the owner has signed it in with `tailscale up`. Safe to run again.
#   bash ~board/board/deploy/linux/enable-tailnet.sh [extra-login,...]
# The page is then https://<server>.<tailnet>.ts.net for the tailnet user who signed the server in (and any extra
# logins given). Nothing is opened to the internet: Serve answers on the tailnet only, never through Funnel.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run this as root" >&2; exit 1; }
command -v jq >/dev/null || { echo "jq is missing (deploy/linux/setup-server.sh installs it)" >&2; exit 1; }

status=$(tailscale status --json)
[ "$(jq -r .BackendState <<<"$status")" = Running ] || { echo "tailscale is not signed in: run tailscale up first" >&2; exit 1; }
name=$(jq -r '.Self.DNSName' <<<"$status" | sed 's/\.$//')
login=$(jq -r '.User[(.Self.UserID|tostring)].LoginName // empty' <<<"$status")
tagged=$(jq -r '(.Self.Tags // []) | length' <<<"$status")
[ -n "$name" ] && [ "$name" != null ] || { echo "no tailnet name (is MagicDNS on in the admin console?)" >&2; exit 1; }
users=${1:-}
if [ "$tagged" = 0 ] && [ -n "$login" ]; then
    users=${users:+$users,}$login
fi
[ -n "$users" ] || { echo "the server is tagged: give the owner's tailnet login as the first argument" >&2; exit 1; }

cat > /etc/board/board.env <<EOF
# written by deploy/linux/enable-tailnet.sh on $(date -u +%F)
BOARD_TAILNET_HOST=$name
BOARD_TAILNET_USERS=$users
EOF
chmod 0644 /etc/board/board.env

# Serve: https on the tailnet name, to the board on 127.0.0.1. The first time, Tailscale may print a link to switch on
# HTTPS certificates for the tailnet: the owner opens it, then this runs again.
tailscale funnel reset >/dev/null 2>&1 || true
tailscale serve --bg --https=443 http://127.0.0.1:7820
systemctl restart board
sleep 3
systemctl is-active --quiet board || { echo "board did not come back: journalctl -u board -n 80" >&2; exit 1; }
echo
echo "page and app: https://$name   (for $users)"
tailscale serve status
