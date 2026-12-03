# Lyricue Web on Windows (for testing; production runs on the Pi under gunicorn).
#
#   .\windows\run.ps1 -Demo -Offline         # demo tracks, no network, no Spotify account
#   .\windows\run.ps1 -Demo                  # + 2 real songs looked up live on LRCLIB
#   .\windows\run.ps1                        # real Spotify: open http://127.0.0.1:5000/setup
#   .\windows\run.ps1 -Prefix /lyricue       # served at http://127.0.0.1:5000/lyricue/
#   .\windows\run.ps1 -Lan                   # listen on all interfaces (firewall prompt)
#   .\windows\run.ps1 -Test                  # run the pytest suite
#   .\windows\run.ps1 -ForgetAll             # rotate the server key (signs out every browser)
#
# Needs Python 3.11+ (python.org installer or `winget install Python.Python.3.12`).
param(
  [switch]$Demo,
  [switch]$Offline,
  [switch]$Test,
  [switch]$Lan,
  [switch]$ForgetAll,
  [int]$Port = 5000,
  [string]$Prefix = "",
  [string]$DataDir = "$env:LOCALAPPDATA\LyricueWeb"
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

# ---- find Python 3.11+ ------------------------------------------------------
function Find-Python {
  $candidates = @(
    [pscustomobject]@{ Exe = "py";      Pre = @("-3") },
    [pscustomobject]@{ Exe = "python";  Pre = @() },
    [pscustomobject]@{ Exe = "python3"; Pre = @() }
  )
  foreach ($c in $candidates) {
    if (-not (Get-Command $c.Exe -ErrorAction SilentlyContinue)) { continue }
    $pre = $c.Pre
    try { $v = & $c.Exe @pre -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null } catch { continue }
    if ($LASTEXITCODE -ne 0 -or -not $v) { continue }   # e.g. the Microsoft Store "python" stub
    $parts = "$v".Trim().Split(".")
    if ([int]$parts[0] -gt 3 -or ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 11)) { return $c }
  }
  throw "Python 3.11 or newer not found. Install it from python.org (tick 'Add to PATH') or: winget install Python.Python.3.12"
}

# ---- venv ---------------------------------------------------------------------
$Venv = Join-Path $Root ".venv-win"
$Py = Join-Path $Venv "Scripts\python.exe"
if (-not (Test-Path $Py)) {
  $sys = Find-Python
  $pre = $sys.Pre
  Write-Host "==> Creating venv in $Venv (using $($sys.Exe))"
  & $sys.Exe @pre -m venv $Venv
  if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
}
$stamp = Join-Path $Venv ".req-stamp"
$reqHash = (Get-FileHash (Join-Path $Root "requirements.txt")).Hash + (Get-FileHash (Join-Path $Root "requirements-dev.txt")).Hash
if (-not (Test-Path $stamp) -or (Get-Content $stamp -Raw).Trim() -ne $reqHash) {
  Write-Host "==> Installing requirements"
  & $Py -m pip install --disable-pip-version-check -q -r (Join-Path $Root "requirements-dev.txt")
  if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
  Set-Content -Path $stamp -Value $reqHash
}

$env:PYTHONIOENCODING = "utf-8"
Remove-Item Env:LYRICUE_CONFIG -ErrorAction SilentlyContinue

if ($Test) {
  & $Py -m pytest -q
  exit $LASTEXITCODE
}
if ($ForgetAll) {
  & $Py -m app forget-all --data-dir $DataDir
  exit $LASTEXITCODE
}

# ---- serve --------------------------------------------------------------------
$BindHost = if ($Lan) { "0.0.0.0" } else { "127.0.0.1" }
$env:LYRICUE_URL_PREFIX = $Prefix
$appArgs = @("-m", "app", "serve", "--host", $BindHost, "--port", "$Port", "--data-dir", $DataDir)
if ($Offline) { $appArgs += "--offline" } elseif ($Demo) { $appArgs += "--demo" }

$p = if ($Prefix) { "/" + $Prefix.Trim("/") } else { "" }
Write-Host ""
Write-Host "Lyricue Web  ->  http://127.0.0.1:$Port$p/        (setup: http://127.0.0.1:$Port$p/setup)"
Write-Host "Data (server key + lyrics cache): $DataDir"
if (-not $Demo -and -not $Offline) {
  Write-Host "Spotify redirect URI to register: http://127.0.0.1:$Port/callback   (sign-in is automatic in a browser on this PC)"
}
Write-Host "Ctrl+C to stop."
Write-Host ""
& $Py @appArgs
exit $LASTEXITCODE
