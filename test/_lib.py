"""Shared helpers for the beszel test/ entry scripts (Python ports of the
archived PowerShell orchestrators in ps1/).

Rules for every helper here:
- Python 3.8+ standard library only; no third-party imports.
- Child processes inherit the console for build/test commands and are started
  window-hidden for background hubs/agents (CREATE_NO_WINDOW on Windows).
- HTTP helpers never use a system proxy (mirrors the PowerShell clients that
  set UseProxy=$false), because a local dev proxy must not intercept the hub.
- Cleanup helpers refuse to touch anything outside the expected location.
"""

import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from datetime import datetime

TEST_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TEST_DIR)
E2E_DIR = os.path.join(TEST_DIR, "e2e")

IS_WINDOWS = os.name == "nt"
_CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0


class ScriptError(RuntimeError):
    """Fatal, user-facing script failure (mirrors PS `throw`)."""


def timestamp_run_id():
    """Run id like the PS scripts: yyyyMMdd-HHmmss."""
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def new_artifacts_dir(suite_name):
    """Create and return test/artifacts/<suite>/<run id>."""
    path = os.path.join(TEST_DIR, "artifacts", suite_name, timestamp_run_id())
    os.makedirs(path, exist_ok=True)
    return path


def free_tcp_port():
    """Ask the OS for a free loopback TCP port (bind-and-release)."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        return listener.getsockname()[1]
    finally:
        listener.close()


def safe_temp_dir(prefix):
    """Create %TEMP%/<prefix>-<uuid> and return its path."""
    path = os.path.join(tempfile.gettempdir(), "%s-%s" % (prefix, uuid.uuid4().hex))
    os.makedirs(path, exist_ok=True)
    return path


def assert_safe_temp_dir(path, prefix):
    """Refuse to clean a path that is not %TEMP%/<prefix>-* (PS Assert-SafeTemporaryPath)."""
    temp_root = os.path.normcase(os.path.realpath(tempfile.gettempdir()))
    resolved = os.path.normcase(os.path.realpath(path))
    if not resolved.startswith(temp_root.rstrip(os.sep) + os.sep):
        raise ScriptError("Refusing to clean a path outside the temporary directory: %s" % resolved)
    if not re.match(re.escape(prefix) + r"-.+", os.path.basename(resolved)):
        raise ScriptError("Refusing to clean an unexpected temporary directory: %s" % resolved)


def remove_tree_safe(path, prefix):
    """assert_safe_temp_dir + rmtree if it still exists."""
    assert_safe_temp_dir(path, prefix)
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)


def run_native(args, cwd=None, env=None, check=True, capture=False, timeout=None):
    """Run a child command; inherit the console unless capture=True.

    Returns CompletedProcess (stdout/stderr filled only when capture=True).
    Raises ScriptError on nonzero exit when check=True (PS Invoke-Native).
    """
    completed = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        capture_output=capture,
        text=capture,
        encoding="utf-8" if capture else None,
        errors="replace" if capture else None,
        timeout=timeout,
    )
    if check and completed.returncode != 0:
        raise ScriptError("%s failed with exit code %d" % (args[0], completed.returncode))
    return completed


def popen_hidden(args, cwd=None, env=None, stdout_path=None):
    """Start a background process with no console window; return Popen.

    With stdout_path the child's stdout+stderr go to that file (append mode),
    mirroring PS Start-Process -RedirectStandardOutput/-Error pairs.
    """
    kwargs = {}
    if stdout_path is not None:
        kwargs["stdout"] = open(stdout_path, "ab")
        kwargs["stderr"] = subprocess.STDOUT
    if IS_WINDOWS:
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    return subprocess.Popen(args, cwd=cwd, env=env, **kwargs)


def kill_process_tree(pid):
    """Kill a process and its descendants (PS Process.Kill($true))."""
    if pid is None or pid <= 0:
        return
    if IS_WINDOWS:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        import signal

        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


def pids_listening_on_port(port):
    """Windows: PIDs with a socket in LISTENING state on the given port.

    Reads netstat -ano output (the PS Stop-HubByPort approach: kill by
    port-PID, never taskkill /IM, so an unrelated install is never hit).
    """
    if not IS_WINDOWS:
        raise ScriptError("pids_listening_on_port is Windows-only")
    out = subprocess.run(
        ["netstat", "-ano"], capture_output=True, text=True, errors="replace", check=False
    ).stdout
    pids = set()
    for line in out.splitlines():
        fields = line.split()
        if len(fields) >= 5 and fields[3].upper() == "LISTENING":
            local = fields[1]
            if local.endswith(":%d" % port):
                try:
                    pid = int(fields[4])
                except ValueError:
                    continue
                if pid > 0 and pid != os.getpid():
                    pids.add(pid)
    return sorted(pids)


def stop_hub_by_port(port):
    """Kill whatever listens on the port, return list of killed PIDs."""
    killed = []
    for pid in pids_listening_on_port(port):
        kill_process_tree(pid)
        killed.append(pid)
    return killed


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_request(method, url, headers=None, body=None, timeout=10.0, use_proxy=False):
    """Minimal REST helper; returns (status, response_bytes).

    use_proxy=False (default) bypasses any system proxy — hub calls are
    always local. Raises urllib.error.URLError on connection failures.
    """
    request = urllib.request.Request(url, data=body, method=method)
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    opener = _NO_PROXY_OPENER if not use_proxy else urllib.request.build_opener()
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def http_json(method, url, headers=None, body=None, timeout=10.0, use_proxy=False):
    """http_request + JSON decode; returns (status, parsed)."""
    status, data = http_request(method, url, headers=headers, body=body, timeout=timeout, use_proxy=use_proxy)
    parsed = None
    if data:
        try:
            parsed = json.loads(data.decode("utf-8"))
        except ValueError:
            parsed = None
    return status, parsed


def wait_for_http(url, timeout_s=30.0, poll_s=0.25, process=None, ok=lambda status: 200 <= status < 300):
    """Poll url until ok(status) or timeout; abort early if process exits.

    Mirrors the PS Wait-ForHub/Wait-ForHttpReady loops (120 tries x 250 ms).
    """
    import time

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise ScriptError("Hub exited early with code %s" % process.returncode)
        try:
            status, _ = http_request("GET", url, timeout=max(poll_s * 4, 2.0))
            if ok(status):
                return status
        except OSError:
            pass
        time.sleep(poll_s)
    raise ScriptError("Service did not become ready within %.0f seconds: %s" % (timeout_s, url))


def write_json(path, payload):
    """Write UTF-8 (no BOM) pretty JSON — PS ConvertTo-Json | Set-Content utf8."""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")


def write_text(path, text):
    """Write UTF-8 (no BOM) text with LF newlines."""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def copy_tree(src, dst):
    """Copy a directory tree over an existing destination (PS Copy-Item -Recurse -Force)."""
    shutil.copytree(src, dst, dirs_exist_ok=True)


def copy_glob(source_dir, pattern, dst):
    """Copy matching entries from source_dir into dst (PS Copy-Item <dir>\\* -Recurse)."""
    os.makedirs(dst, exist_ok=True)
    for entry in glob.glob(os.path.join(source_dir, pattern)):
        target = os.path.join(dst, os.path.basename(entry))
        if os.path.isdir(entry):
            shutil.copytree(entry, target, dirs_exist_ok=True)
        else:
            shutil.copy2(entry, target)


def child_env(**overrides):
    """os.environ copy plus overrides; None values remove the variable."""
    env = os.environ.copy()
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return env


def fail(message):
    """Print to stderr and exit 1 (PS Write-Error + implicit stop)."""
    print(message, file=sys.stderr)
    sys.exit(1)
