#!/usr/bin/env python3
"""Faithful Python port of ps1/run-remote-live-e2e.ps1.

Runs the live-server-monitoring Playwright spec on a remote Linux Hub host
over SSH while a beszel-agent runs on a second monitored host, then pulls
all evidence back into test/artifacts/<run id>.

Flag mapping (PowerShell -> argparse):
    [Parameter(Mandatory)][string]$HubHost                        -> --hub-host (required)
    [Parameter(Mandatory)][string]$AgentHost                      -> --agent-host (required)
    [Parameter(Mandatory)][string]$HubPublicAddress               -> --hub-public-address (required)
    [ValidateRange(1024, 65535)][int]$HubPort = 39090             -> --hub-port (int, default 39090)
    [string]$RemoteRepository = '~/Code/beszel'                   -> --remote-repository
    [Parameter(Mandatory)][string]$SystemName                     -> --system-name (required)
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402

# Remote cleanup snippet (PS single-quoted here-string, placeholders replaced).
CLEANUP_AGENT_TEMPLATE = """agent_dir='__AGENT_DIR__'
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
"""


def _run_checked(executable, argument_list, failure_message):
    completed = subprocess.run([executable] + argument_list)
    if completed.returncode != 0:
        raise _lib.ScriptError(
            "%s (exit code %d)" % (failure_message, completed.returncode)
        )


def main():
    parser = argparse.ArgumentParser(description="Live monitoring E2E across remote Hub and Agent hosts.")
    parser.add_argument("--hub-host", required=True, help="SSH host that runs the hub and Playwright")
    parser.add_argument("--agent-host", required=True, help="SSH host that runs the monitored agent")
    parser.add_argument("--hub-public-address", required=True, help="Public IP the agent dials back to")
    parser.add_argument("--hub-port", type=int, default=39090, help="Public hub port (1024..65535)")
    parser.add_argument("--remote-repository", default="~/Code/beszel", help="Repository path on the hub host")
    parser.add_argument("--system-name", required=True, help="System name registered in the hub")
    options = parser.parse_args()
    if not 1024 <= options.hub_port <= 65535:
        parser.error("--hub-port must be between 1024 and 65535")

    for host_name in (options.hub_host, options.agent_host, options.system_name):
        if not re.match(r"^[A-Za-z0-9._-]+$", host_name):
            raise _lib.ScriptError("Unsafe host or system name: %s" % host_name)
    if not re.match(r"^[0-9A-Fa-f:.]+$", options.hub_public_address):
        raise _lib.ScriptError("Unsafe Hub public address: %s" % options.hub_public_address)
    if not re.match(r"^[~/A-Za-z0-9._-]+$", options.remote_repository):
        raise _lib.ScriptError("Unsafe remote repository path: %s" % options.remote_repository)

    repository_root = _lib.REPO_ROOT
    ssh_exe = shutil.which("ssh.exe") or shutil.which("ssh")
    scp_exe = shutil.which("scp.exe") or shutil.which("scp")
    if ssh_exe is None or scp_exe is None:
        raise _lib.ScriptError("ssh/scp executables not found on PATH")
    independent_connection_options = [
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
        "-o",
        "ClearAllForwardings=yes",
    ]
    agent_binary = os.path.join(repository_root, "build", "linux", "beszel-agent-glibc")
    runner_script = os.path.join(repository_root, "test", "run-linux-browser-e2e.sh")
    live_spec = os.path.join(repository_root, "test", "e2e", "specs", "live-server-monitoring.spec.ts")

    for required_file in (agent_binary, runner_script, live_spec):
        if not os.path.isfile(required_file):
            raise _lib.ScriptError("Required file not found: %s" % required_file)

    run_id = "remote-live-%s" % datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    universal_token = str(uuid.uuid4())
    remote_agent_directory = "/tmp/beszel-live-e2e-%s" % run_id
    remote_agent_binary = "%s/beszel-agent" % remote_agent_directory
    hub_url = "http://%s:%d" % (options.hub_public_address, options.hub_port)
    local_artifacts_root = os.path.join(repository_root, "test", "artifacts")
    local_temporary_root = os.path.realpath(tempfile.gettempdir())
    local_temporary_directory = os.path.join(local_temporary_root, "beszel-live-e2e-%s" % run_id)
    local_public_key = os.path.join(local_temporary_directory, "agent-public-key.txt")
    local_agent_log = os.path.join(local_temporary_directory, "agent.log")
    runner_process = None
    runner_exit_code = 1

    os.makedirs(local_temporary_directory)  # no exist_ok: mirrors New-Item -ErrorAction Stop
    os.makedirs(local_artifacts_root, exist_ok=True)

    try:
        _run_checked(
            scp_exe,
            [
                runner_script,
                "%s:%s/test/run-linux-browser-e2e.sh" % (options.hub_host, options.remote_repository),
            ],
            "Failed to deploy the Linux browser runner",
        )
        _run_checked(
            scp_exe,
            [
                live_spec,
                "%s:%s/test/e2e/specs/live-server-monitoring.spec.ts"
                % (options.hub_host, options.remote_repository),
            ],
            "Failed to deploy the live monitoring spec",
        )

        resolve = subprocess.run(
            [ssh_exe, options.hub_host, "cd %s && pwd" % options.remote_repository],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if resolve.returncode != 0:
            raise _lib.ScriptError(
                "Failed to resolve the remote repository (exit code %d)" % resolve.returncode
            )
        remote_repository_absolute = resolve.stdout.strip().splitlines()[-1].strip()
        if not re.match(r"^/[A-Za-z0-9_./-]+$", remote_repository_absolute):
            raise _lib.ScriptError(
                "Unsafe resolved remote repository path: %s" % remote_repository_absolute
            )
        remote_output = "%s/test/artifacts/%s" % (remote_repository_absolute, run_id)

        prepare_agent_command = "mkdir -p -- '%s/data'" % remote_agent_directory
        _run_checked(
            ssh_exe,
            [options.agent_host, prepare_agent_command],
            "Failed to prepare the monitored host",
        )
        _run_checked(
            scp_exe,
            [agent_binary, "%s:%s" % (options.agent_host, remote_agent_binary)],
            "Failed to deploy the NVML Agent",
        )
        _run_checked(
            ssh_exe,
            [options.agent_host, "chmod 700 -- '%s'" % remote_agent_binary],
            "Failed to make the Agent executable",
        )

        runner_environment = " ".join(
            [
                "BESZEL_E2E_RUN_ID='%s'" % run_id,
                "BESZEL_E2E_BIND_HOST='0.0.0.0'",
                "BESZEL_E2E_PUBLIC_HOST='%s'" % options.hub_public_address,
                "BESZEL_E2E_PORT='%d'" % options.hub_port,
                "BESZEL_E2E_SYSTEM_NAME='%s'" % options.system_name,
                "BESZEL_E2E_UNIVERSAL_TOKEN='%s'" % universal_token,
                "BESZEL_E2E_INSTALL_BROWSER='0'",
            ]
        )
        runner_command = (
            "cd '%s' && env %s bash test/run-linux-browser-e2e.sh"
            % (remote_repository_absolute, runner_environment)
        )

        runner_process = subprocess.Popen(
            [ssh_exe, options.hub_host, runner_command],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        public_key_ready = False
        for _attempt in range(240):
            probe = subprocess.run(
                [ssh_exe] + independent_connection_options
                + [options.hub_host, "test -s '%s/agent-public-key.txt'" % remote_output],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if probe.returncode == 0:
                public_key_ready = True
                break
            if runner_process.poll() is not None:
                break
            time.sleep(0.25)
        if not public_key_ready:
            raise _lib.ScriptError("Hub public key was not published within 60 seconds.")

        _run_checked(
            scp_exe,
            independent_connection_options
            + [
                "%s:%s/agent-public-key.txt" % (options.hub_host, remote_output),
                local_public_key,
            ],
            "Failed to retrieve the Hub public key",
        )
        with open(local_public_key, "r", encoding="utf-8") as handle:
            public_key = handle.read().strip()
        if not re.match(r"^ssh-ed25519 [A-Za-z0-9+/=]+(?: .*)?$", public_key):
            raise _lib.ScriptError("Hub produced an invalid Ed25519 public key.")

        start_agent_command = " ".join(
            [
                "nohup env DATA_DIR='%s/data' SYSTEM_NAME='%s'" % (remote_agent_directory, options.system_name),
                "'%s' --key '%s' --url '%s' --token '%s' --listen '127.0.0.1:0'"
                % (remote_agent_binary, public_key, hub_url, universal_token),
                "> '%s/agent.log' 2>&1 < /dev/null & echo $! > '%s/agent.pid'"
                % (remote_agent_directory, remote_agent_directory),
            ]
        )
        _run_checked(
            ssh_exe,
            [options.agent_host, start_agent_command],
            "Failed to start the monitored Agent",
        )

        runner_output, runner_error = runner_process.communicate()
        runner_exit_code = runner_process.returncode
        runner_output_text = (runner_output or b"").decode("utf-8", "replace")
        runner_error_text = (runner_error or b"").decode("utf-8", "replace")
        print(runner_output_text, end="")
        if runner_error_text:
            print(runner_error_text, file=sys.stderr, end="")

        agent_log_pull = subprocess.run(
            [scp_exe, "%s:%s/agent.log" % (options.agent_host, remote_agent_directory), local_agent_log]
        )
        if agent_log_pull.returncode == 0:
            _run_checked(
                scp_exe,
                [local_agent_log, "%s:%s/agent.log" % (options.hub_host, remote_output)],
                "Failed to attach the Agent log",
            )
        _run_checked(
            scp_exe,
            ["-r", "%s:%s" % (options.hub_host, remote_output), local_artifacts_root],
            "Failed to retrieve live E2E evidence",
        )
    finally:
        if runner_process is not None and runner_process.poll() is None:
            _lib.kill_process_tree(runner_process.pid)
            runner_process.wait()

        cleanup_agent_command = CLEANUP_AGENT_TEMPLATE.replace(
            "__AGENT_DIR__", remote_agent_directory
        ).replace("__AGENT_BIN__", remote_agent_binary)
        subprocess.run([ssh_exe, options.agent_host, cleanup_agent_command])

        resolved_temporary_directory = os.path.realpath(local_temporary_directory)
        if resolved_temporary_directory.lower().startswith(local_temporary_root.lower() + os.sep):
            shutil.rmtree(resolved_temporary_directory, ignore_errors=True)

    if runner_exit_code != 0:
        raise _lib.ScriptError(
            "Remote live monitoring E2E failed with exit code %d." % runner_exit_code
        )

    print("Remote live monitoring E2E passed. Evidence: test/artifacts/%s" % run_id)


if __name__ == "__main__":
    try:
        main()
    except _lib.ScriptError as error:
        _lib.fail(str(error))
