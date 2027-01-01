#!/usr/bin/env bash
# One command: deploy main.bicep into an existing resource group.
#   BOARD_IMAGE=<registry>/<image>:<tag> ./deploy.sh [extra az deployment args, e.g. ingressMode=external]
# Environment: BOARD_IMAGE (required), BOARD_RESOURCE_GROUP (default: board), BOARD_KEY_VAULT, BOARD_TS_SECRET_URL,
# BOARD_TAILNET_HOST, BOARD_TAILNET_USERS. Log in first (az login); nothing secret is read or written here.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
: "${BOARD_IMAGE:?set BOARD_IMAGE to the board image}"
rg=${BOARD_RESOURCE_GROUP:-board}
command -v az >/dev/null || { echo "the Azure CLI (az) is missing" >&2; exit 1; }
az provider show -n Microsoft.App --query registrationState -o tsv | grep -qx Registered \
  || { echo "Microsoft.App is not registered: az provider register -n Microsoft.App" >&2; exit 1; }
params=(boardImage="$BOARD_IMAGE")
[ -z "${BOARD_KEY_VAULT:-}" ] || params+=(keyVaultName="$BOARD_KEY_VAULT")
[ -z "${BOARD_TS_SECRET_URL:-}" ] || params+=(tailscaleAuthKeySecretUrl="$BOARD_TS_SECRET_URL")
[ -z "${BOARD_TAILNET_HOST:-}" ] || params+=(tailnetHost="$BOARD_TAILNET_HOST")
[ -z "${BOARD_TAILNET_USERS:-}" ] || params+=(tailnetUsers="$BOARD_TAILNET_USERS")
az deployment group create -g "$rg" -f "$here/main.bicep" -p "${params[@]}" "$@" \
  --query properties.outputs -o json
