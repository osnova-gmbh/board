#!/usr/bin/env bash
set -euo pipefail

# Read-only inventory helper for osnova-gmbh private repos, org plan, runner groups, and billing.
# Run from an owner workstation or session whose gh CLI has org & private-repo read access.
# Prints zero credentials, projects private metadata and YAML into fixed structural
# summaries, and fails closed (non-zero exit) if ANY required org, billing, repo, root-contents,
# Trunk, or workflow read is denied or ambiguous.

ORG="${1:-osnova-gmbh}"
REPOS=(agent-db cogit-library cogit-saas-migrate cogit-core cogit-app)
ACCESS_ERRORS=0

TMPDIR_INV="$(mktemp -d)"
trap 'rm -rf "${TMPDIR_INV}"' EXIT

for cmd in gh jq python3; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "ERROR: required command '${cmd}' not found in PATH." >&2
    exit 1
  fi
done

# Execute a read-only gh api call.
# Returns:
#   0  on success (stdout written to ${TMPDIR_INV}/out.json)
#   44 ONLY on an unambiguous HTTP 404 when allow_404=1 (rejects ambiguous 403/401/5xx text mentioning "Not Found")
#   1  on any denied, ambiguous, or errored read (increments ACCESS_ERRORS)
gh_api_checked() {
  local endpoint="$1"
  local allow_404="${2:-0}"
  local out_file="${TMPDIR_INV}/out.json"
  local err_file="${TMPDIR_INV}/err.txt"

  if gh api "${endpoint}" > "${out_file}" 2> "${err_file}"; then
    return 0
  fi

  local err_txt combined_txt
  err_txt="$(cat "${err_file}" 2>/dev/null || true)"
  combined_txt="$(cat "${err_file}" "${out_file}" 2>/dev/null || true)"

  # Fail closed immediately on any non-404 status or denial indicator, even if text mentions "Not Found".
  local has_denial_or_other_status=0
  if grep -qiE 'HTTP (40[0-35-9]|4[1-9][0-9]|5[0-9]{2})|"status"[[:space:]]*:[[:space:]]*"?(40[0-35-9]|4[1-9][0-9]|5[0-9]{2})"?|Resource not accessible|Forbidden|Unauthorized|Bad credentials' <<< "${combined_txt}"; then
    has_denial_or_other_status=1
  fi

  if [[ "${allow_404}" -eq 1 && "${has_denial_or_other_status}" -eq 0 ]]; then
    local err_is_404=0
    local body_is_404=0
    if grep -qE 'HTTP 404\b' <<< "${err_txt}"; then
      err_is_404=1
    fi
    if jq -e 'type == "object" and ((.status | tostring) == "404") and (.message == "Not Found")' "${out_file}" >/dev/null 2>&1; then
      body_is_404=1
    fi
    # Require unambiguous 404 from stderr and (when body is non-empty) a consistent 404 JSON body.
    if [[ "${err_is_404}" -eq 1 && ( ! -s "${out_file}" || "${body_is_404}" -eq 1 ) ]]; then
      return 44
    fi
  fi

  local status_hint="denied/ambiguous"
  if grep -qE 'HTTP 403|"status"[[:space:]]*:[[:space:]]*"?403"?' <<< "${combined_txt}"; then
    status_hint="HTTP 403"
  elif grep -qE 'HTTP 401|"status"[[:space:]]*:[[:space:]]*"?401"?' <<< "${combined_txt}"; then
    status_hint="HTTP 401"
  elif grep -qE 'HTTP 404|"status"[[:space:]]*:[[:space:]]*"?404"?' <<< "${combined_txt}"; then
    status_hint="HTTP 404 (unverified/ambiguous)"
  fi
  echo "ACCESS_ERROR: GitHub API read (${status_hint})" >&2
  ACCESS_ERRORS=$((ACCESS_ERRORS + 1))
  return 1
}

# Do not print parser exceptions, file names, labels, expressions or other private strings.
summarize_yaml() {
  python3 -I - "$1" "${TMPDIR_INV}/out.json" <<'PY'
import base64
import json
import re
import sys

def summary(kind, data):
    if not isinstance(data, dict):
        raise ValueError
    if kind == "trunk":
        merge = data.get("merge", {})
        statuses = merge.get("required_statuses", [])
        if not isinstance(statuses, list):
            raise ValueError
        return {"has_merge_section": "merge" in data, "required_status_count": len(statuses)}

    events = data.get("on", data.get(True))
    if isinstance(events, str):
        events = [events]
    if not isinstance(events, (dict, list)) or not events:
        raise ValueError
    push = events.get("push") if isinstance(events, dict) else None
    branches = push.get("branches", []) if isinstance(push, dict) else []
    jobs = data["jobs"]
    if not isinstance(jobs, dict) or not jobs:
        raise ValueError
    result = []
    for job in jobs.values():
        text = json.dumps(job, default=str)
        runner = job.get("runs-on")
        labels = runner.get("labels") if isinstance(runner, dict) else runner
        if not isinstance(labels, list):
            labels = [labels]
        result.append({
            "self_hosted_label": "self-hosted" in labels,
            "has_runner_group": isinstance(runner, dict) and "group" in runner,
            "has_matrix": bool((job.get("strategy") or {}).get("matrix")),
            "has_services": bool(job.get("services")),
            "has_container": bool(job.get("container")),
            "has_sudo_or_apt": bool(re.search(r"\b(sudo|apt-get|apt)\b", text)),
            "has_playwright": "playwright" in text.lower(),
            "has_docker_cmd": bool(re.search(r"\bdocker\b", text)),
            "has_upload_artifact": "actions/upload-artifact" in text,
            "has_cache": "actions/cache@" in text or '"cache":' in text,
        })
    text = json.dumps(data, default=str)
    return {
        "triggers": [e for e in ("push", "pull_request", "merge_group", "workflow_dispatch", "schedule") if e in events],
        "push_includes_trunk_merge": any("trunk-merge/" in str(b) for b in branches),
        "has_cancel_in_progress": "cancel-in-progress" in text,
        "has_trunk_merge_ref": "trunk-merge/" in text,
        "jobs": result,
    }

try:
    import yaml
    with open(sys.argv[2], encoding="utf-8") as f:
        encoded = json.load(f)["content"]
    raw = base64.b64decode("".join(encoded.split()), validate=True)
    print(json.dumps(summary(sys.argv[1], yaml.safe_load(raw)), sort_keys=True))
except Exception:
    sys.exit("ACCESS_ERROR: cannot summarize file (requires PyYAML and valid base64 YAML)")
PY
}

