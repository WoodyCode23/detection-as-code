#!/usr/bin/env bash
# Repository protections for a public repo. Run right after making the repo public
# (branch rulesets and fork-PR approval are not available on free private repos).
#
# What it enforces:
#   - auto-merge disabled; GitHub Actions cannot approve pull requests; read-only workflow token
#   - main: changes only through pull requests, one approving review from a code owner,
#     stale approvals dismissed, all CI jobs must pass, no force pushes, no deletion
#   - CI on pull requests from outside contributors runs only after the maintainer approves it
#   - private vulnerability reporting, secret scanning and push protection on
#
# The repository admin can bypass the main ruleset so the maintainer's own work can land;
# outside contributions can never be merged without the maintainer doing it by hand.
set -euo pipefail

REPO="${REPO:-WoodyCode23/detection-as-code}"

vis=$(gh api "repos/$REPO" --jq .visibility)
[ "$vis" = "public" ] || { echo "repo is $vis; make it public first" >&2; exit 1; }

gh api -X PATCH "repos/$REPO" -F allow_auto_merge=false -F delete_branch_on_merge=true >/dev/null
gh api -X PUT "repos/$REPO/actions/permissions/workflow" \
  -f default_workflow_permissions=read -F can_approve_pull_request_reviews=false
gh api -X PUT "repos/$REPO/actions/permissions/fork-pr-contributor-approval" \
  -f approval_policy=all_external_contributors
gh api -X PUT "repos/$REPO/private-vulnerability-reporting" >/dev/null
gh api -X PATCH "repos/$REPO" --input - >/dev/null <<'JSON'
{"security_and_analysis": {"secret_scanning": {"status": "enabled"},
                           "secret_scanning_push_protection": {"status": "enabled"}}}
JSON

existing=$(gh api "repos/$REPO/rulesets" --jq '.[] | select(.name=="protect-main") | .id')
method=POST; path="repos/$REPO/rulesets"
if [ -n "$existing" ]; then method=PUT; path="repos/$REPO/rulesets/$existing"; fi

gh api -X "$method" "$path" --input - >/dev/null <<'JSON'
{
  "name": "protect-main",
  "target": "branch",
  "enforcement": "active",
  "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
  "bypass_actors": [{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}],
  "rules": [
    {"type": "deletion"},
    {"type": "non_fast_forward"},
    {"type": "pull_request", "parameters": {
      "required_approving_review_count": 1,
      "require_code_owner_review": true,
      "dismiss_stale_reviews_on_push": true,
      "require_last_push_approval": true,
      "required_review_thread_resolution": true,
      "allowed_merge_methods": ["merge", "squash"]
    }},
    {"type": "required_status_checks", "parameters": {
      "strict_required_status_checks_policy": true,
      "required_status_checks": [
        {"context": "Lint rules and tooling"},
        {"context": "Run rules against samples (Kusto emulator)"},
        {"context": "Bicep compiles and Sentinel export is valid"},
        {"context": "Response pipeline end to end (Kusto emulator)"},
        {"context": "Sandbox simulations (offline, scripted models)"}
      ]
    }}
  ]
}
JSON

echo "Protections applied to $REPO:"
gh api "repos/$REPO" --jq '{visibility, allow_auto_merge}'
gh api "repos/$REPO/actions/permissions/workflow"
gh api "repos/$REPO/rulesets" --jq '.[] | {name, enforcement}'
