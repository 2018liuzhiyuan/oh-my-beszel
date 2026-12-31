#!/usr/bin/env python3
"""Faithful Python port of ps1/run-status-reason-e2e.ps1.

Boots the Hub the way a release user gets it (build\\windows package +
Monitor.exe native hub mode) and runs the browser scenarios against it.
--from-source falls back to a plain `go build` exe for quick dev iterations.

Flag mapping (PowerShell -> argparse):
    [int]$RepeatEach = 1 (1..50) -> --repeat-each (int, default 1, validated 1..50)
    [switch]$SkipBuild      -> --skip-build
    [switch]$InstallBrowser -> --install-browser
    [switch]$FromSource     -> --from-source

Deviations: `npm` resolved via shutil.which on Windows (.cmd shim); go
package path uses os.path.join instead of `.\\`.
"""

import argparse
import os
import shutil
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402

TEMP_PREFIX = "beszel-status-reason-e2e"


def _restore_env(name, previous):
    if previous is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous


def _pump_stream(stream, sink):
    try:
        for chunk in iter(lambda: stream.read(65536), b""):
            sink.append(chunk)
    except OSError:
        pass


def _wait_for_hub_health(base_url, hub_process):
    """PS health loop: 120 attempts x 250 ms against /api/health."""
    for _attempt in range(120):
        if hub_process.poll() is not None:
            raise _lib.ScriptError(
                "Hub exited before becoming healthy with code %s" % hub_process.returncode
            )
        try:
            status, _body = _lib.http_request("GET", base_url + "/api/health")
            if 200 <= status < 300:
                return
        except OSError:
            # The listener may not be ready yet.
            pass
        time.sleep(0.25)
    raise _lib.ScriptError("Hub did not become healthy within 30 seconds")


