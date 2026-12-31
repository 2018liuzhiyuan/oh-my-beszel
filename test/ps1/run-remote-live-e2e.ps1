[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$HubHost,
    [Parameter(Mandatory)]
    [string]$AgentHost,
    [Parameter(Mandatory)]
    [string]$HubPublicAddress,
    [ValidateRange(1024, 65535)]
    [int]$HubPort = 39090,
    [string]$RemoteRepository = '~/Code/beszel',
    [Parameter(Mandatory)]
    [string]$SystemName
)

$ErrorActionPreference = 'Stop'

foreach ($hostName in @($HubHost, $AgentHost, $SystemName)) {
    if ($hostName -notmatch '^[A-Za-z0-9._-]+$') {
        throw "Unsafe host or system name: $hostName"
    }
}
if ($HubPublicAddress -notmatch '^[0-9A-Fa-f:.]+$') {
    throw "Unsafe Hub public address: $HubPublicAddress"
}
if ($RemoteRepository -notmatch '^[~/A-Za-z0-9._-]+$') {
    throw "Unsafe remote repository path: $RemoteRepository"
}

$repositoryRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$sshExe = (Get-Command 'ssh.exe' -ErrorAction Stop).Source
$scpExe = (Get-Command 'scp.exe' -ErrorAction Stop).Source
$independentConnectionOptions = @(
    '-o', 'ControlMaster=no',
    '-o', 'ControlPath=none',
    '-o', 'ClearAllForwardings=yes'
)
$agentBinary = Join-Path $repositoryRoot 'build/linux/beszel-agent-glibc'
$runnerScript = Join-Path $repositoryRoot 'test/run-linux-browser-e2e.sh'
$liveSpec = Join-Path $repositoryRoot 'test/e2e/specs/live-server-monitoring.spec.ts'

foreach ($requiredFile in @($agentBinary, $runnerScript, $liveSpec)) {
    if (-not (Test-Path -LiteralPath $requiredFile -PathType Leaf)) {
        throw "Required file not found: $requiredFile"
    }
}

$runId = 'remote-live-{0}' -f (Get-Date).ToUniversalTime().ToString('yyyyMMdd-HHmmss')
$universalToken = [guid]::NewGuid().ToString()
$remoteOutput = ''
$remoteAgentDirectory = "/tmp/beszel-live-e2e-$runId"
$remoteAgentBinary = "$remoteAgentDirectory/beszel-agent"
$hubUrl = "http://${HubPublicAddress}:$HubPort"
$localArtifactsRoot = Join-Path $repositoryRoot 'test/artifacts'
$localTemporaryRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$localTemporaryDirectory = Join-Path $localTemporaryRoot "beszel-live-e2e-$runId"
$localPublicKey = Join-Path $localTemporaryDirectory 'agent-public-key.txt'
$localAgentLog = Join-Path $localTemporaryDirectory 'agent.log'
$runnerProcess = $null
$runnerOutputTask = $null
$runnerErrorTask = $null
$runnerExitCode = 1

New-Item -ItemType Directory -Path $localTemporaryDirectory -ErrorAction Stop | Out-Null
New-Item -ItemType Directory -Path $localArtifactsRoot -Force -ErrorAction Stop | Out-Null

function Invoke-NativeChecked {
    param([string]$Executable, [string[]]$ArgumentList, [string]$FailureMessage)
    & $Executable @ArgumentList
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        throw "$FailureMessage (exit code $exitCode)"
    }
}

