<#
Soft stop: keep the workspace, rules and data, but stop new data arriving.
Removes every data collection rule association (machines stop sending) and the
subscription activity log setting. Re-attach machines to resume.
#>
param(
  [string]$ResourceGroup = "rg-dac-sentinel-lab",
  [string]$SettingName = "activity-log-to-sentinel"
)
$ErrorActionPreference = "Stop"
$api = "2022-06-01"

& az account show *> $null
if ($LASTEXITCODE -ne 0) { throw "Not logged in. Run: az login" }
$sub = & az account show --query id -o tsv

$dcrs = & az monitor data-collection rule list -g $ResourceGroup --query "[].name" -o tsv
foreach ($dcr in $dcrs) {
  $url = "https://management.azure.com/subscriptions/$sub/resourceGroups/$ResourceGroup/providers/Microsoft.Insights/dataCollectionRules/$dcr/associations?api-version=$api"
  $ids = & az rest --method get --url $url --query "value[].id" -o tsv
  foreach ($id in $ids) {
    if (-not $id) { continue }
    Write-Host "Removing association $id"
    & az rest --method delete --url "https://management.azure.com${id}?api-version=$api" -o none
    if ($LASTEXITCODE -ne 0) { throw "failed to remove $id" }
  }
}

& az monitor diagnostic-settings subscription delete --name $SettingName --yes 2>$null
if ($LASTEXITCODE -eq 0) { Write-Host "Removed activity log setting $SettingName" }
else { Write-Host "No activity log setting named $SettingName to remove" }

Write-Host "Ingestion stopped. Stored data and rules remain (and retention charges continue). Use teardown.ps1 to delete everything."
