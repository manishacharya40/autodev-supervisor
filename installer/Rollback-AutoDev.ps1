$ErrorActionPreference = 'Stop'
$currentPath = Join-Path $PSScriptRoot 'current.txt'
$previousPath = Join-Path $PSScriptRoot 'previous.txt'
if (-not (Test-Path -LiteralPath $previousPath)) {
    Write-Output 'No previous installation is available.'
    exit 1
}
$current = (Get-Content -Raw -LiteralPath $currentPath).Trim()
$previous = (Get-Content -Raw -LiteralPath $previousPath).Trim()
if ($current -notmatch '\A[A-Za-z0-9.-]+\z' -or $previous -notmatch '\A[A-Za-z0-9.-]+\z' -or
    -not (Test-Path -LiteralPath (Join-Path $PSScriptRoot "versions/$previous/autodev/application.py"))) {
    throw 'The previous installation could not be verified.'
}
$lockFile = Join-Path $PSScriptRoot 'data/application.lock'
$lock = $null
try {
    if (Test-Path -LiteralPath $lockFile) {
        try {
            $lock = [IO.File]::Open($lockFile, 'Open', 'ReadWrite', 'ReadWrite')
            $lock.Lock(0, 1)
        } catch {
            throw 'Close the AutoDev launcher window before rolling back.'
        }
    }
    $staged = Join-Path $PSScriptRoot 'current.rollback'
    [IO.File]::WriteAllText($staged, $previous)
    [IO.File]::Replace($staged, $currentPath, $previousPath)
    Write-Output "AutoDev will start version $previous on the next launch."
} finally {
    if ($null -ne $lock) { $lock.Dispose() }
}