out="${TMPDIR_INV}/out.json"
# A directory response must be one complete list. GitHub caps Contents at 1,000 entries.
check_directory() {
  jq -es 'length == 1 and (.[0] | type == "array" and length < 1000 and
    all(.[]; (.type == "file" or .type == "dir" or .type == "symlink" or .type == "submodule")
      and (.name | type == "string" and length > 0 and . != "." and . != ".." and
           (test("[[:cntrl:]/]") | not))) and (map(.name) | unique | length) == length)' "$out" >/dev/null 2>&1 ||
    { echo "ACCESS_ERROR: invalid or incomplete directory listing" >&2; exit 1; }
}

# Require parent evidence for a masked 404, including the Trunk path.
verify_absence() {
  local parent="$1" child="$2"
  if jq -e --arg dir "$parent" 'any(.[]; .name == $dir)' "${TMPDIR_INV}/root.json" >/dev/null; then
    gh_api_checked "$base/contents/$parent" || exit 1
    check_directory
    jq -e --arg name "$child" 'all(.[]; .name != $name)' "$out" >/dev/null ||
      { echo "ACCESS_ERROR: inconsistent directory response" >&2; exit 1; }
  fi
}

echo "=== Organization Plan & Runner Groups ==="
if gh_api_checked "orgs/${ORG}"; then
  jq -e 'select((.plan.name == "free" or .plan.name == "team" or .plan.name == "enterprise")
    and (.owned_private_repos | type == "number")) | {plan: .plan.name, owned_private_repos}' "$out" 2>/dev/null ||
    { echo "ACCESS_ERROR: missing organization metadata" >&2; exit 1; }
fi

if gh_api_checked "orgs/${ORG}/actions/runner-groups"; then
  jq -e 'select(.runner_groups | type == "array") |
    select(.total_count == null or .total_count == (.runner_groups | length)) |
    .runner_groups | select(all(.[];
      (.id | type == "number") and (.visibility == "selected" or .visibility == "all" or .visibility == "private")
      and (.allows_public_repositories | type == "boolean") and (.default | type == "boolean"))) |
    map({id, visibility, allows_public_repositories, default})' "$out" 2>/dev/null ||
    { echo "ACCESS_ERROR: invalid or incomplete runner groups" >&2; exit 1; }
fi

if gh_api_checked "orgs/${ORG}/settings/billing/actions"; then
  jq -e 'def count: if type == "number" then . else null end;
    select(.included_minutes | type == "number") |
    {total_minutes_used: (.total_minutes_used|count), total_paid_minutes_used: (.total_paid_minutes_used|count),
     included_minutes: (.included_minutes|count), ubuntu: (.minutes_used_breakdown.UBUNTU|count),
     windows: (.minutes_used_breakdown.WINDOWS|count), macos: (.minutes_used_breakdown.MACOS|count)}' "$out" 2>/dev/null ||
    { echo "ACCESS_ERROR: missing billing data" >&2; exit 1; }
fi

for repo in "${REPOS[@]}"; do
  echo "=== ${repo} ==="
  base="repos/${ORG}/${repo}"
  gh_api_checked "$base" || continue
  jq -e '.private == true' "$out" >/dev/null 2>&1 ||
    { echo "ACCESS_ERROR: cannot confirm private repository" >&2; exit 1; }
  gh_api_checked "$base/contents" || continue
  check_directory
  cp "$out" "${TMPDIR_INV}/root.json"

  echo "--- Trunk summary ---"
  rc=0
  gh_api_checked "$base/contents/.trunk/trunk.yaml" 1 || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    summarize_yaml trunk
  elif [[ "$rc" -eq 44 ]]; then
    verify_absence .trunk trunk.yaml
    echo '{"present": false}'
  fi

  echo "--- Workflow summary ---"
  rc=0
  gh_api_checked "$base/contents/.github/workflows" 1 || rc=$?
  if [[ "$rc" -eq 44 ]]; then
    verify_absence .github workflows
    echo '{"workflow_count": 0}'
    continue
  elif [[ "$rc" -ne 0 ]]; then
    continue
  fi

  check_directory
  # Materialize before reading so a failed jq cannot masquerade as an empty list.
  jq -r '.[] | select(.name | test("\\.ya?ml$"; "i")) |
    if .type == "file" then .name | @uri else error("unexpected workflow entry") end' "$out" > "${TMPDIR_INV}/names"
  mapfile -t names < "${TMPDIR_INV}/names"
  if [[ "${#names[@]}" -eq 0 ]]; then
    echo '{"workflow_count": 0}'
  fi
  for name in "${names[@]}"; do
    if gh_api_checked "$base/contents/.github/workflows/$name"; then
      summarize_yaml workflow
    fi
  done
done

if [[ "$ACCESS_ERRORS" -gt 0 ]]; then
  echo "ERROR: ${ACCESS_ERRORS} read-only probe(s) failed or were denied." >&2
  exit 1
fi
