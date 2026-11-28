<#
.SYNOPSIS
  Read-only inventory of installed software and the OS build, as JSON.

.DESCRIPTION
  Reads the Uninstall registry keys (64-bit, 32-bit WOW6432Node, and the current
  user's hive) and the OS version. It changes nothing on the machine and makes no
  network calls. Output schema: intel-inventory/1, consumed by `python -m intel map`.

  Output goes to stdout, or to -OutFile. Keep the result under intel/stack/inventory/
  (git-ignored): a software list is a map of your attack surface.

.EXAMPLE
  powershell -NoProfile -File windows_inventory.ps1 -OutFile ..\stack\inventory\lab-win11.json
#>
[CmdletBinding()]
param([string]$OutFile)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$keys = @(
  'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
  'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*',
  'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*'
)

$seen = @{}
$software = foreach ($k in $keys) {
  Get-ItemProperty -Path $k -ErrorAction SilentlyContinue |
    Where-Object { $_.PSObject.Properties['DisplayName'] -and $_.DisplayName -and -not ($_.PSObject.Properties['SystemComponent'] -and $_.SystemComponent -eq 1) } |
    ForEach-Object {
      $version = if ($_.PSObject.Properties['DisplayVersion']) { [string]$_.DisplayVersion } else { '' }
      $publisher = if ($_.PSObject.Properties['Publisher']) { [string]$_.Publisher } else { '' }
      $id = "$($_.DisplayName)|$version"
      if (-not $seen.ContainsKey($id)) {
        $seen[$id] = $true
        [ordered]@{ name = [string]$_.DisplayName; version = $version; publisher = $publisher }
      }
    }
}

$cv = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
$ubr = if ($cv.PSObject.Properties['UBR']) { [string]$cv.UBR } else { '' }
$inv = [ordered]@{
  schema    = 'intel-inventory/1'
  collector = 'windows_inventory.ps1'
  collected = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
  host      = $env:COMPUTERNAME.ToLower()
  os        = [ordered]@{
    family  = 'windows'
    name    = [string]$cv.ProductName
    version = "$($cv.CurrentMajorVersionNumber).$($cv.CurrentMinorVersionNumber).$($cv.CurrentBuildNumber)"
    build   = "$($cv.CurrentBuildNumber).$ubr"
  }
  software  = @($software | Sort-Object { $_.name })
}

$json = $inv | ConvertTo-Json -Depth 5
if ($OutFile) {
  # UTF-8 without BOM: Windows PowerShell 5.1 adds a BOM with Out-File/Set-Content.
  [IO.File]::WriteAllText($OutFile, $json, (New-Object Text.UTF8Encoding($false)))
  Write-Host "wrote $OutFile ($($inv.software.Count) packages)"
} else {
  $json
}
