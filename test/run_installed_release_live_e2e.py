#!/usr/bin/env python3
"""Faithful Python port of ps1/run-installed-release-live-e2e.ps1.

Runs the installed-release live user-flow Playwright spec against an
already-running release hub (started manually), with two agent fixtures
serving as monitored systems, and deletes the fixture systems afterwards.

Flag mapping (PowerShell -> argparse):
    [string]$ReleaseDirectory -> --release-directory (required)
    [switch]$InstallBrowser -> --install-browser (store_true)
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402


class AgentFixture:
    def __init__(self, process, log_path, port):
        self.process = process
        self.log_path = log_path
        self.port = port
        self.output_chunks = []
        self.error_chunks = []
        self.threads = [
            threading.Thread(target=self._pump, args=(process.stdout, self.output_chunks), daemon=True),
            threading.Thread(target=self._pump, args=(process.stderr, self.error_chunks), daemon=True),
        ]
        for thread in self.threads:
            thread.start()

    @staticmethod
    def _pump(stream, sink):
        try:
            for chunk in iter(lambda: stream.read(65536), b""):
                sink.append(chunk)
        except OSError:
            pass

    def log_text(self):
        text = b"".join(self.output_chunks).decode("utf-8", "replace") + b"".join(
            self.error_chunks
        ).decode("utf-8", "replace")
        return text


def hub_api(path, method="GET", headers=None, body=None, timeout=15.0):
    """PS Invoke-HubApi: (status, body-text); JSON body objects are serialized."""
    payload = None
    if body is not None:
        payload = body if isinstance(body, str) else json.dumps(body, separators=(",", ":"))
    request_headers = dict(headers or {})
    if payload is not None:
        request_headers.setdefault("Content-Type", "application/json")
    status, data = _lib.http_request(method, base_url + path, headers=request_headers, body=payload, timeout=timeout)
    return status, (data or b"").decode("utf-8", "replace")


def wait_for_hub():
    """PS Wait-ForHub: 30 s budget, 2 s per-request timeout, 300 ms sleep."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            status, _body = hub_api("/api/health", timeout=2.0)
            if status == 200:
                return
        except OSError:
            time.sleep(0.3)
    raise _lib.ScriptError("Release Hub did not become healthy at %s" % base_url)


def start_agent_fixture(binary, port, public_key, data_directory, log_path):
    """PS Start-AgentFixture: env-driven agent, 20 s listen-or-die window."""
    os.makedirs(data_directory, exist_ok=True)
    environment = _lib.child_env(
        KEY=public_key,
        LISTEN="127.0.0.1:%d" % port,
        DATA_DIR=data_directory,
    )
    spawn_kwargs = {"creationflags": _lib._CREATE_NO_WINDOW} if _lib.IS_WINDOWS else {}
    try:
        process = subprocess.Popen(
            [binary],
            cwd=data_directory,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **spawn_kwargs,
        )
    except OSError as error:
        raise _lib.ScriptError("Unable to start Agent fixture on port %d: %s" % (port, error))
    fixture = AgentFixture(process, log_path, port)
    deadline = time.monotonic() + 20
    listening = False
    while time.monotonic() < deadline:
        time.sleep(0.25)
        if process.poll() is not None:
            break
        if str(port) in _lib.pids_listening_on_port(port) or _port_owned_by(port, process.pid):
            listening = True
            break
    if process.poll() is not None or not listening:
        if process.poll() is None:
            _lib.kill_process_tree(process.pid)
            process.wait()
        for thread in fixture.threads:
            thread.join(timeout=5)
        log = fixture.log_text()
        _lib.write_text(log_path, log)
        raise _lib.ScriptError("Agent fixture failed to listen on port %d. Log: %s" % (port, log))
    return fixture


def _port_owned_by(port, pid):
    return pid in _lib.pids_listening_on_port(port)


def stop_agent_fixture(fixture):
    """PS Stop-AgentFixture: kill, drain output, persist the log."""
    if fixture is None:
        return
    process = fixture.process
    if process.poll() is None:
        _lib.kill_process_tree(process.pid)
        process.wait()
    for thread in fixture.threads:
        thread.join(timeout=5)
    _lib.write_text(fixture.log_path, fixture.log_text())


