#!/usr/bin/env python3
"""Cross-platform Python regression and boundary stress suite for alert recovery.

Runs entirely on Python 3.8+ standard library (Windows, macOS, Linux) against an
isolated temporary Beszel Hub binary and temporary SQLite database. Never touches
port 8090 or any existing deployment/data directory.

Scenarios covered:
  1. Stale Status alert clears on down -> up transition and resolves alert history.
  2. Stale Status alert clears on steady-state up -> up update (no missed transition).
  3. Triggered Status/CPU/GpuMemoryFree alerts clear on paused and pending transitions.
  4. Non-down system deletion removes pending alert cleanly without errors.
  5. Concurrent flap stress across many systems (rapid down/up/paused/pending races,
     interleaved with alert threshold/min edits and alert delete/recreate).
  6. Real Hub restart self-heal: stale Status alerts injected into SQLite for up,
     paused, and pending systems are automatically cleared on startup while a
     genuinely down system's triggered Status alert is preserved.
  7. Delayed 1-minute down timer race across a Hub restart (restorePendingStatusAlerts
     followed by rapid recovery to up) — enabled by default; skip with --fast.
  8. Optional Playwright Chromium UI check (--browser) verifying active-alerts.tsx
     hides stale Status alerts for up/paused/pending systems, hides alerts on paused
     systems, keeps valid alerts visible, and removes resolved alerts via SSE without
     reloading.
"""

import argparse
import concurrent.futures
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402

TEMP_PREFIX = "beszel-alert-recovery-e2e"
ADMIN_EMAIL = "alert-recovery-e2e@example.com"
ADMIN_PASSWORD = "Beszel-Alert-E2E-2026!"
FORBIDDEN_PORT = 8090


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


