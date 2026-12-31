[CmdletBinding()]
param(
    [switch]$Quick
)

$ErrorActionPreference = 'Stop'
$repositoryRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$goCache = Join-Path $repositoryRoot 'test\artifacts\.go-build-cache'

New-Item -ItemType Directory -Force -Path $goCache | Out-Null
$env:GOCACHE = $goCache

$goCommand = Get-Command 'go' -ErrorAction Stop
$goExe = $goCommand.Source

$nativeArgs = @(
    'run'
    './test/cmd/testrunner'
    '-go'
    $goExe
)

$bunCommand = Get-Command 'bun' -ErrorAction SilentlyContinue
if ($null -ne $bunCommand) {
    $nativeArgs += @('-bun', $bunCommand.Source)
}
if ($Quick) {
    $nativeArgs += '-quick'
}

Push-Location -LiteralPath $repositoryRoot
try {
    $env:GOEXPERIMENT = 'nojsonv2'
    & $goExe @nativeArgs
    $exitCode = $LASTEXITCODE
}
finally {
    Pop-Location
}

exit $exitCode