def main():
    global base_url

    parser = argparse.ArgumentParser(description="Live user-flow E2E against an installed release hub.")
    parser.add_argument(
        "--release-directory",
        required=True,
        help="Extracted release directory holding config.json, app\\beszel.exe and Monitor.exe",
    )
    parser.add_argument("--install-browser", action="store_true", help="Install the Playwright chromium browser")
    options = parser.parse_args()

    repo_root = _lib.REPO_ROOT
    release = os.path.abspath(options.release_directory)
    if not os.path.isdir(release):
        raise _lib.ScriptError("Release directory not found: %s" % release)
    config_path = os.path.join(release, "config.json")
    hub_binary = os.path.join(release, "app", "beszel.exe")
    monitor = os.path.join(release, "Monitor.exe")
    e2e_directory = _lib.E2E_DIR
    playwright_cli = os.path.join(e2e_directory, "node_modules", "@playwright", "test", "cli.js")
    spec = os.path.join(e2e_directory, "specs", "installed-release-live-user-flow.spec.ts")
    for required in (config_path, hub_binary, monitor, spec):
        if not os.path.isfile(required):
            raise _lib.ScriptError("Required file not found: %s" % required)

    with open(config_path, "r", encoding="utf-8-sig") as handle:
        config = json.load(handle)
    host_name = str(config.get("host") or "127.0.0.1")
    port = int(config.get("port") or 8090)
    if host_name not in ("127.0.0.1", "localhost"):
        raise _lib.ScriptError("Live release E2E only accepts a loopback Hub, got %s" % host_name)
    base_url = "http://127.0.0.1:%d" % port
    email = str(config.get("hub", {}).get("userEmail") or "")
    password = str(config.get("hub", {}).get("userPassword") or "")
    if not email or not password:
        raise _lib.ScriptError("config.json must contain hub.userEmail and hub.userPassword for browser login")

    owner_pids = _lib.pids_listening_on_port(port)
    if not owner_pids:
        raise _lib.ScriptError("Start this release Hub before running the live E2E: %s" % base_url)
    # the port owner must be the release hub binary (PS Get-Process path check)
    owner_path = _ps_process_path(owner_pids[0])
    if owner_path is None or owner_path.lower() != os.path.realpath(hub_binary).lower():
        raise _lib.ScriptError("Port %d belongs to %s, not %s" % (port, owner_path, hub_binary))
    wait_for_hub()

    auth_payload = {"identity": email, "password": password}
    status, body = hub_api("/api/collections/users/auth-with-password", method="POST", body=auth_payload)
    if status != 200:
        status, body = hub_api(
            "/api/collections/_superusers/auth-with-password", method="POST", body=auth_payload
        )
    if status != 200:
        raise _lib.ScriptError("Unable to authenticate to release Hub (status %d)" % status)
    token = str((json.loads(body) or {}).get("token") or "")
    info_status, info_body = hub_api("/api/beszel/info", headers={"Authorization": token})
    if info_status != 200:
        raise _lib.ScriptError("Unable to read Hub public key (status %d)" % info_status)
    public_key = str((json.loads(info_body) or {}).get("key") or "")
    if not re.match(r"^ssh-ed25519 [A-Za-z0-9+/=]+", public_key):
        raise _lib.ScriptError("Hub returned an invalid public key")

    run_id = _lib.timestamp_run_id()
    output_directory = os.path.join(_lib.TEST_DIR, "artifacts", "installed-release-live-e2e", run_id)
    agent_binary = os.path.join(output_directory, "beszel-agent.exe")
    agent_port_a = _lib.free_tcp_port()
    agent_port_b = _lib.free_tcp_port()
    while agent_port_b == agent_port_a:
        agent_port_b = _lib.free_tcp_port()
    system_name = "release-live-%s" % run_id
    fixtures = []
    environment_names = (
        "BESZEL_E2E_BASE_URL",
        "BESZEL_E2E_EMAIL",
        "BESZEL_E2E_PASSWORD",
        "BESZEL_E2E_OUTPUT_DIR",
        "BESZEL_E2E_SYSTEM_NAME",
        "BESZEL_E2E_AGENT_PORT_A",
        "BESZEL_E2E_AGENT_PORT_B",
    )
    previous_environment = {name: os.environ.get(name) for name in environment_names}

    os.makedirs(output_directory, exist_ok=True)
    try:
        os.environ["GOEXPERIMENT"] = "nojsonv2"
        _lib.run_native(
            [
                "go",
                "build",
                "-trimpath",
                "-ldflags",
                "-s -w",
                "-o",
                agent_binary,
                "./internal/cmd/agent",
            ],
            cwd=repo_root,
        )
        fixtures.append(
            start_agent_fixture(
                agent_binary,
                agent_port_a,
                public_key,
                os.path.join(output_directory, "agent-a-data"),
                os.path.join(output_directory, "agent-a.log"),
            )
        )
        fixtures.append(
            start_agent_fixture(
                agent_binary,
                agent_port_b,
                public_key,
                os.path.join(output_directory, "agent-b-data"),
                os.path.join(output_directory, "agent-b.log"),
            )
        )

        if not os.path.isfile(playwright_cli):
            npm = shutil.which("npm")
            if npm is None:
                raise _lib.ScriptError("npm not found on PATH")
            _lib.run_native([npm, "install", "--no-package-lock"], cwd=e2e_directory)
        if options.install_browser:
            _lib.run_native(["node", playwright_cli, "install", "chromium"], cwd=e2e_directory)

        os.environ["BESZEL_E2E_BASE_URL"] = base_url
        os.environ["BESZEL_E2E_EMAIL"] = email
        os.environ["BESZEL_E2E_PASSWORD"] = password
        os.environ["BESZEL_E2E_OUTPUT_DIR"] = output_directory
        os.environ["BESZEL_E2E_SYSTEM_NAME"] = system_name
        os.environ["BESZEL_E2E_AGENT_PORT_A"] = str(agent_port_a)
        os.environ["BESZEL_E2E_AGENT_PORT_B"] = str(agent_port_b)
        _lib.run_native(
            [
                "node",
                playwright_cli,
                "test",
                "installed-release-live-user-flow.spec.ts",
                "--project=linux-chromium",
                "--max-failures=1",
                "--config=playwright.config.ts",
            ],
            cwd=e2e_directory,
        )

        _lib.write_json(
            os.path.join(output_directory, "run-summary.json"),
            {
                "runId": run_id,
                "releaseDirectory": release,
                "baseUrl": base_url,
                "systemName": system_name,
                "agentPorts": [agent_port_a, agent_port_b],
                "completed": True,
            },
        )
        print("Installed release live E2E passed. Evidence: %s" % output_directory)
    finally:
        for fixture in fixtures:
            stop_agent_fixture(fixture)
        for name in environment_names:
            previous = previous_environment[name]
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous
        query_filter = urllib.parse.quote("name ~ '%s'" % system_name, safe="")
        try:
            records_status, records_body = hub_api(
                "/api/collections/systems/records?filter=%s&perPage=20" % query_filter,
                headers={"Authorization": token},
            )
            if records_status == 200:
                for record in (json.loads(records_body) or {}).get("items") or []:
                    if str(record.get("name") or "").startswith(system_name):
                        hub_api(
                            "/api/collections/systems/records/%s" % record.get("id"),
                            method="DELETE",
                            headers={"Authorization": token},
                        )
        except OSError as error:
            print("Fixture cleanup failed: %s" % error, file=sys.stderr)


def _ps_process_path(pid):
    """Path of a running process via in-box PowerShell (PS Get-Process .Path)."""
    completed = subprocess.run(
        [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "(Get-Process -Id %d -ErrorAction SilentlyContinue).Path" % pid,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return completed.stdout.strip() or None


if __name__ == "__main__":
    try:
        main()
    except _lib.ScriptError as error:
        _lib.fail(str(error))
