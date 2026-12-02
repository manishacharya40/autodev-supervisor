$ErrorActionPreference = 'Stop'
$currentPath = Join-Path $PSScriptRoot 'current.txt'
$previousPath = Join-Path $PSScriptRoot 'previous.txt'
if (-not (Test-Path -LiteralPath $previousPath)) {
    Write-Output 'No previous installation is available.'
    exit 1
}
$launchLock = [IO.File]::Open((Join-Path $PSScriptRoot 'startup.lock'), 'OpenOrCreate', 'ReadWrite', 'ReadWrite')
$lock = $null
try {
    try {
        $launchLock.Lock(0, 1)
        $lockFile = Join-Path $PSScriptRoot 'data/application.lock'
        if (Test-Path -LiteralPath $lockFile) {
            $lock = [IO.File]::Open($lockFile, 'Open', 'ReadWrite', 'ReadWrite')
            $lock.Lock(0, 1)
        }
    } catch {
        throw 'Close the AutoDev launcher window before rolling back.'
    }
    $current = (Get-Content -Raw -LiteralPath $currentPath).Trim()
    $previous = (Get-Content -Raw -LiteralPath $previousPath).Trim()
    if ($current -notmatch '\A[A-Za-z0-9][A-Za-z0-9.-]{0,63}\z' -or
        $previous -notmatch '\A[A-Za-z0-9][A-Za-z0-9.-]{0,63}\z' -or
        $current.EndsWith('.') -or $previous.EndsWith('.') -or
        -not [IO.File]::Exists((Join-Path $PSScriptRoot "versions/$previous/autodev/application.py")) -or
        -not [IO.File]::Exists((Join-Path $PSScriptRoot "versions/$previous/runtime/python.exe"))) {
        throw 'The previous installation could not be verified.'
    }
    if ($current -eq $previous) {
        Write-Output "AutoDev is already set to version $previous."
        exit 0
    }
    $staged = Join-Path $PSScriptRoot 'current.rollback'
    [IO.File]::WriteAllText($staged, $previous)
    [IO.File]::WriteAllText((Join-Path $PSScriptRoot 'startup-fallback.txt'), $previous)
    [IO.File]::Replace($staged, $currentPath, $previousPath)
    Write-Output "AutoDev will start version $previous on the next launch."
} finally {
    if ($null -ne $lock) { $lock.Dispose() }
    $launchLock.Dispose()
}
