#Requires -Version 7.0

# Boots the Hub the way a release user gets it (build\windows package +
# Monitor.exe native hub mode) and runs the browser scenarios against it.
# -FromSource falls back to a plain `go build` exe for quick dev iterations.

[CmdletBinding()]
param(
	[ValidateRange(1, 50)]
	[int]$RepeatEach = 1,
	[switch]$SkipBuild,
	[switch]$InstallBrowser,
	# Test the release package by default (release-flagged exe booted through
	# the real Monitor.exe entrypoint). -FromSource builds a plain dev exe instead.
	[switch]$FromSource
)

$ErrorActionPreference = 'Stop'

function Invoke-Native {
	param(
		[Parameter(Mandatory)]
		[string]$FilePath,
		[Parameter(Mandatory)]
		[string[]]$ArgumentList,
		[Parameter(Mandatory)]
		[string]$WorkingDirectory
	)

	Push-Location -LiteralPath $WorkingDirectory
	try {
		& $FilePath @ArgumentList
		$exitCode = $LASTEXITCODE
		if ($exitCode -ne 0) {
			throw "$FilePath failed with exit code $exitCode"
		}
	}
	finally {
		Pop-Location
	}
}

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

function Assert-SafeTemporaryPath {
	param(
		[Parameter(Mandatory)]
		[string]$Path
	)

	$tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd([IO.Path]::DirectorySeparatorChar)
	$resolved = [IO.Path]::GetFullPath($Path)
	$expectedPrefix = $tempRoot + [IO.Path]::DirectorySeparatorChar
	if (-not $resolved.StartsWith($expectedPrefix, [StringComparison]::OrdinalIgnoreCase)) {
		throw "Refusing to clean a path outside the temporary directory: $resolved"
	}
	if ([IO.Path]::GetFileName($resolved) -notlike 'beszel-status-reason-e2e-*') {
		throw "Refusing to clean an unexpected temporary directory: $resolved"
	}
}

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$siteDirectory = Join-Path $repoRoot 'internal\site'
$e2eDirectory = Join-Path $PSScriptRoot 'e2e'
$runId = Get-Date -Format 'yyyyMMdd-HHmmss'
$outputDirectory = Join-Path $PSScriptRoot "artifacts\status-reason-e2e\$runId"
$temporaryDirectory = Join-Path ([IO.Path]::GetTempPath()) "beszel-status-reason-e2e-$([Guid]::NewGuid().ToString('N'))"
$dataDirectory = Join-Path $temporaryDirectory 'data'
$hubBinary = Join-Path $temporaryDirectory 'beszel-status-reason-e2e.exe'
$packageDirectory = Join-Path $temporaryDirectory 'pkg'
$packageSource = Join-Path $repoRoot 'build\windows'
$hubLog = Join-Path $outputDirectory 'hub.log'
$playwrightCli = Join-Path $e2eDirectory 'node_modules\@playwright\test\cli.js'
$port = Get-FreeTcpPort
$baseUrl = "http://127.0.0.1:$port"
$email = 'status-reason-e2e@example.com'
$password = 'Beszel-E2E-2026!'

New-Item -ItemType Directory -Path $outputDirectory -Force | Out-Null
New-Item -ItemType Directory -Path $dataDirectory -Force | Out-Null

$hubProcess = $null
$hubStdoutTask = $null
$hubStderrTask = $null
$previousGoExperiment = $env:GOEXPERIMENT
$previousGoCache = $env:GOCACHE
$testEnvironmentNames = @(
	'BESZEL_E2E_BASE_URL',
	'BESZEL_E2E_EMAIL',
	'BESZEL_E2E_PASSWORD',
	'BESZEL_E2E_OUTPUT_DIR'
)
$previousTestEnvironment = @{}
foreach ($name in $testEnvironmentNames) {
	$previousTestEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}

