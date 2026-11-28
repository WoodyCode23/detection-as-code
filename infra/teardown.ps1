<#
Delete everything the lab created: the resource group (workspace, Sentinel, rules,
DCRs, budget) and the subscription-level activity log setting.
You must type the resource group name to confirm.
#>
param(
  [string]$ResourceGroup = "rg-dac-sentinel-lab",
  [string]$SettingName = "activity-log-to-sentinel"
)
$ErrorActionPreference = "Stop"

& az account show *> $null
if ($LASTEXITCODE -ne 0) { throw "Not logged in. Run: az login" }
Write-Host "Subscription: $(& az account show --query name -o tsv)"

$exists = (& az group exists -n $ResourceGroup) -eq "true"
if (-not $exists) {
  Write-Host "Resource group $ResourceGroup does not exist; only removing the activity log setting."
} else {
  Write-Host "This permanently deletes resource group '$ResourceGroup' and everything in it:"
  & az resource list -g $ResourceGroup --query "[].{type:type,name:name}" -o table
  $answer = Read-Host "Type the resource group name to confirm"
  if ($answer -ne $ResourceGroup) { throw "Name did not match. Nothing deleted." }
  & az group delete -n $ResourceGroup --yes
  if ($LASTEXITCODE -ne 0) { throw "group delete failed" }
  Write-Host "Deleted $ResourceGroup"
}

& az monitor diagnostic-settings subscription delete --name $SettingName --yes 2>$null
if ($LASTEXITCODE -eq 0) { Write-Host "Removed activity log setting $SettingName" }
else { Write-Host "No activity log setting named $SettingName to remove" }
