#!/usr/bin/env python3
"""Faithful Python port of ps1/run-wsl.ps1.

Drives the WSL compatibility build (test/build-wsl.sh) and, unless skipped,
the Linux browser E2E (test/run-linux-browser-e2e.sh) through wsl.exe.

Flag mapping (PowerShell -> argparse):
    -Distribution 'Ubuntu'      -> --distribution  (default 'Ubuntu')
    -Proxy ''                   -> --proxy         (default '')
    -GoProxy 'https://...'      -> --go-proxy      (default 'https://proxy.golang.org,direct')
    -NoBootstrap                -> --no-bootstrap  (store_true)
    -SkipBrowserE2E             -> --skip-browser-e2e (store_true)

The second wsl.exe invocation reuses the first argument list with only the
last element swapped (mirroring the PS `$nativeArgs[-1] = ...` mutation).
"""

import argparse
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description="Run the WSL compatibility build and Linux browser E2E.")
    parser.add_argument("--distribution", default="Ubuntu", help="WSL distribution to use")
    parser.add_argument("--proxy", default="", help="HTTP proxy handed to the Linux side")
    parser.add_argument("--go-proxy", default="https://proxy.golang.org,direct", help="GOPROXY for the Linux build")
    parser.add_argument("--no-bootstrap", action="store_true", help="Require preinstalled Linux toolchains")
    parser.add_argument("--skip-browser-e2e", action="store_true", help="Skip the Linux browser E2E stage")
    args = parser.parse_args()

    wsl_exe = shutil.which("wsl.exe")
    if not wsl_exe:
        _lib.fail("wsl.exe not found on PATH")

    native_args = [
        "--distribution",
        args.distribution,
        "--cd",
        _lib.REPO_ROOT,
        "--exec",
        "env",
        "BESZEL_WSL_GOPROXY=%s" % args.go_proxy,
    ]
    if args.proxy:
        native_args.append("BESZEL_WSL_PROXY=%s" % args.proxy)
    if args.no_bootstrap:
        native_args.append("BESZEL_WSL_BOOTSTRAP=0")
    native_args += [
        "bash",
        "./test/build-wsl.sh",
    ]

    completed = subprocess.run([wsl_exe] + native_args, cwd=_lib.REPO_ROOT)
    exit_code = completed.returncode
    if exit_code != 0:
        print("WSL compatibility build failed with exit code %d." % exit_code, file=sys.stderr)

    if not args.skip_browser_e2e:
        native_args[-1] = "./test/run-linux-browser-e2e.sh"
        completed = subprocess.run([wsl_exe] + native_args, cwd=_lib.REPO_ROOT)
        exit_code = completed.returncode
        if exit_code != 0:
            print("WSL Linux browser E2E failed with exit code %d." % exit_code, file=sys.stderr)

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
