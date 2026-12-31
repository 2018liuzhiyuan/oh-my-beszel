# Automated test suite

## Entry point

`test/test.sh` is the single entry point. It first regex-matches every script
under `test/` except itself (top level plus the archived `ps1/` originals;
generated directories are skipped) and syntax-validates each one — `*.py` via
`py_compile`, `*.sh` via `bash -n` plus a CRLF check, `*.ps1` via the
PowerShell language parser — and then runs the strict Go suite:

```bash
bash test/test.sh               # validate every script, then the strict suite
bash test/test.sh --quick       # skip the race detector and active fuzzing
bash test/test.sh --validate-only
```

The strict suite continues after failures and checks:

1. compilation of every Go package with the `testing` build tag;
2. `go vet`, randomized uncached tests, coverage, and the race detector;
3. active fuzzing of SMART parsing, system JSON transport boundaries, and local tunnel port assignments;
4. latency, memory, and allocation budgets from `test/config.json`;
5. Windows amd64 builds of Hub, Agent, and Monitor, plus Linux Hub and Linux, FreeBSD, and Darwin Agent cross-builds;
6. frontend unit tests, TypeScript, Biome, and production build checks.

Every run writes isolated logs and binaries under `test/artifacts/<run-id>/`. JSON and Markdown reports are written under `test/reports/<run-id>/`, with `latest.json` and `latest.md` pointing to the newest result. `test/.last-run.json` records the latest report paths for automation.

The process exits with code `1` when any functional, race, build, frontend, fuzz, or performance stage fails. Packages without test files are reported as coverage warnings without hiding failures from other modules.

## Security and Port Regressions

Run the focused regression suite from the repository root on Windows:

```powershell
$env:GOEXPERIMENT = 'nojsonv2'
go test -tags=testing -shuffle=on -count=1 -timeout=120s ./agent ./internal/hub ./test/cmd/testrunner
go test -race -tags=testing -run '^TestWebSocketClient' -timeout=120s ./agent
go test -tags=testing -run '^$' -fuzz '^FuzzParseLocalPortAssignment$' -fuzztime=5s ./internal/hub
pwsh -NoProfile -File deploy/windows/hub/local-forward-stderr.test.ps1
pwsh -NoProfile -File deploy/windows/hub/local-forward-failures.test.ps1
```

The suite covers TLS and signature rejection, reconnect and close state,
OAuth signup restrictions and existing-account roles, literal SSH paths,
malformed port records, save failure recovery, and SSH process/log cleanup.
OAuth tests use a local provider fixture and execute the real API and internal
record creation flow. Fuzzing of port assignments also runs through the strict
entry point; `--quick` skips active fuzzing.

## Scenario runners (Python)

The scenario runners are Python scripts (CPython 3.8+, standard library
only) ported 1:1 from the original PowerShell orchestrators, which are kept
for reference under `test/ps1/`. Shared helpers live in `test/_lib.py`
(free-port allocation, guarded temp directories, no-proxy HTTP polling,
process-tree cleanup, kill-by-port-PID). Run them with `python` from the
repository root:

```bash
python test/run_chaos_e2e.py --rounds 6
```

## Full WSL Linux compatibility build

From Windows, run the complete build and compatibility matrix in the installed
Ubuntu WSL distribution:

```bash
python test/run_wsl.py
```

If Windows uses a localhost HTTP proxy, pass it explicitly. The Linux script
automatically replaces `127.0.0.1` or `localhost` with the WSL host gateway:

```bash
python test/run_wsl.py --proxy http://127.0.0.1:7899
```

The entry point invokes `test/build-wsl.sh`, which:

1. uses native Linux Go, Bun, and Node.js toolchains, bootstrapping versioned cached
   copies with pinned SHA-256 checks when they are missing;
2. copies the current worktree to an isolated Linux temporary directory so
   Linux dependencies never overwrite the Windows `node_modules` directory;
3. installs and builds the frontend, runs frontend tests, TypeScript, and
   Biome checks;
4. runs all Go tests and `go vet` under Linux;
5. builds native Linux Hub and Agent binaries, including the glibc/NVML Agent;
6. cross-builds Windows Hub, Agent, and Monitor binaries from WSL;
7. smoke-tests the Linux binaries and records file types and SHA-256 hashes.

Logs, environment metadata, checksums, and binaries are written to
`test/artifacts/wsl-<UTC timestamp>/`. Pass `--no-bootstrap` to require
preinstalled Linux Go 1.26.1+, Bun, and Node.js 22.12+ instead of downloading
cached toolchains.

After every successful run, stable Linux release files are also published to
`build/linux/`: `beszel`, `beszel-agent`, `beszel-agent-glibc`,
`sha256sums.txt`, `build-info.txt`, and `README.txt`.

By default, `run_wsl.py` then starts that Linux Hub in WSL and runs a real
Linux Chromium test suite. It performs high-frequency module navigation,
theme/language and command-palette interaction, all settings-page navigation,
and eight logout/login cycles. It also records light and dark screenshots of
the login page, home, containers, S.M.A.R.T., and every settings page at 375,
768, and 1280 pixel widths (60 screenshots total) under
`test/artifacts/linux-browser-<UTC timestamp>/`.

