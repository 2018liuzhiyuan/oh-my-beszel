#Requires -Version 7.0

# Fresh-Windows smoke gate: verifies the portable package works on a stock,
# locked-down Windows machine without a PowerShell runtime dependency.
#
# Covered flows:
#   0. the package contains no .ps1 files
#   A. fresh double-click: no scheduled task -> hub direct-starts natively,
#      autostart registers itself (scratch name via BESZEL_MONITOR_TASK_NAME)
#      without also /Run-ing the task (no port-bind churn)
#   B. second double-click attaches to the running hub
#   C. Monitor.exe uninstall-task removes the scratch task
#   D. Monitor.exe install-task starts the hub through the real scheduled task
# The machine's real 'Beszel Hub' task must be byte-identical afterwards.

[CmdletBinding()]
param(
	[switch]$SkipBuild
)

$ErrorActionPreference = 'Stop'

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
	param([Parameter(Mandatory)][string]$Path)
	$tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd([IO.Path]::DirectorySeparatorChar)
	$resolved = [IO.Path]::GetFullPath($Path)
	if (-not $resolved.StartsWith($tempRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
		throw "Refusing to clean a path outside the temporary directory: $resolved"
	}
	if ([IO.Path]::GetFileName($resolved) -notlike 'beszel-fresh-e2e-*') {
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

function Stop-ProcessesUnder {
	param([Parameter(Mandatory)][string]$Root)
	Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
		Where-Object { $_.ExecutablePath -like "$Root*" } |
		ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

function Wait-ForHttpOk {
	param([Parameter(Mandatory)][string]$Url, [int]$TimeoutSeconds = 45)
	$handler = [Net.Http.HttpClientHandler]::new()
	$handler.UseProxy = $false
	$client = [Net.Http.HttpClient]::new($handler)
	$client.Timeout = [TimeSpan]::FromSeconds(3)
	try {
		$deadline = (Get-Date).AddSeconds($TimeoutSeconds)
		while ((Get-Date) -lt $deadline) {
			try {
				$response = $client.GetAsync($Url).GetAwaiter().GetResult()
				if ($response.StatusCode -eq [Net.HttpStatusCode]::OK) { return $true }
			}
			catch {
				Start-Sleep -Milliseconds 400
			}
		}
		return $false
	}
	finally {
		$client.Dispose()
		$handler.Dispose()
	}
}

function Remove-ScratchTask {
	param([Parameter(Mandatory)][string]$Name)
	if ($Name -notlike 'beszel-fresh-e2e-*') { throw "refusing to delete non-scratch task $Name" }
	schtasks.exe /End /TN $Name 2>&1 | Out-Null
	schtasks.exe /Delete /TN $Name /F 2>&1 | Out-Null
}

# Monitor.exe is a GUI-subsystem binary: the shell's call operator does not
# wait for it, so subcommands must go through Start-Process -Wait to get a
# real exit code and a completed action before the next assertion runs.
function Invoke-Monitor {
	param(
		[Parameter(Mandatory)][string]$ExePath,
		[Parameter(Mandatory)][string[]]$ArgumentList
	)
	$process = Start-Process -FilePath $ExePath -ArgumentList $ArgumentList -WindowStyle Hidden -Wait -PassThru
	return $process.ExitCode
}

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$packageSource = Join-Path $repoRoot 'build\windows'
$runId = Get-Date -Format 'yyyyMMdd-HHmmss'
$outputDirectory = Join-Path $PSScriptRoot "artifacts\fresh-windows-e2e\$runId"
$temporaryDirectory = Join-Path ([IO.Path]::GetTempPath()) "beszel-fresh-e2e-$([Guid]::NewGuid().ToString('N'))"
$scratchTaskA = "beszel-fresh-e2e-auto-$([Guid]::NewGuid().ToString('N').Substring(0, 8))"
$scratchTaskD = "beszel-fresh-e2e-inst-$([Guid]::NewGuid().ToString('N').Substring(0, 8))"
$port = Get-FreeTcpPort
$baseUrl = "http://127.0.0.1:$port"
$failures = [Collections.Generic.List[string]]::new()

$realTaskBefore = (Get-ScheduledTask -TaskName 'Beszel Hub' -ErrorAction SilentlyContinue).Actions.Execute

New-Item -ItemType Directory -Path $outputDirectory -Force | Out-Null

try {
	if (-not $SkipBuild) {
		Push-Location $repoRoot
		try {
			& pwsh -NoLogo -NoProfile -File (Join-Path $repoRoot 'deploy\windows\build.ps1')
			if ($LASTEXITCODE -ne 0) { throw "build.ps1 failed with $LASTEXITCODE" }
		}
		finally { Pop-Location }
	}
	if (-not (Test-Path -LiteralPath (Join-Path $packageSource 'Monitor.exe'))) {
		throw "package not found at $packageSource; run without -SkipBuild first"
	}

	# --- 0. static: the release has no PowerShell payload ---
	$scripts = @(Get-ChildItem -LiteralPath $packageSource -Recurse -File -Filter '*.ps1')
	if ($scripts.Count -ne 0) {
		throw "release package contains PowerShell scripts: $($scripts.FullName -join ', ')"
	}
	Write-Host 'No PowerShell scripts found in the release package'

	# --- fresh extract ---
	New-Item -ItemType Directory -Path $temporaryDirectory -Force | Out-Null
	Copy-Item -Path (Join-Path $packageSource '*') -Destination $temporaryDirectory -Recurse -Force

	@{
		host = '127.0.0.1'
		port = $port
		openBrowser = $false
		tasks = @('beszel-fresh-e2e-missing-task')
		hub = @{
			userEmail = 'fresh-e2e@example.com'
			userPassword = 'Fresh-E2E-2026!'
			autoLogin = 'fresh-e2e@example.com'
			checkUpdates = $false
		}
	} | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $temporaryDirectory 'config.json') -Encoding utf8

	$env:BESZEL_MONITOR_TASK_NAME = $scratchTaskA
	# a failure message box would hang the hidden launcher processes
	$env:BESZEL_MONITOR_NO_MSGBOX = '1'
	$monitorExe = Join-Path $temporaryDirectory 'Monitor.exe'

	# --- A. fresh double-click ---
	$launcher = Start-Process -FilePath $monitorExe -WorkingDirectory $temporaryDirectory -WindowStyle Hidden -PassThru
	if (-not (Wait-ForHttpOk -Url $baseUrl)) { $failures.Add('A: dashboard did not come up from a fresh double-click') }
	Wait-Process -Id $launcher.Id -Timeout 20 -ErrorAction SilentlyContinue
	if ($launcher.ExitCode -notin 0, $null) { $failures.Add("A: launcher exit $($launcher.ExitCode)") }

	$launcherLog = (Get-Content -LiteralPath (Join-Path $temporaryDirectory 'launcher.log') -Raw -ErrorAction SilentlyContinue) ?? ''
	if ($launcherLog -notmatch 'not registered') { $failures.Add("A: launcher.log missing direct-start note: $launcherLog") }
	if ($launcherLog -notmatch [regex]::Escape($scratchTaskA)) { $failures.Add("A: launcher.log missing autostart registration: $launcherLog") }

	$scratch = Get-ScheduledTask -TaskName $scratchTaskA -ErrorAction SilentlyContinue
	if (-not $scratch) {
		$failures.Add('A: autostart task was not registered')
	}
	elseif ($scratch.Actions.Execute -ne $monitorExe) {
		$failures.Add("A: task action points at $($scratch.Actions.Execute), expected $monitorExe")
	}
	elseif ($scratch.Actions.Arguments -ne 'hub') {
		$failures.Add("A: task action arguments are $($scratch.Actions.Arguments), expected hub")
	}
	if ($scratch -and $scratch.State -eq 'Running') {
		$failures.Add('A: registration must not /Run the task while the direct-started hub owns the port')
	}

	# the long-running supervisor must be Monitor.exe itself
	$runner = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
		Where-Object { $_.Name -eq 'Monitor.exe' -and $_.ExecutablePath -eq $monitorExe -and $_.CommandLine -match '\shub(?:\s|$)' }
	if (-not $runner) { $failures.Add('A: native Monitor.exe hub supervisor is not running') }

	Start-Sleep -Seconds 3
	$hubLog = (Get-Content -LiteralPath (Join-Path $temporaryDirectory 'app\hub.log') -Raw -ErrorAction SilentlyContinue) ?? ''
	if ($hubLog -match 'Only one usage of each socket address') { $failures.Add('A: port-bind race in hub.log — task was started alongside the direct hub') }

	# --- B. second double-click attaches ---
	$second = Start-Process -FilePath $monitorExe -WorkingDirectory $temporaryDirectory -WindowStyle Hidden -PassThru
	Wait-Process -Id $second.Id -Timeout 20 -ErrorAction SilentlyContinue
	if ($second.ExitCode -notin 0, $null) { $failures.Add("B: second launch exit $($second.ExitCode)") }
	$launcherLog2 = (Get-Content -LiteralPath (Join-Path $temporaryDirectory 'launcher.log') -Raw -ErrorAction SilentlyContinue) ?? ''
	$registrations = ([regex]::Matches($launcherLog2, 'registered logon task')).Count
	if ($registrations -ne 1) { $failures.Add("B: expected exactly 1 registration, log has $registrations") }

	# --- C. uninstall-task removes the scratch task ---
	$exitCode = Invoke-Monitor -ExePath $monitorExe -ArgumentList @('uninstall-task', $scratchTaskA)
	if ($exitCode -ne 0) { $failures.Add("C: uninstall-task exit $exitCode") }
	if (Get-ScheduledTask -TaskName $scratchTaskA -ErrorAction SilentlyContinue) { $failures.Add('C: scratch task still exists after uninstall-task') }

	# --- D. install-task starts the hub through the scheduled task chain ---
	Stop-HubByPort -Port $port
	Start-Sleep -Seconds 1
	$exitCode = Invoke-Monitor -ExePath $monitorExe -ArgumentList @('install-task', $scratchTaskD)
	if ($exitCode -ne 0) { $failures.Add("D: install-task exit $exitCode") }
	if (-not (Wait-ForHttpOk -Url $baseUrl)) { $failures.Add('D: hub did not come up through the scheduled task') }
	$installedTask = Get-ScheduledTask -TaskName $scratchTaskD -ErrorAction SilentlyContinue
	if (-not $installedTask) { $failures.Add('D: install-task did not register the task') }
	elseif ($installedTask.Actions.Arguments -ne 'hub') { $failures.Add("D: scheduled task does not use native hub mode: $($installedTask.Actions.Arguments)") }
	$exitCode = Invoke-Monitor -ExePath $monitorExe -ArgumentList @('uninstall-task', $scratchTaskD)
	if ($exitCode -ne 0) { $failures.Add("D: uninstall-task exit $exitCode") }

	if ($failures.Count) {
		$failures | ForEach-Object { Write-Host "FAIL: $_" }
		throw "$($failures.Count) fresh-Windows check(s) failed"
	}
	Write-Host "Fresh-Windows E2E passed on port $port (tasks $scratchTaskA / $scratchTaskD)"
}
finally {
	Remove-Item Env:\BESZEL_MONITOR_TASK_NAME -ErrorAction SilentlyContinue
	Remove-Item Env:\BESZEL_MONITOR_NO_MSGBOX -ErrorAction SilentlyContinue

	Remove-ScratchTask -Name $scratchTaskA
	Remove-ScratchTask -Name $scratchTaskD
	Stop-HubByPort -Port $port
	Stop-ProcessesUnder -Root $temporaryDirectory

	$realTaskAfter = (Get-ScheduledTask -TaskName 'Beszel Hub' -ErrorAction SilentlyContinue).Actions.Execute
	if ($realTaskAfter -ne $realTaskBefore) {
		throw "the gate must not modify the real 'Beszel Hub' task: [$realTaskBefore] -> [$realTaskAfter]"
	}

	Copy-Item -LiteralPath (Join-Path $temporaryDirectory 'launcher.log') -Destination (Join-Path $outputDirectory 'launcher.log') -ErrorAction SilentlyContinue
	Copy-Item -LiteralPath (Join-Path $temporaryDirectory 'app\hub.log') -Destination (Join-Path $outputDirectory 'hub.log') -ErrorAction SilentlyContinue
	Assert-SafeTemporaryPath -Path $temporaryDirectory
	for ($attempt = 0; $attempt -lt 5 -and (Test-Path -LiteralPath $temporaryDirectory); $attempt++) {
		Remove-Item -Recurse -Force -LiteralPath $temporaryDirectory -ErrorAction SilentlyContinue
		if (Test-Path -LiteralPath $temporaryDirectory) { Start-Sleep -Seconds 1 }
	}
}
