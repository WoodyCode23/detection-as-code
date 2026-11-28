<#
.SYNOPSIS
  Install, remove or check a Windows scheduled task that keeps one sandbox worker running all the time.

.DESCRIPTION
  install    runs `python -m sandbox worker --name <Worker> --follow` at log-on for the current user, hidden,
             restarting it if it stops. Worker names come from sandbox/workers.yaml; a shared-GPU worker keeps
             yielding to other workloads exactly as it does when run by hand.
  uninstall  removes the task.
  status     shows the task and the queue.
  Running the worker as a scheduled task keeps it independent of any interactive or Claude Code session.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\worker-task.ps1 install -Worker laptop
#>
param(
    [Parameter(Mandatory = $true, Position = 0)][ValidateSet('install', 'uninstall', 'status')][string]$Action,
    [Parameter(Mandatory = $true)][ValidatePattern('^[a-z][a-z0-9_-]{0,31}$')][string]$Worker,
    [string]$Python = '',
    [string]$TaskName = ''
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if (-not $TaskName) { $TaskName = "dac-sandbox-worker-$Worker" }

switch ($Action) {
    'install' {
        if (-not $Python) {
            $venv = Join-Path $repo '.venv\Scripts\pythonw.exe'
            $Python = if (Test-Path $venv) { $venv } else { (Get-Command pythonw.exe -ErrorAction Stop).Source }
        }
        if (-not (Test-Path $Python)) { throw "Python not found: $Python" }
        $user = "$env:USERDOMAIN\$env:USERNAME"
        $act = New-ScheduledTaskAction -Execute $Python -Argument "-m sandbox worker --name $Worker --follow" -WorkingDirectory $repo
        $trg = New-ScheduledTaskTrigger -AtLogOn -User $user
        $set = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -StartWhenAvailable -MultipleInstances IgnoreNew -Hidden
        $pri = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $trg -Settings $set -Principal $pri -Force | Out-Null
        Write-Host "Installed '$TaskName': runs '$Python -m sandbox worker --name $Worker --follow' in $repo at log-on."
        Write-Host "Start it now with: Start-ScheduledTask -TaskName $TaskName"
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
        $py = Join-Path $repo '.venv\Scripts\python.exe'
        & $py -m sandbox status
    }
}