Use `--skip-browser-e2e` only when a build-only compatibility check is intended.
To rerun the browser suite against the already published Linux build, use:

```powershell
wsl.exe --distribution Ubuntu --cd "$PWD" --exec bash ./test/run-linux-browser-e2e.sh
```

The same scripts run directly on a native or remote Ubuntu host, without WSL:

```bash
cd ~/Code/beszel
BESZEL_WSL_GOPROXY=https://goproxy.cn,direct bash test/build-wsl.sh
bash test/run-linux-browser-e2e.sh
```

Omit `BESZEL_WSL_GOPROXY` when `https://proxy.golang.org` is reachable.

## Two-host live Linux monitoring E2E

To prove the full monitoring path with a real GPU server, run the Windows
orchestrator below. It does not use WSL. The Hub and Linux Chromium run on
`hub-node`, while the NVML Agent runs temporarily on
`gpu-node-a` and reports over WebSocket to the Hub:

```bash
python test/run_remote_live_e2e.py \
  --hub-host hub-node \
  --agent-host gpu-node-a \
  --hub-public-address 192.0.2.10 \
  --system-name gpu-node-a
```

The live scenario enables a permanent test universal token, verifies automatic
server registration, waits for real CPU/memory/disk/network meters, opens the
server details page, and requires both aggregate GPU charts plus all eight A800
per-GPU charts. It captures desktop and 375-pixel mobile evidence in addition
to the existing 60-screenshot matrix. The temporary Agent process and its exact
`/tmp/beszel-live-e2e-*` directory are removed after the run; Hub evidence is
copied back to `test/artifacts/remote-live-<UTC timestamp>/`.

Change these explicit topology parameters for your environment; `--hub-port`
defaults to `39090`:

```bash
python test/run_remote_live_e2e.py \
  --hub-host hub-node \
  --agent-host gpu-node-a \
  --hub-public-address 192.0.2.10 \
  --hub-port 39090
```

## CPU state alert browser checks

For the selectively merged CPU I/O wait and steal alerts, run the isolated Hub
and browser checks with:

```bash
python test/run_cpu_state_alerts_e2e.py
```

This checks configuring, saving, disabling and applying both alert types to
multiple test systems at desktop and mobile widths. It also checks independent
dismissal using API-seeded display fixtures; actual metric-trigger and recovery
behavior is covered by the Go CPU alert integration tests. Evidence is written
under `test/artifacts/cpu-state-alerts-e2e/`; existing Hub data is not used.

## Status reason and hub logs browser checks

For the offline-reason UX (status indicator tooltip, system page reason, the
admin Hub Logs settings page, and the hub-disconnect banner), run:

```bash
python test/run_status_reason_e2e.py
```

By default this tests the **release package**: it builds `build\windows`
(release build flags), copies it to a pristine temporary directory, writes a
`config.json` like a release user, and boots it through the real
`Monitor.exe hub` before driving the browser scenarios. The scenarios create a
system whose agent port is unreachable, let real polling drive it down, and
verify the stored `status_info`, the hover explanation on the red indicator,
the persistent reason on the system page, the filtered Hub Logs view at
desktop and mobile widths, and the connection-lost banner lifecycle (the
outage is simulated by aborting `/api/health` on an already-open page, since
the app cannot load at all once the hub is dead). Evidence is written under
`test/artifacts/status-reason-e2e/<run-id>/`. Pass `--from-source` to iterate
against a plain `go build` hub instead, `--skip-build` to reuse the current
package. API-level authorization and filter behavior for the logs endpoint
is covered by the Go API tests in `internal/hub/logs_api_test.go`.

## Windows portable package release gate

Before publishing a release, verify the actual distributable end to end:

```bash
python test/run_portable_package_e2e.py
```

The runner rebuilds the production web UI and `build\windows`, **compresses it into the release zip,
asserts the zip carries no runtime state** (`beszel_data`, logs), and extracts
two pristine copies exactly like fresh downloads. It verifies first-boot
account creation with the **admin** role, the embedded web UI, SSH host
discovery through `Include`, down-reason persistence, the admin hub-logs
endpoint, the `System down` mirror in `hub.log`, and oversized-log rotation.

The release launcher is then exercised the way a user operates it: repeated
`Monitor.exe` double-clicks, editing `config.json` to migrate one install from
one random port to another, and starting a second extracted copy on a third
port without stopping or sharing data with the first. Playwright drives both
live release installs through login, add-system and copied agent instructions,
system details, edit, pause/resume, search, theme and language changes, every
settings page, logout/login, and deletion. Screenshots, Playwright results,
launcher/hub logs, and the built zip are retained under the run's output
directory. Use `--install-browser` for a first-time Chromium install.

### Installed release live user flow

To exercise an already extracted release directory against real local
Agents, start its Hub and pass `--release-directory`:

```bash
python test/run_installed_release_live_e2e.py --release-directory <path-to-extracted-release>
```

