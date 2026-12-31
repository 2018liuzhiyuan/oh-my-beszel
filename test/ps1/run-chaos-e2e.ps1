#Requires -Version 7.0

# Chaos / high-frequency UI soak test against the freshly built release
# package: rapid page navigation, repeated add-system dialog opens verifying
# the SSH config auto-read (~/.ssh/config on Windows), view/language/theme
# toggling. Fails on any page error, failed ssh-hosts read, or broken nav.

[CmdletBinding()]
param(
	[ValidateRange(1, 20)]
	[int]$Rounds = 6
)

$ErrorActionPreference = 'Stop'

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$e2eDirectory = Join-Path $PSScriptRoot 'e2e'
$runId = Get-Date -Format 'yyyyMMdd-HHmmss'
$outputDirectory = Join-Path $PSScriptRoot "artifacts\chaos-e2e\$runId"
$temporaryDirectory = Join-Path ([IO.Path]::GetTempPath()) "beszel-chaos-e2e-$([Guid]::NewGuid().ToString('N'))"
$packageSource = Join-Path $repoRoot 'build\windows'
$playwrightCli = Join-Path $e2eDirectory 'node_modules\@playwright\test\cli.js'
$hubLog = Join-Path $outputDirectory 'hub.log'

function Get-FreeTcpPort {
	$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
	$listener.Start()
	try {
		return ([Net.IPEndPoint]$listener.LocalEndpoint).Port
	}
	finally {
		$listener.Stop()
	}
}

function Invoke-Native2 {
	param([string]$FilePath, [string[]]$ArgumentList, [string]$WorkingDirectory)
	Push-Location -LiteralPath $WorkingDirectory
	try {
		& $FilePath @ArgumentList
		$exitCode = $LASTEXITCODE
		if ($exitCode -ne 0) { throw "$FilePath failed with exit code $exitCode" }
	}
	finally {
		Pop-Location
	}
}

function Assert-SafeTemporaryPath {
	param([string]$Path)
	$tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd([IO.Path]::DirectorySeparatorChar)
	$resolved = [IO.Path]::GetFullPath($Path)
	if (-not $resolved.StartsWith($tempRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
		throw "Refusing to clean a path outside the temporary directory: $resolved"
	}
	if ([IO.Path]::GetFileName($resolved) -notlike 'beszel-chaos-e2e-*') {
		throw "Refusing to clean an unexpected temporary directory: $resolved"
	}
}

New-Item -ItemType Directory -Path $outputDirectory -Force | Out-Null
New-Item -ItemType Directory -Path $temporaryDirectory -Force | Out-Null
$email = 'chaos-e2e@example.com'
$password = 'Beszel-E2E-2026!'
$port = Get-FreeTcpPort
$baseUrl = "http://127.0.0.1:$port"

$hubProcess = $null
try {
	# fresh-device copy of the release package
	Copy-Item -Path (Join-Path $packageSource '*') -Destination $temporaryDirectory -Recurse -Force
	@{
		host = '127.0.0.1'
		port = $port
		hub = @{
			userEmail = $email
			userPassword = $password
			autoLogin = $email
			checkUpdates = $false
		}
	} | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $temporaryDirectory 'config.json') -Encoding utf8

	$hubProcess = Start-Process -FilePath (Join-Path $temporaryDirectory 'Monitor.exe') -ArgumentList @('hub') -WorkingDirectory $temporaryDirectory -WindowStyle Hidden -PassThru

	$handler = [Net.Http.HttpClientHandler]::new()
	$handler.UseProxy = $false
	$client = [Net.Http.HttpClient]::new($handler)
	try {
		$healthy = $false
		for ($attempt = 0; $attempt -lt 120; $attempt += 1) {
			if ($hubProcess.HasExited) { throw "Hub exited early with code $($hubProcess.ExitCode)" }
			try {
				if ($client.GetAsync("$baseUrl/api/health").GetAwaiter().GetResult().IsSuccessStatusCode) { $healthy = $true; break }
			} catch [Net.Http.HttpRequestException] {}
			Start-Sleep -Milliseconds 250
		}
		if (-not $healthy) { throw 'Hub did not become healthy within 30 seconds' }
	}
	finally {
		$client.Dispose()
		$handler.Dispose()
	}

	$env:BESZEL_E2E_BASE_URL = $baseUrl
	$env:BESZEL_E2E_EMAIL = $email
	$env:BESZEL_E2E_PASSWORD = $password
	$env:BESZEL_E2E_OUTPUT_DIR = $outputDirectory
	$env:BESZEL_CHAOS_ROUNDS = "$Rounds"
	Invoke-Native2 -FilePath 'node' -ArgumentList @(
		$playwrightCli,
		'test',
		'chaos-navigation.spec.ts',
		'--project=linux-chromium',
		'--config=playwright.bulk-actions.config.ts'
	) -WorkingDirectory $e2eDirectory

	Write-Host "Chaos E2E passed. Evidence: $outputDirectory"
}
finally {
	$env:BESZEL_CHAOS_ROUNDS = $null
	foreach ($name in @('BESZEL_E2E_BASE_URL', 'BESZEL_E2E_EMAIL', 'BESZEL_E2E_PASSWORD', 'BESZEL_E2E_OUTPUT_DIR')) {
		[Environment]::SetEnvironmentVariable($name, $null, 'Process')
	}
	if ($null -ne $hubProcess -and -not $hubProcess.HasExited) {
		$hubProcess.Kill($true)
		$hubProcess.WaitForExit()
	}
	$packageHubLog = Join-Path $temporaryDirectory 'app\hub.log'
	if (Test-Path -LiteralPath $packageHubLog) {
		New-Item -ItemType Directory -Path $outputDirectory -Force | Out-Null
		Copy-Item -LiteralPath $packageHubLog -Destination $hubLog -ErrorAction SilentlyContinue
	}
	Assert-SafeTemporaryPath -Path $temporaryDirectory
	if (Test-Path -LiteralPath $temporaryDirectory) {
		Remove-Item -Recurse -Force -LiteralPath $temporaryDirectory
	}
}
