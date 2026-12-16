param([string]$InstallRoot, [int]$ParentProcessId)
$ErrorActionPreference = 'Stop'
$root = if ($InstallRoot) { [IO.Path]::GetFullPath($InstallRoot) } else {
    [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
}
$setup = Join-Path $root 'app\setup'
$data = Join-Path $root 'user_data'
$runtime = Join-Path $root 'user_data\runtime'
$python = Join-Path $runtime 'venv\Scripts\python.exe'
$lockPath = Join-Path $data 'setup.lock'
$guard = $null

function Assert-NoRedirect([string]$path) {
    $current = [IO.Path]::GetFullPath($path)
    while ($current) {
        $item = Get-Item -LiteralPath $current -Force -ErrorAction Stop
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "Redirected path refused: $($item.FullName)"
        }
        $current = [IO.Path]::GetDirectoryName($current)
    }
}

function Test-OwnedPythonAlias($item, [string]$runtimePath) {
    $pythonDir = Join-Path $runtimePath 'python'
    $alias = Join-Path $pythonDir 'cpython-3.13-windows-x86_64-none'
    $target = Join-Path $pythonDir 'cpython-3.13.15-windows-x86_64-none'
    if ($item.FullName -ne $alias -or $item.LinkType -ne 'Junction' -or -not $item.PSIsContainer) {
        return $false
    }
    $targets = @($item.Target)
    if ($targets.Count -ne 1 -or $targets[0] -ne $target -or
        -not (Test-Path -LiteralPath $target -PathType Container)) {
        return $false
    }
    Assert-NoRedirect $target
    return $true
}

function Assert-Tree {
    param([string]$path, [switch]$RemovePythonAlias)
    $stack = New-Object 'System.Collections.Generic.Stack[string]'
    $stack.Push($path)
    while ($stack.Count) {
        $dir = $stack.Pop()
        foreach ($item in @(Get-ChildItem -LiteralPath $dir -Force -ErrorAction Stop)) {
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                if (Test-OwnedPythonAlias $item $path) {
                    # Delete the junction itself, never recurse through it.
                    if ($RemovePythonAlias) { [IO.Directory]::Delete($item.FullName, $false) }
                    continue
                }
                throw "Redirected runtime entry refused: $($item.FullName)"
            }
            if ($item.PSIsContainer) { $stack.Push($item.FullName) }
        }
    }
}

