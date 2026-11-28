#!/usr/bin/env bash
# Delete everything the lab created: the resource group (workspace, Sentinel,
# rules, DCRs, budget) and the subscription-level activity log setting.
# You must type the resource group name to confirm.
#
# Optional environment: RESOURCE_GROUP (default rg-dac-sentinel-lab),
# SETTING_NAME (default activity-log-to-sentinel).
set -euo pipefail

RESOURCE_GROUP="${RESOURCE_GROUP:-rg-dac-sentinel-lab}"
SETTING_NAME="${SETTING_NAME:-activity-log-to-sentinel}"

az account show >/dev/null 2>&1 || { echo "Not logged in. Run: az login" >&2; exit 1; }
echo "Subscription: $(az account show --query name -o tsv)"

if [ "$(az group exists -n "$RESOURCE_GROUP")" != "true" ]; then
  echo "Resource group $RESOURCE_GROUP does not exist; only removing the activity log setting."
else
  echo "This permanently deletes resource group '$RESOURCE_GROUP' and everything in it:"
  az resource list -g "$RESOURCE_GROUP" --query "[].{type:type,name:name}" -o table
  printf "Type the resource group name to confirm: "
  read -r answer
  [ "$answer" = "$RESOURCE_GROUP" ] || { echo "Name did not match. Nothing deleted." >&2; exit 1; }
  az group delete -n "$RESOURCE_GROUP" --yes
  echo "Deleted $RESOURCE_GROUP"
fi

az monitor diagnostic-settings subscription delete --name "$SETTING_NAME" --yes 2>/dev/null \
  && echo "Removed activity log setting $SETTING_NAME" \
  || echo "No activity log setting named $SETTING_NAME to remove"