class HubInstance:
    """Manages an isolated Hub process bound to a random loopback port."""

    def __init__(self, binary_path, work_dir, data_dir, port, log_path):
        if port == FORBIDDEN_PORT:
            raise _lib.ScriptError("Refusing to run test Hub on production port %d" % FORBIDDEN_PORT)
        self.binary_path = binary_path
        self.work_dir = work_dir
        self.data_dir = data_dir
        self.port = port
        self.base_url = "http://127.0.0.1:%d" % port
        self.log_path = log_path
        self.process = None
        self._stdout_chunks = []
        self._stderr_chunks = []
        self._threads = []

    def start(self):
        env = _lib.child_env(
            BESZEL_HUB_USER_EMAIL=ADMIN_EMAIL,
            BESZEL_HUB_USER_PASSWORD=ADMIN_PASSWORD,
            BESZEL_HUB_APP_URL=self.base_url,
            BESZEL_HUB_CHECK_UPDATES="false",
        )
        kwargs = {}
        if _lib.IS_WINDOWS:
            kwargs["creationflags"] = _lib._CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        self._stdout_chunks = []
        self._stderr_chunks = []
        self.process = subprocess.Popen(
            [self.binary_path, "--dir", self.data_dir, "serve", "--http", "127.0.0.1:%d" % self.port],
            cwd=self.work_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **kwargs,
        )
        self._threads = [
            threading.Thread(target=_pump_stream, args=(self.process.stdout, self._stdout_chunks), daemon=True),
            threading.Thread(target=_pump_stream, args=(self.process.stderr, self._stderr_chunks), daemon=True),
        ]
        for t in self._threads:
            t.start()
        _lib.wait_for_http(self.base_url + "/api/health", timeout_s=30.0, poll_s=0.2, process=self.process)

    def stop(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            _lib.kill_process_tree(self.process.pid)
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        for t in self._threads:
            t.join(timeout=5)
        for stream in (self.process.stdout, self.process.stderr):
            if stream is not None:
                stream.close()
        text = (
            b"".join(self._stdout_chunks).decode("utf-8", "replace")
            + b"".join(self._stderr_chunks).decode("utf-8", "replace")
        )
        with open(self.log_path, "ab") as handle:
            handle.write(("\n=== Hub session port %d ===\n" % self.port).encode("utf-8"))
            handle.write(text.encode("utf-8"))
        self.process = None


class HubClient:
    """Minimal stdlib-only PocketBase REST client (bypasses system proxy)."""

    def __init__(self, base_url):
        self.base_url = base_url
        self.token = None
        self.user_id = None

    def _headers(self):
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = self.token
        return headers

    def login(self, email=ADMIN_EMAIL, password=ADMIN_PASSWORD):
        body = json.dumps({"identity": email, "password": password}).encode("utf-8")
        status, payload = _lib.http_json(
            "POST",
            self.base_url + "/api/collections/users/auth-with-password",
            headers={"Content-Type": "application/json"},
            body=body,
        )
        if status != 200 or not payload or "token" not in payload:
            raise _lib.ScriptError("Failed to authenticate test admin (HTTP %s): %s" % (status, payload))
        self.token = payload["token"]
        self.user_id = payload["record"]["id"]

    def create_record(self, collection, data):
        body = json.dumps(data).encode("utf-8")
        status, payload = _lib.http_json(
            "POST",
            "%s/api/collections/%s/records" % (self.base_url, collection),
            headers=self._headers(),
            body=body,
        )
        if status not in (200, 201) or not payload:
            raise _lib.ScriptError("create %s failed (HTTP %s): %s" % (collection, status, payload))
        return payload

    def update_record(self, collection, record_id, data):
        body = json.dumps(data).encode("utf-8")
        status, payload = _lib.http_json(
            "PATCH",
            "%s/api/collections/%s/records/%s" % (self.base_url, collection, record_id),
            headers=self._headers(),
            body=body,
        )
        if status != 200 or not payload:
            raise _lib.ScriptError("update %s/%s failed (HTTP %s): %s" % (collection, record_id, status, payload))
        return payload

    def get_record(self, collection, record_id):
        status, payload = _lib.http_json(
            "GET",
            "%s/api/collections/%s/records/%s" % (self.base_url, collection, record_id),
            headers=self._headers(),
        )
        if status != 200 or not payload:
            raise _lib.ScriptError("get %s/%s failed (HTTP %s): %s" % (collection, record_id, status, payload))
        return payload

    def list_records(self, collection, filter_expr=None, per_page=200):
        params = {"perPage": str(per_page)}
        if filter_expr:
            params["filter"] = filter_expr
        url = "%s/api/collections/%s/records?%s" % (
            self.base_url,
            collection,
            urllib.parse.urlencode(params),
        )
        status, payload = _lib.http_json("GET", url, headers=self._headers())
        if status != 200 or not payload:
            raise _lib.ScriptError("list %s failed (HTTP %s): %s" % (collection, status, payload))
        return payload.get("items", [])

    def delete_record(self, collection, record_id):
        status, _ = _lib.http_request(
            "DELETE",
            "%s/api/collections/%s/records/%s" % (self.base_url, collection, record_id),
            headers=self._headers(),
        )
        if status not in (200, 204):
            raise _lib.ScriptError("delete %s/%s failed (HTTP %s)" % (collection, record_id, status))


def _assert(condition, message):
    if not condition:
        raise _lib.ScriptError("ASSERTION FAILED: " + message)


def _sqlite_set_triggered(db_path, alert_id, triggered):
    """Mutate alerts.triggered directly in SQLite (simulating hook bypass / race residue)."""
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        conn.execute("UPDATE alerts SET triggered = ? WHERE id = ?", (1 if triggered else 0, alert_id))
        conn.commit()
    finally:
        conn.close()


def _sqlite_set_system_status(db_path, system_id, status):
    """Mutate systems.status directly in SQLite for deterministic UI fixture states."""
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        conn.execute("UPDATE systems SET status = ? WHERE id = ?", (status, system_id))
        conn.commit()
    finally:
        conn.close()


def _sqlite_get_triggered(db_path, alert_id):
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        row = conn.execute("SELECT triggered FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        return bool(row[0]) if row is not None else None
    finally:
        conn.close()


def _get_alert_record(client, alert_id):
    rows = client.list_records("alerts", 'id="%s"' % alert_id, per_page=1)
    return rows[0] if rows else None


def _wait_for_alert_triggered(client, alert_id, expected, timeout_s=5.0):
    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        rec = _get_alert_record(client, alert_id)
        last = rec.get("triggered") if rec else None
        if rec is not None and bool(last) == expected:
            return
        time.sleep(0.05)
    raise _lib.ScriptError(
        "Alert %s did not reach triggered=%s within %.1fs (last=%r)" % (alert_id, expected, timeout_s, last)
    )


def _make_system(client, name, status="paused"):
    return client.create_record(
        "systems",
        {
            "name": name,
            "host": "127.0.0.1",
            "port": "45876",
            "users": [client.user_id],
            "status": status,
        },
    )


def _make_alert(client, system_id, name="Status", value=0, minutes=1, triggered=False):
    return client.create_record(
        "alerts",
        {
            "user": client.user_id,
            "system": system_id,
            "name": name,
            "value": value,
            "min": minutes,
            "triggered": triggered,
        },
    )


def _assert_no_unresolved_history(client, alert_id, label):
    rows = client.list_records("alerts_history", 'alert_id="%s" && resolved=null' % alert_id)
    _assert(len(rows) == 0, "%s: expected 0 unresolved alerts_history rows, got %d" % (label, len(rows)))


def scenario_down_to_up_clears_and_resolves_history(client):
    sys_rec = _make_system(client, "rec-down-up", status="paused")
    alert = _make_alert(client, sys_rec["id"], name="Status", minutes=1, triggered=False)

    client.update_record("systems", sys_rec["id"], {"status": "down"})
    # Trigger through the API so alerts_history records an active incident.
    client.update_record("alerts", alert["id"], {"triggered": True})
    open_rows = client.list_records("alerts_history", 'alert_id="%s" && resolved=null' % alert["id"])
    _assert(len(open_rows) == 1, "down->up setup: expected 1 open history record, got %d" % len(open_rows))

    client.update_record("systems", sys_rec["id"], {"status": "up"})
    _wait_for_alert_triggered(client, alert["id"], False)
    _assert_no_unresolved_history(client, alert["id"], "down->up recovery")
    client.delete_record("systems", sys_rec["id"])


def scenario_up_to_up_clears_stale_status(client):
    sys_rec = _make_system(client, "rec-up-up", status="paused")
    client.update_record("systems", sys_rec["id"], {"status": "up"})
    alert = _make_alert(client, sys_rec["id"], name="Status", minutes=1, triggered=True)

    # Steady-state up -> up update must still clear a stale Status alert.
    client.update_record("systems", sys_rec["id"], {"status": "up"})
    _wait_for_alert_triggered(client, alert["id"], False)
    _assert_no_unresolved_history(client, alert["id"], "up->up stale recovery")
    client.delete_record("systems", sys_rec["id"])


def scenario_pause_and_pending_clear_all_alert_types(client):
    for target_status in ("paused", "pending"):
        sys_rec = _make_system(client, "rec-%s-clear" % target_status, status="paused")
        client.update_record("systems", sys_rec["id"], {"status": "down"})
        alerts = [
            _make_alert(client, sys_rec["id"], name="Status", minutes=1, triggered=True),
            _make_alert(client, sys_rec["id"], name="CPU", value=80, minutes=1, triggered=True),
            _make_alert(client, sys_rec["id"], name="GpuMemoryFree", value=16, minutes=1, triggered=True),
        ]
        client.update_record("systems", sys_rec["id"], {"status": target_status})
        for alert in alerts:
            _wait_for_alert_triggered(client, alert["id"], False)
            _assert_no_unresolved_history(client, alert["id"], "%s/%s" % (target_status, alert["name"]))
        client.delete_record("systems", sys_rec["id"])


def scenario_delete_system_with_pending_alert(client):
    sys_rec = _make_system(client, "rec-delete-pending", status="paused")
    alert = _make_alert(client, sys_rec["id"], name="Status", minutes=1, triggered=False)
    client.update_record("systems", sys_rec["id"], {"status": "down"})
    client.delete_record("systems", sys_rec["id"])
    # Ensure no orphaned alerts remain after system deletion.
    remaining = client.list_records("alerts", 'id="%s"' % alert["id"])
    _assert(len(remaining) == 0, "expected deleted system's alert to be removed, found %d" % len(remaining))


def scenario_concurrent_flap_stress(client, system_count=8, rounds_per_system=20):
    systems = []
    alerts = []
    for idx in range(system_count):
        sys_rec = _make_system(client, "stress-%02d" % idx, status="paused")
        alert = _make_alert(client, sys_rec["id"], name="Status", minutes=1, triggered=False)
        systems.append(sys_rec)
        alerts.append(alert)

    errors = []
    errors_lock = threading.Lock()

    def flap_worker(idx):
        rng = random.Random(20261223 + idx)
        sys_id = systems[idx]["id"]
        alert_id = alerts[idx]["id"]
        final_status = ("up", "paused", "pending")[idx % 3]
        try:
            for step in range(rounds_per_system):
                status = rng.choice(("down", "up", "paused", "pending", "down", "up"))
                client.update_record("systems", sys_id, {"status": status})
                if step % 5 == 0:
                    # Interleave alert threshold/min edits and stale triggers.
                    client.update_record("alerts", alert_id, {"min": rng.choice((1, 2, 5))})
                if step % 7 == 0 and status == "down":
                    client.update_record("alerts", alert_id, {"triggered": True})
            client.update_record("systems", sys_id, {"status": final_status})
            # Issue a second steady-state update to catch late writers.
            client.update_record("systems", sys_id, {"status": final_status})
        except Exception as exc:  # noqa: BLE001
            with errors_lock:
                errors.append("worker %d: %s" % (idx, exc))

    with concurrent.futures.ThreadPoolExecutor(max_workers=system_count) as pool:
        futures = [pool.submit(flap_worker, idx) for idx in range(system_count)]
        for fut in futures:
            fut.result()

    _assert(not errors, "concurrent flap stress errors: %s" % "; ".join(errors))

    for idx, (sys_rec, alert) in enumerate(zip(systems, alerts)):
        final_status = ("up", "paused", "pending")[idx % 3]
        _wait_for_alert_triggered(client, alert["id"], False, timeout_s=5.0)
        _assert_no_unresolved_history(client, alert["id"], "stress-%02d (%s)" % (idx, final_status))
        client.delete_record("systems", sys_rec["id"])


def scenario_restart_self_heal(hub, client, db_path):
    """Stop hub, inject stale triggered Status flags via SQLite, restart, verify heal."""
    cases = {
        "up": False,
        "paused": False,
        "pending": False,
        "down": True,  # valid down alert must stay active
    }
    created = {}
    for status in cases:
        sys_rec = _make_system(client, "restart-%s" % status, status="paused")
        if status != "paused":
            client.update_record("systems", sys_rec["id"], {"status": status})
        alert = _make_alert(client, sys_rec["id"], name="Status", minutes=1, triggered=False)
        created[status] = (sys_rec, alert)

    # Also leave down systems with triggered=False to test restorePendingStatusAlerts:
    # 1) paused immediately after restart (no poller interference during 65s timer wait)
    # 2) recovered to up immediately after restart (poller may re-mark unreachable port down,
    #    then a subsequent recovery to up must clear any newly triggered alert cleanly).
    race_paused_sys = _make_system(client, "restart-timer-paused", status="paused")
    client.update_record("systems", race_paused_sys["id"], {"status": "down"})
    race_paused_alert = _make_alert(client, race_paused_sys["id"], name="Status", minutes=1, triggered=False)

    race_up_sys = _make_system(client, "restart-timer-up", status="paused")
    client.update_record("systems", race_up_sys["id"], {"status": "down"})
    race_up_alert = _make_alert(client, race_up_sys["id"], name="Status", minutes=1, triggered=False)

    hub.stop()
    for status, (_, alert) in created.items():
        _sqlite_set_triggered(db_path, alert["id"], True)
        _assert(_sqlite_get_triggered(db_path, alert["id"]) is True, "SQLite seed failed for %s" % status)

    hub.start()
    client.login()

    # Immediately transition both restored-timer systems out of down.
    client.update_record("systems", race_paused_sys["id"], {"status": "paused"})
    client.update_record("systems", race_up_sys["id"], {"status": "up"})

    for status, expected in cases.items():
        _, alert = created[status]
        _wait_for_alert_triggered(client, alert["id"], expected, timeout_s=5.0)

    return created, (race_paused_sys, race_paused_alert), (race_up_sys, race_up_alert)


def scenario_wait_for_cancelled_timer(client, created, race_paused_pair, race_up_pair, wait_seconds=65):
    """Ensure the restored 1-minute down timer stays cancelled, and any real re-down clears on recovery."""
    race_paused_sys, race_paused_alert = race_paused_pair
    race_up_sys, race_up_alert = race_up_pair
    time.sleep(wait_seconds)
    paused_rec = _get_alert_record(client, race_paused_alert["id"])
    _assert(
        paused_rec is not None and paused_rec.get("triggered") is False,
        "restored 1-minute down timer fired after system was paused!",
    )
    # If the unreachable test port caused the poller to mark restart-timer-up down again,
    # recovering it to up must immediately clear its triggered alert.
    client.update_record("systems", race_up_sys["id"], {"status": "up"})
    _wait_for_alert_triggered(client, race_up_alert["id"], False, timeout_s=5.0)
    # The genuinely down system must still have its valid alert intact.
    _, down_alert = created["down"]
    down_rec = _get_alert_record(client, down_alert["id"])
    _assert(
        down_rec is not None and down_rec.get("triggered") is True,
        "valid down alert disappeared unexpectedly",
    )
    for sys_rec, _ in created.values():
        client.delete_record("systems", sys_rec["id"])
    client.delete_record("systems", race_paused_sys["id"])
    client.delete_record("systems", race_up_sys["id"])


def scenario_browser_ui_check(hub, client, db_path, output_dir, install_browser=False):
    e2e_dir = _lib.E2E_DIR
    playwright_cli = os.path.join(e2e_dir, "node_modules", "@playwright", "test", "cli.js")
    if not os.path.isfile(playwright_cli):
        raise _lib.ScriptError("Playwright CLI not found at %s" % playwright_cli)
    if install_browser:
        _lib.run_native(["node", playwright_cli, "install", "chromium", "--no-shell"], cwd=e2e_dir)

    # Seed UI fixtures with deterministic statuses so unreachable test ports cannot flip
    # them during the Chromium check, and inject contradictory triggered=1 rows in SQLite
    # to verify active-alerts.tsx's belt-and-suspenders guard.
    stale_up_sys = _make_system(client, "ui-stale-up", status="paused")
    stale_up_alert = _make_alert(client, stale_up_sys["id"], name="Status", minutes=1, triggered=False)

    stale_pending_sys = _make_system(client, "ui-stale-pending", status="paused")
    stale_pending_alert = _make_alert(client, stale_pending_sys["id"], name="Status", minutes=1, triggered=False)

    paused_sys = _make_system(client, "ui-paused-cpu", status="paused")
    paused_alert = _make_alert(client, paused_sys["id"], name="CPU", value=80, minutes=1, triggered=False)

    valid_down_sys = _make_system(client, "ui-valid-down", status="paused")
    client.update_record("systems", valid_down_sys["id"], {"status": "down"})
    valid_down_alert = _make_alert(client, valid_down_sys["id"], name="Status", minutes=1, triggered=True)

    valid_cpu_sys = _make_system(client, "ui-valid-cpu", status="paused")
    valid_cpu_alert = _make_alert(client, valid_cpu_sys["id"], name="CPU", value=80, minutes=1, triggered=True)

    _sqlite_set_system_status(db_path, stale_up_sys["id"], "up")
    _sqlite_set_system_status(db_path, stale_pending_sys["id"], "pending")
    _sqlite_set_system_status(db_path, valid_cpu_sys["id"], "up")
    for aid in (stale_up_alert["id"], stale_pending_alert["id"], paused_alert["id"]):
        _sqlite_set_triggered(db_path, aid, True)

    env_names = (
        "BESZEL_E2E_BASE_URL",
        "BESZEL_E2E_EMAIL",
        "BESZEL_E2E_PASSWORD",
        "BESZEL_E2E_OUTPUT_DIR",
        "BESZEL_E2E_RESOLVE_ALERT_ID",
        "BESZEL_E2E_RESOLVE_SYSTEM_NAME",
    )
    previous = {name: os.environ.get(name) for name in env_names}
    try:
        os.environ["BESZEL_E2E_BASE_URL"] = hub.base_url
        os.environ["BESZEL_E2E_EMAIL"] = ADMIN_EMAIL
        os.environ["BESZEL_E2E_PASSWORD"] = ADMIN_PASSWORD
        os.environ["BESZEL_E2E_OUTPUT_DIR"] = output_dir
        os.environ["BESZEL_E2E_RESOLVE_ALERT_ID"] = valid_cpu_alert["id"]
        os.environ["BESZEL_E2E_RESOLVE_SYSTEM_NAME"] = valid_cpu_sys["name"]
        _lib.run_native(
            [
                "node",
                playwright_cli,
                "test",
                "alert-recovery.spec.ts",
                "--config=playwright.alert-recovery.config.ts",
            ],
            cwd=e2e_dir,
        )
    finally:
        for name, val in previous.items():
            _restore_env(name, val)

    for sys_rec in (stale_up_sys, stale_pending_sys, paused_sys, valid_down_sys, valid_cpu_sys):
        client.delete_record("systems", sys_rec["id"])


def build_hub(repo_root, binary_path):
    prev_exp = os.environ.get("GOEXPERIMENT")
    prev_cache = os.environ.get("GOCACHE")
    try:
        os.environ["GOEXPERIMENT"] = "nojsonv2"
        os.environ["GOCACHE"] = os.path.join(_lib.TEST_DIR, "artifacts", ".go-build-cache")
        os.makedirs(os.environ["GOCACHE"], exist_ok=True)
        _lib.run_native(
            ["go", "build", "-o", binary_path, "./internal/cmd/hub"],
            cwd=repo_root,
        )
    finally:
        _restore_env("GOEXPERIMENT", prev_exp)
        _restore_env("GOCACHE", prev_cache)


def main():
    parser = argparse.ArgumentParser(description="Cross-platform Python regression and boundary stress tests for Beszel alert recovery.")
    parser.add_argument("--binary", default="", help="Use an existing Hub binary instead of running go build")
    parser.add_argument("--fast", action="store_true", help="Skip the real 65-second restored-timer wait")
    parser.add_argument("--stress-systems", type=int, default=8, help="Concurrent systems for flap stress (default: 8)")
    parser.add_argument("--stress-rounds", type=int, default=20, help="State transitions per system (default: 20)")
    parser.add_argument("--browser", action="store_true", help="Also run Playwright Chromium UI verification")
    parser.add_argument("--install-browser", action="store_true", help="Install Playwright Chromium before --browser")
    args = parser.parse_args()

    if args.stress_systems < 1 or args.stress_rounds < 1:
        parser.error("--stress-systems and --stress-rounds must be >= 1")

    repo_root = _lib.REPO_ROOT
    output_dir = _lib.new_artifacts_dir("alert-recovery-e2e")
    temp_dir = _lib.safe_temp_dir(TEMP_PREFIX)
    data_dir = os.path.join(temp_dir, "beszel_data")
    db_path = os.path.join(data_dir, "data.db")
    hub_log = os.path.join(output_dir, "hub.log")
    exe_name = "beszel-alert-recovery-e2e.exe" if _lib.IS_WINDOWS else "beszel-alert-recovery-e2e"
    binary_path = os.path.abspath(args.binary) if args.binary else os.path.join(temp_dir, exe_name)
    port = _lib.free_tcp_port()

    os.makedirs(data_dir, exist_ok=True)
    hub = HubInstance(binary_path, temp_dir, data_dir, port, hub_log)
    client = HubClient(hub.base_url)

    try:
        if not args.binary:
            print("[1/7] Building isolated Hub binary...")
            build_hub(repo_root, binary_path)
        else:
            if not os.path.isfile(binary_path):
                raise _lib.ScriptError("Hub binary not found: %s" % binary_path)
            print("[1/7] Using prebuilt Hub binary: %s" % binary_path)

        print("[2/7] Starting isolated Hub on %s..." % hub.base_url)
        hub.start()
        client.login()

        print("[3/7] Running Status down->up and up->up recovery checks...")
        scenario_down_to_up_clears_and_resolves_history(client)
        scenario_up_to_up_clears_stale_status(client)

        print("[4/7] Running pause/pending/delete alert cleanup checks...")
        scenario_pause_and_pending_clear_all_alert_types(client)
        scenario_delete_system_with_pending_alert(client)

        print("[5/7] Running concurrent flap stress (%d systems x %d rounds)..." % (args.stress_systems, args.stress_rounds))
        scenario_concurrent_flap_stress(client, args.stress_systems, args.stress_rounds)

        print("[6/7] Running Hub restart self-heal & stale SQLite recovery checks...")
        created, race_paused_pair, race_up_pair = scenario_restart_self_heal(hub, client, db_path)

        if args.fast:
            print("[7/7] Skipping 65s restored-timer wait (--fast).")
            for sys_rec, _ in created.values():
                client.delete_record("systems", sys_rec["id"])
            client.delete_record("systems", race_paused_pair[0]["id"])
            client.delete_record("systems", race_up_pair[0]["id"])
        else:
            print("[7/7] Waiting 65s to confirm restored 1-minute down timer stays cancelled...")
            scenario_wait_for_cancelled_timer(client, created, race_paused_pair, race_up_pair, wait_seconds=65)

        if args.browser:
            print("[UI] Running Playwright Chromium active-alerts verification...")
            scenario_browser_ui_check(hub, client, db_path, output_dir, install_browser=args.install_browser)

        print("Alert recovery Python regression & stress suite PASSED. Evidence: %s" % output_dir)
    finally:
        hub.stop()
        _lib.assert_safe_temp_dir(temp_dir, TEMP_PREFIX)
        for _ in range(5):
            if not os.path.isdir(temp_dir):
                break
            shutil.rmtree(temp_dir, ignore_errors=True)
            if os.path.isdir(temp_dir):
                time.sleep(0.5)


if __name__ == "__main__":
    main()
