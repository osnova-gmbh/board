#!/usr/bin/env bash
set -euo pipefail

# Provision a hardened VPS host for osnova-gmbh private-repo GitHub Actions runners.
# Run ONLY from the owner's trusted workstation or control-plane host (never from an LLM VM).
# Fetches the provider API token dynamically from Azure Key Vault (into $VPS_TOKEN_VAR); writes no secrets to disk or cloud-init.

usage() {
  cat <<'EOF'
Usage:
  AZURE_KEYVAULT_NAME=<vault> VPS_SSH_KEY=<key-name> \
    VPS_CLI=<the provider's CLI> VPS_TOKEN_VAR=<the variable that CLI reads its token from> \
    ./provision-vps-runner.sh [--dry-run] [--reconcile-firewall] [--types type-a,type-b] [--locations loc-a,loc-b,loc-c] [server-name] [cloud-init-file]

Options:
  --dry-run                Print planned provider CLI commands without querying Azure/VPS provider or creating resources.
  --reconcile-firewall     Replace drifted firewall rules with strict deny-all-inbound outbound-only rules.
                           Without this flag, an existing firewall with any inbound rule fails closed.
  --types <csv>            Ordered server types to try (default: type-a,type-b; add type-c,type-d if the first types are sold out).
  --locations <csv>        Ordered EU locations to try (default: loc-a,loc-b,loc-c).
EOF
}

DRY_RUN=0
RECONCILE_FW=0
TYPES_CSV="type-a,type-b"
LOCATIONS_CSV="loc-a,loc-b,loc-c"
POSITIONAL=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --reconcile-firewall) RECONCILE_FW=1; shift ;;
    --types) TYPES_CSV="${2:?missing value for --types}"; shift 2 ;;
    --locations) LOCATIONS_CSV="${2:?missing value for --locations}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) POSITIONAL+=("$1"); shift ;;
  esac
done

SERVER_NAME="${POSITIONAL[0]:-osnova-gha-runner-01}"
CLOUD_INIT_FILE="${POSITIONAL[1]:-$(dirname "$0")/cloud-init.yaml}"
FW_NAME="osnova-gha-runner-fw"

if [[ ! -f "${CLOUD_INIT_FILE}" ]]; then
  echo "ERROR: cloud-init file not found: ${CLOUD_INIT_FILE}" >&2
  exit 1
fi

IFS=',' read -r -a TYPES <<< "${TYPES_CSV}"
IFS=',' read -r -a LOCATIONS <<< "${LOCATIONS_CSV}"

