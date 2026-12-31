#!/usr/bin/env python3
"""Faithful Python port of test/ps1/run-cpu-state-alerts-e2e.ps1.

Builds the beszel hub (Go, with the frontend bundle), serves it on a free
loopback port with seeded admin credentials, then runs the Playwright
"cpu-state-alerts" E2E suite via node, capturing the hub log under
test/artifacts/cpu-state-alerts-e2e/<run id>/ and cleaning a guarded
%TEMP%/beszel-cpu-alert-e2e-<uuid> directory afterwards.

Flag mapping (PowerShell -> Python):
    [ValidateRange(1, 50)][int]$RepeatEach = 1   ->  --repeat-each N
                                                    (int, default 1; range
                                                    1..50 validated after parse
                                                    via parser.error)
    [switch]$SkipBuild                           ->  --skip-build
    [switch]$InstallBrowser                      ->  --install-browser

Behavior notes (mirrors of the PS1):
- Same defaults, paths, endpoints and poll budget: hub health is polled at
  $baseUrl/api/health 120 times x 250 ms (~30 s), aborting early when the hub
  process has exited; artifacts land in test/artifacts/cpu-state-alerts-e2e/
  <yyyyMMdd-HHmmss>; the temp workspace is %TEMP%/beszel-cpu-alert-e2e-<guid>,
  asserted safe before removal.
- Env vars mutated exactly like the PS1: GOEXPERIMENT=nojsonv2 and
  GOCACHE=test/artifacts/.go-build-cache around the go build (restored right
  after and again in finally); BESZEL_E2E_BASE_URL / BESZEL_E2E_EMAIL /
  BESZEL_E2E_PASSWORD / BESZEL_E2E_OUTPUT_DIR set for the Playwright run and
  restored (or removed when previously unset) in finally.
- The hub child gets BESZEL_HUB_USER_EMAIL / BESZEL_HUB_USER_PASSWORD /
  BESZEL_HUB_APP_URL / BESZEL_HUB_CHECK_UPDATES=false in its own environment,
  runs hidden with stdout/stderr captured to memory and combined into hub.log.
- Requires Python 3.8+, standard library only.
"""

import argparse
import os
import shutil
import subprocess
import threading
import time

import _lib

SUITE_NAME = "cpu-state-alerts-e2e"
TEMP_PREFIX = "beszel-cpu-alert-e2e"
HUB_EMAIL = "cpu-alert-e2e@example.com"
HUB_PASSWORD = "Beszel-E2E-2026!"
TEST_ENVIRONMENT_NAMES = (
    "BESZEL_E2E_BASE_URL",
    "BESZEL_E2E_EMAIL",
    "BESZEL_E2E_PASSWORD",
    "BESZEL_E2E_OUTPUT_DIR",
)
HEALTH_ATTEMPTS = 120
HEALTH_POLL_SECONDS = 0.25


def _parse_args(argv=None):
    """PS param() block -> argparse (see module docstring for the mapping)."""
    parser = argparse.ArgumentParser(
        description="Build the hub and run the cpu-state-alerts Playwright E2E "
        "suite (port of ps1/run-cpu-state-alerts-e2e.ps1)."
    )
    parser.add_argument(
        "--repeat-each",
        type=int,
        default=1,
        metavar="N",
        help="Playwright --repeat-each value, 1..50 (default: 1).",
    )
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="Skip the frontend 'bun run build' step.",
    )
    parser.add_argument(
        "--install-browser",
        action="store_true",
        help="Run 'playwright install chromium --no-shell' before the suite.",
    )
    parsed = parser.parse_args(argv)
    if not 1 <= parsed.repeat_each <= 50:
        parser.error("--repeat-each must be between 1 and 50")
    return parsed


def _restore_env(name, previous):
    """Restore a saved env var; remove it when it was previously unset
    (PS $env:X = $previous / [Environment]::SetEnvironmentVariable(name, $null))."""
    if previous is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous


def _start_pipe_reader(pipe):
    """Read a child pipe to EOF on a daemon thread (PS ReadToEndAsync).

    Returns (thread, sink) where sink collects the raw bytes read.
    """
    sink = []

    def _read():
        try:
            sink.append(pipe.read())
        except (OSError, ValueError):
            pass

    thread = threading.Thread(target=_read, daemon=True)
    thread.start()
    return thread, sink


def _decode_sink(sink):
    """Decode captured child output as UTF-8, tolerating stray bytes."""
    data = sink[0] if sink else b""
    if not data:
        return ""
    return data.decode("utf-8", "replace")


def _wait_for_hub(hub_process, base_url):
    """PS health loop: 120 attempts x 250 ms against /api/health.

    Aborts early when the hub process has exited; uses a short per-request
    timeout so the ~30 s budget holds even if a socket is accepted but never
    answered (PS GetAsync had a 100 s default request timeout).
    """
    healthy = False
    for _attempt in range(HEALTH_ATTEMPTS):
        if hub_process.poll() is not None:
            raise _lib.ScriptError(
                "Hub exited before becoming healthy with code %d" % hub_process.returncode
            )
        try:
            status, _ = _lib.http_request("GET", base_url + "/api/health", timeout=2.0)
            if 200 <= status < 300:
                healthy = True
                break
        except OSError:
            # The listener may not be ready yet.
            pass
        time.sleep(HEALTH_POLL_SECONDS)
    if not healthy:
        raise _lib.ScriptError("Hub did not become healthy within 30 seconds")


