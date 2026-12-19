<#
.SYNOPSIS
  Builds the Novel Review desktop app (frozen Python server + Tauri shell).
.DESCRIPTION
  Default: release build with an NSIS installer under desktop\src-tauri\target\release\bundle\nsis\.
  -Debug      fast debug build of the exe only (no installer).
  -SkipServer reuse the existing desktop\dist\novel-review-server.exe instead of re-running PyInstaller.
#>
param(
    [switch]$Debug,
    [switch]$SkipServer
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
$frozen = Join-Path $repo 'desktop\dist\novel-review-server.exe'
$tauriDir = Join-Path $repo 'desktop\src-tauri'
$sidecar = Join-Path $tauriDir 'binaries\novel-review-server-x86_64-pc-windows-msvc.exe'

# --- Prerequisites (all checked before anything is built) ---
if (-not (Test-Path $python)) {
    Write-Error "Missing $python. Create the venv and run: pip install -e `".[desktop]`""
}
if (-not $SkipServer) {
    $ErrorActionPreference = 'Continue'   # native stderr must not abort before our message
    & $python -c "import PyInstaller" 2>$null
    $ErrorActionPreference = 'Stop'
    if ($LASTEXITCODE -ne 0) {
        Write-Error "PyInstaller is not installed in the venv. Run: .venv\Scripts\python.exe -m pip install -e `".[desktop]`""
    }
}
if (-not (Get-Command cargo -ErrorAction SilentlyContinue)) {
    Write-Error "cargo not found. Install Rust (MSVC toolchain) from https://rustup.rs"
}
$ErrorActionPreference = 'Continue'
cargo tauri --version 2>$null | Out-Null
$ErrorActionPreference = 'Stop'
if ($LASTEXITCODE -ne 0) {
    Write-Error "The Tauri CLI is not installed. Run: cargo install tauri-cli --version `"^2`" --locked"
}
if ($SkipServer -and -not (Test-Path $frozen)) {
    Write-Error "-SkipServer given but $frozen does not exist. Run without -SkipServer first."
}

# PyInstaller and cargo write progress to stderr. Under Windows PowerShell 5.1 with redirected
# output, 'Stop' turns those lines into terminating errors; the $LASTEXITCODE checks catch failures.
# --- Frozen server ---
if (-not $SkipServer) {
    Push-Location $repo
    $ErrorActionPreference = 'Continue'
    try {
        & $python -m PyInstaller desktop/server.spec --noconfirm --distpath desktop/dist --workpath desktop/build
        if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed (exit $LASTEXITCODE)" }
    } finally { $ErrorActionPreference = 'Stop'; Pop-Location }
}
New-Item -ItemType Directory -Force (Split-Path $sidecar) | Out-Null
Copy-Item $frozen $sidecar -Force

# --- Tauri shell ---
Push-Location $tauriDir
$ErrorActionPreference = 'Continue'
try {
    if ($Debug) {
        cargo tauri build --debug --no-bundle
    } else {
        cargo tauri build
    }
    if ($LASTEXITCODE -ne 0) { throw "cargo tauri build failed (exit $LASTEXITCODE)" }
} finally { $ErrorActionPreference = 'Stop'; Pop-Location }

# --- Result ---
$outputs = @()
if ($Debug) {
    $outputs += Get-ChildItem (Join-Path $tauriDir 'target\debug') -Filter '*.exe' -File |
        Where-Object { $_.Name -notlike 'build-script*' }
} else {
    $outputs += Get-ChildItem (Join-Path $tauriDir 'target\release\bundle\nsis') -Filter '*.exe' -File
}
foreach ($f in $outputs) {
    '{0}  ({1:N1} MB)' -f $f.FullName, ($f.Length / 1MB)
}