# Strict firewall compliance check: zero inbound rules, exact outbound-only TCP/UDP/ICMP rules.
verify_firewall_json() {
  jq -e '
    (.rules // []) as $r
    | ([ $r[] | select(.direction == "in") ] | length) == 0
    and ([ $r[] | select(.direction == "out" and .protocol == "tcp" and .port == "1-65535") ] | length) >= 1
    and ([ $r[] | select(.direction == "out" and .protocol == "udp" and .port == "1-65535") ] | length) >= 1
    and ([ $r[] | select(.direction == "out" and .protocol == "icmp") ] | length) >= 1
  ' >/dev/null
}

if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "[dry-run] Would fetch secret 'vps-api-token' from Azure Key Vault '${AZURE_KEYVAULT_NAME:-<AZURE_KEYVAULT_NAME>}'"
  echo "[dry-run] Would create or verify existing VPS provider Firewall '${FW_NAME}' (fail-closed if any direction=='in' rule exists; reconcile=${RECONCILE_FW})"
  echo "[dry-run] Candidate (type, location) order:"
  for st in "${TYPES[@]}"; do
    for loc in "${LOCATIONS[@]}"; do
      echo "  - ${VPS_CLI:-<VPS_CLI>} server create --name ${SERVER_NAME} --type ${st} --image ubuntu-24.04 --location ${loc} --ssh-key ${VPS_SSH_KEY:-<VPS_SSH_KEY>} --firewall ${FW_NAME} --user-data-from-file ${CLOUD_INIT_FILE}"
    done
  done
  exit 0
fi

VAULT_NAME="${AZURE_KEYVAULT_NAME:?set AZURE_KEYVAULT_NAME}"
SSH_KEY_NAME="${VPS_SSH_KEY:?set VPS_SSH_KEY}"
CLI="${VPS_CLI:?set VPS_CLI to the provider CLI}"
TOKEN_VAR="${VPS_TOKEN_VAR:?set VPS_TOKEN_VAR to the variable that CLI reads its token from}"
[[ "${TOKEN_VAR}" =~ ^[A-Z_][A-Z0-9_]*$ ]] || { echo "ERROR: VPS_TOKEN_VAR must be a variable name." >&2; exit 1; }

for cmd in az "${CLI}" jq; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "ERROR: required command '${cmd}' not found in PATH." >&2
    exit 1
  fi
done

TOKEN_VALUE="$(az keyvault secret show --vault-name "${VAULT_NAME}" --name "vps-api-token" --query value -o tsv)"
export "${TOKEN_VAR}=${TOKEN_VALUE}"
unset TOKEN_VALUE
trap 'unset "${TOKEN_VAR}"' EXIT

DESIRED_FW_RULES_FILE="$(mktemp)"
trap 'rm -f "${DESIRED_FW_RULES_FILE}"; unset "${TOKEN_VAR}"' EXIT
cat > "${DESIRED_FW_RULES_FILE}" <<'JSON'
[
  {"direction":"out","protocol":"tcp","port":"1-65535","destination_ips":["0.0.0.0/0","::/0"],"description":"Allow outbound TCP"},
  {"direction":"out","protocol":"udp","port":"1-65535","destination_ips":["0.0.0.0/0","::/0"],"description":"Allow outbound UDP"},
  {"direction":"out","protocol":"icmp","destination_ips":["0.0.0.0/0","::/0"],"description":"Allow outbound ICMP"}
]
JSON

# 1. Create or strictly verify existing VPS provider firewall (never silently attach a drifted firewall)
if ! FW_JSON="$("${CLI}" firewall describe "${FW_NAME}" -o json 2>/dev/null)"; then
  "${CLI}" firewall create --name "${FW_NAME}" --rules-file "${DESIRED_FW_RULES_FILE}"
  FW_JSON="$("${CLI}" firewall describe "${FW_NAME}" -o json)"
fi

if ! verify_firewall_json <<< "${FW_JSON}"; then
  if [[ "${RECONCILE_FW}" -eq 1 ]]; then
    echo "WARN: Existing firewall '${FW_NAME}' drifted from deny-all-inbound policy; reconciling rules..." >&2
    "${CLI}" firewall replace-rules "${FW_NAME}" --rules-file "${DESIRED_FW_RULES_FILE}"
    FW_JSON="$("${CLI}" firewall describe "${FW_NAME}" -o json)"
    if ! verify_firewall_json <<< "${FW_JSON}"; then
      echo "ERROR: Firewall '${FW_NAME}' still fails verification after reconciliation." >&2
      exit 1
    fi
  else
    echo "ERROR: Existing firewall '${FW_NAME}' has unexpected inbound rules or missing outbound rules." >&2
    echo "Inspect with '${CLI} firewall describe ${FW_NAME}' or re-run with --reconcile-firewall." >&2
    exit 1
  fi
fi

# 2. Attempt creation across non-deprecated (type, location) pairs.
#    the provider's server_types.locations[].deprecation == null checks deprecation only, NOT live stock;
#    live stockouts surface as resource_unavailable at create time and fall through to the next candidate.
CREATED=0
for st in "${TYPES[@]}"; do
  ST_JSON="$("${CLI}" server-type describe "${st}" -o json 2>/dev/null || true)"
  if [[ -z "${ST_JSON}" ]]; then
    echo "WARN: server type '${st}' not found; skipping." >&2
    continue
  fi
  for loc in "${LOCATIONS[@]}"; do
    if ! jq -e --arg loc "${loc}" \
      '.locations[] | select(.name == $loc and .deprecation == null)' <<< "${ST_JSON}" >/dev/null 2>&1; then
      echo "INFO: ${st} not offered or deprecated in ${loc}; skipping." >&2
      continue
    fi
    echo "INFO: Attempting to provision ${SERVER_NAME} (${st} in ${loc})..."
    if "${CLI}" server create \
      --name "${SERVER_NAME}" \
      --type "${st}" \
      --image ubuntu-24.04 \
      --location "${loc}" \
      --ssh-key "${SSH_KEY_NAME}" \
      --firewall "${FW_NAME}" \
      --user-data-from-file "${CLOUD_INIT_FILE}" \
      --label "role=gha-runner-private" \
      --label "org=osnova-gmbh"; then
      echo "SUCCESS: Provisioned ${SERVER_NAME} (${st} in ${loc})."
      CREATED=1
      break 2
    else
      echo "WARN: ${st} in ${loc} failed (likely out of stock / resource_unavailable); trying next candidate..." >&2
    fi
  done
done

if [[ "${CREATED}" -ne 1 ]]; then
  echo "ERROR: Could not provision ${SERVER_NAME} with types [${TYPES_CSV}] in [${LOCATIONS_CSV}]." >&2
  echo "Tip: Re-run with --types type-c,type-d or inspect live stock in the provider's console." >&2
  exit 1
fi

echo "Next steps (one-time bootstrap via the provider's web console, then exclusively over private overlay SSH):"
echo "  0. Console bootstrap prerequisite (osnova-gha-runner-fw blocks all inbound TCP/22):"
echo "       - VPS provider Ubuntu 24.04 servers created with --ssh-key have a locked root password (VNC console login fails until unlocked)."
echo "       - Either trigger a one-time 'Reset Root Password' in the provider's console (and run 'passwd -l root' right after overlay SSH works),"
echo "         OR temporarily add a single-IP /32 inbound SSH rule for enrollment and immediately reconcile back with --reconcile-firewall."
echo "       - Wait for cloud-init to finish before enrolling: 'cloud-init status --wait' (if using WireGuard, set OVERLAY_MODE=wireguard in cloud-init.yaml before boot)."
echo "  1. Enroll overlay: 'tailscale up --ssh --advertise-tags=tag:gha-runner' (or configure /etc/wireguard/wg0.conf), then verify overlay SSH and run 'passwd -l root'."
echo "  2. Resolve and verify the multi-arch OCI index digest (per-arch child digests return 404 from attestation API):"
echo "       DIGEST=\$(docker buildx imagetools inspect ghcr.io/actions/actions-runner:2.339.0 --format '{{json .Manifest.Digest}}' | tr -d '\"')"
echo "       gh attestation verify --owner actions \"oci://ghcr.io/actions/actions-runner@\${DIGEST}\""
echo "  3. Over overlay SSH, write mode-0600 root:root /etc/gha-runner/env with KEYHOLE_JIT_URL, KEYHOLE_HOST_TOKEN, RUNNER_IMAGE"
echo "  4. Start slots: systemctl enable --now gha-runner@{1..4}"
