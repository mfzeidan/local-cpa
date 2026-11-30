# Build reproducible Windows LocalCPA.exe bundle using PyInstaller.
# Requires a build-only venv with PyInstaller installed (never added to runtime deps).
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $RootDir

$PythonBin = if ($env:PYTHON_BIN) { $env:PYTHON_BIN } else { "python" }
& $PythonBin -m PyInstaller --clean --noconfirm packaging/local_cpa.spec

$ExePath = Join-Path $RootDir "dist\LocalCPA\LocalCPA.exe"
Write-Host "Built $ExePath"

# Smoke-test loopback startup without opening a browser
& $ExePath --check-only

if ($env:WINDOWS_SIGN_CERT) {
    signtool sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 `
        /f $env:WINDOWS_SIGN_CERT /p $env:WINDOWS_SIGN_PASSWORD $ExePath
}

Get-FileHash -Algorithm SHA256 $ExePath