try {
    Invoke-NativeChecked -Executable $scpExe -ArgumentList @(
        $runnerScript
        "${HubHost}:$RemoteRepository/test/run-linux-browser-e2e.sh"
    ) -FailureMessage 'Failed to deploy the Linux browser runner'
    Invoke-NativeChecked -Executable $scpExe -ArgumentList @(
        $liveSpec
        "${HubHost}:$RemoteRepository/test/e2e/specs/live-server-monitoring.spec.ts"
    ) -FailureMessage 'Failed to deploy the live monitoring spec'

    $remoteRepositoryOutput = & $sshExe $HubHost "cd $RemoteRepository && pwd"
    $resolveExitCode = $LASTEXITCODE
    if ($resolveExitCode -ne 0) {
        throw "Failed to resolve the remote repository (exit code $resolveExitCode)"
    }
    $remoteRepositoryAbsolute = ($remoteRepositoryOutput | Select-Object -Last 1).Trim()
    if ($remoteRepositoryAbsolute -notmatch '^/[A-Za-z0-9_./-]+$') {
        throw "Unsafe resolved remote repository path: $remoteRepositoryAbsolute"
    }
    $remoteOutput = "$remoteRepositoryAbsolute/test/artifacts/$runId"

    $prepareAgentCommand = "mkdir -p -- '$remoteAgentDirectory/data'"
    Invoke-NativeChecked -Executable $sshExe -ArgumentList @($AgentHost, $prepareAgentCommand) -FailureMessage 'Failed to prepare the monitored host'
    Invoke-NativeChecked -Executable $scpExe -ArgumentList @($agentBinary, "${AgentHost}:$remoteAgentBinary") -FailureMessage 'Failed to deploy the NVML Agent'
    Invoke-NativeChecked -Executable $sshExe -ArgumentList @($AgentHost, "chmod 700 -- '$remoteAgentBinary'") -FailureMessage 'Failed to make the Agent executable'

    $runnerEnvironment = @(
        "BESZEL_E2E_RUN_ID='$runId'"
        "BESZEL_E2E_BIND_HOST='0.0.0.0'"
        "BESZEL_E2E_PUBLIC_HOST='$HubPublicAddress'"
        "BESZEL_E2E_PORT='$HubPort'"
        "BESZEL_E2E_SYSTEM_NAME='$SystemName'"
        "BESZEL_E2E_UNIVERSAL_TOKEN='$universalToken'"
        "BESZEL_E2E_INSTALL_BROWSER='0'"
    ) -join ' '
    $runnerCommand = "cd '$remoteRepositoryAbsolute' && env $runnerEnvironment bash test/run-linux-browser-e2e.sh"

    $runnerStartInfo = [Diagnostics.ProcessStartInfo]::new()
    $runnerStartInfo.FileName = $sshExe
    $runnerStartInfo.UseShellExecute = $false
    $runnerStartInfo.RedirectStandardOutput = $true
    $runnerStartInfo.RedirectStandardError = $true
    $runnerStartInfo.ArgumentList.Add($HubHost)
    $runnerStartInfo.ArgumentList.Add($runnerCommand)
    $runnerProcess = [Diagnostics.Process]::new()
    $runnerProcess.StartInfo = $runnerStartInfo
    if (-not $runnerProcess.Start()) {
        throw 'Failed to start the remote Hub test process.'
    }
    $runnerOutputTask = $runnerProcess.StandardOutput.ReadToEndAsync()
    $runnerErrorTask = $runnerProcess.StandardError.ReadToEndAsync()

    $publicKeyReady = $false
    for ($attempt = 0; $attempt -lt 240; $attempt += 1) {
        & $sshExe @independentConnectionOptions $HubHost "test -s '$remoteOutput/agent-public-key.txt'" 2>$null
        if ($LASTEXITCODE -eq 0) {
            $publicKeyReady = $true
            break
        }
        if ($runnerProcess.HasExited) {
            break
        }
        Start-Sleep -Milliseconds 250
    }
    if (-not $publicKeyReady) {
        throw 'Hub public key was not published within 60 seconds.'
    }

    Invoke-NativeChecked -Executable $scpExe -ArgumentList @(
        $independentConnectionOptions
        "${HubHost}:$remoteOutput/agent-public-key.txt"
        $localPublicKey
    ) -FailureMessage 'Failed to retrieve the Hub public key'
    $publicKey = (Get-Content -Raw -LiteralPath $localPublicKey).Trim()
    if ($publicKey -notmatch '^ssh-ed25519 [A-Za-z0-9+/=]+(?: .*)?$') {
        throw 'Hub produced an invalid Ed25519 public key.'
    }

    $startAgentCommand = @(
        "nohup env DATA_DIR='$remoteAgentDirectory/data' SYSTEM_NAME='$SystemName'"
        "'$remoteAgentBinary' --key '$publicKey' --url '$hubUrl' --token '$universalToken' --listen '127.0.0.1:0'"
        "> '$remoteAgentDirectory/agent.log' 2>&1 < /dev/null & echo `$! > '$remoteAgentDirectory/agent.pid'"
    ) -join ' '
    Invoke-NativeChecked -Executable $sshExe -ArgumentList @($AgentHost, $startAgentCommand) -FailureMessage 'Failed to start the monitored Agent'

    $runnerProcess.WaitForExit()
    $runnerExitCode = $runnerProcess.ExitCode
    $runnerOutput = $runnerOutputTask.GetAwaiter().GetResult()
    $runnerError = $runnerErrorTask.GetAwaiter().GetResult()
    $runnerOutput
    if ($runnerError) {
        [Console]::Error.WriteLine($runnerError)
    }

    & $scpExe "${AgentHost}:$remoteAgentDirectory/agent.log" $localAgentLog
    if ($LASTEXITCODE -eq 0) {
        Invoke-NativeChecked -Executable $scpExe -ArgumentList @($localAgentLog, "${HubHost}:$remoteOutput/agent.log") -FailureMessage 'Failed to attach the Agent log'
    }
    Invoke-NativeChecked -Executable $scpExe -ArgumentList @('-r', "${HubHost}:$remoteOutput", $localArtifactsRoot) -FailureMessage 'Failed to retrieve live E2E evidence'
} finally {
    if ($runnerProcess -and -not $runnerProcess.HasExited) {
        $runnerProcess.Kill($true)
        $runnerProcess.WaitForExit()
    }

    $cleanupAgentCommand = @'
agent_dir='__AGENT_DIR__'
agent_bin='__AGENT_BIN__'
pid_file="$agent_dir/agent.pid"
if test -f "$pid_file"; then
    pid="$(cat "$pid_file")"
    case "$pid" in (*[!0-9]*|'') pid='' ;; esac
    if test -n "$pid" && test -e "/proc/$pid/exe" && test "$(readlink -f "/proc/$pid/exe")" = "$agent_bin"; then
        kill "$pid" 2>/dev/null || true
    fi
fi
case "$agent_dir" in (/tmp/beszel-live-e2e-*) rm -rf -- "$agent_dir" ;; (*) exit 2 ;; esac
'@
    $cleanupAgentCommand = $cleanupAgentCommand.Replace('__AGENT_DIR__', $remoteAgentDirectory).Replace('__AGENT_BIN__', $remoteAgentBinary)
    & $sshExe $AgentHost $cleanupAgentCommand

    $resolvedTemporaryDirectory = [IO.Path]::GetFullPath($localTemporaryDirectory)
    if ($resolvedTemporaryDirectory.StartsWith($localTemporaryRoot, [StringComparison]::OrdinalIgnoreCase)) {
        Remove-Item -Recurse -Force -LiteralPath $resolvedTemporaryDirectory -ErrorAction SilentlyContinue
    }
}

if ($runnerExitCode -ne 0) {
    throw "Remote live monitoring E2E failed with exit code $runnerExitCode."
}

Write-Host "Remote live monitoring E2E passed. Evidence: test/artifacts/$runId"
