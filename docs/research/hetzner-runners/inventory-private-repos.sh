#!/usr/bin/env bash
set -euo pipefail

# Read-only inventory helper for osnova-gmbh private repos, org plan, runner groups, and billing.
# Run from an owner workstation or session whose gh CLI has org & private-repo read access.
# Prints zero credentials, redacts private file bodies and credential-shaped labels to safe structural
# summaries, and fails closed (non-zero exit) if ANY required org, billing, repo, root-contents,
# Trunk, or workflow read is denied or ambiguous.

ORG="${1:-osnova-gmbh}"
REPOS=(agent-db cogit-library cogit-saas-migrate cogit-core cogit-app)
ACCESS_ERRORS=0

TMPDIR_INV="$(mktemp -d)"
trap 'rm -rf "${TMPDIR_INV}"' EXIT

for cmd in gh jq base64 python3; do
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
  echo "ACCESS_ERROR: ${endpoint} (${status_hint})" >&2
  ACCESS_ERRORS=$((ACCESS_ERRORS + 1))
  return 1
}

summarize_trunk_yaml() {
  python3 -c '
import json
import re
import sys

raw = sys.stdin.read()

CRED_PATTERNS = [
    (re.compile(r"(?:https?|ssh)://\S+", re.IGNORECASE), "<redacted-url>"),
    (re.compile(r"\bgit@[^\s:/]+:[^\s]+", re.IGNORECASE), "<redacted-url>"),
    (re.compile(r"\b[^\s:@/]+:[^\s@/]+@[^\s/]+"), "<redacted-cred>"),
    (re.compile(r"(?i)\b(?:bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{8,}"), "<redacted-auth>"),
    (re.compile(r"(?i)\b([a-z0-9_-]*(?:token|secret|key|password|passwd|pwd|auth|credential))\s*[:=]\s*\S+"), r"\1=<redacted>"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{16,})\b"), "<redacted-token>"),
    (re.compile(r"\b(?:sk-(?:proj-|ant-|or-v1-)?[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|npm_[A-Za-z0-9]{20,}|pypi-[A-Za-z0-9_-]{20,})\b"), "<redacted-token>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "<redacted-jwt>"),
    (re.compile(r"(?<![A-Za-z0-9_+/=])(?=[A-Za-z0-9_+/=]{32,}(?![A-Za-z0-9_+/=]))(?=.*[0-9])(?=.*[A-Za-z])[A-Za-z0-9_+/=]{32,}"), "<redacted-secret>"),
]

def sanitize_label(value: object) -> str:
    text = str(value).strip()
    for pat, repl in CRED_PATTERNS:
        text = pat.sub(repl, text)
    return text[:120]

version = None
has_merge = False
statuses: list[str] = []

try:
    import yaml  # type: ignore
    data = yaml.safe_load(raw) or {}
    if isinstance(data, dict):
        if data.get("version") is not None:
            version = sanitize_label(data["version"])
        merge = data.get("merge")
        if isinstance(merge, dict):
            has_merge = True
            req = merge.get("required_statuses")
            if isinstance(req, list):
                statuses = [sanitize_label(item) for item in req if item is not None]
except Exception:
    in_merge = False
    in_req = False
    for line in raw.splitlines():
        if re.match(r"^\s*version\s*:", line):
            version = sanitize_label(line.split(":", 1)[1])
        elif re.match(r"^merge\s*:", line):
            has_merge = True
            in_merge = True
            in_req = False
        elif in_merge and re.match(r"^\S", line):
            in_merge = False
            in_req = False
        elif in_merge and re.match(r"^\s+required_statuses\s*:", line):
            in_req = True
        elif in_req:
            m = re.match(r"^\s+-\s+(.+)$", line)
            if m:
                statuses.append(sanitize_label(m.group(1).strip().strip("\"\x27")))
            elif line.strip() and not line.lstrip().startswith("#"):
                in_req = False

print(json.dumps({
    "version": version,
    "has_merge_section": has_merge,
    "required_statuses": statuses,
}, sort_keys=True))
'
}

summarize_workflow_yaml() {
  local wf_name="$1"
  python3 -c '
import json
import re
import sys

wf_name = sys.argv[1]
raw = sys.stdin.read()

CRED_PATTERNS = [
    (re.compile(r"(?:https?|ssh)://\S+", re.IGNORECASE), "<redacted-url>"),
    (re.compile(r"\bgit@[^\s:/]+:[^\s]+", re.IGNORECASE), "<redacted-url>"),
    (re.compile(r"\b[^\s:@/]+:[^\s@/]+@[^\s/]+"), "<redacted-cred>"),
    (re.compile(r"(?i)\b(?:bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{8,}"), "<redacted-auth>"),
    (re.compile(r"(?i)\b([a-z0-9_-]*(?:token|secret|key|password|passwd|pwd|auth|credential))\s*[:=]\s*\S+"), r"\1=<redacted>"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{16,})\b"), "<redacted-token>"),
    (re.compile(r"\b(?:sk-(?:proj-|ant-|or-v1-)?[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|npm_[A-Za-z0-9]{20,}|pypi-[A-Za-z0-9_-]{20,})\b"), "<redacted-token>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "<redacted-jwt>"),
    (re.compile(r"(?<![A-Za-z0-9_+/=])(?=[A-Za-z0-9_+/=]{32,}(?![A-Za-z0-9_+/=]))(?=.*[0-9])(?=.*[A-Za-z])[A-Za-z0-9_+/=]{32,}"), "<redacted-secret>"),
]

def sanitize_text(text: str, limit: int = 80) -> str:
    s = text.strip()
    for pat, repl in CRED_PATTERNS:
        s = pat.sub(repl, s)
    return s[:limit]

def sanitize_runs_on(val: object) -> list[str]:
    if isinstance(val, str):
        items = [val]
    elif isinstance(val, list):
        items = [str(x) for x in val]
    elif isinstance(val, dict):
        parts: list[str] = []
        grp = val.get("group")
        if grp:
            parts.append(f"group:{grp}")
        labels = val.get("labels")
        if isinstance(labels, str):
            parts.append(labels)
        elif isinstance(labels, list):
            parts.extend(str(x) for x in labels)
        items = parts
    else:
        items = []
    return [sanitize_text(item, 80) for item in items]

def scan_flags(text: str) -> dict[str, bool]:
    return {
        "has_sudo_or_apt": bool(re.search(r"\b(sudo|apt-get|apt)\b", text)),
        "has_playwright": bool(re.search(r"\bplaywright\b", text, re.IGNORECASE)),
        "has_docker_cmd": bool(re.search(r"\b(docker|docker-compose)\b", text)),
        "has_upload_artifact": bool(re.search(r"actions/upload-artifact", text)),
        "has_cache": bool(re.search(r"actions/cache@|cache:", text)),
        "has_trunk_merge_ref": bool(re.search(r"trunk-merge/", text)),
        "has_cancel_in_progress": bool(re.search(r"cancel-in-progress\s*:", text)),
    }

triggers: list[str] = []
push_includes_trunk_merge = False
jobs_summary: list[dict[str, object]] = []

try:
    import yaml  # type: ignore
    data = yaml.safe_load(raw) or {}
    if isinstance(data, dict):
        on_cfg = data.get("on", data.get(True))
        if isinstance(on_cfg, str):
            triggers = [sanitize_text(on_cfg, 40)]
        elif isinstance(on_cfg, list):
            triggers = [sanitize_text(str(x), 40) for x in on_cfg]
        elif isinstance(on_cfg, dict):
            triggers = sorted(sanitize_text(str(k), 40) for k in on_cfg.keys())
            push_cfg = on_cfg.get("push")
            if isinstance(push_cfg, dict):
                branches = push_cfg.get("branches") or []
                if isinstance(branches, list):
                    push_includes_trunk_merge = any("trunk-merge" in str(b) for b in branches)
        jobs = data.get("jobs") or {}
        if isinstance(jobs, dict):
            for job_id, job_cfg in jobs.items():
                if not isinstance(job_cfg, dict):
                    continue
                job_text = json.dumps(job_cfg, default=str)
                flags = scan_flags(job_text)
                strategy = job_cfg.get("strategy")
                has_matrix = isinstance(strategy, dict) and bool(strategy.get("matrix"))
                jobs_summary.append({
                    "id": sanitize_text(str(job_id), 80),
                    "runs_on": sanitize_runs_on(job_cfg.get("runs-on")),
                    "has_matrix": has_matrix,
                    "has_services": bool(job_cfg.get("services")),
                    "has_container": bool(job_cfg.get("container")),
                    "has_sudo_or_apt": flags["has_sudo_or_apt"],
                    "has_playwright": flags["has_playwright"],
                    "has_docker_cmd": flags["has_docker_cmd"],
                    "has_upload_artifact": flags["has_upload_artifact"],
                    "has_cache": flags["has_cache"],
                })
except Exception:
    # Pure-stdlib fallback when PyYAML is not installed: never emit raw lines.
    runs_on_matches = re.findall(r"^\s*runs-on\s*:\s*(.+)$", raw, re.MULTILINE)
    push_includes_trunk_merge = bool(re.search(r"branches\s*:.*trunk-merge", raw, re.DOTALL))
    flags = scan_flags(raw)
    jobs_summary.append({
        "id": "<summary>",
        "runs_on": sanitize_runs_on(runs_on_matches),
        "has_matrix": bool(re.search(r"^\s*matrix\s*:", raw, re.MULTILINE)),
        "has_services": bool(re.search(r"^\s*services\s*:", raw, re.MULTILINE)),
        "has_container": bool(re.search(r"^\s*container\s*:", raw, re.MULTILINE)),
        "has_sudo_or_apt": flags["has_sudo_or_apt"],
        "has_playwright": flags["has_playwright"],
        "has_docker_cmd": flags["has_docker_cmd"],
        "has_upload_artifact": flags["has_upload_artifact"],
        "has_cache": flags["has_cache"],
    })

wf_flags = scan_flags(raw)
print(json.dumps({
    "file": sanitize_text(wf_name, 80),
    "triggers": triggers,
    "push_includes_trunk_merge": push_includes_trunk_merge,
    "has_cancel_in_progress": wf_flags["has_cancel_in_progress"],
    "has_trunk_merge_ref": wf_flags["has_trunk_merge_ref"],
    "jobs": jobs_summary,
}, sort_keys=True))
' "${wf_name}"
}

echo "=== Organization Plan & Runner Groups (${ORG}) ==="
if gh_api_checked "orgs/${ORG}" 0; then
  jq '{login, plan: .plan.name, owned_private_repos, public_repos}' "${TMPDIR_INV}/out.json"
  if ! jq -e '.plan.name != null and .owned_private_repos != null' "${TMPDIR_INV}/out.json" >/dev/null; then
    echo "ACCESS_ERROR: orgs/${ORG} returned redacted plan/owned_private_repos (null)" >&2
    ACCESS_ERRORS=$((ACCESS_ERRORS + 1))
  fi
fi

if gh_api_checked "orgs/${ORG}/actions/runner-groups" 0; then
  jq '[.runner_groups[] | {id, visibility, allows_public_repositories, default}]' "${TMPDIR_INV}/out.json"
fi

if gh_api_checked "orgs/${ORG}/settings/billing/actions" 0; then
  jq '{total_minutes_used, total_paid_minutes_used, included_minutes, minutes_used_breakdown}' "${TMPDIR_INV}/out.json"
fi

for repo in "${REPOS[@]}"; do
  echo ""
  echo "=== ${ORG}/${repo} ==="
  if ! gh_api_checked "repos/${ORG}/${repo}" 0; then
    continue
  fi
  jq '{full_name, private, default_branch}' "${TMPDIR_INV}/out.json"

  # Verify Contents: Read permission on the repository root BEFORE treating any subpath HTTP 404 as absent.
  # GitHub can return HTTP 404 on private repo contents when a token has Metadata: Read without Contents: Read.
  if ! gh_api_checked "repos/${ORG}/${repo}/contents" 0; then
    continue
  fi
  if ! jq -e 'type == "array"' "${TMPDIR_INV}/out.json" >/dev/null 2>&1; then
    echo "ACCESS_ERROR: repos/${ORG}/${repo}/contents returned unexpected non-array payload" >&2
    ACCESS_ERRORS=$((ACCESS_ERRORS + 1))
    continue
  fi

  echo "--- .trunk/trunk.yaml (redacted summary) ---"
  rc=0
  gh_api_checked "repos/${ORG}/${repo}/contents/.trunk/trunk.yaml" 1 || rc=$?
  if [[ "${rc}" -eq 0 ]]; then
    jq -er '.content' "${TMPDIR_INV}/out.json" | base64 -d | summarize_trunk_yaml
  elif [[ "${rc}" -eq 44 ]]; then
    echo '{"present": false}'
  fi

  echo "--- .github/workflows/* (redacted summary) ---"
  rc=0
  gh_api_checked "repos/${ORG}/${repo}/contents/.github/workflows" 1 || rc=$?
  if [[ "${rc}" -eq 44 ]]; then
    echo '{"workflow_count": 0}'
    continue
  elif [[ "${rc}" -ne 0 ]]; then
    continue
  fi

  mapfile -t WF_NAMES < <(jq -r '.[] | select(.type == "file" or .type == null) | .name' "${TMPDIR_INV}/out.json")
  if [[ "${#WF_NAMES[@]}" -eq 0 ]]; then
    echo '{"workflow_count": 0}'
    continue
  fi
  for wf in "${WF_NAMES[@]}"; do
    [[ -z "${wf}" ]] && continue
    if gh_api_checked "repos/${ORG}/${repo}/contents/.github/workflows/${wf}" 0; then
      jq -er '.content' "${TMPDIR_INV}/out.json" | base64 -d | summarize_workflow_yaml "${wf}"
    fi
  done
done

if [[ "${ACCESS_ERRORS}" -gt 0 ]]; then
  echo "ERROR: ${ACCESS_ERRORS} read-only probe(s) failed or were denied." >&2
  exit 1
fi