def _main(argv=None):
    script_args = _parse_args(argv)

    repo_root = _lib.REPO_ROOT
    site_directory = os.path.join(repo_root, "internal", "site")
    e2e_directory = _lib.E2E_DIR
    output_directory = _lib.new_artifacts_dir(SUITE_NAME)
    temporary_directory = _lib.safe_temp_dir(TEMP_PREFIX)
    data_directory = os.path.join(temporary_directory, "data")
    hub_binary = os.path.join(temporary_directory, "beszel-cpu-alert-e2e.exe")
    hub_log = os.path.join(output_directory, "hub.log")
    playwright_cli = os.path.join(
        e2e_directory, "node_modules", "@playwright", "test", "cli.js"
    )
    port = _lib.free_tcp_port()
    base_url = "http://127.0.0.1:%d" % port

    os.makedirs(data_directory, exist_ok=True)

    hub_process = None
    stdout_thread = None
    stderr_thread = None
    stdout_sink = []
    stderr_sink = []
    previous_go_experiment = os.environ.get("GOEXPERIMENT")
    previous_go_cache = os.environ.get("GOCACHE")
    previous_test_environment = {name: os.environ.get(name) for name in TEST_ENVIRONMENT_NAMES}

    try:
        if not script_args.skip_build:
            _lib.run_native(["bun", "run", "build"], cwd=site_directory)

        os.environ["GOEXPERIMENT"] = "nojsonv2"
        os.environ["GOCACHE"] = os.path.join(_lib.TEST_DIR, "artifacts", ".go-build-cache")
        _lib.run_native(
            ["go", "build", "-o", hub_binary, os.path.join("internal", "cmd", "hub")],
            cwd=repo_root,
        )
        _restore_env("GOCACHE", previous_go_cache)
        _restore_env("GOEXPERIMENT", previous_go_experiment)

        if not os.path.exists(playwright_cli):
            # npm is a .cmd shim on Windows, which CreateProcess cannot launch
            # by bare name; resolve it the way PowerShell does (bun/go/node are
            # plain .exe files found on PATH exactly like under PS).
            npm = shutil.which("npm") or "npm"
            _lib.run_native([npm, "install", "--no-package-lock"], cwd=e2e_directory)
        if script_args.install_browser:
            _lib.run_native(
                ["node", playwright_cli, "install", "chromium", "--no-shell"],
                cwd=e2e_directory,
            )

        hub_env = os.environ.copy()
        hub_env["BESZEL_HUB_USER_EMAIL"] = HUB_EMAIL
        hub_env["BESZEL_HUB_USER_PASSWORD"] = HUB_PASSWORD
        hub_env["BESZEL_HUB_APP_URL"] = base_url
        hub_env["BESZEL_HUB_CHECK_UPDATES"] = "false"

        popen_kwargs = {}
        if _lib.IS_WINDOWS:
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        hub_process = subprocess.Popen(
            [
                hub_binary,
                "--dir", data_directory,
                "serve",
                "--http", "127.0.0.1:%d" % port,
            ],
            cwd=temporary_directory,
            env=hub_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **popen_kwargs,
        )
        stdout_thread, stdout_sink = _start_pipe_reader(hub_process.stdout)
        stderr_thread, stderr_sink = _start_pipe_reader(hub_process.stderr)

        _wait_for_hub(hub_process, base_url)

        os.environ["BESZEL_E2E_BASE_URL"] = base_url
        os.environ["BESZEL_E2E_EMAIL"] = HUB_EMAIL
        os.environ["BESZEL_E2E_PASSWORD"] = HUB_PASSWORD
        os.environ["BESZEL_E2E_OUTPUT_DIR"] = output_directory
        playwright_arguments = [
            playwright_cli,
            "test",
            "cpu-state-alerts.spec.ts",
            "--project=linux-chromium",
            "--max-failures=1",
            "--config=playwright.cpu-state-alerts.config.ts",
            "--repeat-each=%d" % script_args.repeat_each,
        ]
        _lib.run_native(["node"] + playwright_arguments, cwd=e2e_directory)

        print("CPU state alerts E2E passed. Evidence: %s" % output_directory)
    finally:
        _restore_env("GOCACHE", previous_go_cache)
        _restore_env("GOEXPERIMENT", previous_go_experiment)
        for name in TEST_ENVIRONMENT_NAMES:
            _restore_env(name, previous_test_environment.get(name))

        if hub_process is not None:
            if hub_process.poll() is None:
                _lib.kill_process_tree(hub_process.pid)
                hub_process.wait()
            if stdout_thread is not None:
                stdout_thread.join()
            if stderr_thread is not None:
                stderr_thread.join()
            _lib.write_text(hub_log, _decode_sink(stdout_sink) + _decode_sink(stderr_sink))
            for pipe in (hub_process.stdout, hub_process.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

        _lib.remove_tree_safe(temporary_directory, TEMP_PREFIX)


if __name__ == "__main__":
    try:
        _main()
    except _lib.ScriptError as error:
        _lib.fail(str(error))
    except OSError as error:
        # Missing tool / spawn failure: PS would stop with a terminating error.
        _lib.fail(str(error))
