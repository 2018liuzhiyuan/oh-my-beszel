#!/usr/bin/env python3
"""Faithful Python port of ps1/run-logout-latency-e2e.ps1.

Thin wrapper: invokes the sibling run_readme_screenshots.py with the spec
pinned to logout-latency.spec.ts and all other flags forwarded.

Flag mapping (PowerShell -> argparse):
    [int]$RepeatEach = 1 (1..50) -> --repeat-each   (int, default 1, validated 1..50)
    [switch]$SkipBuild           -> --skip-build    (store_true)
    [switch]$InstallBrowser      -> --install-browser (store_true)

The PS original ran the sibling in-process (`& script`), so a failing
sibling failed the wrapper via its own exit; here the sibling runs as a
child process and its exit code is propagated verbatim.
"""

import argparse
import os
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description="Logout latency E2E (wraps run_readme_screenshots.py).")
    parser.add_argument("--repeat-each", type=int, default=1, help="Repeat each test N times (1..50)")
    parser.add_argument("--skip-build", action="store_true", help="Skip the frontend/hub build stage")
    parser.add_argument("--install-browser", action="store_true", help="Install the Playwright browser first")
    args = parser.parse_args()
    if not 1 <= args.repeat_each <= 50:
        parser.error("--repeat-each must be between 1 and 50")

    script_dir = os.path.dirname(os.path.abspath(__file__))
    sibling = os.path.join(script_dir, "run_readme_screenshots.py")
    command = [
        sys.executable,
        sibling,
        "--spec",
        "logout-latency.spec.ts",
        "--repeat-each",
        str(args.repeat_each),
    ]
    if args.skip_build:
        command.append("--skip-build")
    if args.install_browser:
        command.append("--install-browser")

    completed = subprocess.run(command, cwd=script_dir)
    sys.exit(completed.returncode)


if __name__ == "__main__":
    main()
