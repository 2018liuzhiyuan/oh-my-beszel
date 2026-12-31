#!/usr/bin/env python3
"""Faithful Python port of ps1/run-fresh-windows-e2e.ps1.

Fresh-Windows smoke gate: verifies the portable package works on a stock,
locked-down Windows machine without a PowerShell runtime dependency.

Covered flows:
  0. the package contains no .ps1 files
  A. fresh double-click: no scheduled task -> hub direct-starts natively,
     autostart registers itself (scratch name via BESZEL_MONITOR_TASK_NAME)
     without also /Run-ing the task (no port-bind churn)
  B. second double-click attaches to the running hub
  C. Monitor.exe uninstall-task removes the scratch task
  D. Monitor.exe install-task starts the hub through the real scheduled task
The machine's real 'Beszel Hub' task must be byte-identical afterwards.

Flag mapping (PowerShell -> argparse):
    [switch]$SkipBuild -> --skip-build (store_true)

System queries that need CIM / ScheduledTask cmdlets go through the
in-box powershell.exe (test-harness dependency only; the release package
itself must stay PowerShell-free, which this gate asserts).
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402

TEMP_PREFIX = "beszel-fresh-e2e"


def _ps_command(snippet):
    """Run a Windows PowerShell 5.1 snippet; return stdout text ('' on failure)."""
    completed = subprocess.run(
        ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", snippet],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return completed.stdout


def get_scheduled_task(task_name):
    """PS Get-ScheduledTask projection: {execute, arguments, state} or None."""
    escaped = task_name.replace("'", "''")
    output = _ps_command(
        "$t = Get-ScheduledTask -TaskName '%s' -ErrorAction SilentlyContinue; "
        "if ($t) { 'EXEC=' + $t.Actions.Execute; 'ARGS=' + $t.Actions.Arguments; 'STATE=' + $t.State }" % escaped
    )
    if not output.strip():
        return None
    info = {}
    for line in output.splitlines():
        if line.startswith("EXEC="):
            info["execute"] = line[len("EXEC="):]
        elif line.startswith("ARGS="):
            info["arguments"] = line[len("ARGS="):]
        elif line.startswith("STATE="):
            info["state"] = line[len("STATE="):]
    return info if info else None


def stop_hub_by_port(port):
    """PS Stop-HubByPort: kill listeners on the port, then wait up to 15 s."""
    pids = _lib.pids_listening_on_port(port)
    for pid in pids:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    for pid in pids:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            probe = subprocess.run(
                ["tasklist", "/FI", "PID eq %d" % pid], capture_output=True, text=True, check=False
            )
            if str(pid) not in probe.stdout:
                break
            time.sleep(0.25)


def stop_processes_under(root):
    """PS Stop-ProcessesUnder: kill every process whose ExecutablePath is under root."""
    escaped = root.replace("'", "''")
    _ps_command(
        "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
        "Where-Object { $_.ExecutablePath -like '%s*' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" % escaped
    )


def find_hub_supervisor(monitor_exe):
    """PS runner check: Monitor.exe at monitor_exe with 'hub' on the command line."""
    escaped = monitor_exe.replace("'", "''")
    output = _ps_command(
        "(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
        "Where-Object { $_.Name -eq 'Monitor.exe' -and $_.ExecutablePath -eq '%s' "
        "-and $_.CommandLine -match '\\shub(\\s|$)' } | "
        "Select-Object -First 1).ProcessId" % escaped
    )
    return output.strip()


def wait_for_http_ok(url, timeout_seconds=45):
    """PS Wait-ForHttpOk: 3 s per-request timeout, 400 ms retry sleep."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            status, _body = _lib.http_request("GET", url, timeout=3.0)
            if status == 200:
                return True
        except OSError:
            pass
        time.sleep(0.4)
    return False


