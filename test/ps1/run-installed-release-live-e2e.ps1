#Requires -Version 7.0

[CmdletBinding()]
param(
	[Parameter(Mandatory)][string]$ReleaseDirectory,
	[switch]$InstallBrowser
)

$ErrorActionPreference = 'Stop'

function Invoke-Native {
	param(
		[Parameter(Mandatory)][string]$FilePath,
		[Parameter(Mandatory)][string[]]$ArgumentList,
		[Parameter(Mandatory)][string]$WorkingDirectory
	)
	Push-Location -LiteralPath $WorkingDirectory
	try {
		& $FilePath @ArgumentList
		$exitCode = $LASTEXITCODE
		if ($exitCode -ne 0) { throw "$FilePath failed with exit code $exitCode" }
	}
	finally { Pop-Location }
}

function Get-FreeTcpPort {
	$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
	$listener.Start()
	try { return ([Net.IPEndPoint]$listener.LocalEndpoint).Port }
	finally { $listener.Stop() }
}

function Invoke-HubApi {
	param(
		[Parameter(Mandatory)][string]$Path,
		[string]$Method = 'GET',
		[hashtable]$Headers = @{},
		[object]$Body,
		[int]$TimeoutSec = 15
	)
	$handler = [Net.Http.HttpClientHandler]::new()
	$handler.UseProxy = $false
	$client = [Net.Http.HttpClient]::new($handler)
	$client.Timeout = [TimeSpan]::FromSeconds($TimeoutSec)
	try {
		$request = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::$Method, [Uri]::new("$script:BaseUrl$Path"))
		foreach ($name in $Headers.Keys) { $request.Headers.TryAddWithoutValidation($name, $Headers[$name]) | Out-Null }
		if ($null -ne $Body) {
			$payload = if ($Body -is [string]) { $Body } else { $Body | ConvertTo-Json -Depth 6 -Compress }
			$request.Content = [Net.Http.StringContent]::new($payload, [Text.UTF8Encoding]::new($false), 'application/json')
		}
		$response = $client.SendAsync($request).GetAwaiter().GetResult()
		$content = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
		return [pscustomobject]@{ Status = [int]$response.StatusCode; Body = $content }
	}
	finally { $client.Dispose(); $handler.Dispose() }
}

function Wait-ForHub {
	$deadline = (Get-Date).AddSeconds(30)
	while ((Get-Date) -lt $deadline) {
		try {
			$response = Invoke-HubApi -Path '/api/health' -TimeoutSec 2
			if ($response.Status -eq 200) { return }
		}
		catch { Start-Sleep -Milliseconds 300 }
	}
	throw "Release Hub did not become healthy at $script:BaseUrl"
}

function Start-AgentFixture {
	param(
		[Parameter(Mandatory)][string]$Binary,
		[Parameter(Mandatory)][int]$Port,
		[Parameter(Mandatory)][string]$PublicKey,
		[Parameter(Mandatory)][string]$DataDirectory,
		[Parameter(Mandatory)][string]$LogPath
	)
	New-Item -ItemType Directory -Path $DataDirectory -Force | Out-Null
	$startInfo = [Diagnostics.ProcessStartInfo]::new()
	$startInfo.FileName = $Binary
	$startInfo.WorkingDirectory = $DataDirectory
	$startInfo.UseShellExecute = $false
	$startInfo.CreateNoWindow = $true
	$startInfo.RedirectStandardOutput = $true
	$startInfo.RedirectStandardError = $true
	$startInfo.Environment['KEY'] = $PublicKey
	$startInfo.Environment['LISTEN'] = "127.0.0.1:$Port"
	$startInfo.Environment['DATA_DIR'] = $DataDirectory
	$process = [Diagnostics.Process]::new()
	$process.StartInfo = $startInfo
	if (-not $process.Start()) { throw "Unable to start Agent fixture on port $Port" }
	$outputTask = $process.StandardOutput.ReadToEndAsync()
	$errorTask = $process.StandardError.ReadToEndAsync()
	$deadline = (Get-Date).AddSeconds(20)
	do {
		Start-Sleep -Milliseconds 250
		$listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
			Where-Object OwningProcess -eq $process.Id
	} until ($listener -or $process.HasExited -or (Get-Date) -ge $deadline)
	if ($process.HasExited -or -not $listener) {
		if (-not $process.HasExited) { $process.Kill($true); $process.WaitForExit() }
		$log = $outputTask.GetAwaiter().GetResult() + $errorTask.GetAwaiter().GetResult()
		[IO.File]::WriteAllText($LogPath, $log)
		throw "Agent fixture failed to listen on port $Port. Log: $log"
	}
	return [pscustomobject]@{ Process = $process; Output = $outputTask; Error = $errorTask; LogPath = $LogPath; Port = $Port }
}

