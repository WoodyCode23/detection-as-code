<#
.SYNOPSIS
  Install, remove or check the Windows scheduled task that runs the event watcher every hour.

.DESCRIPTION
  install    runs `pythonw -m watch once` hourly for the current user, hidden, in the repo folder.
             Uses the current user's own context (no administrator rights needed). A pass that is still
             running when the next hour comes round is not started twice.
  uninstall  removes the task.
  status     shows the task, and the watcher's own status (python -m watch status).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\watch-task.ps1 install
  powershell -ExecutionPolicy Bypass -File scripts\watch-task.ps1 install -Python C:\path\to\pythonw.exe -EveryMinutes 30
#>
param(
    [Parameter(Mandatory = $true, Position = 0)][ValidateSet('install', 'uninstall', 'status')][string]$Action,
    [string]$Python = '',
    [ValidateRange(15, 1440)][int]$EveryMinutes = 60,
    [string]$TaskName = 'detection-as-code-event-watcher'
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
        $act = New-ScheduledTaskAction -Execute $Python -Argument '-m watch once' -WorkingDirectory $repo
        $trg = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes) -RepetitionDuration (New-TimeSpan -Days 3650)
        $set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 2) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -StartWhenAvailable -MultipleInstances IgnoreNew -Hidden
        $pri = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $trg -Settings $set -Principal $pri -Force | Out-Null
        Write-Host "Installed '$TaskName': runs '$Python -m watch once' in $repo every $EveryMinutes minutes, starting in 2 minutes."
        Write-Host "Run it now with: Start-ScheduledTask -TaskName $TaskName"
        Write-Host "Events: $repo\watch-out\events.jsonl   State: $repo\watch-out\state.json"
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
        if ($t) { $i = $t | Get-ScheduledTaskInfo; Write-Host "Task: $($t.State), last run $($i.LastRunTime), last result $($i.LastTaskResult), next run $($i.NextRunTime)" }
        else { Write-Host "Task '$TaskName' is not installed." }
        $py = Join-Path $repo '.venv\Scripts\python.exe'
        if (-not (Test-Path $py)) { $py = 'python' }
        Push-Location $repo
        try { & $py -m watch status } finally { Pop-Location }
    }
}
