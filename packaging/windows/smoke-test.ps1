<#
.SYNOPSIS
  Installs Spark Swapper's MSI on this PC, starts it, updates it the way the app does, then uninstalls it: the check
  CI runs on a Windows runner. Run it from the repository's root (it reads swapper\updater.py for the update script).

.PARAMETER Msi
  The MSI under test.
.PARAMETER Old
  An older MSI (a lower version). With it the test installs that one first and then updates to -Msi through the
  in-app updater's PowerShell script; without it, it installs -Msi straight away.

.EXAMPLE
  packaging\windows\smoke-test.ps1 -Old build\old\SparkSwapper-0.0.1-win-x64.msi -Msi dist\SparkSwapper-2.8.0-win-x64.msi
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory = $true)][string]$Msi,
  [string]$Old
)

$ErrorActionPreference = 'Stop'
$inst = Join-Path $env:LOCALAPPDATA 'Programs\Spark Swapper'
$data = Join-Path $env:LOCALAPPDATA 'Spark Swapper'
$lnk = Join-Path ([Environment]::GetFolderPath('Programs')) 'Spark Swapper.lnk'
$logs = Join-Path ([IO.Path]::GetTempPath()) 'spark-swapper-smoke'
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$Msi = (Resolve-Path $Msi).Path
if ($Old) { $Old = (Resolve-Path $Old).Path }

function Invoke-Msi([string[]]$MsiArgs, [string]$Log) {
  $p = Start-Process msiexec.exe -ArgumentList ($MsiArgs + @('/qn', '/norestart', '/l*v', "`"$Log`"")) -Wait -PassThru
  if ($p.ExitCode -ne 0) {
    Get-Content $Log -Tail 60 | Write-Host
    throw "msiexec $($MsiArgs[0]) ended with code $($p.ExitCode)"
  }
}

function Wait-Page {
  for ($i = 0; $i -lt 45; $i++) {
    Start-Sleep -Seconds 2
    try { return Invoke-RestMethod -TimeoutSec 3 -Uri 'http://127.0.0.1:8999/api/session' } catch { }
  }
  Get-Content (Join-Path $data 'state\logs\spark-swapper.log') -Tail 60 -ErrorAction SilentlyContinue | Write-Host
  throw "Spark Swapper's page didn't answer on http://127.0.0.1:8999"
}

# 1. Install (quietly: SPARKSWAPPER_UPDATE=1 keeps it from opening a browser) and start it like the Startup shortcut.
$first = if ($Old) { $Old } else { $Msi }
Invoke-Msi @('/i', "`"$first`"", 'SPARKSWAPPER_UPDATE=1') (Join-Path $logs 'install.log')
foreach ($f in 'SparkSwapper.exe', 'python3*.dll', 'python3*._pth', 'swapper\app.py', 'swapper\catalog.json', 'swapper\web\app.js') {
  if (-not (Test-Path (Join-Path $inst $f))) { throw "$f wasn't installed into $inst" }
}
if (Test-Path (Join-Path $inst 'python.exe')) { throw 'python.exe was installed; only SparkSwapper.exe should be' }
if (-not (Test-Path $lnk)) { throw "no Start menu shortcut at $lnk" }
Start-Process -FilePath (Join-Path $inst 'SparkSwapper.exe') -WorkingDirectory $inst `
  -ArgumentList @('-B', '-X', 'utf8', "`"$inst\swapper\app.py`"")
$s = Wait-Page
if ($s.edition -ne 'windows') { throw "expected the Windows edition, got $($s | ConvertTo-Json -Compress)" }
Write-Host "Installed $(Split-Path $first -Leaf): Spark Swapper $($s.version), $($s.edition) edition, $($s.platform_label)"

# 2. Update to -Msi the way the app does (updater.py's WIN_UPDATE_PS1): stop the app, msiexec /qn, start it again.
if ($Old) {
  $script = Join-Path $logs 'update.ps1'
  python -c "import sys; sys.path.insert(0, 'swapper'); import updater; open(sys.argv[1], 'w', encoding='utf-8-sig').write(updater.WIN_UPDATE_PS1)" $script
  if ($LASTEXITCODE -ne 0) { throw "couldn't write updater.py's update script" }
  $result = Join-Path $data 'state\update-result.json'
  Remove-Item -Force $result -ErrorAction SilentlyContinue
  $appPid = (Get-Process SparkSwapper | Select-Object -First 1).Id
  Start-Process -FilePath powershell.exe -WindowStyle Hidden -ArgumentList @(
    '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', "`"$script`"",
    '-Msi', "`"$Msi`"", '-Exe', "`"$inst\SparkSwapper.exe`"", '-App', "`"$inst\swapper\app.py`"",
    '-Result', "`"$result`"", '-MsiLog', "`"$logs\update-msi.log`"", '-AppPid', "$appPid", '-Port', '8999',
    '-From', 'old', '-To', 'new')
  $deadline = (Get-Date).AddMinutes(4)
  while (-not (Test-Path $result) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 3 }
  if (-not (Test-Path $result)) { throw "the update script wrote no result in 4 minutes" }
  $r = Get-Content $result -Raw | ConvertFrom-Json
  if ($r.state -ne 'ok') {
    Get-Content "$logs\update-msi.log" -Tail 60 -ErrorAction SilentlyContinue | Write-Host
    throw "the update failed: $($r.message)"
  }
  $s = Wait-Page
  if ((Get-Process SparkSwapper | Select-Object -First 1).Id -eq $appPid) { throw 'the old app is still the one running' }
  Write-Host "Updated to $(Split-Path $Msi -Leaf): Spark Swapper $($s.version) is answering"
}

# 3. Uninstall: the app stops, the program folder and shortcuts go, the data folder stays.
Invoke-Msi @('/x', "`"$Msi`"") (Join-Path $logs 'uninstall.log')
Start-Sleep -Seconds 2
if (Get-Process SparkSwapper -ErrorAction SilentlyContinue) { throw 'Spark Swapper is still running after the uninstall' }
if (Test-Path $inst) { throw "the uninstall left $inst" }
if (Test-Path $lnk) { throw 'the uninstall left the Start menu shortcut' }
if (-not (Test-Path (Join-Path $data 'config'))) { throw "the uninstall removed the data folder $data" }
Write-Host 'Install, start, update and uninstall: all fine.'
