param([switch]$VerifyOnly)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$data = Join-Path $root 'data'
$current = Join-Path $root 'current.txt'
$previous = Join-Path $root 'previous.txt'

function Read-Release([string]$Path) {
    if (-not [IO.File]::Exists($Path)) { return $null }
    $release = [IO.File]::ReadAllText($Path).Trim()
    if ($release -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9.-]{0,63}\z' -or $release.EndsWith('.')) {
        throw 'The installed release pointer is invalid.'
    }
    return $release
}

function Test-Startup([string]$Release) {
    $version = [IO.Path]::GetFullPath((Join-Path $root "versions/$Release"))
    $runtime = [IO.Path]::GetFullPath((Join-Path $version 'runtime/python.exe'))
    $launch = New-Object System.Diagnostics.ProcessStartInfo
    $launch.FileName = $runtime
    $launch.WorkingDirectory = $version
    $launch.Arguments = '-m autodev.application --startup-probe'
    $launch.UseShellExecute = $false
    $probe = New-Object System.Diagnostics.Process
    try {
        $probe.StartInfo = $launch
        if (-not $probe.Start()) {
            Write-Warning "The startup test process could not be started for $Release."
            return $false
        }
        if (-not $probe.WaitForExit(20000)) {
            if (-not $probe.HasExited) { $probe.Kill() }
            if (-not $probe.WaitForExit(3000)) {
                throw 'The isolated startup test process could not be stopped.'
            }
            Write-Warning "The startup test timed out for $Release."
            return $false
        }
        $exitCode = $probe.ExitCode
        if ($exitCode -ne 0) {
            Write-Warning "The startup test for $Release exited with code $exitCode."
            return $false
        }
        return $true
    } catch [System.ComponentModel.Win32Exception] {
        # A launch error identifies a Windows process setup problem. Surface it
        # explicitly so the selected release is not marked unhealthy on that basis.
        throw "Could not start the isolated startup test for ${Release}: $($_.Exception.GetBaseException().Message)"
    } finally {
        $probe.Dispose()
    }
}

[void][IO.Directory]::CreateDirectory($data)
$launchLock = [IO.File]::Open((Join-Path $root 'startup.lock'), 'OpenOrCreate', 'ReadWrite', 'ReadWrite')
try {
    try {
        $launchLock.Lock(0, 1)
    } catch {
        throw 'Another AutoDev launch is already in progress.'
    }
    $pointer = if ([IO.File]::Exists($current)) { $current } else { Join-Path $root 'current.old' }
    $release = Read-Release $pointer
    if (-not $release) { throw 'No installed AutoDev release was found.' }

    $appLock = [IO.File]::Open((Join-Path $data 'application.lock'), 'OpenOrCreate', 'ReadWrite', 'ReadWrite')
    try {
        try {
            $appLock.Lock(0, 1)
        } catch {
            throw 'AutoDev is already running. Close it before verifying or changing releases.'
        }
        $marker = Join-Path $root 'startup-verified.txt'
        $verified = Read-Release $marker
        $fallbackMarker = Join-Path $root 'startup-fallback.txt'
        $restored = Read-Release $fallbackMarker
        $app = Join-Path $root "versions/$release/autodev/application.py"
        $appExists = [IO.File]::Exists($app) -and
            [IO.File]::Exists((Join-Path $root "versions/$release/runtime/python.exe"))
        if (-not $appExists) { Write-Warning "Required application files are missing for $release." }
        if (-not $appExists -or ($release -ne $verified -and $release -ne $restored)) {
            if ($appExists -and (Test-Startup $release)) {
                [IO.File]::WriteAllText($marker, $release)
            } else {
                $fallback = Read-Release $previous
                if (-not $fallback -or $fallback -eq $release -or $pointer -ne $current -or
                    -not [IO.File]::Exists((Join-Path $root "versions/$fallback/runtime/python.exe")) -or
                    -not [IO.File]::Exists((Join-Path $root "versions/$fallback/autodev/application.py"))) {
                    throw 'Startup verification failed. A usable previous release could not be restored.'
                }
                if ((Read-Release $current) -ne $release) {
                    throw 'The selected release changed during verification. Launch AutoDev again.'
                }
                $stage = Join-Path $root 'current.startup-rollback'
                [IO.File]::WriteAllText($stage, $fallback)
                [IO.File]::WriteAllText($fallbackMarker, $fallback)
                [IO.File]::Replace($stage, $current, (Join-Path $root 'failed-startup.txt'))
                Write-Output "AutoDev restored $fallback after $release failed startup verification."
                $release = $fallback
            }
        }
    } finally {
        $appLock.Dispose()
    }

    if ($VerifyOnly) {
        if ($release -eq (Read-Release $marker)) {
            Write-Output "Startup verified for $release."
        } else {
            Write-Output "Selected previous release $release."
        }
    }

    if (-not $VerifyOnly) {
        $version = Join-Path $root "versions/$release"
        Push-Location -LiteralPath $version
        try {
            & (Join-Path $version 'runtime/python.exe') -m autodev.application --data $data
            exit $LASTEXITCODE
        } finally {
            Pop-Location
        }
    }
} finally {
    $launchLock.Dispose()
}
