<#
.SYNOPSIS
Kestrel installer for Windows 11 (x86-64). UNVALIDATED: written without access to PowerShell or a Windows host.

.DESCRIPTION
Creates an isolated .venv with uv and registers an MCP client through `kestrel setup`.
It never pairs a phone, never writes secrets, and never installs Apple drivers or Tesseract for you.

.PARAMETER DryRun     Print what would happen and change nothing.
.PARAMETER Uninstall  Remove the .venv in this checkout. Keeps pairing and data.
.PARAMETER PurgeData  With -Uninstall, also delete Kestrel state and data directories.
.PARAMETER Client     codex, claude, cursor or manual (default manual).
.PARAMETER Approvals  none, client or native (default client).
.PARAMETER InstallUv  Allow `winget install astral-sh.uv` when uv is missing. Off by default.
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$Uninstall,
    [switch]$PurgeData,
    [ValidateSet('codex', 'claude', 'cursor', 'manual')][string]$Client = 'manual',
    [ValidateSet('none', 'client', 'native', 'mac')][string]$Approvals = 'client',
    [switch]$InstallUv
)

$ErrorActionPreference = 'Stop'
Set-Location -Path $PSScriptRoot

function Write-Info([string]$Message) { [Console]::Error.WriteLine($Message) }

function Invoke-Step([string]$Description, [scriptblock]$Action) {
    if ($DryRun) {
        Write-Info "[dry-run] $Description"
    } else {
        & $Action
    }
}

$arch = $env:PROCESSOR_ARCHITECTURE
if ($arch -ne 'AMD64') {
    Write-Info "Architecture $arch is not x86-64. Windows on ARM is untested."
}

$venv = Join-Path $PSScriptRoot '.venv'
$venvPython = Join-Path $venv 'Scripts\python.exe'
$venvKestrel = Join-Path $venv 'Scripts\kestrel.exe'

if ($Uninstall) {
    Invoke-Step "Remove-Item -Recurse -Force $venv" { if (Test-Path $venv) { Remove-Item -Recurse -Force $venv } }
    Write-Info 'Removed .venv. Remove the client entry too:'
    Write-Info '  codex: codex mcp remove kestrel'
    Write-Info '  claude: claude mcp remove --scope user kestrel'
    Write-Info '  cursor: delete the kestrel key under mcpServers in %USERPROFILE%\.cursor\mcp.json'
    if ($PurgeData) {
        $state = if ($env:KESTREL_STATE_DIR) { $env:KESTREL_STATE_DIR } else { Join-Path $env:LOCALAPPDATA 'Kestrel' }
        $data = if ($env:KESTREL_DATA_DIR) { $env:KESTREL_DATA_DIR } else { Join-Path $env:LOCALAPPDATA 'Kestrel' }
        foreach ($dir in @($state, $data) | Select-Object -Unique) {
            Invoke-Step "Remove-Item -Recurse -Force $dir" { if (Test-Path $dir) { Remove-Item -Recurse -Force $dir } }
        }
    } else {
        Write-Info 'State and data kept. Use -PurgeData to delete them.'
    }
    exit 0
}

# uv
$uv = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uv) {
    if ($InstallUv) {
        Invoke-Step 'winget install --id astral-sh.uv -e' { winget install --id astral-sh.uv -e }
        if (-not $DryRun) { $uv = Get-Command uv -ErrorAction SilentlyContinue }
    } else {
        Write-Info 'uv was not found. Install it with: winget install --id astral-sh.uv -e (or rerun with -InstallUv).'
    }
}
if (-not $uv -and -not $DryRun) {
    Write-Info 'uv is required to create the Python 3.12 environment. Install it and rerun.'
    exit 1
}

# Apple Mobile Device Support (usbmux). Detect only, never install.
$apple = Get-Service -Name 'Apple Mobile Device Service' -ErrorAction SilentlyContinue
if (-not $apple) {
    Write-Info 'Apple Mobile Device Service not found. Install the Apple Devices app from the Microsoft Store or iTunes from Apple, then reconnect the phone. Kestrel does not install it for you.'
} elseif ($apple.Status -ne 'Running') {
    Write-Info 'Apple Mobile Device Service is installed but not running. Start it from services.msc.'
}

# Tesseract is optional (OCR). Detect only.
if (-not (Get-Command tesseract -ErrorAction SilentlyContinue)) {
    Write-Info 'Tesseract not found. OCR needs it (or PaddleOCR). Install with: winget install --id UB-Mannheim.TesseractOCR -e'
}
Write-Info 'iOS 17+ tunnels may need an elevated shell. Run kestrel doctor for the current status. Unvalidated.'

Invoke-Step 'uv venv --python 3.12 .venv' { uv venv --python 3.12 --allow-existing $venv; if ($LASTEXITCODE -ne 0) { throw 'uv venv failed' } }
# requirements.lock pins macOS pyobjc packages, so Windows resolves from pyproject.toml.
Invoke-Step 'uv pip install --python .venv .' { uv pip install --python $venvPython .; if ($LASTEXITCODE -ne 0) { throw 'uv pip install failed' } }

if ($DryRun) {
    Write-Info "[dry-run] $venvKestrel setup --client $Client --approvals $Approvals --dry-run"
    exit 0
}
Write-Info "Installed in $venv."
& $venvKestrel setup --client $Client --approvals $Approvals
exit $LASTEXITCODE
