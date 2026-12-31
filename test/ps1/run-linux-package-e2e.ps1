#Requires -Version 7.0

# Linux-package smoke gate: extracts the release tarball inside WSL exactly
# like a fresh Linux user and verifies it is usable out of the box:
#   - executable bits survived packaging (the om.3 launch shipped 644
#     binaries packed on NTFS - nothing was runnable after extraction)
#   - sha256sums.txt verifies
#   - the hub serves its first-run page from a bare `./beszel serve`
#   - `beszel-agent health` fails with no agent and passes with one running
#   - the agent answers with its SSH banner; the glibc/NVML variant loads
#
# Requires a WSL distro (default Ubuntu). Everything runs in one wsl.exe
# invocation so the WSL VM idle-timeout cannot strand the test midway.

[CmdletBinding()]
param(
	[switch]$SkipBuild,
	[string]$Tag = 'dev',
	[string]$Distribution = 'Ubuntu'
)

$ErrorActionPreference = 'Stop'

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$tarPath = Join-Path $repoRoot "build\oh-my-beszel_${Tag}_linux_amd64.tar.gz"
$runId = Get-Date -Format 'yyyyMMdd-HHmmss'
$outputDirectory = Join-Path $PSScriptRoot "artifacts\linux-package-e2e\$runId"
New-Item -ItemType Directory -Path $outputDirectory -Force | Out-Null

if (-not $SkipBuild) {
	& pwsh -NoLogo -NoProfile -File (Join-Path $repoRoot 'deploy\linux\build.ps1') -Tag $Tag
	if ($LASTEXITCODE -ne 0) { throw "deploy/linux/build.ps1 failed with $LASTEXITCODE" }
}
if (-not (Test-Path -LiteralPath $tarPath)) {
	throw "tarball not found at $tarPath; run without -SkipBuild first"
}

function ConvertTo-WslPath {
	param([Parameter(Mandatory)][string]$Path)
	$full = [IO.Path]::GetFullPath($Path)
	$drive = $full.Substring(0, 1).ToLower()
	return "/mnt/$drive" + $full.Substring(2).Replace('\', '/')
}

$bashScript = @'
set -eu

TAR="$1"
WORK=$(mktemp -d /tmp/beszel-linux-e2e-XXXXXX)
HUB_PID=""
AGENT_PID=""
cleanup() {
	[ -n "$HUB_PID" ] && kill "$HUB_PID" 2>/dev/null || true
	[ -n "$AGENT_PID" ] && kill "$AGENT_PID" 2>/dev/null || true
	rm -rf "$WORK"
}
trap cleanup EXIT
fail() { echo "FAIL: $1"; [ -f "$WORK/hub.out" ] && tail -5 "$WORK/hub.out"; [ -f "$WORK/agent.out" ] && tail -5 "$WORK/agent.out"; exit 1; }

tar xzf "$TAR" -C "$WORK"
cd "$WORK/oh-my-beszel-linux-amd64"

for bin in beszel beszel-agent beszel-agent-glibc; do
	[ -x "$bin" ] || fail "$bin is not executable after extraction"
done
echo "exec bits ok"

sha256sum --check --quiet sha256sums.txt || fail "sha256sums.txt mismatch"
echo "checksums ok"

# health must FAIL while no agent runs (agents <= 0.18.8 lied here: process
# start refreshed the health file, so `health` always exited 0)
rm -f /dev/shm/beszel_health "${TMPDIR:-/tmp}/beszel_health"
if ./beszel-agent health >/dev/null 2>&1; then
	fail "beszel-agent health must fail when no agent is running"
fi
echo "negative health ok"

./beszel-agent-glibc -v >/dev/null 2>&1 || fail "glibc agent does not start (linkage?)"
echo "glibc agent loads ok"

HUB_PORT=18095
AGENT_PORT=18096
./beszel serve --http 127.0.0.1:$HUB_PORT >"$WORK/hub.out" 2>&1 &
HUB_PID=$!
ready=""
for _ in $(seq 1 60); do
	if curl -sf -o /dev/null "http://127.0.0.1:$HUB_PORT/"; then ready=1; break; fi
	sleep 0.5
done
[ -n "$ready" ] || fail "hub did not serve the first-run page within 30s"
echo "hub serves ok"

ssh-keygen -t ed25519 -f "$WORK/testkey" -N "" -q
KEY="$(cat "$WORK/testkey.pub")" LISTEN=127.0.0.1:$AGENT_PORT ./beszel-agent >"$WORK/agent.out" 2>&1 &
AGENT_PID=$!
ready=""
for _ in $(seq 1 30); do
	if (exec 3<>/dev/tcp/127.0.0.1/$AGENT_PORT) 2>/dev/null; then ready=1; break; fi
	sleep 0.5
done
[ -n "$ready" ] || fail "agent did not listen within 15s"

banner=$( (exec 3<>/dev/tcp/127.0.0.1/$AGENT_PORT; head -c 32 <&3) 2>/dev/null || true )
case "$banner" in
	SSH-2.0-beszel_*) echo "agent banner ok" ;;
	*) fail "unexpected agent banner: $banner" ;;
esac

LISTEN=127.0.0.1:$AGENT_PORT ./beszel-agent health >/dev/null 2>&1 || fail "health must pass with a running agent"
echo "positive health ok"

echo "LINUX-PACKAGE-E2E-PASS"
'@

$scriptHostPath = Join-Path $repoRoot '.tmp\linux-package-e2e.sh'
New-Item -ItemType Directory -Path (Split-Path $scriptHostPath) -Force | Out-Null
[IO.File]::WriteAllText($scriptHostPath, $bashScript.Replace("`r`n", "`n"))

$wslScript = ConvertTo-WslPath $scriptHostPath
$wslTar = ConvertTo-WslPath $tarPath
$output = & wsl.exe -d $Distribution -e bash $wslScript $wslTar 2>&1
$exitCode = $LASTEXITCODE
$output | Set-Content -LiteralPath (Join-Path $outputDirectory 'wsl-run.log')
$output | ForEach-Object { Write-Host $_ }
if ($exitCode -ne 0 -or ($output -join "`n") -notmatch 'LINUX-PACKAGE-E2E-PASS') {
	throw "Linux package E2E failed (exit $exitCode); log: $outputDirectory\wsl-run.log"
}
Write-Host "Linux package E2E passed. Evidence: $outputDirectory"
