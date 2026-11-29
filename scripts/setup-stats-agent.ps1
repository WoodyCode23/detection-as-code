<#
.SYNOPSIS
  One command on a fresh Windows machine: get the repo, make its venv, install the requirements, install the stats agent task.

.DESCRIPTION
  Safe to run again: it updates an existing clone (fast-forward only), reuses the venv, keeps the token file.
  Needs git and Python 3.11 or newer on PATH. Extra arguments for the task (-Bind, -Port, -Label, -ModelsDir) are passed on.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -Command "iwr -UseBasicParsing https://raw.githubusercontent.com/WoodyCode23/detection-as-code/main/scripts/setup-stats-agent.ps1 -OutFile setup-stats-agent.ps1; .\setup-stats-agent.ps1 -Bind 100.64.0.10 -Label laptop; Remove-Item setup-stats-agent.ps1"

.EXAMPLE
  From an existing clone:  powershell -ExecutionPolicy Bypass -File scripts\setup-stats-agent.ps1 -Bind 100.64.0.10 -Label laptop
#>
param(
    [string]$Dir = (Join-Path $env:USERPROFILE 'detection-as-code'),
    [string]$RepoUrl = 'https://github.com/WoodyCode23/detection-as-code.git',
    [string]$Bind = '',
    [ValidateRange(1, 65535)][int]$Port = 11500,
    [string]$Label = 'remote',
    [string]$ModelsDir = ''
)
$ErrorActionPreference = 'Stop'
foreach ($tool in 'git', 'python') {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool was not found on PATH. Install it and run this again." }
}

# Run from inside a clone: use that clone. Otherwise clone or update $Dir.
$here = if ($PSScriptRoot) { Split-Path -Parent $PSScriptRoot } else { '' }
if ($here -and (Test-Path (Join-Path $here 'hoststats\agent.py'))) {
    $Dir = $here
} elseif (Test-Path (Join-Path $Dir '.git')) {
    git -C $Dir pull --ff-only
    if ($LASTEXITCODE -ne 0) { throw "git pull failed in $Dir (local changes? resolve them and run again)." }
} else {
    git clone $RepoUrl $Dir
    if ($LASTEXITCODE -ne 0) { throw 'git clone failed.' }
}
Set-Location $Dir

if (-not (Test-Path '.venv\Scripts\python.exe')) {
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the venv (Python 3.11 or newer is needed).' }
}
& '.venv\Scripts\python.exe' -m pip install --quiet --upgrade pip
& '.venv\Scripts\python.exe' -m pip install --quiet -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'pip install failed.' }

$taskArgs = @{ Port = $Port; Label = $Label }
if ($Bind) { $taskArgs.Bind = $Bind }
if ($ModelsDir) { $taskArgs.ModelsDir = $ModelsDir }
& (Join-Path $Dir 'scripts\stats-agent-task.ps1') @taskArgs
