#Requires -Version 7.0

# Release-package gate: compresses build\windows into the actual distributable
# zip, extracts pristine copies exactly like fresh downloads, and verifies the
# flows release users depend on: first-boot admin account, embedded UI, SSH
# config discovery, down-reason persistence, logs/rotation, repeated Monitor
# double-clicks, config-driven port changes, simultaneous installs on separate
# ports, and a browser-driven user workflow. The zip must contain no runtime
# state.

[CmdletBinding()]
param(
	[switch]$SkipBuild,
	[switch]$InstallBrowser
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
	if ([IO.Path]::GetFileName($resolved) -notlike 'beszel-portable-e2e-*') {
		throw "Refusing to clean an unexpected temporary directory: $resolved"
	}
}

function Stop-HubByPort {
	param([Parameter(Mandatory)][int]$Port)

	$connections = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
	foreach ($connection in $connections) {
		Stop-Process -Id $connection.OwningProcess -Force -ErrorAction SilentlyContinue
	}
	foreach ($connection in $connections) {
		Wait-Process -Id $connection.OwningProcess -Timeout 15 -ErrorAction SilentlyContinue
	}
}

function Invoke-HubApi {
	param(
		[Parameter(Mandatory)]
		[string]$Path,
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
		$uri = [Uri]::new("$script:BaseUrl$Path")
		$request = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::$Method, $uri)
		foreach ($name in $Headers.Keys) {
			$request.Headers.TryAddWithoutValidation($name, $Headers[$name]) | Out-Null
		}
		if ($null -ne $Body) {
			$payload = if ($Body -is [string]) { $Body } else { $Body | ConvertTo-Json -Depth 6 -Compress }
			# UTF8Encoding($false) avoids a BOM prefix, which PocketBase's JSON parser rejects
			$request.Content = [Net.Http.StringContent]::new($payload, [Text.UTF8Encoding]::new($false), 'application/json')
		}
		$response = $client.SendAsync($request).GetAwaiter().GetResult()
		$content = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
		return [pscustomobject]@{
			Status = [int]$response.StatusCode
			Body = $content
		}
	}
	finally {
		$client.Dispose()
		$handler.Dispose()
	}
}

function Wait-ForHub {
	$deadline = (Get-Date).AddSeconds(45)
	while ((Get-Date) -lt $deadline) {
		try {
			$response = Invoke-HubApi -Path '/api/beszel/first-run' -TimeoutSec 3
			if ($response.Status -eq 200) {
				return $response
			}
		}
		catch {
			Start-Sleep -Milliseconds 400
		}
	}
	$bootLog = Join-Path $temporaryDirectory ('app' + '\\' + 'hub.log')
	$bootLogContent = if (Test-Path -LiteralPath $bootLog) { (Get-Content -LiteralPath $bootLog -Raw | Select-Object -First 1) } else { '<no app/hub.log>' }
	throw "Portable hub did not become healthy within 45 seconds. Boot log: $bootLogContent"
}

function Test-HttpReady {
	param([Parameter(Mandatory)][string]$Url)

	$handler = [Net.Http.HttpClientHandler]::new()
	$handler.UseProxy = $false
	$client = [Net.Http.HttpClient]::new($handler)
	$client.Timeout = [TimeSpan]::FromSeconds(2)
	try {
		$response = $client.GetAsync($Url).GetAwaiter().GetResult()
		return $response.StatusCode -eq [Net.HttpStatusCode]::OK
	}
	catch {
		return $false
	}
	finally {
		$client.Dispose()
		$handler.Dispose()
	}
}

function Wait-ForHttpReady {
	param(
		[Parameter(Mandatory)][string]$Url,
		[Parameter(Mandatory)][string]$InstallDirectory,
		[int]$TimeoutSeconds = 60
	)

	$deadline = (Get-Date).AddSeconds($TimeoutSeconds)
	while ((Get-Date) -lt $deadline) {
		if (Test-HttpReady -Url $Url) { return }
		Start-Sleep -Milliseconds 400
	}
	$hubLog = Join-Path $InstallDirectory 'app\hub.log'
	$launcherLog = Join-Path $InstallDirectory 'launcher.log'
	$hubLogContent = (Get-Content -LiteralPath $hubLog -Raw -ErrorAction SilentlyContinue) ?? '<no app/hub.log>'
	$launcherLogContent = (Get-Content -LiteralPath $launcherLog -Raw -ErrorAction SilentlyContinue) ?? '<no launcher.log>'
	throw "Release hub at $Url did not become ready. launcher.log: $launcherLogContent hub.log: $hubLogContent"
}

