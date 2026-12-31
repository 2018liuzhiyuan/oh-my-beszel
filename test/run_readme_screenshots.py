#!/usr/bin/env python3
"""Faithful Python port of ps1/run-readme-screenshots.ps1.

Builds the frontend + a scratch hub, seeds a demo SSH config and a superuser,
then runs one of the screenshot/route Playwright specs against it.

Flag mapping (PowerShell -> argparse):
    [int]$RepeatEach = 1 (1..50) -> --repeat-each (int, default 1, validated 1..50)
    [string]$Spec = 'readme-screenshots.spec.ts' (ValidateSet) -> --spec
        (choices: readme-screenshots.spec.ts, system-name-routes.spec.ts,
        logout-latency.spec.ts)
    [switch]$SkipBuild      -> --skip-build
    [switch]$InstallBrowser -> --install-browser

Deviations: `npm` resolved via shutil.which on Windows (.cmd shim); hub
health failure messages use the PS wording via a local wait helper.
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

TEMP_PREFIX = "beszel-readme-shots"

DEMO_SSH_CONFIG = """Host demo-gpu-03
  HostName 192.0.2.41
  User demo
Host demo-gpu-04
  HostName 192.0.2.42
  User demo
Host demo-worker-02
  HostName 192.0.2.51
  User demo
Host demo-storage-02
  HostName 192.0.2.61
  User demo
"""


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
    parser = argparse.ArgumentParser(description="Run a screenshot/route Playwright spec against a scratch hub.")
    parser.add_argument("--repeat-each", type=int, default=1, help="Repeat each test N times (1..50)")
    parser.add_argument(
        "--spec",
        default="readme-screenshots.spec.ts",
        choices=[
            "readme-screenshots.spec.ts",
            "system-name-routes.spec.ts",
            "logout-latency.spec.ts",
        ],
        help="Playwright spec file to run",
    )
    parser.add_argument("--skip-build", action="store_true", help="Skip the bun frontend build")
    parser.add_argument("--install-browser", action="store_true", help="Install the Playwright chromium browser")
    options = parser.parse_args()
    if not 1 <= options.repeat_each <= 50:
        parser.error("--repeat-each must be between 1 and 50")

    repo_root = _lib.REPO_ROOT
    site_directory = os.path.join(repo_root, "internal", "site")
    e2e_directory = _lib.E2E_DIR
    run_id = _lib.timestamp_run_id()
    output_directory = os.path.join(_lib.TEST_DIR, "artifacts", "readme-screenshots-%s" % run_id)
    temporary_directory = _lib.safe_temp_dir(TEMP_PREFIX)
    data_directory = os.path.join(temporary_directory, "data")
    hub_binary = os.path.join(temporary_directory, "beszel-readme-shots.exe")
    hub_log = os.path.join(output_directory, "hub.log")
    playwright_cli = os.path.join(e2e_directory, "node_modules", "@playwright", "test", "cli.js")
    port = _lib.free_tcp_port()
    base_url = "http://127.0.0.1:%d" % port
    email = "demo@example.com"
    password = "Beszel-E2E-2026!"

    os.makedirs(output_directory, exist_ok=True)
    os.makedirs(data_directory, exist_ok=True)

    _lib.write_text(os.path.join(temporary_directory, "demo-ssh-config"), DEMO_SSH_CONFIG)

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
        "BESZEL_HUB_USER_EMAIL",
        "BESZEL_HUB_USER_PASSWORD",
    )
    previous_test_environment = {name: os.environ.get(name) for name in test_environment_names}

    try:
        if not options.skip_build:
            _lib.run_native(["bun", "run", "build"], cwd=site_directory)

        os.environ["GOEXPERIMENT"] = "nojsonv2"
        os.environ["GOCACHE"] = os.path.join(_lib.TEST_DIR, "artifacts", ".go-build-cache")
        _lib.run_native(
            ["go", "build", "-o", hub_binary, os.path.join("internal", "cmd", "hub")],
            cwd=repo_root,
        )
        _restore_env("GOCACHE", previous_go_cache)
        _restore_env("GOEXPERIMENT", previous_go_experiment)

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

        os.environ["BESZEL_HUB_USER_EMAIL"] = email
        os.environ["BESZEL_HUB_USER_PASSWORD"] = password
        _lib.run_native(
            [
                hub_binary,
                "--dir",
                data_directory,
                "superuser",
                "upsert",
                "screenshots@example.com",
                password,
            ],
            cwd=temporary_directory,
        )

        hub_environment = _lib.child_env(
            BESZEL_HUB_USER_EMAIL=email,
            BESZEL_HUB_USER_PASSWORD=password,
            BESZEL_HUB_APP_URL=base_url,
            BESZEL_HUB_CHECK_UPDATES="false",
            SSH_CONFIG_PATH="demo-ssh-config",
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
                options.spec,
                "--project=linux-chromium",
                "--max-failures=1",
                "--config=playwright.readme-screenshots.config.ts",
                "--repeat-each=%d" % options.repeat_each,
            ],
            cwd=e2e_directory,
        )

        print("%s passed. Evidence: %s" % (options.spec, output_directory))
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

        _lib.remove_tree_safe(temporary_directory, TEMP_PREFIX)


if __name__ == "__main__":
    try:
        main()
    except _lib.ScriptError as error:
        _lib.fail(str(error))
