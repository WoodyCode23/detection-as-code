<#
.SYNOPSIS
  Install (or remove) the read-only stats agent as a Windows scheduled task on THIS machine.

.DESCRIPTION
  Runs `python -m hoststats serve` from this repo's venv, at log-on and at start-up, restarting it if it stops.
  It serves this machine's RAM, VRAM, disk, CPU and GPU numbers on GET /v1/stats, read-only, behind a bearer token
  (see docs/stats-agent.md).

  First run: creates a random token file under your profile (%USERPROFILE%\.dac-stats-agent\token, readable only by
  you) if it is missing, writes %USERPROFILE%\.dac-stats-agent\config.json, registers the task and starts it. It prints
  where the token file is: copy that file's contents to the console machine (token_file in sandbox\workers.yaml).
  A token file that already exists is never overwritten.

  -Bind     the address to listen on. Default: this machine's private-network address (100.64.0.0/10) if it has one,
            otherwise 127.0.0.1. Never 0.0.0.0 unless you pass it yourself.
  -Port     default 11500.
  -Label    a name shown instead of the host name (the host name is never sent). Default: the word "remote".
  -ModelsDir  the Ollama models folder, so its free disk space is reported (default: OLLAMA_MODELS or %USERPROFILE%\.ollama\models).
  -Remove   stops and removes the task (the token file and config are kept; delete them yourself if you want).

  The start-up trigger needs an elevated PowerShell. Without one the task is installed with the log-on trigger only
  and the script says so.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\stats-agent-task.ps1 -Bind 100.64.0.10 -Label laptop
  powershell -ExecutionPolicy Bypass -File scripts\stats-agent-task.ps1 -Remove
#>
param(
    [string]$Bind = '',
    [ValidateRange(1, 65535)][int]$Port = 11500,
    [ValidatePattern('^[A-Za-z0-9 _.-]{0,64}$')][string]$Label = 'remote',
    [string]$ModelsDir = '',
    [string]$Python = '',
    [string]$TaskName = 'dac-stats-agent',
    [switch]$Remove
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot

if ($Remove) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed '$TaskName'. The token file and config in $env:USERPROFILE\.dac-stats-agent were kept."
    } else {
        Write-Host "No task named '$TaskName'."
    }
    return
}

if (-not $Python) {
    $venv = Join-Path $repo '.venv\Scripts\pythonw.exe'
    $Python = if (Test-Path $venv) { $venv } else { throw "No venv at $venv. Run scripts\setup-stats-agent.ps1 first." }
}
if (-not (Test-Path $Python)) { throw "Python not found: $Python" }

if (-not $Bind) {
    $found = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -match '^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.' } | Select-Object -First 1
    $Bind = if ($found) { $found.IPAddress } else { '127.0.0.1' }
    if (-not $found) { Write-Warning 'No private-network (100.64.0.0/10) address found: listening on 127.0.0.1 only. Re-run with -Bind <address> to reach it from another machine.' }
}
if ($Bind -notmatch '^[0-9a-fA-F:.]+$') { throw "Bind must be an IP address: $Bind" }

# The token: 32 random bytes as hex, created once, readable only by the current user.
$dir = Join-Path $env:USERPROFILE '.dac-stats-agent'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$tokenFile = Join-Path $dir 'token'
if (-not (Test-Path $tokenFile)) {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $rng.GetBytes($bytes); $rng.Dispose()
    [System.IO.File]::WriteAllText($tokenFile, (($bytes | ForEach-Object { $_.ToString('x2') }) -join ''))
    $acl = Get-Acl $tokenFile
    $acl.SetAccessRuleProtection($true, $false)
    $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($me, 'FullControl', 'Allow')))
    Set-Acl -Path $tokenFile -AclObject $acl
    Write-Host "Created a new token file: $tokenFile"
} else {
    Write-Host "Using the existing token file: $tokenFile"
}

if (-not $ModelsDir) {
    $ModelsDir = if ($env:OLLAMA_MODELS) { $env:OLLAMA_MODELS } else { Join-Path $env:USERPROFILE '.ollama\models' }
}
$cfg = [ordered]@{ bind = $Bind; port = $Port; token_file = $tokenFile; label = $Label; models_dir = $ModelsDir }
$cfgFile = Join-Path $dir 'config.json'
[System.IO.File]::WriteAllText($cfgFile, ($cfg | ConvertTo-Json))

$user = "$env:USERDOMAIN\$env:USERNAME"
$act = New-ScheduledTaskAction -Execute $Python -Argument "-m hoststats serve --config `"$cfgFile`"" -WorkingDirectory $repo
$set = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew -Hidden
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$boot = New-ScheduledTaskTrigger -AtStartup
# S4U: runs as you without a stored password, whether or not you are logged on. No admin rights are requested.
$pri = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
try {
    Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger @($logon, $boot) -Settings $set -Principal $pri -Force | Out-Null
    $triggers = 'log-on and start-up'
} catch {
    Write-Warning 'Could not add the start-up trigger (needs an elevated PowerShell). Installing with the log-on trigger only.'
    $pri = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $logon -Settings $set -Principal $pri -Force | Out-Null
    $triggers = 'log-on'
}
Start-ScheduledTask -TaskName $TaskName
Write-Host "Installed '$TaskName' ($triggers): serves GET /v1/stats on ${Bind}:$Port as '$Label', read-only, bearer token required."
Write-Host "Token file : $tokenFile   (copy its contents to the console machine's token_file; keep it private)"
Write-Host "Config     : $cfgFile"
Write-Host "Windows may ask to allow Python through the firewall: allow it on private networks only."
Write-Host "Remove with: powershell -ExecutionPolicy Bypass -File scripts\stats-agent-task.ps1 -Remove"
