#!/usr/bin/env python3
"""Faithful Python port of ps1/run-chaos-e2e.ps1.

Chaos / high-frequency UI soak test against the freshly built release
package: rapid page navigation, repeated add-system dialog opens verifying
the SSH config auto-read (~/.ssh/config on Windows), view/language/theme
toggling. Fails on any page error, failed ssh-hosts read, or broken nav.

Flag mapping (PowerShell -> argparse):
    [int]$Rounds = 6 (1..20) -> --rounds (int, default 6, validated 1..20)

Deviations: hub health failure messages are worded like the shared
_lib.wait_for_http helper instead of the PS originals (same 120x250ms
budget, same early abort when the hub process exits).
"""

import argparse
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402

TEMP_PREFIX = "beszel-chaos-e2e"


def main():
    parser = argparse.ArgumentParser(description="Chaos / high-frequency UI soak test against the release package.")
    parser.add_argument("--rounds", type=int, default=6, help="Chaos rounds (1..20)")
    args = parser.parse_args()
    if not 1 <= args.rounds <= 20:
        parser.error("--rounds must be between 1 and 20")

    repo_root = _lib.REPO_ROOT
    e2e_directory = _lib.E2E_DIR
    run_id = _lib.timestamp_run_id()
    output_directory = os.path.join(_lib.TEST_DIR, "artifacts", "chaos-e2e", run_id)
    temporary_directory = _lib.safe_temp_dir(TEMP_PREFIX)
    package_source = os.path.join(repo_root, "build", "windows")
    playwright_cli = os.path.join(e2e_directory, "node_modules", "@playwright", "test", "cli.js")

    os.makedirs(output_directory, exist_ok=True)
    email = "chaos-e2e@example.com"
    password = "Beszel-E2E-2026!"
    port = _lib.free_tcp_port()
    base_url = "http://127.0.0.1:%d" % port

    hub_process = None
    test_environment_names = (
        "BESZEL_E2E_BASE_URL",
        "BESZEL_E2E_EMAIL",
        "BESZEL_E2E_PASSWORD",
        "BESZEL_E2E_OUTPUT_DIR",
        "BESZEL_CHAOS_ROUNDS",
    )
    previous_environment = {name: os.environ.get(name) for name in test_environment_names}
    try:
        # fresh-device copy of the release package
        _lib.copy_glob(package_source, "*", temporary_directory)
        _lib.write_json(
            os.path.join(temporary_directory, "config.json"),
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
            [os.path.join(temporary_directory, "Monitor.exe"), "hub"],
            cwd=temporary_directory,
            stdout_path=os.devnull,
        )

        _lib.wait_for_http(base_url + "/api/health", timeout_s=30.0, poll_s=0.25, process=hub_process)

        os.environ["BESZEL_E2E_BASE_URL"] = base_url
        os.environ["BESZEL_E2E_EMAIL"] = email
        os.environ["BESZEL_E2E_PASSWORD"] = password
        os.environ["BESZEL_E2E_OUTPUT_DIR"] = output_directory
        os.environ["BESZEL_CHAOS_ROUNDS"] = str(args.rounds)
        _lib.run_native(
            [
                "node",
                playwright_cli,
                "test",
                "chaos-navigation.spec.ts",
                "--project=linux-chromium",
                "--config=playwright.bulk-actions.config.ts",
            ],
            cwd=e2e_directory,
        )

        print("Chaos E2E passed. Evidence: %s" % output_directory)
    finally:
        for name in test_environment_names:
            previous = previous_environment[name]
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous

        if hub_process is not None and hub_process.poll() is None:
            _lib.kill_process_tree(hub_process.pid)
            hub_process.wait()
        package_hub_log = os.path.join(temporary_directory, "app", "hub.log")
        if os.path.isfile(package_hub_log):
            os.makedirs(output_directory, exist_ok=True)
            try:
                shutil.copy2(package_hub_log, os.path.join(output_directory, "hub.log"))
            except OSError:
                pass
        _lib.remove_tree_safe(temporary_directory, TEMP_PREFIX)


if __name__ == "__main__":
    try:
        main()
    except _lib.ScriptError as error:
        _lib.fail(str(error))