The runner verifies that the listening process is the `app\beszel.exe` from
that release, builds two isolated Windows Agent fixtures on random ports, and
uses Playwright to add a uniquely named system through the UI. The system must
reach `up` on port A, remain `up` after editing it to port B, survive a page
reload and pause/resume cycle, open its detail page, appear in search, and be
deleted through the confirmation dialog. API checks confirm the saved port,
status, record deletion, and fingerprint cleanup. Existing systems are never
selected or deleted. Evidence is retained under
`test/artifacts/installed-release-live-e2e/<run-id>/`.

`deploy/windows/build.ps1` also refuses to build while runtime artifacts sit
in the output directory, so a stale database can never be packaged in the
first place.

## README screenshot capture

Generate the README gallery from an isolated Hub with synthetic monitoring data:

```bash
python test/run_readme_screenshots.py
```

The runner uses a temporary database and SSH configuration. It replaces system
names and addresses with demo values before the browser captures the pages, and
checks the footer repository link, populated charts, and visible text for leaks.
Nine PNG files are written to `docs/assets/screenshots/`; the capture manifest and
browser evidence are saved under `test/artifacts/readme-screenshots-<timestamp>/`.
Home captures use Chinese. Server history, GPU history, and SSH management are captured in both Chinese and English; English files use the `-en` suffix and reject Chinese UI text. Sample telemetry illustrates the interface and is not hardware validation.

## Hostname URL regression

Run the isolated hostname URL scenarios at desktop and mobile widths:

```bash
python test/run_readme_screenshots.py --spec system-name-routes.spec.ts --repeat-each 2
```

This checks Unicode, reserved characters, traversal-like names, long names,
collisions, live renaming, legacy bookmarks, refresh HTTP status, and browser
Back/Forward navigation. It uses synthetic systems and leaves production data
and README screenshots untouched. Add `--skip-build` when the frontend is current.

## Logout latency regression

Run the compiled frontend against a disposable Hub:

```bash
python test/run_logout_latency_e2e.py --repeat-each 2
```

Each run measures 20 logouts at 1280px and 20 at 375px, alternating the overview
and system-detail page. Each cycle sends five real pointer clicks at the original logout position with a
20ms press duration; all five must arrive within 500ms. Reports include the actual
click count, logout-item hit count, and burst duration. Once logout dismisses the
menu, later clicks may hit the new page; the test verifies the session stays logged
out. Login and test-data preparation are outside the measurement.
The clock starts at the first trusted pointerdown and stops once credentials are
cleared and the enabled login form is visible across two animation frames.
Every sample must be strictly below **500ms**; any sample at or above 500ms, failed
logout, or uncaught page error fails the test. P95 and maximum are reported for
inspection, but the pass gate applies to every sample, not the average.

The runner uses a random loopback port and temporary database, refuses port 8090,
and cleans up its processes and synthetic data. Per-viewport `logout-latency.json`
reports are saved inside the run's `test/artifacts/readme-screenshots-*/playwright/`
directory. Use `--install-browser` for a first-time Chromium install, or `--skip-build`
only when the frontend is current. Results describe local Chromium at the tested
viewport sizes; rerun on target hardware to check that environment's latency.

## Windows column interactions

After preparing the frontend, run the isolated Windows Chromium scenarios:

```bash
python test/run_windows_column_reorder_e2e.py
```

The runner builds a temporary Hub, creates a test-only database, verifies column
ordering, keyboard operation, Escape cancellation and responsive action columns,
and stops the Hub and removes the database on exit. Use `--install-browser` on the
first run if Chromium has not been installed; `--repeat-each 3` repeats each scenario.

## Focused Linux browser reruns

`run-linux-browser-e2e.sh` forwards optional arguments to Playwright. For example:

```bash
bash test/run-linux-browser-e2e.sh systems-table-column-reorder.spec.ts --repeat-each=3
```

The full default run covers eight browser scenarios and produces the 60-image
page/theme/viewport matrix plus table-layout evidence. The ninth scenario requires
the separate two-host live runner and its expected A800 hardware. It is skipped
when the runner's universal-token environment variable is absent.

On minimal Ubuntu installations the browser script extracts its shared-library
and CJK-font dependencies into the current user's cache; it does not require sudo.
It reuses the Node.js toolchain prepared by `build-wsl.sh` for Playwright, and checks
that fontconfig selects a font with Simplified Chinese coverage.

## SSH Agent identity and deployment concurrency

Run the local fixture checks on Windows with Ubuntu WSL installed:

```powershell
python test/run_agent_identity_e2e.py
```

The runner builds the actual Linux Agent and executes the deployment and probe
scripts in temporary WSL homes. It checks same-account reuse, concurrent locking,
different UIDs, real port ownership, port selection races, process recovery,
instance health isolation, checksum rejection, and exhausted port ranges. It
uses local root and UID 65534 fixtures; it does not connect to remote servers.
Reports are written to `test/artifacts/agent-identity-<UTC timestamp>/report.json`.

API permission and identity spoofing regressions run with:

```powershell
$env:GOEXPERIMENT = 'nojsonv2'
go test -tags=testing -run '^Test(AgentDeploymentIdentity|PersistAgentDeployment|ParseAgentDeploymentResult)' ./internal/hub
```