function Stop-AgentFixture {
	param([object]$Fixture)
	if ($null -eq $Fixture) { return }
	$process = $Fixture.Process
	if (-not $process.HasExited) { $process.Kill($true); $process.WaitForExit() }
	$log = $Fixture.Output.GetAwaiter().GetResult() + $Fixture.Error.GetAwaiter().GetResult()
	[IO.File]::WriteAllText([string]$Fixture.LogPath, $log)
	$process.Dispose()
}

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$release = (Resolve-Path -LiteralPath $ReleaseDirectory).Path
$configPath = Join-Path $release 'config.json'
$hubBinary = Join-Path $release 'app\beszel.exe'
$monitor = Join-Path $release 'Monitor.exe'
$e2eDirectory = Join-Path $PSScriptRoot 'e2e'
$playwrightCli = Join-Path $e2eDirectory 'node_modules\@playwright\test\cli.js'
$spec = Join-Path $e2eDirectory 'specs\installed-release-live-user-flow.spec.ts'
foreach ($required in @($configPath, $hubBinary, $monitor, $spec)) {
	if (-not (Test-Path -LiteralPath $required -PathType Leaf)) { throw "Required file not found: $required" }
}

$config = Get-Content -Raw -LiteralPath $configPath | ConvertFrom-Json
$hostName = if ($config.host) { [string]$config.host } else { '127.0.0.1' }
$port = if ($config.port) { [int]$config.port } else { 8090 }
if ($hostName -notin @('127.0.0.1', 'localhost')) { throw "Live release E2E only accepts a loopback Hub, got $hostName" }
$script:BaseUrl = "http://127.0.0.1:$port"
$email = [string]$config.hub.userEmail
$password = [string]$config.hub.userPassword
if (-not $email -or -not $password) { throw 'config.json must contain hub.userEmail and hub.userPassword for browser login' }

$listener = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $listener) { throw "Start this release Hub before running the live E2E: $script:BaseUrl" }
$owner = Get-Process -Id $listener.OwningProcess -ErrorAction Stop
if (-not [string]::Equals($owner.Path, $hubBinary, [StringComparison]::OrdinalIgnoreCase)) {
	throw "Port $port belongs to $($owner.Path), not $hubBinary"
}
Wait-ForHub

$authPayload = @{ identity = $email; password = $password }
$auth = Invoke-HubApi -Path '/api/collections/users/auth-with-password' -Method POST -Body $authPayload
if ($auth.Status -ne 200) {
	$auth = Invoke-HubApi -Path '/api/collections/_superusers/auth-with-password' -Method POST -Body $authPayload
}
if ($auth.Status -ne 200) { throw "Unable to authenticate to release Hub (status $($auth.Status))" }
$token = [string](($auth.Body | ConvertFrom-Json).token)
$info = Invoke-HubApi -Path '/api/beszel/info' -Headers @{ Authorization = $token }
if ($info.Status -ne 200) { throw "Unable to read Hub public key (status $($info.Status))" }
$publicKey = [string](($info.Body | ConvertFrom-Json).key)
if ($publicKey -notmatch '^ssh-ed25519 [A-Za-z0-9+/=]+') { throw 'Hub returned an invalid public key' }

