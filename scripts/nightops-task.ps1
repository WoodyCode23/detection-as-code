<#
.SYNOPSIS
  Install, remove or check the Windows scheduled task that keeps `python -m nightops serve` running.

.DESCRIPTION
  install    runs the controller at log-on for the current user, hidden, restarting it if it fails.
             Uses the current user's own context (no administrator rights needed).
  uninstall  removes the task.
  status     shows the task and the controller's status.json.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\nightops-task.ps1 install
  powershell -ExecutionPolicy Bypass -File scripts\nightops-task.ps1 install -Python C:\path\to\python.exe
#>
param(
    [Parameter(Mandatory = $true, Position = 0)][ValidateSet('install', 'uninstall', 'status')][string]$Action,
    [string]$Python = '',
    [string]$TaskName = 'nightops-overnight-controller'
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
        $act = New-ScheduledTaskAction -Execute $Python -Argument '-m nightops serve' -WorkingDirectory $repo
        $trg = New-ScheduledTaskTrigger -AtLogOn -User $user
        $set = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -StartWhenAvailable -MultipleInstances IgnoreNew -Hidden
        $pri = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $trg -Settings $set -Principal $pri -Force | Out-Null
        Write-Host "Installed '$TaskName': runs '$Python -m nightops serve' in $repo at log-on."
        Write-Host "Start it now with: Start-ScheduledTask -TaskName $TaskName"
        Write-Host "Its log: $repo\nightops-out\serve.log"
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
        $s = Join-Path $repo 'nightops-out\status.json'
        if (Test-Path $s) { Get-Content $s -Raw } else { Write-Host 'No status.json yet.' }
    }
}
