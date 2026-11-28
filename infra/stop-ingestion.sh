#!/usr/bin/env bash
# Soft stop: keep the workspace, rules and data, but stop new data arriving.
# Removes every data collection rule association (machines stop sending) and
# the subscription activity log setting. Re-attach machines to resume.
#
# Optional environment: RESOURCE_GROUP (default rg-dac-sentinel-lab),
# SETTING_NAME (default activity-log-to-sentinel).
set -euo pipefail

RESOURCE_GROUP="${RESOURCE_GROUP:-rg-dac-sentinel-lab}"
SETTING_NAME="${SETTING_NAME:-activity-log-to-sentinel}"
API="2022-06-01"

az account show >/dev/null 2>&1 || { echo "Not logged in. Run: az login" >&2; exit 1; }
SUB="$(az account show --query id -o tsv)"

for dcr in $(az monitor data-collection rule list -g "$RESOURCE_GROUP" --query "[].name" -o tsv); do
  for id in $(az rest --method get \
      --url "https://management.azure.com/subscriptions/$SUB/resourceGroups/$RESOURCE_GROUP/providers/Microsoft.Insights/dataCollectionRules/$dcr/associations?api-version=$API" \
      --query "value[].id" -o tsv); do
    echo "Removing association $id"
    az rest --method delete --url "https://management.azure.com${id}?api-version=$API" -o none
  done
done

az monitor diagnostic-settings subscription delete --name "$SETTING_NAME" --yes 2>/dev/null \
  && echo "Removed activity log setting $SETTING_NAME" \
  || echo "No activity log setting named $SETTING_NAME to remove"

echo "Ingestion stopped. Stored data and rules remain (and retention charges continue). Use teardown.sh to delete everything."