def main():
    parser = argparse.ArgumentParser(description="Status reason + hub health E2E against a release-style hub.")
    parser.add_argument("--repeat-each", type=int, default=1, help="Repeat each test N times (1..50)")
    parser.add_argument("--skip-build", action="store_true", help="Skip frontend/package build steps")
    parser.add_argument("--install-browser", action="store_true", help="Install the Playwright chromium browser")
    parser.add_argument(
        "--from-source",
        action="store_true",
        help="Boot a plain go-build dev exe instead of the release package",
    )
    options = parser.parse_args()
    if not 1 <= options.repeat_each <= 50:
        parser.error("--repeat-each must be between 1 and 50")

    repo_root = _lib.REPO_ROOT
    site_directory = os.path.join(repo_root, "internal", "site")
    e2e_directory = _lib.E2E_DIR
    run_id = _lib.timestamp_run_id()
    output_directory = os.path.join(_lib.TEST_DIR, "artifacts", "status-reason-e2e", run_id)
    temporary_directory = _lib.safe_temp_dir(TEMP_PREFIX)
    data_directory = os.path.join(temporary_directory, "data")
    hub_binary = os.path.join(temporary_directory, "beszel-status-reason-e2e.exe")
    package_directory = os.path.join(temporary_directory, "pkg")
    package_source = os.path.join(repo_root, "build", "windows")
    hub_log = os.path.join(output_directory, "hub.log")
    playwright_cli = os.path.join(e2e_directory, "node_modules", "@playwright", "test", "cli.js")
    port = _lib.free_tcp_port()
    base_url = "http://127.0.0.1:%d" % port
    email = "status-reason-e2e@example.com"
    password = "Beszel-E2E-2026!"

    os.makedirs(output_directory, exist_ok=True)
    os.makedirs(data_directory, exist_ok=True)

    hub_process = None
    pump_threads = []
    stdout_chunks = []
    stderr_chunks = []
    previous_go_experiment = os.environ.get("GOEXPERIMENT")
    previous_go_cache = os.environ.get("GOCACHE")
    test_environment_names = (
        "BESZEL_E2E_BASE_URL",
        "BESZEL_E2E_EMAIL",
        "BESZEL_E2E_PASSWORD",
        "BESZEL_E2E_OUTPUT_DIR",
    )
    previous_test_environment = {name: os.environ.get(name) for name in test_environment_names}

    try:
        if not options.skip_build:
            _lib.run_native(["bun", "run", "build"], cwd=site_directory)

        if options.from_source:
            os.environ["GOEXPERIMENT"] = "nojsonv2"
            os.environ["GOCACHE"] = os.path.join(_lib.TEST_DIR, "artifacts", ".go-build-cache")
            _lib.run_native(
                ["go", "build", "-o", hub_binary, os.path.join("internal", "cmd", "hub")],
                cwd=repo_root,
            )
            _restore_env("GOCACHE", previous_go_cache)
            _restore_env("GOEXPERIMENT", previous_go_experiment)
        else:
            if not os.path.isfile(os.path.join(package_source, "app", "beszel.exe")) or not options.skip_build:
                pwsh_exe = shutil.which("pwsh")
                if pwsh_exe is None:
                    raise _lib.ScriptError("pwsh not found on PATH")
                _lib.run_native(
                    [pwsh_exe, "-NoLogo", "-NoProfile", "-File", os.path.join(repo_root, "deploy", "windows", "build.ps1")],
                    cwd=repo_root,
                )

        if not os.path.isfile(playwright_cli):
            npm = shutil.which("npm")
            if npm is None:
                raise _lib.ScriptError("npm not found on PATH")
            _lib.run_native([npm, "install", "--no-package-lock"], cwd=e2e_directory)
        if options.install_browser:
            _lib.run_native(
                ["node", playwright_cli, "install", "chromium", "--no-shell"],
                cwd=e2e_directory,
            )

        if options.from_source:
            hub_environment = _lib.child_env(
                BESZEL_HUB_USER_EMAIL=email,
                BESZEL_HUB_USER_PASSWORD=password,
                BESZEL_HUB_APP_URL=base_url,
                BESZEL_HUB_CHECK_UPDATES="false",
            )
            spawn_kwargs = {"creationflags": _lib._CREATE_NO_WINDOW} if _lib.IS_WINDOWS else {}
            hub_process = subprocess.Popen(
                [hub_binary, "--dir", data_directory, "serve", "--http", "127.0.0.1:%d" % port],
                cwd=temporary_directory,
                env=hub_environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **spawn_kwargs,
            )
            pump_threads = [
                threading.Thread(target=_pump_stream, args=(hub_process.stdout, stdout_chunks), daemon=True),
                threading.Thread(target=_pump_stream, args=(hub_process.stderr, stderr_chunks), daemon=True),
            ]
            for thread in pump_threads:
                thread.start()
        else:
            # fresh-device copy of the release package, configured like a user would
            os.makedirs(package_directory, exist_ok=True)
            _lib.copy_glob(package_source, "*", package_directory)
            _lib.write_json(
                os.path.join(package_directory, "config.json"),
                {
                    "host": "127.0.0.1",
                    "port": port,
                    "hub": {
                        "userEmail": email,
                        "userPassword": password,
                        "autoLogin": email,
                        "checkUpdates": False,
                    },
                },
            )
            hub_process = _lib.popen_hidden(
                [os.path.join(package_directory, "Monitor.exe"), "hub"],
                cwd=package_directory,
            )

        _wait_for_hub_health(base_url, hub_process)

        os.environ["BESZEL_E2E_BASE_URL"] = base_url
        os.environ["BESZEL_E2E_EMAIL"] = email
        os.environ["BESZEL_E2E_PASSWORD"] = password
        os.environ["BESZEL_E2E_OUTPUT_DIR"] = output_directory
        _lib.run_native(
            [
                "node",
                playwright_cli,
                "test",
                "status-reason.spec.ts",
                "hub-health.spec.ts",
                "--project=linux-chromium",
                "--max-failures=1",
                "--config=playwright.status-reason.config.ts",
                "--repeat-each=%d" % options.repeat_each,
            ],
            cwd=e2e_directory,
        )

        print("Status reason E2E passed. Evidence: %s" % output_directory)
    finally:
        _restore_env("GOCACHE", previous_go_cache)
        _restore_env("GOEXPERIMENT", previous_go_experiment)
        for name in test_environment_names:
            _restore_env(name, previous_test_environment[name])

        if hub_process is not None:
            if hub_process.poll() is None:
                _lib.kill_process_tree(hub_process.pid)
                hub_process.wait()
            for thread in pump_threads:
                thread.join()
            hub_log_text = b"".join(stdout_chunks).decode("utf-8", "replace") + b"".join(
                stderr_chunks
            ).decode("utf-8", "replace")
            _lib.write_text(hub_log, hub_log_text + "\n")
            for stream in (hub_process.stdout, hub_process.stderr):
                if stream is not None:
                    stream.close()
        # package mode: keep the hub's own log as evidence alongside the captured stream
        package_hub_log = os.path.join(package_directory, "app", "hub.log")
        if os.path.isfile(package_hub_log):
            try:
                shutil.copy2(package_hub_log, os.path.join(output_directory, "package-hub.log"))
            except OSError:
                pass

        _lib.assert_safe_temp_dir(temporary_directory, TEMP_PREFIX)
        for _attempt in range(5):
            if not os.path.isdir(temporary_directory):
                break
            shutil.rmtree(temporary_directory, ignore_errors=True)
            if os.path.isdir(temporary_directory):
                time.sleep(1)
        if os.path.isdir(temporary_directory):
            raise _lib.ScriptError(
                "temporary release directory is still locked: %s" % temporary_directory
            )


if __name__ == "__main__":
    try:
        main()
    except _lib.ScriptError as error:
        _lib.fail(str(error))
