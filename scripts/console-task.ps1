<#
.SYNOPSIS
  Install, remove or check the Windows scheduled task that keeps `python -m console` running (loopback only).

.DESCRIPTION
  install    runs the console at log-on for the current user, hidden, restarting it if it fails.
             Uses the current user's own context (no administrator rights needed).
  uninstall  removes the task.
  status     shows the task and whether the console answers.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\console-task.ps1 install
  powershell -ExecutionPolicy Bypass -File scripts\console-task.ps1 install -Python C:\path\to\python.exe
#>
param(
    [Parameter(Mandatory = $true, Position = 0)][ValidateSet('install', 'uninstall', 'status')][string]$Action,
    [string]$Python = '',
    [string]$TaskName = 'dac-console'
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot

switch ($Action) {
    'install' {
        if (-not $Python) {
            $venv = Join-Path $repo '.venv\Scripts\pythonw.exe'
            $Python = if (Test-Path $venv) { $venv } else { (Get-Command pythonw.exe -ErrorAction Stop).Source }
        }
        if (-not (Test-Path $Python)) { throw "Python not found: $Python" }
        $user = "$env:USERDOMAIN\$env:USERNAME"
        $act = New-ScheduledTaskAction -Execute $Python -Argument '-m console' -WorkingDirectory $repo
        $trg = New-ScheduledTaskTrigger -AtLogOn -User $user
        $set = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -StartWhenAvailable -MultipleInstances IgnoreNew -Hidden
        $pri = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $trg -Settings $set -Principal $pri -Force | Out-Null
        Write-Host "Installed '$TaskName': runs '$Python -m console' in $repo at log-on."
        Write-Host "Start it now with: Start-ScheduledTask -TaskName $TaskName"
        Write-Host "Reach it on this PC at http://127.0.0.1:8790/ (phone: through tailscale serve, see docs/console.md)."
    }
    'uninstall' {
        if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
            Write-Host "Removed '$TaskName'."
        } else {
            Write-Host "No task named '$TaskName'."
        }
    }
    'status' {
        $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($t) { $i = $t | Get-ScheduledTaskInfo; Write-Host "Task: $($t.State), last run $($i.LastRunTime), last result $($i.LastTaskResult)" }
        else { Write-Host "Task '$TaskName' is not installed." }
        try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 http://127.0.0.1:8790/; Write-Host "Console answers: HTTP $($r.StatusCode)" }
        catch { Write-Host 'Console is not answering on 127.0.0.1:8790.' }
    }
}
