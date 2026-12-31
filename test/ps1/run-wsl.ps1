[CmdletBinding()]
param(
    [string]$Distribution = 'Ubuntu',
    [string]$Proxy = '',
    [string]$GoProxy = 'https://proxy.golang.org,direct',
    [switch]$NoBootstrap,
    [switch]$SkipBrowserE2E
)

$ErrorActionPreference = 'Stop'
$repositoryRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$wslExe = (Get-Command 'wsl.exe' -ErrorAction Stop).Source

$nativeArgs = @(
    '--distribution'
    $Distribution
    '--cd'
    $repositoryRoot
    '--exec'
    'env'
    "BESZEL_WSL_GOPROXY=$GoProxy"
)

if ($Proxy) {
    $nativeArgs += "BESZEL_WSL_PROXY=$Proxy"
}
if ($NoBootstrap) {
    $nativeArgs += 'BESZEL_WSL_BOOTSTRAP=0'
}

$nativeArgs += @(
    'bash'
    './test/build-wsl.sh'
)

& $wslExe @nativeArgs
$exitCode = $LASTEXITCODE
if ($exitCode -ne 0) {
    Write-Error "WSL compatibility build failed with exit code $exitCode."
}

if (-not $SkipBrowserE2E) {
    $nativeArgs[-1] = './test/run-linux-browser-e2e.sh'
    & $wslExe @nativeArgs
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        Write-Error "WSL Linux browser E2E failed with exit code $exitCode."
    }
}

exit $exitCode