function Invoke-MonitorClick {
	param([Parameter(Mandatory)][string]$InstallDirectory)

	$launcher = Start-Process -FilePath (Join-Path $InstallDirectory 'Monitor.exe') -WorkingDirectory $InstallDirectory -WindowStyle Hidden -PassThru
	try {
		Wait-Process -Id $launcher.Id -Timeout 75 -ErrorAction SilentlyContinue
		if (-not $launcher.HasExited) {
			throw "Monitor.exe did not finish within 75 seconds for $InstallDirectory"
		}
		if ($launcher.ExitCode -ne 0) {
			$launcherLog = (Get-Content -LiteralPath (Join-Path $InstallDirectory 'launcher.log') -Raw -ErrorAction SilentlyContinue) ?? '<no launcher.log>'
			throw "Monitor.exe exited with $($launcher.ExitCode) for $InstallDirectory`: $launcherLog"
		}
	}
	finally {
		if (-not $launcher.HasExited) { Stop-Process -Id $launcher.Id -Force -ErrorAction SilentlyContinue }
		$launcher.Dispose()
	}
}

function Write-ReleaseConfig {
	param(
		[Parameter(Mandatory)][string]$InstallDirectory,
		[Parameter(Mandatory)][int]$Port,
		[Parameter(Mandatory)][string]$Email,
		[Parameter(Mandatory)][string]$Password,
		[string]$SshConfigPath = ''
	)

	$config = @{
		host = '127.0.0.1'
		port = $Port
		openBrowser = $false
		startupTimeoutSeconds = 45
		tasks = @('beszel-portable-e2e-missing-task')
		hub = @{
			userEmail = $Email
			userPassword = $Password
			checkUpdates = $false
		}
	}
	if ($SshConfigPath) { $config.sshConfigPath = $SshConfigPath }
	$config | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $InstallDirectory 'config.json') -Encoding utf8
}

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$packageSource = Join-Path $repoRoot 'build\windows'
$runId = Get-Date -Format 'yyyyMMdd-HHmmss'
$outputDirectory = Join-Path $PSScriptRoot "artifacts\portable-package-e2e\$runId"
$temporaryDirectory = Join-Path ([IO.Path]::GetTempPath()) "beszel-portable-e2e-$([Guid]::NewGuid().ToString('N'))"
$secondaryDirectory = Join-Path ([IO.Path]::GetTempPath()) "beszel-portable-e2e-$([Guid]::NewGuid().ToString('N'))-secondary"
$e2eDirectory = Join-Path $PSScriptRoot 'e2e'
$playwrightCli = Join-Path $e2eDirectory 'node_modules\@playwright\test\cli.js'
$port = Get-FreeTcpPort
$script:BaseUrl = "http://127.0.0.1:$port"
$email = 'portable-e2e@example.com'
$password = 'Portable-E2E-2026!'
$releasePorts = [Collections.Generic.List[int]]::new()
$testEnvironmentNames = @(
	'BESZEL_E2E_BASE_URL',
	'BESZEL_E2E_EMAIL',
	'BESZEL_E2E_PASSWORD',
	'BESZEL_E2E_OUTPUT_DIR',
	'BESZEL_RELEASE_BASE_URLS'
)
$previousTestEnvironment = @{}
foreach ($name in $testEnvironmentNames) {
	$previousTestEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}

New-Item -ItemType Directory -Path $outputDirectory -Force | Out-Null