def remove_scratch_task(name):
    """PS Remove-ScratchTask: refuse non-scratch names; End + Delete /F."""
    if not name.startswith("beszel-fresh-e2e-"):
        raise _lib.ScriptError("refusing to delete non-scratch task %s" % name)
    for arguments in (["/End", "/TN", name], ["/Delete", "/TN", name, "/F"]):
        subprocess.run(
            ["schtasks.exe"] + arguments,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def invoke_monitor(exe_path, argument_list):
    """PS Invoke-Monitor: GUI-subsystem binary, wait and return the exit code."""
    return subprocess.run([exe_path] + argument_list).returncode


def read_text_or_empty(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def wait_for_exit_or_timeout(process, timeout_seconds):
    """PS Wait-Process -Timeout: returns the exit code, or None if still running."""
    try:
        return process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        return None


def main():
    parser = argparse.ArgumentParser(description="Fresh-Windows portable-package smoke gate.")
    parser.add_argument("--skip-build", action="store_true", help="Reuse the built package")
    options = parser.parse_args()

    repo_root = _lib.REPO_ROOT
    package_source = os.path.join(repo_root, "build", "windows")
    run_id = _lib.timestamp_run_id()
    output_directory = os.path.join(_lib.TEST_DIR, "artifacts", "fresh-windows-e2e", run_id)
    temporary_directory = _lib.safe_temp_dir(TEMP_PREFIX)
    scratch_task_a = "beszel-fresh-e2e-auto-%s" % uuid.uuid4().hex[:8]
    scratch_task_d = "beszel-fresh-e2e-inst-%s" % uuid.uuid4().hex[:8]
    port = _lib.free_tcp_port()
    base_url = "http://127.0.0.1:%d" % port
    failures = []

    real_task_before = None
    real_task_info = get_scheduled_task("Beszel Hub")
    if real_task_info is not None:
        real_task_before = real_task_info.get("execute")

    os.makedirs(output_directory, exist_ok=True)

    try:
        if not options.skip_build:
            pwsh_exe = shutil.which("pwsh")
            if pwsh_exe is None:
                raise _lib.ScriptError("pwsh not found on PATH")
            completed = subprocess.run(
                [pwsh_exe, "-NoLogo", "-NoProfile", "-File", os.path.join(repo_root, "deploy", "windows", "build.ps1")],
                cwd=repo_root,
            )
            if completed.returncode != 0:
                raise _lib.ScriptError("build.ps1 failed with %d" % completed.returncode)
        if not os.path.isfile(os.path.join(package_source, "Monitor.exe")):
            raise _lib.ScriptError("package not found at %s; run without --skip-build first" % package_source)

        # --- 0. static: the release has no PowerShell payload ---
        ps1_files = []
        for directory, _dirnames, filenames in os.walk(package_source):
            for filename in filenames:
                if filename.endswith(".ps1"):
                    ps1_files.append(os.path.join(directory, filename))
        if ps1_files:
            raise _lib.ScriptError(
                "release package contains PowerShell scripts: %s" % ", ".join(ps1_files)
            )
        print("No PowerShell scripts found in the release package")

        # --- fresh extract ---
        os.makedirs(temporary_directory, exist_ok=True)
        _lib.copy_glob(package_source, "*", temporary_directory)

        _lib.write_json(
            os.path.join(temporary_directory, "config.json"),
            {
                "host": "127.0.0.1",
                "port": port,
                "openBrowser": False,
                "tasks": ["beszel-fresh-e2e-missing-task"],
                "hub": {
                    "userEmail": "fresh-e2e@example.com",
                    "userPassword": "Fresh-E2E-2026!",
                    "autoLogin": "fresh-e2e@example.com",
                    "checkUpdates": False,
                },
            },
        )

        os.environ["BESZEL_MONITOR_TASK_NAME"] = scratch_task_a
        # a failure message box would hang the hidden launcher processes
        os.environ["BESZEL_MONITOR_NO_MSGBOX"] = "1"
        monitor_exe = os.path.join(temporary_directory, "Monitor.exe")

        # --- A. fresh double-click ---
        launcher = _lib.popen_hidden([monitor_exe], cwd=temporary_directory)
        if not wait_for_http_ok(base_url):
            failures.append("A: dashboard did not come up from a fresh double-click")
        launcher_exit = wait_for_exit_or_timeout(launcher, 20)
        if launcher_exit not in (0, None):
            failures.append("A: launcher exit %s" % launcher_exit)

        launcher_log = read_text_or_empty(os.path.join(temporary_directory, "launcher.log"))
        if "not registered" not in launcher_log:
            failures.append("A: launcher.log missing direct-start note: %s" % launcher_log)
        if scratch_task_a not in launcher_log:
            failures.append("A: launcher.log missing autostart registration: %s" % launcher_log)

        scratch = get_scheduled_task(scratch_task_a)
        if scratch is None:
            failures.append("A: autostart task was not registered")
        elif scratch.get("execute") != monitor_exe:
            failures.append(
                "A: task action points at %s, expected %s" % (scratch.get("execute"), monitor_exe)
            )
        elif scratch.get("arguments") != "hub":
            failures.append(
                "A: task action arguments are %s, expected hub" % scratch.get("arguments")
            )
        if scratch is not None and scratch.get("state") == "Running":
            failures.append("A: registration must not /Run the task while the direct-started hub owns the port")

        # the long-running supervisor must be Monitor.exe itself
        runner = find_hub_supervisor(monitor_exe)
        if not runner:
            failures.append("A: native Monitor.exe hub supervisor is not running")

        time.sleep(3)
        hub_log = read_text_or_empty(os.path.join(temporary_directory, "app", "hub.log"))
        if "Only one usage of each socket address" in hub_log:
            failures.append("A: port-bind race in hub.log - task was started alongside the direct hub")

        # --- B. second double-click attaches ---
        second = _lib.popen_hidden([monitor_exe], cwd=temporary_directory)
        second_exit = wait_for_exit_or_timeout(second, 20)
        if second_exit not in (0, None):
            failures.append("B: second launch exit %s" % second_exit)
        launcher_log2 = read_text_or_empty(os.path.join(temporary_directory, "launcher.log"))
        registrations = launcher_log2.count("registered logon task")
        if registrations != 1:
            failures.append("B: expected exactly 1 registration, log has %d" % registrations)

        # --- C. uninstall-task removes the scratch task ---
        exit_code = invoke_monitor(monitor_exe, ["uninstall-task", scratch_task_a])
        if exit_code != 0:
            failures.append("C: uninstall-task exit %s" % exit_code)
        if get_scheduled_task(scratch_task_a) is not None:
            failures.append("C: scratch task still exists after uninstall-task")

        # --- D. install-task starts the hub through the scheduled task chain ---
        stop_hub_by_port(port)
        time.sleep(1)
        exit_code = invoke_monitor(monitor_exe, ["install-task", scratch_task_d])
        if exit_code != 0:
            failures.append("D: install-task exit %s" % exit_code)
        if not wait_for_http_ok(base_url):
            failures.append("D: hub did not come up through the scheduled task")
        installed_task = get_scheduled_task(scratch_task_d)
        if installed_task is None:
            failures.append("D: install-task did not register the task")
        elif installed_task.get("arguments") != "hub":
            failures.append(
                "D: scheduled task does not use native hub mode: %s" % installed_task.get("arguments")
            )
        exit_code = invoke_monitor(monitor_exe, ["uninstall-task", scratch_task_d])
        if exit_code != 0:
            failures.append("D: uninstall-task exit %s" % exit_code)

        if failures:
            for failure in failures:
                print("FAIL: %s" % failure)
            raise _lib.ScriptError("%d fresh-Windows check(s) failed" % len(failures))
        print("Fresh-Windows E2E passed on port %d (tasks %s / %s)" % (port, scratch_task_a, scratch_task_d))
    finally:
        os.environ.pop("BESZEL_MONITOR_TASK_NAME", None)
        os.environ.pop("BESZEL_MONITOR_NO_MSGBOX", None)

        remove_scratch_task(scratch_task_a)
        remove_scratch_task(scratch_task_d)
        stop_hub_by_port(port)
        stop_processes_under(temporary_directory)

        real_task_info_after = get_scheduled_task("Beszel Hub")
        real_task_after = None
        if real_task_info_after is not None:
            real_task_after = real_task_info_after.get("execute")
        if real_task_after != real_task_before:
            raise _lib.ScriptError(
                "the gate must not modify the real 'Beszel Hub' task: [%s] -> [%s]"
                % (real_task_before, real_task_after)
            )

        import shutil

        for source_name, destination_name in (
            ("launcher.log", "launcher.log"),
            (os.path.join("app", "hub.log"), "hub.log"),
        ):
            source = os.path.join(temporary_directory, source_name)
            if os.path.isfile(source):
                try:
                    shutil.copy2(source, os.path.join(output_directory, destination_name))
                except OSError:
                    pass
        _lib.assert_safe_temp_dir(temporary_directory, TEMP_PREFIX)
        for _attempt in range(5):
            if not os.path.isdir(temporary_directory):
                break
            shutil.rmtree(temporary_directory, ignore_errors=True)
            if os.path.isdir(temporary_directory):
                time.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except _lib.ScriptError as error:
        _lib.fail(str(error))
