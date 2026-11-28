<#
Deploy the lab: infrastructure, Sentinel, then every detection rule.

  Copy-Item infra\parameters.example.json infra\parameters.json   # edit: workspace, budget, YOUR email
  az login
  .\infra\deploy.ps1

Optional parameters: -ResourceGroup (default rg-dac-sentinel-lab), -Location (default eastus),
-Python (default python).
#>
param(
  [string]$ResourceGroup = "rg-dac-sentinel-lab",
  [string]$Location = "eastus",
  [string]$Python = "python"
)
$ErrorActionPreference = "Stop"
$Here = $PSScriptRoot
$Root = Split-Path $Here -Parent

function Invoke-Az {
  # Run az and stop on a non-zero exit code.
  $out = & az @args
  if ($LASTEXITCODE -ne 0) { throw "az $($args -join ' ') failed" }
  $out
}

if (-not (Get-Command az -ErrorAction SilentlyContinue)) { throw "Azure CLI (az) not found" }
if (-not (Test-Path "$Here\parameters.json")) { throw "infra\parameters.json missing: copy infra\parameters.example.json and edit it" }

& az account show *> $null
if ($LASTEXITCODE -ne 0) { throw "Not logged in. Run: az login" }
Write-Host "Subscription: $(Invoke-Az account show --query name -o tsv)"
Write-Host "Resource group: $ResourceGroup ($Location)"

Write-Host "== 1/4 Resource group and infrastructure"
Invoke-Az group create -n $ResourceGroup -l $Location -o none | Out-Null
$outputs = (Invoke-Az deployment group create -g $ResourceGroup -n dac-infra `
    -f "$Here\main.bicep" -p "@$Here\parameters.json" `
    --query properties.outputs -o json) -join "`n" | ConvertFrom-Json
$workspace = $outputs.workspaceName.value
$workspaceId = $outputs.workspaceResourceId.value

Write-Host "== 2/4 Activity log diagnostic setting (subscription scope)"
Invoke-Az deployment sub create -n dac-subscription -l $Location `
  -f "$Here\subscription.bicep" -p workspaceResourceId=$workspaceId -o none | Out-Null

Write-Host "== 3/4 Export detection rules"
Push-Location $Root
try {
  & $Python -m dac export
  if ($LASTEXITCODE -ne 0) { throw "dac export failed" }
} finally { Pop-Location }

Write-Host "== 4/4 Deploy analytics rules"
Invoke-Az deployment group create -g $ResourceGroup -n dac-rules `
  -f "$Root\build\sentinel\all-rules.json" -p workspaceName=$workspace -o none | Out-Null

Write-Host ""
Write-Host "Created:"
Invoke-Az resource list -g $ResourceGroup --query "[].{type:type,name:name}" -o table
Write-Host "Analytics rules deployed: $(Invoke-Az deployment group show -g $ResourceGroup -n dac-rules --query 'length(properties.outputResources)' -o tsv)"
Write-Host ""
Write-Host "Next: attach machines to the data collection rules (docs/trial-runbook.md, day 1)."
Write-Host "Ingestion cap: $($outputs.dailyQuotaGb.value) GB/day"
