# Download the sandbox model lineup into Ollama's model folder without going over a disk budget.
#
#   .\scripts\pull-models.ps1                 # every tier, in order gpu, mixed, ram
#   .\scripts\pull-models.ps1 -Tier gpu       # one tier
#   .\scripts\pull-models.ps1 -WhatIf         # show what would be pulled
#
# Ollama stores models where OLLAMA_MODELS points (set it once for your user, then restart Ollama).
# Before each pull the script measures the folder and skips any model that would take it past the budget
# (budget_gb in sandbox/model-lineup.yaml, or -BudgetGB). Already-present models are skipped.
param(
    [ValidateSet('all', 'gpu', 'mixed', 'ram')] [string]$Tier = 'all',
    [double]$BudgetGB = 0,
    [switch]$WhatIf
)
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$lineupPath = Join-Path $root 'sandbox\model-lineup.yaml'
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

$store = [Environment]::GetEnvironmentVariable('OLLAMA_MODELS', 'User')
if (-not $store) { $store = Join-Path $env:USERPROFILE '.ollama\models' }
if (-not (Test-Path $store)) { throw "model folder $store does not exist" }

# Parse the lineup with Python (PyYAML is already a dependency of the repo).
$json = & $py -c "import json,sys,yaml; print(json.dumps(yaml.safe_load(open(sys.argv[1], encoding='utf-8'))))" $lineupPath
$lineup = $json | ConvertFrom-Json
if ($BudgetGB -le 0) { $BudgetGB = [double]$lineup.budget_gb }

$have = @{}
foreach ($m in (Invoke-RestMethod http://127.0.0.1:11434/api/tags).models) { $have[$m.name] = $true }

function Get-StoreGB { [math]::Round(((Get-ChildItem $store -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum / 1GB), 1) }

$order = @('gpu', 'mixed', 'ram')
# Tier by tier, keeping the lineup's order inside each tier (Sort-Object is not stable in PowerShell 5.1).
$todo = foreach ($t in $order) { $lineup.models | Where-Object { $_.tier -eq $t -and ($Tier -eq 'all' -or $Tier -eq $t) } }

Write-Host "Model folder: $store  (budget $BudgetGB GB, in use $(Get-StoreGB) GB)"
foreach ($m in $todo) {
    $tag = $m.tag
    $key = if ($tag -match ':') { $tag } else { "${tag}:latest" }
    if ($have.ContainsKey($key)) { Write-Host "  have  $tag"; continue }
    $used = Get-StoreGB
    if ($used + [double]$m.gb -gt $BudgetGB) {
        Write-Host "  SKIP  $tag (about $($m.gb) GB would pass the $BudgetGB GB budget; in use $used GB)"
        continue
    }
    if ($WhatIf) { Write-Host "  would pull $tag (about $($m.gb) GB, tier $($m.tier))"; continue }
    Write-Host "  pull  $tag (about $($m.gb) GB, tier $($m.tier))"
    # ollama writes progress to stderr; under 'Stop', PowerShell 5.1 would turn that into a fatal error
    # when output is redirected. Relax it for the native call only and judge success by the exit code.
    $ErrorActionPreference = 'Continue'
    & ollama pull $tag 2>&1 | Where-Object { $_ -notmatch '^\s*pulling [0-9a-f]+.*%' } | ForEach-Object { "$_" }
    $code = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    if ($code -ne 0) { Write-Host "  FAILED $tag (exit $code); continuing" }
}
Write-Host "Done. In use $(Get-StoreGB) GB of $BudgetGB GB."