try {
	if (-not $SkipBuild) {
		Invoke-Native -FilePath 'pwsh' -ArgumentList @(
			'-NoLogo',
			'-NoProfile',
			'-File',
			(Join-Path $repoRoot 'deploy\windows\build.ps1'),
			'-BuildWebUi'
		) -WorkingDirectory $repoRoot
	}
	if (-not (Test-Path -LiteralPath (Join-Path $packageSource 'app\beszel.exe'))) {
		throw "Package not found at $packageSource; run without -SkipBuild first"
	}

	# release artifact: compress the package, verify it is clean, then extract
	# it like a fresh device download
	New-Item -ItemType Directory -Path $temporaryDirectory -Force | Out-Null
	# the built zip is kept as release evidence under the run's output directory
	$zipPath = Join-Path $outputDirectory 'release-package.zip'
	if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
	Compress-Archive -Path (Join-Path $packageSource '*') -DestinationPath $zipPath -CompressionLevel Optimal
	Add-Type -AssemblyName System.IO.Compression.FileSystem
	$zipArchive = [IO.Compression.ZipFile]::OpenRead($zipPath)
	$zipEntries = @($zipArchive.Entries.FullName)
	$zipArchive.Dispose()
	if ($zipEntries | Where-Object { $_ -match '^(beszel_data/|app/beszel_data/|hub\.log|launcher\.log)' }) {
		throw 'The release zip must not contain runtime state (beszel_data or logs)'
	}
	if ($zipEntries | Where-Object { $_ -match '(?i)\.ps1$' }) {
		throw 'The Windows release zip must not contain PowerShell scripts'
	}
	# user-facing layout: only Monitor.exe and editable files at the root;
	# the hub stays inside app
	if ($zipEntries -contains 'beszel.exe') { throw 'beszel.exe must live inside app, not at the zip root' }
	if ($zipEntries -notcontains 'Monitor.exe') { throw 'Monitor.exe must be at the zip root' }
	if ($zipEntries -notcontains 'app/beszel.exe') { throw 'app/beszel.exe missing from the zip' }
	Write-Host ("Release zip built: {0:N0} bytes, {1} entries" -f (Get-Item -LiteralPath $zipPath).Length, $zipEntries.Count)
	Expand-Archive -LiteralPath $zipPath -DestinationPath $temporaryDirectory -Force

	$sshDirectory = Join-Path $temporaryDirectory 'ssh-config.d'
	New-Item -ItemType Directory -Path $sshDirectory -Force | Out-Null
	$sshConfig = Join-Path $temporaryDirectory 'ssh_config'
	Set-Content -LiteralPath $sshConfig -Encoding utf8 -Value @(
		'Host main-box'
		'    HostName 203.0.113.10'
		'Include ssh-config.d/*.conf'
	)
	Set-Content -LiteralPath (Join-Path $sshDirectory 'included.conf') -Encoding utf8 -Value @(
		'Host gpu-jump-target'
		'    HostName 203.0.113.20'
		'    ProxyJump bastion'
	)

	$configJson = Join-Path $temporaryDirectory 'config.json'
	@{
		host = '127.0.0.1'
		port = $port
		hub = @{
			userEmail = $email
			userPassword = $password
			autoLogin = $email
			checkUpdates = $false
		}
		sshConfigPath = $sshConfig
	} | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $configJson -Encoding utf8

	# boot through the real native entrypoint (rotation + env wiring included)
	$hubProcess = Start-Process -FilePath (Join-Path $temporaryDirectory 'Monitor.exe') -ArgumentList @('hub') -WorkingDirectory $temporaryDirectory -WindowStyle Hidden -PassThru
	try {
		$health = Wait-ForHub
		$failures = New-Object System.Collections.Generic.List[string]

		# first boot created the configured account, auto-login applies, and
		# the role is admin (regression: env-bootstrapped users used to be "user")
		if ($health.Body -notmatch '"firstRun":false') { $failures.Add('first-run should report false after bootstrap') }
		$auth = Invoke-HubApi -Path '/api/collections/users/auth-with-password' -Method 'POST' -Body @{ identity = $email; password = $password }
		$authRecord = $null
		try { $authRecord = ($auth.Body | ConvertFrom-Json).record } catch { $authRecord = $null }
		$userId = if ($authRecord) { [string]$authRecord.id } else { '' }
		if ($auth.Status -ne 200 -or -not $userId -or [string]$authRecord.role -ne 'admin') {
			# AUTO_LOGIN authenticates implicitly; use it to check whether the account exists at all
			$users = Invoke-HubApi -Path '/api/collections/users/records'
			$configDump = (Get-Content -LiteralPath $configJson -Raw) -replace '(?m)"userPassword":\s*"[^"]*"', '"userPassword": "***"'
			$failures.Add("first user must authenticate with admin role, got status $($auth.Status) userId=[$userId]: $($auth.Body); users=$($users.Body); config=$configDump)")
		}
		if ($failures.Count) {
			$failures | ForEach-Object { Write-Host "FAIL: $_" }
			throw "$($failures.Count) portable package smoke check(s) failed"
		}

		# embedded web UI is served
		$ui = Invoke-HubApi -Path '/'
		if ($ui.Status -ne 200 -or $ui.Body.Length -lt 1000) { $failures.Add("embedded UI missing or empty (status $($ui.Status), $($ui.Body.Length) bytes)") }

		# ssh discovery follows Include from the packaged config
		$hosts = Invoke-HubApi -Path '/api/beszel/ssh-hosts'
		if ($hosts.Body -notmatch 'gpu-jump-target' -or $hosts.Body -notmatch 'main-box') {
			$failures.Add("ssh-hosts must list main file and included hosts, got: $($hosts.Body)")
		}

		# a monitored system stores its connection failure reason
		$created = Invoke-HubApi -Path '/api/collections/systems/records' -Method 'POST' -Body @{
			name = 'portable-qa'; host = 'gpu-jump-target'; port = '45876'
			ssh_config = $sshConfig; status = 'pending'; users = @($userId)
		}
		if ($created.Status -ne 200) {
			$payload = @{ name = 'portable-qa'; host = 'gpu-jump-target'; port = '45876'; ssh_config = $sshConfig; status = 'pending'; users = @($userId) } | ConvertTo-Json -Depth 6 -Compress
			throw "system create failed (userId=[$userId], payload=$payload): $($created.Body)"
		}
		$systemId = ($created.Body | ConvertFrom-Json).id

		$deadline = (Get-Date).AddSeconds(120)
		$reason = ''
		$status = ''
		while ((Get-Date) -lt $deadline) {
			$record = Invoke-HubApi -Path "/api/collections/systems/records/$systemId"
			$parsed = $record.Body | ConvertFrom-Json
			$status = $parsed.status
			$reason = [string]$parsed.status_info
			if ($status -eq 'down' -and $reason) { break }
			Start-Sleep -Seconds 3
		}
		if ($status -ne 'down' -or -not $reason) { $failures.Add("system should go down with a reason, got status=$status reason=$reason") }

		# admin hub-logs endpoint lists the failure; PocketBase batches log
		# writes on a 3s ticker, so poll briefly for the entry
		$logsBody = ''
		$logsStatus = 0
		$deadline = (Get-Date).AddSeconds(20)
		while ((Get-Date) -lt $deadline) {
			$logs = Invoke-HubApi -Path '/api/beszel/hub-logs?level=8'
			$logsStatus = $logs.Status
			$logsBody = $logs.Body
			if ($logsStatus -eq 200 -and $logsBody -match 'System down') { break }
			Start-Sleep -Seconds 2
		}
		if ($logsStatus -ne 200 -or $logsBody -notmatch 'System down') {
			$failures.Add("hub-logs must list the System down entry, got status $($logsStatus): $($logsBody.Substring(0, [Math]::Min(300, $logsBody.Length)))")
		}

		if ($failures.Count) {
			$failures | ForEach-Object { Write-Host "FAIL: $_" }
			throw "$($failures.Count) portable package smoke check(s) failed"
		}

		Write-Host "Portable package smoke passed on port $port (system reason: $reason)"
	}
	finally {
		Stop-HubByPort -Port $port
		if ($null -ne $hubProcess -and -not $hubProcess.HasExited) {
			Wait-Process -Id $hubProcess.Id -Timeout 20 -ErrorAction SilentlyContinue
			if (-not $hubProcess.HasExited) { Stop-Process -Id $hubProcess.Id -Force -ErrorAction SilentlyContinue }
		}
	}

	# hub.log captured the mirrored reason lines (read after the hub stopped)
	$hubLog = Join-Path $temporaryDirectory ('app\hub.log')
	$mirrored = (Get-Content -LiteralPath $hubLog -Raw -ErrorAction SilentlyContinue) ?? ''
	$mirrored | Set-Content -LiteralPath (Join-Path $outputDirectory 'hub-boot.log')
	if ($mirrored -notmatch 'System down') { throw 'hub.log must mirror the System down error' }

	# rotation: an oversized hub.log is moved aside on the next start
	$hubLog = Join-Path $temporaryDirectory ('app\hub.log')
	$oversized = 'x' * (11 * 1024 * 1024)
	[IO.File]::WriteAllText($hubLog, $oversized)
	$rotationProcess = Start-Process -FilePath (Join-Path $temporaryDirectory 'Monitor.exe') -ArgumentList @('hub') -WorkingDirectory $temporaryDirectory -WindowStyle Hidden -PassThru
	try {
		$deadline = (Get-Date).AddSeconds(20)
		while ((Get-Date) -lt $deadline -and -not (Test-Path -LiteralPath "$hubLog.1")) {
			Start-Sleep -Milliseconds 300
		}
		if (-not (Test-Path -LiteralPath "$hubLog.1")) { throw 'hub.log must rotate to hub.log.1 when oversized' }
		$rotatedSize = (Get-Item -LiteralPath "$hubLog.1").Length
		if ($rotatedSize -lt (10 * 1024 * 1024)) { throw "rotated hub.log.1 unexpectedly small: $rotatedSize" }
		Write-Host 'hub.log rotation passed'
	}
	finally {
		Stop-HubByPort -Port $port
		if ($null -ne $rotationProcess -and -not $rotationProcess.HasExited) {
			Wait-Process -Id $rotationProcess.Id -Timeout 20 -ErrorAction SilentlyContinue
			if (-not $rotationProcess.HasExited) { Stop-Process -Id $rotationProcess.Id -Force -ErrorAction SilentlyContinue }
		}
	}

	Copy-Item -LiteralPath (Join-Path $temporaryDirectory ('app\hub.log')) -Destination (Join-Path $outputDirectory 'hub-rotation.log') -ErrorAction SilentlyContinue

	# Exercise the real release UX across multiple ports and two independent
	# extracts. This covers a user's repeated double-clicks, an edited port,
	# and a second copy running beside the first without shared runtime state.
	$monitorPort = Get-FreeTcpPort
	do { $changedPort = Get-FreeTcpPort } while ($changedPort -eq $monitorPort)
	do { $secondaryPort = Get-FreeTcpPort } while ($secondaryPort -in @($monitorPort, $changedPort))
	foreach ($releasePort in @($monitorPort, $changedPort, $secondaryPort)) { $releasePorts.Add($releasePort) }
	$monitorUrl = "http://127.0.0.1:$monitorPort"
	$changedUrl = "http://127.0.0.1:$changedPort"
	$secondaryUrl = "http://127.0.0.1:$secondaryPort"

	New-Item -ItemType Directory -Path $secondaryDirectory -Force | Out-Null
	Expand-Archive -LiteralPath $zipPath -DestinationPath $secondaryDirectory -Force
	Write-ReleaseConfig -InstallDirectory $temporaryDirectory -Port $monitorPort -Email $email -Password $password -SshConfigPath $sshConfig
	Write-ReleaseConfig -InstallDirectory $secondaryDirectory -Port $secondaryPort -Email $email -Password $password

	# Keep the gate away from the real scheduler entry on the dev machine.
	# NO_MSGBOX prevents a hidden automation failure from blocking on a dialog.
	$env:BESZEL_MONITOR_NO_AUTOREG = '1'
	$env:BESZEL_MONITOR_NO_MSGBOX = '1'
	$realTaskBefore = (Get-ScheduledTask -TaskName 'Beszel Hub' -ErrorAction SilentlyContinue).Actions.Execute
	try {
		Invoke-MonitorClick -InstallDirectory $temporaryDirectory
		Wait-ForHttpReady -Url $monitorUrl -InstallDirectory $temporaryDirectory
		Invoke-MonitorClick -InstallDirectory $temporaryDirectory

		# A release user edits config.json and double-clicks the same Monitor.exe.
		# The old listener must disappear, the new port must come up, and the
		# existing database must remain usable.
		Write-ReleaseConfig -InstallDirectory $temporaryDirectory -Port $changedPort -Email $email -Password $password -SshConfigPath $sshConfig
		Invoke-MonitorClick -InstallDirectory $temporaryDirectory
		Wait-ForHttpReady -Url $changedUrl -InstallDirectory $temporaryDirectory
		$oldPortDeadline = (Get-Date).AddSeconds(15)
		while ((Get-Date) -lt $oldPortDeadline -and (Test-HttpReady -Url $monitorUrl)) {
			Start-Sleep -Milliseconds 300
		}
		if (Test-HttpReady -Url $monitorUrl) { throw "old release port $monitorPort must stop after config.json changes to $changedPort" }

		$primaryLauncherLog = (Get-Content -LiteralPath (Join-Path $temporaryDirectory 'launcher.log') -Raw -ErrorAction SilentlyContinue) ?? ''
		if ($primaryLauncherLog -notmatch 'not registered' -or $primaryLauncherLog -notmatch 'outdated config') {
			throw "launcher.log must prove both the missing-task fallback and port-change restart: $primaryLauncherLog"
		}

		# A second extracted release starts on another port and must not disturb
		# the already-running first install.
		Invoke-MonitorClick -InstallDirectory $secondaryDirectory
		Wait-ForHttpReady -Url $secondaryUrl -InstallDirectory $secondaryDirectory
		if (-not (Test-HttpReady -Url $changedUrl)) { throw 'starting the second release install stopped the first install' }

		# Alternate the same action a user performs: double-click both launchers
		# several times while both hubs are already running.
		for ($clickRound = 1; $clickRound -le 3; $clickRound += 1) {
			Invoke-MonitorClick -InstallDirectory $temporaryDirectory
			Invoke-MonitorClick -InstallDirectory $secondaryDirectory
			if (-not (Test-HttpReady -Url $changedUrl) -or -not (Test-HttpReady -Url $secondaryUrl)) {
				throw "release hubs were not both healthy after double-click round $clickRound"
			}
		}

		if (-not (Test-Path -LiteralPath $playwrightCli)) {
			Invoke-Native -FilePath 'npm' -ArgumentList @('install', '--no-package-lock') -WorkingDirectory $e2eDirectory
		}
		if ($InstallBrowser) {
			Invoke-Native -FilePath 'node' -ArgumentList @($playwrightCli, 'install', 'chromium') -WorkingDirectory $e2eDirectory
		}

		$env:BESZEL_E2E_BASE_URL = $changedUrl
		$env:BESZEL_E2E_EMAIL = $email
		$env:BESZEL_E2E_PASSWORD = $password
		$env:BESZEL_E2E_OUTPUT_DIR = $outputDirectory
		$env:BESZEL_RELEASE_BASE_URLS = @($changedUrl, $secondaryUrl) | ConvertTo-Json -Compress
		Invoke-Native -FilePath 'node' -ArgumentList @(
			$playwrightCli,
			'test',
			'release-package-user-flow.spec.ts',
			'--project=linux-chromium',
			'--max-failures=1',
			'--config=playwright.config.ts'
		) -WorkingDirectory $e2eDirectory

		Copy-Item -LiteralPath (Join-Path $temporaryDirectory 'launcher.log') -Destination (Join-Path $outputDirectory 'primary-launcher.log') -ErrorAction SilentlyContinue
		Copy-Item -LiteralPath (Join-Path $temporaryDirectory 'app\hub.log') -Destination (Join-Path $outputDirectory 'primary-hub.log') -ErrorAction SilentlyContinue
		Copy-Item -LiteralPath (Join-Path $secondaryDirectory 'launcher.log') -Destination (Join-Path $outputDirectory 'secondary-launcher.log') -ErrorAction SilentlyContinue
		Copy-Item -LiteralPath (Join-Path $secondaryDirectory 'app\hub.log') -Destination (Join-Path $outputDirectory 'secondary-hub.log') -ErrorAction SilentlyContinue
		Write-Host "Multi-port Monitor and browser user-flow checks passed on $changedPort and $secondaryPort"
	}
	finally {
		Remove-Item Env:\BESZEL_MONITOR_NO_AUTOREG -ErrorAction SilentlyContinue
		Remove-Item Env:\BESZEL_MONITOR_NO_MSGBOX -ErrorAction SilentlyContinue
		$realTaskAfter = (Get-ScheduledTask -TaskName 'Beszel Hub' -ErrorAction SilentlyContinue).Actions.Execute
		if ($realTaskAfter -ne $realTaskBefore) {
			throw "the gate must not modify the real 'Beszel Hub' task: [$realTaskBefore] -> [$realTaskAfter]"
		}
	}

	Write-Host "Portable package E2E passed. Evidence: $outputDirectory"
}
finally {
	Stop-HubByPort -Port $port
	foreach ($releasePort in $releasePorts) { Stop-HubByPort -Port $releasePort }
	foreach ($name in $testEnvironmentNames) {
		[Environment]::SetEnvironmentVariable($name, $previousTestEnvironment[$name], 'Process')
	}
	Assert-SafeTemporaryPath -Path $temporaryDirectory
	if (Test-Path -LiteralPath $temporaryDirectory) {
		Remove-Item -Recurse -Force -LiteralPath $temporaryDirectory -ErrorAction SilentlyContinue
	}
	Assert-SafeTemporaryPath -Path $secondaryDirectory
	if (Test-Path -LiteralPath $secondaryDirectory) {
		Remove-Item -Recurse -Force -LiteralPath $secondaryDirectory -ErrorAction SilentlyContinue
	}
}
