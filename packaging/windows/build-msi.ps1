<#
.SYNOPSIS
  Builds Spark Swapper's Windows installer: dist\SparkSwapper-<version>-win-x64.msi.

.DESCRIPTION
  1. Downloads python.org's embeddable Python (x64) once into build\cache and checks it against the SHA-256 below.
  2. Stages it with pythonw.exe renamed SparkSwapper.exe, plus the app (swapper\, without __pycache__).
  3. Draws the icon with that Python (make-icon.py).
  4. Builds SparkSwapper.wxs with WiX v5, the version pinned in .config\dotnet-tools.json (dotnet tool restore
     fetches it from nuget.org; the .NET SDK 6 or newer is all it needs).
  Writes the MSI and its SHA-256 (<msi>.sha256) to -Out.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File packaging\windows\build-msi.ps1
#>
[CmdletBinding()]
param(
  # The version to stamp; swapper\VERSION when not given.
  [string]$Version,
  # Where the MSI goes.
  [string]$Out
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is far slower with its progress bar

$PythonVersion = '3.15.2'
$PythonSha256 = 'd012f3aa29cf07436dae8aea1fec0fd195c2612a0b059b1f915ae0afb9ad1f62'
$PythonUrl = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip"
$WixUtil = 'WixToolset.Util.wixext/5.0.2'

$here = $PSScriptRoot
$repo = (Resolve-Path (Join-Path $here '..\..')).Path
if (-not $Version) { $Version = (Get-Content (Join-Path $repo 'swapper\VERSION') -Raw).Trim() }
if ($Version -notmatch '^\d+\.\d+\.\d+$') { throw "The version must be X.Y.Z, got '$Version'." }
if (-not $Out) { $Out = Join-Path $repo 'dist' }
New-Item -ItemType Directory -Force -Path $Out | Out-Null
$Out = (Resolve-Path $Out).Path   # absolute: the WiX steps run from this script's folder

$build = Join-Path $repo 'build\windows'
$cache = Join-Path $repo 'build\cache'
$stage = Join-Path $build 'stage'
if (Test-Path $build) { Remove-Item -Recurse -Force $build }
New-Item -ItemType Directory -Force -Path $stage, $cache | Out-Null

function Get-Sha256([string]$Path) { (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant() }

# 1. Python
$zip = Join-Path $cache (Split-Path $PythonUrl -Leaf)
if (-not (Test-Path $zip) -or (Get-Sha256 $zip) -ne $PythonSha256) {
  Write-Host "Downloading $PythonUrl"
  Invoke-WebRequest -Uri $PythonUrl -OutFile "$zip.part" -UseBasicParsing
  Move-Item -Force "$zip.part" $zip
}
$got = Get-Sha256 $zip
if ($got -ne $PythonSha256) {
  Remove-Item -Force $zip
  throw "python-$PythonVersion-embed-amd64.zip has SHA-256 $got, not $PythonSha256. Not using it."
}
Expand-Archive -LiteralPath $zip -DestinationPath $stage

# 2. The app, run by pythonw.exe under Spark Swapper's name
Move-Item (Join-Path $stage 'pythonw.exe') (Join-Path $stage 'SparkSwapper.exe')
Copy-Item -Recurse (Join-Path $repo 'swapper') (Join-Path $stage 'swapper')
Get-ChildItem -Recurse -Directory -Force (Join-Path $stage 'swapper') -Filter '__pycache__' | Remove-Item -Recurse -Force
Get-ChildItem -Recurse -File -Force (Join-Path $stage 'swapper') -Include '*.pyc', '*.pyo' | Remove-Item -Force
Copy-Item (Join-Path $repo 'LICENSE') (Join-Path $stage 'LICENSE-SparkSwapper.txt')
$staged = (Get-Content (Join-Path $stage 'swapper\VERSION') -Raw).Trim()
if ($staged -ne $Version) { Write-Warning "swapper\VERSION says $staged; the MSI is stamped $Version." }

# The staged Python (its console python.exe, which isn't shipped) must compile every module of the app and load
# what the Windows edition imports. Nothing is written into the stage: compile() only parses.
$python = Join-Path $stage 'python.exe'
$checkPy = Join-Path $build 'check.py'
Set-Content -LiteralPath $checkPy -Encoding ascii -Value @'
import pathlib, sys
bad = []
for f in sorted(pathlib.Path(sys.argv[1]).rglob("*.py")):
    try:
        compile(f.read_bytes(), str(f), "exec", dont_inherit=True)
    except SyntaxError as e:
        bad.append(f"{f}: {e}")
import ssl, sqlite3, ctypes, zipfile, http.server, urllib.request, webbrowser, winreg  # noqa: E401,F401
ssl.create_default_context()
print(f"Python {sys.version.split()[0]}: the app compiles, ssl/ctypes/sqlite3/winreg load")
sys.exit("\n".join(bad) or 0)
'@
& $python -B -I $checkPy (Join-Path $stage 'swapper')
if ($LASTEXITCODE -ne 0) { throw "The staged Python failed its check (exit $LASTEXITCODE)." }

# 3. The icon
$icon = Join-Path $build 'SparkSwapper.ico'
& $python -B -I (Join-Path $here 'make-icon.py') $icon
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $icon)) { throw 'make-icon.py failed.' }
Remove-Item -Force $python   # the package starts the app with SparkSwapper.exe only

# 4. WiX
$msi = Join-Path $Out "SparkSwapper-$Version-win-x64.msi"
Push-Location $here
try {
  # WiX 5's tool targets .NET 6; let it run on whichever newer runtime the SDK brought.
  $env:DOTNET_ROLL_FORWARD = 'Major'
  dotnet tool restore
  if ($LASTEXITCODE -ne 0) { throw 'dotnet tool restore failed.' }
  dotnet wix extension add $WixUtil
  if ($LASTEXITCODE -ne 0) { throw "wix extension add $WixUtil failed." }
  $pdb = Join-Path $build 'SparkSwapper.wixpdb'
  dotnet wix build SparkSwapper.wxs -arch x64 -ext $WixUtil `
    -d "Version=$Version" -d "Icon=$icon" -bindpath "stage=$stage" `
    -intermediatefolder (Join-Path $build 'obj') -pdb $pdb -o $msi
  if ($LASTEXITCODE -ne 0) { throw "wix build failed (exit $LASTEXITCODE)." }
  # Windows Installer's own checks (ICEs). Per-user files under %LOCALAPPDATA% are the point of this package, so
  # the ones written for per-machine packages and roaming profiles (38, 64, 91) don't apply.
  dotnet wix msi validate -pdb $pdb -intermediateFolder (Join-Path $build 'ice') `
    -sice ICE38 -sice ICE64 -sice ICE91 $msi
  if ($LASTEXITCODE -ne 0) { throw "The MSI failed validation (exit $LASTEXITCODE)." }
} finally {
  Pop-Location
}

$sha = Get-Sha256 $msi
[IO.File]::WriteAllText("$msi.sha256", "$sha  $(Split-Path $msi -Leaf)`n")
Write-Host "Built $msi"
Write-Host "SHA-256 $sha"
