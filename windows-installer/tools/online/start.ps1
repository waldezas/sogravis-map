$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$data = Join-Path $root 'user_data'
$runtime = Join-Path $root 'user_data\runtime'
$python = Join-Path $runtime 'venv\Scripts\python.exe'
$setup = Join-Path $PSScriptRoot 'setup_runtime.py'
$essentia = Join-Path $PSScriptRoot 'setup_essentia.py'
$lock = Join-Path $PSScriptRoot 'requirements.lock'
$modelLock = Join-Path $PSScriptRoot 'model-lock.json'
$uninstallTemplate = Join-Path $PSScriptRoot 'uninstall-launcher.txt'
$uninstall = Join-Path $root 'Uninstall-Sogravis.bat'
$uv = Join-Path $runtime 'uv\uv.exe'
$uvHash = '4c4d49d8738847d9b71ba319e49a5688c93eac0fe6204b1df24e98528dddf39a'

function Run-Checked {
    param([string]$File, [string[]]$Arguments)
    & $File @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$File failed (exit $LASTEXITCODE)." }
}

$setupGuard = $null
$started = [Diagnostics.Stopwatch]::StartNew()
$installing = $false
$stage = 'Checking prerequisites'
try {
    if (-not [Environment]::Is64BitOperatingSystem -or $env:PROCESSOR_ARCHITECTURE -notmatch 'AMD64') {
        throw 'Sogravis setup requires 64-bit Windows on x64.'
    }
    foreach ($f in @($setup, $lock, $modelLock, $essentia, $uninstallTemplate,
                     (Join-Path $PSScriptRoot 'setup_essentia.sh'),
                     (Join-Path $PSScriptRoot 'essentia-lock.json'),
                     (Join-Path $PSScriptRoot 'smoke_essentia.py'),
                     (Join-Path $PSScriptRoot 'uninstall.ps1'),
                     (Join-Path $PSScriptRoot 'uninstall_runtime.py'),
                     (Join-Path $PSScriptRoot 'uninstall_plan.py'),
                     (Join-Path $PSScriptRoot 'installed-files.json'))) {
        $entry = Get-Item -LiteralPath $f -Force
        if ($entry.PSIsContainer -or ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Not a regular setup file: $f"
        }
    }
    $wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'
    if (Test-Path -LiteralPath $wsl -PathType Leaf) { & $wsl --status *> $null }
    if (-not (Test-Path -LiteralPath $wsl -PathType Leaf) -or $LASTEXITCODE -ne 0) {
        throw 'WSL 2 is not ready. In an administrator terminal run: wsl --install --no-distribution. Restart if prompted, then rerun this setup from your normal account.'
    }
    foreach ($path in @('.', 'app', 'app\setup', 'Uninstall-Sogravis.bat', 'user_data',
                        'user_data\setup.lock', 'user_data\runtime', 'user_data\runtime\venv',
                        'user_data\runtime\python', 'user_data\runtime\uv',
                        'user_data\runtime\models', 'user_data\runtime\models\clap',
                        'user_data\runtime\ffmpeg', 'user_data\runtime\temp',
                        'user_data\runtime\uv-cache')) {
        $entry = Get-Item -LiteralPath (Join-Path $root $path) -Force -ErrorAction SilentlyContinue
        if ($entry -and ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "A setup folder or file is redirected: $path. Extract a fresh copy to a local folder."
        }
    }
    New-Item -ItemType Directory -Force $runtime | Out-Null
    try {
        $setupGuard = [IO.File]::Open((Join-Path $data 'setup.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    } catch {
        throw 'This folder is already in use or is not writable. Close the other Sogravis window or use a writable local folder.'
    }
    # Ignore inherited Python and package-manager configuration.
    Get-ChildItem Env: | Where-Object { $_.Name -match '^(PYTHON|PIP_|UV_|VIRTUAL_ENV|CONDA|HF_|HUGGINGFACE_|TRANSFORMERS_|CLAP_|SOGRAVIS_)' -or $_.Name -in @('MUSIC_DIR', 'EXTRA_MUSIC_DIRS', 'EXPLORER_API') } |
        ForEach-Object { Remove-Item "Env:$($_.Name)" }
    $env:TEMP = Join-Path $runtime 'temp'
    $env:TMP = $env:TEMP
    $env:XDG_CACHE_HOME = Join-Path $runtime 'xdg-cache'
    $env:NUMBA_CACHE_DIR = Join-Path $runtime 'numba-cache'
    foreach ($dir in @($env:TEMP, $env:XDG_CACHE_HOME, $env:NUMBA_CACHE_DIR)) {
        New-Item -ItemType Directory -Force $dir | Out-Null
    }
    $env:PYTHONNOUSERSITE = '1'
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:UV_NO_CONFIG = '1'
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $runtime 'python'
    $env:UV_CACHE_DIR = Join-Path $runtime 'uv-cache'
    $env:UV_PYTHON_PREFERENCE = 'only-managed'
    $env:HF_HOME = Join-Path $runtime 'hf-cache'
    $env:TORCH_HOME = Join-Path $runtime 'torch-cache'
    $env:PATH = "$(Join-Path $runtime 'ffmpeg');$env:PATH"
    $env:SOGRAVIS_ONLINE_FULL = '1'
    $env:HF_HUB_OFFLINE = '1'
    $env:TRANSFORMERS_OFFLINE = '1'
    $env:HF_HUB_DISABLE_TELEMETRY = '1'
    Set-Location -LiteralPath $root
    Write-Host "`nSogravis local setup"
    Write-Host "Item                         Status"
    Write-Host "---------------------------- -----------------------------"
    Write-Host ("Local Python environment     " + $(if (Test-Path $python) { 'present; checking' } else { 'needed' }))
    Write-Host ("Pinned model and FFmpeg      " + $(if (Test-Path (Join-Path $runtime 'ready.json')) { 'present; checking' } else { 'needed' }))
    $ready = $false
    if (Test-Path -LiteralPath $python) {
        & $python -I $setup --check
        $ready = ($LASTEXITCODE -eq 0)
    }
    $essentiaReceipt = Join-Path $runtime 'essentia\wsl.json'
    $essentiaReady = $false
    if (Test-Path -LiteralPath $essentiaReceipt -PathType Leaf) {
        $essentiaReady = ((Get-Content -LiteralPath $essentiaReceipt -Raw | ConvertFrom-Json).phase -eq 'ready')
    }
    if (-not $ready -or -not $essentiaReady) {
        Write-Host "`nFirst setup or repair downloads missing Windows runtime, CLAP and FFmpeg files."
        Write-Host 'Full setup also provisions a dedicated WSL 2 Essentia environment.'
        Write-Host 'Estimated: 1.5-2 GB to download, 4-6 GB installed (about 4.6 GB in testing).'
        Write-Host 'Have at least 8 GB free for setup.'
        Write-Host 'Maps and caches need extra space and grow with your library.'
        if ((Read-Host 'Download and install now? [y/N]') -notin @('y', 'yes')) {
            Write-Host 'Setup cancelled; no downloads started.'
            exit 1
        }
        $installing = $true
    }
    if (-not $ready) {
        $stage = 'Downloading verified Python bootstrap'
        Write-Host "[Setup] $stage"
        New-Item -ItemType Directory -Force (Split-Path $uv) | Out-Null
        $zip = Join-Path $runtime 'uv-download.zip'
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/astral-sh/uv/releases/download/0.12.5/uv-x86_64-pc-windows-msvc.zip' -OutFile $zip
        if ((Get-FileHash -Algorithm SHA256 -LiteralPath $zip).Hash.ToLowerInvariant() -ne $uvHash) {
            Remove-Item -Force $zip
            throw 'uv download SHA-256 mismatch.'
        }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $archive = [IO.Compression.ZipFile]::OpenRead($zip)
        try {
            $entry = @($archive.Entries | Where-Object { $_.FullName -match '(^|/)uv\.exe$' })
            if ($entry.Count -ne 1) { throw 'Unexpected uv archive layout.' }
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entry[0], $uv, $true)
        } finally { $archive.Dispose(); Remove-Item -Force $zip }
        $stage = 'Preparing local Python and virtual environment'
        Write-Host "[Setup] $stage"
        Run-Checked $uv @('python', 'install', '3.13.15', '--no-bin', '--no-registry')
        if (-not (Test-Path -LiteralPath $python)) {
            Run-Checked $uv @('venv', '--python', '3.13.15', (Join-Path $runtime 'venv'))
        }
        Run-Checked $python @('-I', '-c', 'import sys; assert sys.version_info[:3] == (3, 13, 15) and sys.prefix != sys.base_prefix')
        $stage = 'Installing locked Windows Python packages'
        Write-Host "[Setup] $stage"
        Run-Checked $uv @('pip', 'sync', '--require-hashes', '--only-binary', ':all:', '--python', $python, $lock)
        $stage = 'Downloading and checking CLAP and FFmpeg'
        Write-Host "[Setup] $stage"
        Run-Checked $python @('-I', $setup, '--install')
        Run-Checked $python @('-I', $setup, '--check')
    }
    $stage = 'Checking the dedicated WSL Essentia runtime'
    Write-Host "[Setup] $stage"
    Run-Checked $python @('-I', $essentia)
    $stage = 'Creating the uninstaller'
    if (-not (Test-Path -LiteralPath $uninstall)) {
        $pending = "$uninstall.$([Guid]::NewGuid().ToString('N')).part"
        try {
            [IO.File]::Copy($uninstallTemplate, $pending, $false)
            [IO.File]::Move($pending, $uninstall)
        } finally {
            if (Test-Path -LiteralPath $pending -PathType Leaf) { [IO.File]::Delete($pending) }
        }
    }
    if ($installing) { Write-Host ("Total setup time: " + $started.Elapsed.ToString('hh\:mm\:ss')) }
    Write-Host ''
    Write-Host 'Setup complete. Starting Sogravis...' -ForegroundColor Green
    Write-Host ''
    Write-Host 'Keep this window open while using Sogravis. You can close it when you are done.' -ForegroundColor Cyan
    Write-Host ''
    Write-Host 'Closing it stops the local server, not the installation. Run Start-Sogravis.bat to reopen.' -ForegroundColor Yellow
    Write-Host ''
    $stage = 'Launching Sogravis'
    Run-Checked $python @('-m', 'app.backend.launcher')
} catch {
    Write-Host "`n$($stage) failed: $($_.Exception.Message)" -ForegroundColor Red
    if ($installing) { Write-Host ("Elapsed setup time: " + $started.Elapsed.ToString('hh\:mm\:ss')) }
    Write-Host 'Check your connection and free disk space, then run Start-Sogravis.bat again.'
    exit 1
} finally {
    if ($setupGuard) { $setupGuard.Dispose() }
}
