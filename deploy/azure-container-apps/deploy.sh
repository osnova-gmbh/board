#!/usr/bin/env bash
# One command: OpenTofu init, plan and apply of this folder into an existing resource group.
#   BOARD_IMAGE=<registry>/<image>:<tag> ./deploy.sh [extra tofu plan args, e.g. -var ingress_mode=external]
# Environment: BOARD_IMAGE and BOARD_KEY_VAULT (required), BOARD_RESOURCE_GROUP (default: board),
# BOARD_TS_SECRET_ID, BOARD_TAILNET_HOST, BOARD_TAILNET_USERS. Protect the saved plan and state.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
: "${BOARD_IMAGE:?set BOARD_IMAGE to the board image}"
: "${BOARD_KEY_VAULT:?set BOARD_KEY_VAULT to the existing vault name}"
command -v tofu >/dev/null || { echo "OpenTofu (tofu) is missing" >&2; exit 1; }
vars=(-var "board_image=$BOARD_IMAGE" -var "resource_group_name=${BOARD_RESOURCE_GROUP:-board}")
vars+=(-var "key_vault_name=$BOARD_KEY_VAULT")
[ -z "${BOARD_TS_SECRET_ID:-}" ] || vars+=(-var "tailscale_authkey_secret_id=$BOARD_TS_SECRET_ID")
[ -z "${BOARD_TAILNET_HOST:-}" ] || vars+=(-var "tailnet_host=$BOARD_TAILNET_HOST")
[ -z "${BOARD_TAILNET_USERS:-}" ] || vars+=(-var "tailnet_users=$BOARD_TAILNET_USERS")
tofu -chdir="$here" init -input=false
tofu -chdir="$here" plan -input=false -out=board.tfplan "${vars[@]}" "$@"
tofu -chdir="$here" apply -input=false board.tfplan
