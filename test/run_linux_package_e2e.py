#!/usr/bin/env python3
"""Faithful Python port of ps1/run-linux-package-e2e.ps1.

Linux-package smoke gate: extracts the release tarball inside WSL exactly
like a fresh Linux user and verifies it is usable out of the box:
  - executable bits survived packaging (the om.3 launch shipped 644
    binaries packed on NTFS - nothing was runnable after extraction)
  - sha256sums.txt verifies
  - the hub serves its first-run page from a bare `./beszel serve`
  - `beszel-agent health` fails with no agent and passes with one running
  - the agent answers with its SSH banner; the glibc/NVML variant loads

Requires a WSL distro (default Ubuntu). Everything runs in one wsl.exe
invocation so the WSL VM idle-timeout cannot strand the test midway.

Flag mapping (PowerShell -> argparse):
    [switch]$SkipBuild     -> --skip-build
    [string]$Tag = 'dev'   -> --tag (default 'dev')
    [string]$Distribution = 'Ubuntu' -> --distribution (default 'Ubuntu')
"""

import argparse
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402

# Runs verbatim inside WSL (kept byte-identical to the PS here-string).
BASH_SCRIPT = """set -eu

TAR="$1"
WORK=$(mktemp -d /tmp/beszel-linux-e2e-XXXXXX)
HUB_PID=""
AGENT_PID=""
cleanup() {
\t[ -n "$HUB_PID" ] && kill "$HUB_PID" 2>/dev/null || true
\t[ -n "$AGENT_PID" ] && kill "$AGENT_PID" 2>/dev/null || true
\trm -rf "$WORK"
}
trap cleanup EXIT
fail() { echo "FAIL: $1"; [ -f "$WORK/hub.out" ] && tail -5 "$WORK/hub.out"; [ -f "$WORK/agent.out" ] && tail -5 "$WORK/agent.out"; exit 1; }

tar xzf "$TAR" -C "$WORK"
cd "$WORK/oh-my-beszel-linux-amd64"

for bin in beszel beszel-agent beszel-agent-glibc; do
\t[ -x "$bin" ] || fail "$bin is not executable after extraction"
done
echo "exec bits ok"

sha256sum --check --quiet sha256sums.txt || fail "sha256sums.txt mismatch"
echo "checksums ok"

# health must FAIL while no agent runs (agents <= 0.18.8 lied here: process
# start refreshed the health file, so `health` always exited 0)
rm -f /dev/shm/beszel_health "${TMPDIR:-/tmp}/beszel_health"
if ./beszel-agent health >/dev/null 2>&1; then
\tfail "beszel-agent health must fail when no agent is running"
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
\tif curl -sf -o /dev/null "http://127.0.0.1:$HUB_PORT/"; then ready=1; break; fi
\tsleep 0.5
done
[ -n "$ready" ] || fail "hub did not serve the first-run page within 30s"
echo "hub serves ok"

ssh-keygen -t ed25519 -f "$WORK/testkey" -N "" -q
KEY="$(cat "$WORK/testkey.pub")" LISTEN=127.0.0.1:$AGENT_PORT ./beszel-agent >"$WORK/agent.out" 2>&1 &
AGENT_PID=$!
ready=""
for _ in $(seq 1 30); do
\tif (exec 3<>/dev/tcp/127.0.0.1/$AGENT_PORT) 2>/dev/null; then ready=1; break; fi
\tsleep 0.5
done
[ -n "$ready" ] || fail "agent did not listen within 15s"

banner=$( (exec 3<>/dev/tcp/127.0.0.1/$AGENT_PORT; head -c 32 <&3) 2>/dev/null || true )
case "$banner" in
\tSSH-2.0-beszel_*) echo "agent banner ok" ;;
\t*) fail "unexpected agent banner: $banner" ;;
esac

LISTEN=127.0.0.1:$AGENT_PORT ./beszel-agent health >/dev/null 2>&1 || fail "health must pass with a running agent"
echo "positive health ok"

echo "LINUX-PACKAGE-E2E-PASS"
"""


def convert_to_wsl_path(path):
    """PS ConvertTo-WslPath: F:\\x\\y -> /mnt/f/x/y."""
    full = os.path.abspath(path)
    drive = full[0].lower()
    return "/mnt/%s%s" % (drive, full[2:].replace("\\", "/"))


def main():
    parser = argparse.ArgumentParser(description="Linux release-tarball smoke gate inside WSL.")
    parser.add_argument("--skip-build", action="store_true", help="Reuse an already-built tarball")
    parser.add_argument("--tag", default="dev", help="Release tag used to locate the tarball")
    parser.add_argument("--distribution", default="Ubuntu", help="WSL distribution to use")
    options = parser.parse_args()

    repo_root = _lib.REPO_ROOT
    tar_path = os.path.join(repo_root, "build", "oh-my-beszel_%s_linux_amd64.tar.gz" % options.tag)
    output_directory = _lib.new_artifacts_dir("linux-package-e2e")

    if not options.skip_build:
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            raise _lib.ScriptError("pwsh not found on PATH")
        completed = subprocess.run(
            [pwsh, "-NoLogo", "-NoProfile", "-File", os.path.join(repo_root, "deploy", "linux", "build.ps1"), "-Tag", options.tag],
            cwd=_lib.REPO_ROOT,
        )
        if completed.returncode != 0:
            raise _lib.ScriptError("deploy/linux/build.ps1 failed with %d" % completed.returncode)
    if not os.path.isfile(tar_path):
        raise _lib.ScriptError("tarball not found at %s; run without --skip-build first" % tar_path)

    script_host_path = os.path.join(repo_root, ".tmp", "linux-package-e2e.sh")
    os.makedirs(os.path.dirname(script_host_path), exist_ok=True)
    with open(script_host_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(BASH_SCRIPT)

    wsl_exe = shutil.which("wsl.exe")
    if wsl_exe is None:
        raise _lib.ScriptError("wsl.exe not found on PATH")
    wsl_script = convert_to_wsl_path(script_host_path)
    wsl_tar = convert_to_wsl_path(tar_path)
    completed = subprocess.run(
        [wsl_exe, "-d", options.distribution, "-e", "bash", wsl_script, wsl_tar],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=_lib.REPO_ROOT,
    )
    output_text = completed.stdout + completed.stderr
    _lib.write_text(os.path.join(output_directory, "wsl-run.log"), output_text)
    for line in output_text.splitlines():
        print(line)
    if completed.returncode != 0 or "LINUX-PACKAGE-E2E-PASS" not in output_text:
        raise _lib.ScriptError(
            "Linux package E2E failed (exit %d); log: %s"
            % (completed.returncode, os.path.join(output_directory, "wsl-run.log"))
        )
    print("Linux package E2E passed. Evidence: %s" % output_directory)


if __name__ == "__main__":
    try:
        main()
    except _lib.ScriptError as error:
        _lib.fail(str(error))