function Assert-NoProcesses {
    $prefix = $runtime.TrimEnd('\') + '\'
    $processes = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    foreach ($p in $processes) {
        if ($p.ExecutablePath -and $p.ExecutablePath.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw "A Sogravis runtime process is still running (PID $($p.ProcessId)). Close the app and retry."
        }
        if ($p.CommandLine -and $p.CommandLine.IndexOf($root, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
            $p.Name -match '^(pythonw?|ffmpeg)\.exe$') {
            throw "A possible Sogravis process is still running (PID $($p.ProcessId)). Close it and retry."
        }
    }
}

function Is-Inside([string]$path, [string]$parent) {
    $parent = $parent.TrimEnd('\')
    return ($path.Equals($parent, [StringComparison]::OrdinalIgnoreCase) -or
            $path.StartsWith($parent + '\', [StringComparison]::OrdinalIgnoreCase))
}

function Start-UninstallWorker {
    Assert-NoRedirect $PSCommandPath
    $temp = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
    Assert-NoRedirect $temp
    if (Is-Inside $temp $root) { throw 'Windows temporary folder is inside Sogravis.' }
    $work = Join-Path $temp ('Sogravis-uninstall-' + [Guid]::NewGuid().ToString('N'))
    $worker = Join-Path $work 'cleanup.ps1'
    New-Item -Path $work -ItemType Directory | Out-Null
    try {
        [IO.File]::Copy($PSCommandPath, $worker, $false)
        $command = "& '$($worker.Replace("'", "''"))' -InstallRoot '$($root.Replace("'", "''"))' -ParentProcessId $PID"
        $argument = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
        $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        Start-Process -FilePath $powershell -WorkingDirectory $work -ArgumentList @(
            '-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', $argument)
    } catch {
        [IO.File]::Delete($worker)
        [IO.Directory]::Delete($work, $false)
        throw
    }
}

function Get-PlanPath([string]$relative) {
    $parts = $relative.Split('/')
    if (-not $relative -or @($parts | Where-Object { -not $_ -or $_ -in @('.', '..') -or
            $_ -match '[:\\*?"<>|]|[ .]$' }).Count) { throw "Invalid removal path: $relative" }
    if ($relative -notin @('Start-Sogravis.bat', 'Uninstall-Sogravis.bat', 'README.md', 'app', 'user_data') -and
        $relative -notmatch '\A(app|user_data)/') { throw "Unexpected removal path: $relative" }
    if ($relative -match '\Auser_data/(runtime(?:/|$)|setup\.lock$)') {
        throw "Reserved removal path: $relative"
    }
    $path = [IO.Path]::GetFullPath((Join-Path $root ($relative.Replace('/', '\'))))
    if ($path -eq $root -or -not (Is-Inside $path $root)) { throw "Outside Sogravis: $path" }
    return $path
}

function Remove-OwnShortcut($musicRoots) {
    $desktop = [Environment]::GetFolderPath('DesktopDirectory')
    if (-not $desktop) { return }
    foreach ($music in $musicRoots) {
        if ($music -and (Is-Inside $desktop $music)) { return }
    }
    $link = Join-Path $desktop 'Sogravis Map.lnk'
    if (-not (Test-Path -LiteralPath $link -PathType Leaf)) { return }
    try {
        Assert-NoRedirect $link
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($link)
        if ($shortcut.TargetPath -eq (Join-Path $root 'Start-Sogravis.bat') -and
            $shortcut.WorkingDirectory -eq $root -and -not $shortcut.Arguments) {
            [IO.File]::Delete($link)
        }
    } catch {
        Write-Warning "Desktop shortcut left in place: $($_.Exception.Message)"
    }
}

function Remove-EmptyDirectory([string]$path) {
    if (Test-Path -LiteralPath $path -PathType Container) {
        Assert-NoRedirect $path
        if (-not (Get-ChildItem -LiteralPath $path -Force | Select-Object -First 1)) {
            [IO.Directory]::Delete($path, $false)
        }
    }
}

if (-not $InstallRoot) {
    try { Start-UninstallWorker; exit 0 } catch {
        Write-Host "Could not start uninstall: $($_.Exception.Message)" -ForegroundColor Red
        exit 1
    }
}

$isWorker = (Split-Path -Leaf $PSScriptRoot) -match '\ASogravis-uninstall-[0-9a-f]{32}\z' -and
            (Split-Path -Leaf $PSCommandPath) -eq 'cleanup.ps1' -and -not (Is-Inside $PSScriptRoot $root)
if (-not $isWorker) { throw 'This step must be started by Uninstall-Sogravis.bat.' }

try {
    Assert-NoRedirect $PSCommandPath
    if ($ParentProcessId -gt 0 -and (Get-Process -Id $ParentProcessId -ErrorAction SilentlyContinue)) {
        Wait-Process -Id $ParentProcessId -Timeout 15 -ErrorAction Stop
    }
    Set-Location -LiteralPath ([IO.Path]::GetDirectoryName($PSScriptRoot))
    Write-Host 'Close Sogravis and any terminals using its runtime before continuing.'
    Write-Host 'This removes the installed app, its downloaded runtime and its dedicated Essentia WSL distro.'
    Write-Host 'Music, other WSL distros and the downloaded ZIP are not removed.'
    $choice = Read-Host 'Uninstall: [U] Remove maps/settings too, [K] Keep them, [Enter] Cancel'
    if ($choice -notin @('u', 'k')) { Write-Host 'Cancelled.'; exit 0 }
    Assert-NoRedirect $root
    Assert-NoRedirect $data
    if (Test-Path -LiteralPath $lockPath) { Assert-NoRedirect $lockPath }
    $guard = [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None')
    if (-not (Test-Path -LiteralPath $runtime)) {
        Write-Host 'No local runtime is present. No WSL distro was changed.'
        exit 0
    }
    Assert-NoRedirect $runtime
    foreach ($file in @('uninstall_runtime.py', 'uninstall_plan.py', 'installed-files.json',
                        'setup_essentia.py', 'requirements.lock', 'model-lock.json')) {
        Assert-NoRedirect (Join-Path $setup $file)
    }
    $config = Join-Path $root 'user_data\config'
    if (Test-Path -LiteralPath $config) { Assert-NoRedirect $config }
    $envFile = Join-Path $config '.env'
    if (Test-Path -LiteralPath $envFile) { Assert-NoRedirect $envFile }
    Assert-Tree $runtime
    Assert-NoProcesses
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw 'Local Python is missing; ownership cannot be verified. No removal performed.'
    }
    $planArgs = @('-I', (Join-Path $setup 'uninstall_plan.py'))
    if ($choice -eq 'k') { $planArgs += '--keep-data' }
    $plan = (& $python @planArgs | Out-String)
    if ($LASTEXITCODE -ne 0) { throw 'The install folder could not be checked safely; nothing was removed.' }
    $plan = ConvertFrom-Json -InputObject $plan
    if ($null -eq $plan.files -or $null -eq $plan.dirs -or $null -eq $plan.music_roots) {
        throw 'Incomplete removal plan; nothing was removed.'
    }
    $files = @($plan.files | ForEach-Object { Get-PlanPath $_ })
    $dirs = @($plan.dirs | ForEach-Object { Get-PlanPath $_ })
    foreach ($path in ($files + $dirs)) {
        if (Test-Path -LiteralPath $path) { Assert-NoRedirect $path }
    }
    & $python -I (Join-Path $setup 'uninstall_runtime.py')
    if ($LASTEXITCODE -ne 0) { throw 'Validation or verified WSL removal failed; local runtime was retained.' }
    Assert-NoRedirect $runtime
    Assert-NoProcesses
    Assert-Tree $runtime -RemovePythonAlias
    Remove-Item -LiteralPath $runtime -Recurse -Force -ErrorAction Stop
    Remove-OwnShortcut $plan.music_roots
    foreach ($path in $files) {
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            Assert-NoRedirect $path
            Remove-Item -LiteralPath $path -Force
        }
    }
    $guard.Dispose()
    $guard = $null
    Assert-NoRedirect $lockPath
    [IO.File]::Delete($lockPath)
    foreach ($path in $dirs) { Remove-EmptyDirectory $path }
    Remove-EmptyDirectory $data
    # The batch launcher has exited and the worker is outside the install folder.
    Remove-EmptyDirectory $root
    if (Test-Path -LiteralPath $root) {
        Write-Host "Sogravis was uninstalled. Kept data or unrecognized files are still in $root."
    } else {
        Write-Host 'Sogravis was uninstalled and its folder removed.'
    }
} catch {
    Write-Host "Uninstall stopped: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host 'Nothing else will be removed. Investigate before retrying.'
    exit 1
} finally {
    if ($guard) { $guard.Dispose() }
    [IO.File]::Delete($PSCommandPath)
    [IO.Directory]::Delete($PSScriptRoot, $false)
}
