#!/usr/bin/env bash
set -euo pipefail

# Read-only inventory helper for osnova-gmbh private repos, org plan, runner groups, and billing.
# Run from an owner workstation or session whose gh CLI has org & private-repo read access.
# Prints zero credentials and modifies nothing.

ORG="${1:-osnova-gmbh}"
REPOS=(agent-db cogit-library cogit-saas-migrate cogit-core cogit-app)
ACCESS_ERRORS=0

echo "=== Organization Plan & Runner Groups (${ORG}) ==="
gh api "orgs/${ORG}" --jq '{login, plan: .plan.name, owned_private_repos, public_repos}' || echo "WARN: cannot read org plan"
gh api "orgs/${ORG}/actions/runner-groups" --jq '.runner_groups[] | {id, name, visibility, allows_public_repositories, default}' || echo "WARN: cannot read runner-groups"
gh api "orgs/${ORG}/settings/billing/actions" || echo "WARN: cannot read actions billing (check Billing UI CSV for SKU split)"

for repo in "${REPOS[@]}"; do
  echo ""
  echo "=== ${ORG}/${repo} ==="
  if ! gh api "repos/${ORG}/${repo}" --jq '{full_name, private, default_branch}'; then
    echo "ACCESS_ERROR: ${ORG}/${repo}" >&2
    ACCESS_ERRORS=$((ACCESS_ERRORS + 1))
    continue
  fi

  echo "--- .trunk/trunk.yaml ---"
  if TRUNK_B64="$(gh api "repos/${ORG}/${repo}/contents/.trunk/trunk.yaml" --jq '.content' 2>/dev/null)"; then
    printf '%s' "${TRUNK_B64}" | base64 -d
  else
    echo "(no .trunk/trunk.yaml)"
  fi

  echo "--- .github/workflows/* ---"
  WF_NAMES="$(gh api "repos/${ORG}/${repo}/contents/.github/workflows" --jq '.[].name' 2>/dev/null || true)"
  if [[ -z "${WF_NAMES}" ]]; then
    echo "(no workflows found)"
    continue
  fi
  while IFS= read -r wf; do
    [[ -z "${wf}" ]] && continue
    echo "  * ${wf}"
    WF_TXT="$(gh api "repos/${ORG}/${repo}/contents/.github/workflows/${wf}" --jq '.content' | base64 -d)"
    grep -nE 'runs-on:|matrix:|services:|container:|sudo |apt-get|playwright|docker |upload-artifact|cache@|trunk-merge|cancel-in-progress' <<< "${WF_TXT}" | sed 's/^/      /' || true
  done <<< "${WF_NAMES}"
done

if [[ "${ACCESS_ERRORS}" -gt 0 ]]; then
  echo "ERROR: ${ACCESS_ERRORS}/${#REPOS[@]} repositories could not be read." >&2
  exit 1
fi
