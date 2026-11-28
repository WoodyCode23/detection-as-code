#!/usr/bin/env bash
# Deploy the lab: infrastructure, Sentinel, then every detection rule.
#
#   cp infra/parameters.example.json infra/parameters.json   # edit: workspace, budget, YOUR email
#   az login
#   infra/deploy.sh
#
# Optional environment: RESOURCE_GROUP (default rg-dac-sentinel-lab),
# LOCATION (default eastus), PYTHON (default python3, then python).
set -euo pipefail

RESOURCE_GROUP="${RESOURCE_GROUP:-rg-dac-sentinel-lab}"
LOCATION="${LOCATION:-eastus}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
PYTHON="${PYTHON:-$(command -v python3 || command -v python || true)}"

command -v az >/dev/null || { echo "Azure CLI (az) not found" >&2; exit 1; }
[ -n "$PYTHON" ] || { echo "python not found (set PYTHON)" >&2; exit 1; }
[ -f "$HERE/parameters.json" ] || { echo "infra/parameters.json missing: copy infra/parameters.example.json and edit it" >&2; exit 1; }

if ! az account show >/dev/null 2>&1; then
  echo "Not logged in. Run: az login" >&2
  exit 1
fi
echo "Subscription: $(az account show --query name -o tsv)"
echo "Resource group: $RESOURCE_GROUP ($LOCATION)"

echo "== 1/4 Resource group and infrastructure"
az group create -n "$RESOURCE_GROUP" -l "$LOCATION" -o none
OUT="$(az deployment group create -g "$RESOURCE_GROUP" -n dac-infra \
  -f "$HERE/main.bicep" -p "@$HERE/parameters.json" \
  --query properties.outputs -o json)"
WORKSPACE="$(printf '%s' "$OUT" | "$PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["workspaceName"]["value"])')"
WORKSPACE_ID="$(printf '%s' "$OUT" | "$PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["workspaceResourceId"]["value"])')"

echo "== 2/4 Activity log diagnostic setting (subscription scope)"
az deployment sub create -n dac-subscription -l "$LOCATION" \
  -f "$HERE/subscription.bicep" -p workspaceResourceId="$WORKSPACE_ID" -o none

echo "== 3/4 Export detection rules"
(cd "$ROOT" && "$PYTHON" -m dac export)

echo "== 4/4 Deploy analytics rules"
az deployment group create -g "$RESOURCE_GROUP" -n dac-rules \
  -f "$ROOT/build/sentinel/all-rules.json" -p workspaceName="$WORKSPACE" -o none

echo
echo "Created:"
az resource list -g "$RESOURCE_GROUP" --query "[].{type:type,name:name}" -o table
echo "Analytics rules deployed: $(az deployment group show -g "$RESOURCE_GROUP" -n dac-rules --query 'length(properties.outputResources)' -o tsv)"
echo
echo "Next: attach machines to the data collection rules (docs/trial-runbook.md, day 1)."
echo "Ingestion cap: $(printf '%s' "$OUT" | "$PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["dailyQuotaGb"]["value"])') GB/day"