try {
	if (-not $SkipBuild) {
		Invoke-Native -FilePath 'bun' -ArgumentList @('run', 'build') -WorkingDirectory $siteDirectory
	}

	if ($FromSource) {
		$env:GOEXPERIMENT = 'nojsonv2'
		$env:GOCACHE = Join-Path $PSScriptRoot 'artifacts\.go-build-cache'
		Invoke-Native -FilePath 'go' -ArgumentList @('build', '-o', $hubBinary, '.\internal\cmd\hub') -WorkingDirectory $repoRoot
		$env:GOCACHE = $previousGoCache
		$env:GOEXPERIMENT = $previousGoExperiment
	} else {
		if (-not (Test-Path -LiteralPath (Join-Path $packageSource 'app\beszel.exe')) -or -not $SkipBuild) {
			Invoke-Native -FilePath 'pwsh' -ArgumentList @('-NoLogo', '-NoProfile', '-File', (Join-Path $repoRoot 'deploy\windows\build.ps1')) -WorkingDirectory $repoRoot
		}
	}

	if (-not (Test-Path -LiteralPath $playwrightCli)) {
		Invoke-Native -FilePath 'npm' -ArgumentList @('install', '--no-package-lock') -WorkingDirectory $e2eDirectory
	}
	if ($InstallBrowser) {
		Invoke-Native -FilePath 'node' -ArgumentList @($playwrightCli, 'install', 'chromium', '--no-shell') -WorkingDirectory $e2eDirectory
	}

	if ($FromSource) {
		$startInfo = [Diagnostics.ProcessStartInfo]::new()
		$startInfo.FileName = $hubBinary
		$startInfo.WorkingDirectory = $temporaryDirectory
		$startInfo.UseShellExecute = $false
		$startInfo.CreateNoWindow = $true
		$startInfo.RedirectStandardOutput = $true
		$startInfo.RedirectStandardError = $true
		foreach ($argument in @('--dir', $dataDirectory, 'serve', '--http', "127.0.0.1:$port")) {
			$startInfo.ArgumentList.Add($argument)
		}
		$startInfo.Environment['BESZEL_HUB_USER_EMAIL'] = $email
		$startInfo.Environment['BESZEL_HUB_USER_PASSWORD'] = $password
		$startInfo.Environment['BESZEL_HUB_APP_URL'] = $baseUrl
		$startInfo.Environment['BESZEL_HUB_CHECK_UPDATES'] = 'false'

		$hubProcess = [Diagnostics.Process]::Start($startInfo)
		$hubStdoutTask = $hubProcess.StandardOutput.ReadToEndAsync()
		$hubStderrTask = $hubProcess.StandardError.ReadToEndAsync()
	} else {
		# fresh-device copy of the release package, configured like a user would
		New-Item -ItemType Directory -Path $packageDirectory -Force | Out-Null
		Copy-Item -Path (Join-Path $packageSource '*') -Destination $packageDirectory -Recurse -Force
		@{
			host = '127.0.0.1'
			port = $port
			hub = @{
				userEmail = $email
				userPassword = $password
				autoLogin = $email
				checkUpdates = $false
			}
		} | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $packageDirectory 'config.json') -Encoding utf8
		$hubProcess = Start-Process -FilePath (Join-Path $packageDirectory 'Monitor.exe') -ArgumentList @('hub') -WorkingDirectory $packageDirectory -WindowStyle Hidden -PassThru
	}

	$handler = [Net.Http.HttpClientHandler]::new()
	$handler.UseProxy = $false
	$client = [Net.Http.HttpClient]::new($handler)
	try {
		$healthy = $false
		for ($attempt = 0; $attempt -lt 120; $attempt += 1) {
			if ($hubProcess.HasExited) {
				throw "Hub exited before becoming healthy with code $($hubProcess.ExitCode)"
			}
			try {
				$response = $client.GetAsync("$baseUrl/api/health").GetAwaiter().GetResult()
				if ($response.IsSuccessStatusCode) {
					$healthy = $true
					break
				}
			}
			catch [Net.Http.HttpRequestException] {
				# The listener may not be ready yet.
			}
			Start-Sleep -Milliseconds 250
		}
		if (-not $healthy) {
			throw 'Hub did not become healthy within 30 seconds'
		}
	}
	finally {
		$client.Dispose()
		$handler.Dispose()
	}

	$env:BESZEL_E2E_BASE_URL = $baseUrl
	$env:BESZEL_E2E_EMAIL = $email
	$env:BESZEL_E2E_PASSWORD = $password
	$env:BESZEL_E2E_OUTPUT_DIR = $outputDirectory
	$playwrightArguments = @(
		$playwrightCli,
		'test',
		'status-reason.spec.ts',
		'hub-health.spec.ts',
		'--project=linux-chromium',
		'--max-failures=1',
		'--config=playwright.status-reason.config.ts',
		"--repeat-each=$RepeatEach"
	)
	Invoke-Native -FilePath 'node' -ArgumentList $playwrightArguments -WorkingDirectory $e2eDirectory

	Write-Host "Status reason E2E passed. Evidence: $outputDirectory"
}
finally {
	$env:GOCACHE = $previousGoCache
	$env:GOEXPERIMENT = $previousGoExperiment
	foreach ($name in $testEnvironmentNames) {
		[Environment]::SetEnvironmentVariable($name, $previousTestEnvironment[$name], 'Process')
	}

	if ($null -ne $hubProcess) {
		if (-not $hubProcess.HasExited) {
			$hubProcess.Kill($true)
			$hubProcess.WaitForExit()
		}
		$stdout = if ($null -ne $hubStdoutTask) { $hubStdoutTask.GetAwaiter().GetResult() } else { '' }
		$stderr = if ($null -ne $hubStderrTask) { $hubStderrTask.GetAwaiter().GetResult() } else { '' }
		Set-Content -LiteralPath $hubLog -Value ($stdout + $stderr) -Encoding utf8
		$hubProcess.Dispose()
	}
	# package mode: keep the hub's own log as evidence alongside the captured stream
	$packageHubLog = Join-Path $packageDirectory 'app\hub.log'
	if (Test-Path -LiteralPath $packageHubLog) {
		Copy-Item -LiteralPath $packageHubLog -Destination (Join-Path $outputDirectory 'package-hub.log') -ErrorAction SilentlyContinue
	}

	Assert-SafeTemporaryPath -Path $temporaryDirectory
	for ($attempt = 0; $attempt -lt 5 -and (Test-Path -LiteralPath $temporaryDirectory); $attempt += 1) {
		Remove-Item -Recurse -Force -LiteralPath $temporaryDirectory -ErrorAction SilentlyContinue
		if (Test-Path -LiteralPath $temporaryDirectory) { Start-Sleep -Seconds 1 }
	}
	if (Test-Path -LiteralPath $temporaryDirectory) {
		throw "temporary release directory is still locked: $temporaryDirectory"
	}
}
