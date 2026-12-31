#!/usr/bin/env python3
"""Run high-frequency click Playwright E2E tests against an isolated Beszel Hub.

Builds a fresh Hub binary embedding internal/site/dist inside beszel/.tmp,
creates an admin and non-admin user, seeds a sample system + stats/alerts, runs
specs/retention-rapid-clicks.spec.ts, checks hub.log for panics or SQLite lock
errors, and verifies the admin's retentionDays=14 survives non-admin clicks.
"""

import argparse
import json
import os
import shutil
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402

PB_DATE_FMT = "%Y-%m-%d %H:%M:%S.000Z"


def json_body(payload):
    return json.dumps(payload).encode("utf-8")


def auth_headers(token):
    return {"Authorization": token, "Content-Type": "application/json"}


def build_hub(bin_dir):
    os.makedirs(bin_dir, exist_ok=True)
    hub_bin = os.path.join(bin_dir, "beszel.exe" if _lib.IS_WINDOWS else "beszel")
    env = _lib.child_env(GOEXPERIMENT="nojsonv2", CGO_ENABLED="0")
    _lib.run_native(["go", "build", "-o", hub_bin, "./internal/cmd/hub"], cwd=_lib.REPO_ROOT, env=env)
    return hub_bin


def check_log_clean(log_path):
    if not os.path.isfile(log_path):
        return []
    bad = ("panic:", "fatal error:", "DATA RACE", "database is locked", "SQLITE_BUSY")
    hits = []
    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
        for line_no, line in enumerate(fh, start=1):
            for marker in bad:
                if marker in line:
                    hits.append("hub.log:%d: %s" % (line_no, line.strip()[:200]))
                    break
    return hits