$runId = Get-Date -Format 'yyyyMMdd-HHmmss'
$outputDirectory = Join-Path $PSScriptRoot "artifacts\installed-release-live-e2e\$runId"
$agentBinary = Join-Path $outputDirectory 'beszel-agent.exe'
$agentPortA = Get-FreeTcpPort
do { $agentPortB = Get-FreeTcpPort } while ($agentPortB -eq $agentPortA)
$systemName = "release-live-$runId"
$fixtures = [Collections.Generic.List[object]]::new()
$environmentNames = @('BESZEL_E2E_BASE_URL', 'BESZEL_E2E_EMAIL', 'BESZEL_E2E_PASSWORD', 'BESZEL_E2E_OUTPUT_DIR', 'BESZEL_E2E_SYSTEM_NAME', 'BESZEL_E2E_AGENT_PORT_A', 'BESZEL_E2E_AGENT_PORT_B')
$previousEnvironment = @{}
foreach ($name in $environmentNames) { $previousEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process') }

New-Item -ItemType Directory -Path $outputDirectory -Force | Out-Null
try {
	$env:GOEXPERIMENT = 'nojsonv2'
	Invoke-Native -FilePath 'go' -ArgumentList @('build', '-trimpath', '-ldflags', '-s -w', '-o', $agentBinary, './internal/cmd/agent') -WorkingDirectory $repoRoot
	$fixtures.Add((Start-AgentFixture -Binary $agentBinary -Port $agentPortA -PublicKey $publicKey -DataDirectory (Join-Path $outputDirectory 'agent-a-data') -LogPath (Join-Path $outputDirectory 'agent-a.log')))
	$fixtures.Add((Start-AgentFixture -Binary $agentBinary -Port $agentPortB -PublicKey $publicKey -DataDirectory (Join-Path $outputDirectory 'agent-b-data') -LogPath (Join-Path $outputDirectory 'agent-b.log')))

	if (-not (Test-Path -LiteralPath $playwrightCli)) {
		Invoke-Native -FilePath 'npm' -ArgumentList @('install', '--no-package-lock') -WorkingDirectory $e2eDirectory
	}
	if ($InstallBrowser) {
		Invoke-Native -FilePath 'node' -ArgumentList @($playwrightCli, 'install', 'chromium') -WorkingDirectory $e2eDirectory
	}

	$env:BESZEL_E2E_BASE_URL = $script:BaseUrl
	$env:BESZEL_E2E_EMAIL = $email
	$env:BESZEL_E2E_PASSWORD = $password
	$env:BESZEL_E2E_OUTPUT_DIR = $outputDirectory
	$env:BESZEL_E2E_SYSTEM_NAME = $systemName
	$env:BESZEL_E2E_AGENT_PORT_A = [string]$agentPortA
	$env:BESZEL_E2E_AGENT_PORT_B = [string]$agentPortB
	Invoke-Native -FilePath 'node' -ArgumentList @(
		$playwrightCli,
		'test',
		'installed-release-live-user-flow.spec.ts',
		'--project=linux-chromium',
		'--max-failures=1',
		'--config=playwright.config.ts'
	) -WorkingDirectory $e2eDirectory

	@{
		runId = $runId
		releaseDirectory = $release
		baseUrl = $script:BaseUrl
		systemName = $systemName
		agentPorts = @($agentPortA, $agentPortB)
		completed = $true
	} | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $outputDirectory 'run-summary.json') -Encoding utf8
	Write-Host "Installed release live E2E passed. Evidence: $outputDirectory"
}
finally {
	foreach ($fixture in $fixtures) { Stop-AgentFixture -Fixture $fixture }
	foreach ($name in $environmentNames) { [Environment]::SetEnvironmentVariable($name, $previousEnvironment[$name], 'Process') }
	$filter = [Uri]::EscapeDataString("name ~ '$systemName'")
	try {
		$records = Invoke-HubApi -Path "/api/collections/systems/records?filter=$filter&perPage=20" -Headers @{ Authorization = $token }
		if ($records.Status -eq 200) {
			foreach ($record in @(($records.Body | ConvertFrom-Json).items)) {
				if ([string]$record.name -like "$systemName*") {
					Invoke-HubApi -Path "/api/collections/systems/records/$($record.id)" -Method DELETE -Headers @{ Authorization = $token } | Out-Null
				}
			}
		}
	}
	catch { Write-Warning "Fixture cleanup failed: $($_.Exception.Message)" }
}
