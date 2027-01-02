#!/usr/bin/env bash
# One command: OpenTofu init, plan and apply of this folder into an existing resource group.
#   BOARD_IMAGE=<registry>/<image>:<tag> ./deploy.sh [extra tofu apply args, e.g. -var ingress_mode=external]
# Environment: BOARD_IMAGE (required), BOARD_RESOURCE_GROUP (default: board), BOARD_KEY_VAULT, BOARD_TS_SECRET_ID,
# BOARD_TAILNET_HOST, BOARD_TAILNET_USERS. Log in first (az login); nothing secret is read or written here.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
: "${BOARD_IMAGE:?set BOARD_IMAGE to the board image}"
command -v tofu >/dev/null || { echo "OpenTofu (tofu) is missing" >&2; exit 1; }
vars=(-var "board_image=$BOARD_IMAGE" -var "resource_group_name=${BOARD_RESOURCE_GROUP:-board}")
[ -z "${BOARD_KEY_VAULT:-}" ] || vars+=(-var "key_vault_name=$BOARD_KEY_VAULT")
[ -z "${BOARD_TS_SECRET_ID:-}" ] || vars+=(-var "tailscale_authkey_secret_id=$BOARD_TS_SECRET_ID")
[ -z "${BOARD_TAILNET_HOST:-}" ] || vars+=(-var "tailnet_host=$BOARD_TAILNET_HOST")
[ -z "${BOARD_TAILNET_USERS:-}" ] || vars+=(-var "tailnet_users=$BOARD_TAILNET_USERS")
tofu -chdir="$here" init -input=false
tofu -chdir="$here" plan -input=false -out=board.tfplan "${vars[@]}" "$@"
tofu -chdir="$here" apply -input=false board.tfplan