def main():
    parser = argparse.ArgumentParser(description="High-frequency click Playwright E2E runner.")
    parser.add_argument("--rounds", type=int, default=5, help="Navigation chaos rounds (1..20)")
    args = parser.parse_args()
    if not 1 <= args.rounds <= 20:
        parser.error("--rounds must be between 1 and 20")

    artifacts_dir = _lib.new_artifacts_dir("rapid-clicks-e2e")
    tmp_root = os.path.join(_lib.REPO_ROOT, ".tmp", "rapid-clicks-" + uuid.uuid4().hex[:10])
    os.makedirs(tmp_root, exist_ok=True)
    hub_data_dir = os.path.join(tmp_root, "hub-data")
    hub_log_path = os.path.join(artifacts_dir, "hub.log")
    db_path = os.path.join(hub_data_dir, "data.db")
    hub_port = _lib.free_tcp_port()
    base_url = "http://127.0.0.1:%d" % hub_port
    playwright_cli = os.path.join(_lib.E2E_DIR, "node_modules", "@playwright", "test", "cli.js")

    admin_email = "rapid-admin@example.com"
    member_email = "rapid-member@example.com"
    password = "Beszel-Rapid-2026!"

    hub_proc = None
    try:
        print("[1/4] Building isolated Hub binary (embedding internal/site/dist)...")
        hub_bin = build_hub(os.path.join(tmp_root, "bin"))

        print("[2/4] Starting isolated Hub on %s..." % base_url)
        os.makedirs(hub_data_dir, exist_ok=True)
        hub_env = _lib.child_env(APP_URL=base_url, CHECK_UPDATES="false", BESZEL_LOG_LEVEL="info")
        hub_proc = _lib.popen_hidden(
            [hub_bin, "serve", "--http=127.0.0.1:%d" % hub_port, "--dir=%s" % hub_data_dir],
            cwd=tmp_root,
            env=hub_env,
            stdout_path=hub_log_path,
        )
        _lib.wait_for_http(base_url + "/api/health", timeout_s=30.0, poll_s=0.25, process=hub_proc)

        # Create admin + non-admin users.
        st, _ = _lib.http_json(
            "POST",
            base_url + "/api/beszel/create-user",
            headers={"Content-Type": "application/json"},
            body=json_body({"email": admin_email, "password": password}),
        )
        assert st == 200, "create-user failed: %s" % st
        st, admin_auth = _lib.http_json(
            "POST",
            base_url + "/api/collections/users/auth-with-password",
            headers={"Content-Type": "application/json"},
            body=json_body({"identity": admin_email, "password": password}),
        )
        assert st == 200, "admin auth failed: %s" % st
        admin_id = admin_auth["record"]["id"]
        admin_token = admin_auth["token"]

        st, super_auth = _lib.http_json(
            "POST",
            base_url + "/api/collections/_superusers/auth-with-password",
            headers={"Content-Type": "application/json"},
            body=json_body({"identity": admin_email, "password": password}),
        )
        assert st == 200, "superuser auth failed: %s" % st
        super_token = super_auth["token"]

        st, member_rec = _lib.http_json(
            "POST",
            base_url + "/api/collections/users/records",
            headers=auth_headers(super_token),
            body=json_body(
                {
                    "email": member_email,
                    "password": password,
                    "passwordConfirm": password,
                    "role": "user",
                    "verified": True,
                }
            ),
        )
        assert st in (200, 201), "create member failed: %s %r" % (st, member_rec)
        member_id = member_rec["id"]

        # Ensure both users have initial user_settings records.
        for uid, token in ((admin_id, admin_token),):
            _lib.http_json(
                "POST",
                base_url + "/api/collections/user_settings/records",
                headers=auth_headers(token),
                body=json_body({"user": uid, "settings": {"chartTime": "1h"}}),
            )
        st, member_auth = _lib.http_json(
            "POST",
            base_url + "/api/collections/users/auth-with-password",
            headers={"Content-Type": "application/json"},
            body=json_body({"identity": member_email, "password": password}),
        )
        assert st == 200, "member auth failed: %s" % st
        _lib.http_json(
            "POST",
            base_url + "/api/collections/user_settings/records",
            headers=auth_headers(member_auth["token"]),
            body=json_body({"user": member_id, "settings": {"chartTime": "1h"}}),
        )

        # Seed a paused system + recent stats so home & detail routes render real rows.
        conn = sqlite3.connect(db_path, timeout=15.0)
        try:
            sys_id = uuid.uuid4().hex[:15]
            now_utc = datetime.now(timezone.utc)
            conn.execute(
                "INSERT INTO systems (id, name, host, port, status, users, info) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    sys_id,
                    "rapid-demo",
                    "127.0.0.1",
                    "45898",
                    "paused",
                    json.dumps([admin_id, member_id]),
                    json.dumps({"cpu": 22.5, "mp": 25.0, "dp": 20.0, "v": "0.18.8"}),
                ),
            )
            for mins in (5, 15, 30):
                conn.execute(
                    "INSERT INTO system_stats (id, system, type, stats, created) VALUES (?, ?, ?, ?, ?)",
                    (
                        uuid.uuid4().hex[:15],
                        sys_id,
                        "1m",
                        '{"cpu": 22.5, "m": 64, "mu": 16, "mp": 25}',
                        (now_utc - timedelta(minutes=mins)).strftime(PB_DATE_FMT),
                    ),
                )
            conn.commit()
        finally:
            conn.close()

        print("[3/4] Running Playwright rapid-click E2E (%d chaos rounds)..." % args.rounds)
        pw_env = _lib.child_env(
            BESZEL_E2E_BASE_URL=base_url,
            BESZEL_E2E_ADMIN_EMAIL=admin_email,
            BESZEL_E2E_MEMBER_EMAIL=member_email,
            BESZEL_E2E_PASSWORD=password,
            BESZEL_E2E_OUTPUT_DIR=artifacts_dir,
            BESZEL_RAPID_ROUNDS=str(args.rounds),
        )
        _lib.run_native(
            [
                "node",
                playwright_cli,
                "test",
                "retention-rapid-clicks.spec.ts",
                "--project=linux-chromium",
                "--config=playwright.bulk-actions.config.ts",
            ],
            cwd=_lib.E2E_DIR,
            env=pw_env,
        )

        print("[4/4] Verifying final DB invariants and hub.log cleanliness...")
        st, admin_settings_list = _lib.http_json(
            "GET",
            base_url + "/api/collections/user_settings/records?perPage=5",
            headers=auth_headers(admin_token),
        )
        assert st == 200 and admin_settings_list["items"][0]["settings"]["retentionDays"] == 14, (
            "admin retentionDays was corrupted by non-admin clicks: %r" % admin_settings_list
        )
        hits = check_log_clean(hub_log_path)
        assert not hits, "hub.log contained fatal/locking errors: %s" % hits[:5]
        print("Rapid-click E2E PASSED. Evidence: %s" % artifacts_dir)
    finally:
        if hub_proc is not None and hub_proc.poll() is None:
            _lib.kill_process_tree(hub_proc.pid)
            try:
                hub_proc.wait(timeout=5)
            except Exception:
                pass
        if os.path.isdir(tmp_root):
            shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as err:
        _lib.fail("Rapid-click E2E FAILED: %s" % err)
