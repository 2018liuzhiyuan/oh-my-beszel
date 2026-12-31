#!/usr/bin/env python3
"""Faithful Python port of test/ps1/run-bulk-actions-e2e.ps1.

Boots a scratch Hub from source and verifies that systems imported via the
SSH host manager get a fingerprints token, and that token-less legacy
systems self-heal when the edit dialog is opened.

Flag mapping (PowerShell -> Python):
    [switch]$SkipBuild  ->  --skip-build  (argparse store_true, default False)
    (the PS script declares no other parameters)

Environment variables (mirrors the PS script exactly):
    GOEXPERIMENT   set to 'nojsonv2' around the hub build, restored after
    GOCACHE        set to test/artifacts/.go-build-cache around the hub
                   build, restored after
    BESZEL_E2E_BASE_URL, BESZEL_E2E_EMAIL, BESZEL_E2E_PASSWORD,
    BESZEL_E2E_OUTPUT_DIR
                   set for the Playwright run, restored/removed in the
                   finally block
    BESZEL_HUB_USER_EMAIL, BESZEL_HUB_USER_PASSWORD, BESZEL_HUB_APP_URL,
    BESZEL_HUB_CHECK_UPDATES
                   passed to the hub child process only
"""

import argparse
import os
import shutil
import subprocess
import threading
import time

import _lib

TEMP_PREFIX = "beszel-bulk-actions-e2e"


def _restore_env(name, previous):
    """Restore a process env variable; None removes it (PS $env: = $null)."""
    if previous is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous


def _resolve_npm():
    """npm is a .cmd shim on Windows that CreateProcess cannot spawn bare."""
    resolved = shutil.which("npm")
    if resolved is None:
        raise _lib.ScriptError("npm executable not found on PATH")
    return resolved


def _pump_stream(stream, sink):
    """Drain a child pipe into sink (PS StandardOutput.ReadToEndAsync)."""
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
    parser = argparse.ArgumentParser(
        description=(
            "Boot a scratch Hub from source and run the bulk-actions Playwright"
            " E2E suite (port of test/ps1/run-bulk-actions-e2e.ps1)."
        )
    )
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="skip the bun/go build steps and reuse the previously built hub binary",
    )
    options = parser.parse_args()

    repo_root = _lib.REPO_ROOT
    site_directory = os.path.join(repo_root, "internal", "site")
    e2e_directory = _lib.E2E_DIR
    output_directory = _lib.new_artifacts_dir("bulk-actions-e2e")
    temporary_directory = _lib.safe_temp_dir(TEMP_PREFIX)
    data_directory = os.path.join(temporary_directory, "data")
    hub_binary = os.path.join(temporary_directory, "beszel-bulk-actions-e2e.exe")
    hub_log = os.path.join(output_directory, "hub.log")
    playwright_cli = os.path.join(e2e_directory, "node_modules", "@playwright", "test", "cli.js")
    port = _lib.free_tcp_port()
    base_url = "http://127.0.0.1:%d" % port
    email = "bulk-actions-e2e@example.com"
    password = "Beszel-E2E-2026!"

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

            os.environ["GOEXPERIMENT"] = "nojsonv2"
            os.environ["GOCACHE"] = os.path.join(_lib.TEST_DIR, "artifacts", ".go-build-cache")
            _lib.run_native(["go", "build", "-o", hub_binary, r".\internal\cmd\hub"], cwd=repo_root)
            _restore_env("GOCACHE", previous_go_cache)
            _restore_env("GOEXPERIMENT", previous_go_experiment)
        if not os.path.exists(hub_binary):
            raise _lib.ScriptError(
                "Hub binary not found at %s; run without -SkipBuild first" % hub_binary
            )

        if not os.path.exists(playwright_cli):
            _lib.run_native([_resolve_npm(), "install", "--no-package-lock"], cwd=e2e_directory)

        hub_env = _lib.child_env(
            BESZEL_HUB_USER_EMAIL=email,
            BESZEL_HUB_USER_PASSWORD=password,
            BESZEL_HUB_APP_URL=base_url,
            BESZEL_HUB_CHECK_UPDATES="false",
        )
        spawn_kwargs = {}
        if _lib.IS_WINDOWS:
            spawn_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            hub_process = subprocess.Popen(
                [hub_binary, "--dir", data_directory, "serve", "--http", "127.0.0.1:%d" % port],
                cwd=temporary_directory,
                env=hub_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **spawn_kwargs,
            )
        except OSError as error:
            raise _lib.ScriptError("Failed to start hub process: %s" % error)
        pump_threads = [
            threading.Thread(
                target=_pump_stream, args=(hub_process.stdout, stdout_chunks), daemon=True
            ),
            threading.Thread(
                target=_pump_stream, args=(hub_process.stderr, stderr_chunks), daemon=True
            ),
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
                "bulk-actions.spec.ts",
                "--project=linux-chromium",
                "--max-failures=1",
                "--config=playwright.bulk-actions.config.ts",
            ],
            cwd=e2e_directory,
        )

        print("Bulk actions E2E passed. Evidence: %s" % output_directory)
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
