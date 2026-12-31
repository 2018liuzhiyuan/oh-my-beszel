#!/usr/bin/env python3
"""End-to-end stress and edge-case test suite for Beszel offline history sync,
multi-agent isolation, and configurable retention cleanup.

Uses Python 3.8+ standard library only (reuses _lib.py). Builds isolated
temporary Hub and Agent binaries, starts real processes on loopback ephemeral
ports, exercises concurrent API traffic and boundary conditions, and writes a
JSON summary under test/artifacts/history-retention-stress/<run_id>/.
"""

import argparse
import concurrent.futures
import json
import math
import os
import random
import shutil
import sqlite3
import struct
import sys
import time
import tempfile
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402

TEMP_PREFIX = "beszel-history-stress"
PB_DATE_FMT = "%Y-%m-%d %H:%M:%S.000Z"


def percentile(values, p):
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(math.ceil((p / 100.0) * len(ordered))) - 1))
    return ordered[idx]


def dir_stats(path):
    file_count = 0
    total_bytes = 0
    if not os.path.isdir(path):
        return file_count, total_bytes
    for root, _, files in os.walk(path):
        for name in files:
            full = os.path.join(root, name)
            try:
                total_bytes += os.path.getsize(full)
                file_count += 1
            except OSError:
                pass
    return file_count, total_bytes


def auth_headers(token):
    return {
        "Authorization": token,
        "Content-Type": "application/json",
    }


def json_body(payload):
    return json.dumps(payload).encode("utf-8")


def wait_for_condition(desc, timeout_s, poll_s, predicate):
    deadline = time.monotonic() + timeout_s
    last_val = None
    while time.monotonic() < deadline:
        last_val = predicate()
        if last_val:
            return last_val
        time.sleep(poll_s)
    raise AssertionError("Timed out after %.1fs waiting for: %s (last=%r)" % (timeout_s, desc, last_val))


def build_binaries(bin_dir, skip_hub=False, skip_agent=False):
    os.makedirs(bin_dir, exist_ok=True)
    hub_bin = os.path.join(bin_dir, "beszel.exe" if _lib.IS_WINDOWS else "beszel")
    agent_bin = os.path.join(bin_dir, "beszel-agent.exe" if _lib.IS_WINDOWS else "beszel-agent")
    env = _lib.child_env(GOEXPERIMENT="nojsonv2", CGO_ENABLED="0")
    if not skip_hub:
        _lib.run_native(["go", "build", "-o", hub_bin, "./internal/cmd/hub"], cwd=_lib.REPO_ROOT, env=env)
    if not skip_agent:
        _lib.run_native(["go", "build", "-o", agent_bin, "./internal/cmd/agent"], cwd=_lib.REPO_ROOT, env=env)
    return hub_bin, agent_bin


def pb_create_first_admin(base_url, email, password):
    status, data = _lib.http_json(
        "POST",
        base_url + "/api/beszel/create-user",
        headers={"Content-Type": "application/json"},
        body=json_body({"email": email, "password": password}),
    )
    if status != 200:
        raise AssertionError("create-user failed: status=%s body=%r" % (status, data))
    return pb_auth_user(base_url, email, password)


def pb_auth_user(base_url, email, password):
    status, data = _lib.http_json(
        "POST",
        base_url + "/api/collections/users/auth-with-password",
        headers={"Content-Type": "application/json"},
        body=json_body({"identity": email, "password": password}),
    )
    if status != 200 or not isinstance(data, dict) or not data.get("token"):
        raise AssertionError("auth-with-password failed for %s: status=%s body=%r" % (email, status, data))
    return data["token"], data["record"]


def pb_auth_superuser(base_url, email, password):
    status, data = _lib.http_json(
        "POST",
        base_url + "/api/collections/_superusers/auth-with-password",
        headers={"Content-Type": "application/json"},
        body=json_body({"identity": email, "password": password}),
    )
    if status != 200 or not isinstance(data, dict) or not data.get("token"):
        raise AssertionError("superuser auth failed: status=%s body=%r" % (status, data))
    return data["token"]


def pb_create_user(base_url, super_token, email, password, role):
    status, data = _lib.http_json(
        "POST",
        base_url + "/api/collections/users/records",
        headers=auth_headers(super_token),
        body=json_body(
            {
                "email": email,
                "password": password,
                "passwordConfirm": password,
                "role": role,
                "verified": True,
            }
        ),
    )
    if status not in (200, 201) or not isinstance(data, dict):
        raise AssertionError("create user %s (%s) failed: status=%s body=%r" % (email, role, status, data))
    return data


def pb_get_or_create_settings(base_url, user_token, user_id):
    status, data = _lib.http_json(
        "GET",
        base_url + "/api/collections/user_settings/records?perPage=10",
        headers=auth_headers(user_token),
    )
    if status == 200 and isinstance(data, dict) and data.get("items"):
        return data["items"][0]
    status, created = _lib.http_json(
        "POST",
        base_url + "/api/collections/user_settings/records",
        headers=auth_headers(user_token),
        body=json_body({"user": user_id, "settings": {"chartTime": "1h"}}),
    )
    if status not in (200, 201) or not isinstance(created, dict):
        raise AssertionError("create user_settings failed: status=%s body=%r" % (status, created))
    return created


def pb_update_settings(base_url, token, settings_id, settings_obj):
    return _lib.http_json(
        "PATCH",
        base_url + "/api/collections/user_settings/records/" + settings_id,
        headers=auth_headers(token),
        body=json_body({"settings": settings_obj}),
    )


def pb_list_records(base_url, token, collection, filter_expr="", per_page=200):
    query = {"perPage": str(per_page)}
    if filter_expr:
        query["filter"] = filter_expr
    url = base_url + "/api/collections/" + collection + "/records?" + urllib.parse.urlencode(query)
    return _lib.http_json("GET", url, headers=auth_headers(token))


def sqlite_connect(db_path):
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def seed_stat_row(conn, table, system_id, rec_type, age_delta, payload_json, now_utc):
    rec_id = uuid.uuid4().hex[:15]
    ts_str = (now_utc - age_delta).strftime(PB_DATE_FMT)
    conn.execute(
        "INSERT INTO %s (id, system, type, stats, created) VALUES (?, ?, ?, ?, ?)" % table,
        (rec_id, system_id, rec_type, payload_json, ts_str),
    )
    return rec_id


def seed_alert_row(conn, user_id, system_id, age_delta, now_utc):
    rec_id = uuid.uuid4().hex[:15]
    ts_str = (now_utc - age_delta).strftime(PB_DATE_FMT)
    conn.execute(
        "INSERT INTO alerts_history (id, user, system, name, value, created) VALUES (?, ?, ?, ?, ?, ?)",
        (rec_id, user_id, system_id, "CPU", 91.5, ts_str),
    )
    return rec_id


def existing_ids(conn, table, ids):
    if not ids:
        return set()
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute("SELECT id FROM %s WHERE id IN (%s)" % (table, placeholders), tuple(ids)).fetchall()
    return {row[0] for row in rows}


def start_agent(agent_bin, data_dir, port, pub_key, history_interval, log_path, extra_env=None):
    os.makedirs(data_dir, exist_ok=True)
    env_vars = {prefix + key: None for prefix in ("", "BESZEL_AGENT_")
                for key in ("TOKEN", "TOKEN_FILE", "HUB_URL", "KEY", "KEY_FILE", "DATA_DIR", "LISTEN", "HISTORY_INTERVAL")}
    env_vars.update({
        "LISTEN": "127.0.0.1:%d" % port,
        "KEY": pub_key,
        "DATA_DIR": data_dir,
        "HISTORY_INTERVAL": history_interval,
        "DISABLE_SYSTEMD": "true",
        "LOG_LEVEL": "info",
    })
    if extra_env:
        env_vars.update(extra_env)
    proc = _lib.popen_hidden([agent_bin], cwd=_lib.TEST_DIR, env=_lib.child_env(**env_vars), stdout_path=log_path)
    return proc


def wait_for_tcp_port(port, timeout_s=15.0, proc=None):
    import socket

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise AssertionError("Agent exited early with code %s on port %d" % (proc.returncode, port))
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        try:
            sock.connect(("127.0.0.1", port))
            return
        except OSError:
            time.sleep(0.15)
        finally:
            sock.close()
    raise AssertionError("Agent did not open TCP port %d within %.1fs" % (port, timeout_s))


def check_log_clean(log_path, label):
    if not os.path.isfile(log_path):
        return []
    bad_markers = ("panic:", "fatal error:", "DATA RACE", "database is locked", "SQLITE_BUSY")
    hits = []
    with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
        for line_no, line in enumerate(handle, start=1):
            for marker in bad_markers:
                if marker in line:
                    hits.append("%s:%d: %s" % (label, line_no, line.strip()[:200]))
                    break
    return hits


def scenario_retention_validation(base_url, admin_token, admin_settings_id, member_token, member_user_id, member_settings_id, ro_token, ro_settings_id):
    results = {}

    # 1. Default retentionDays must be 7 for newly created user_settings.
    status, listing = pb_list_records(base_url, admin_token, "user_settings", per_page=10)
    assert status == 200 and isinstance(listing, dict) and listing.get("items"), "list admin settings failed: %s %r" % (status, listing)
    admin_rec = listing["items"][0]
    assert admin_rec["settings"].get("retentionDays") == 7, "expected default retentionDays=7, got %r" % admin_rec["settings"]
    results["default_retention_days"] = admin_rec["settings"].get("retentionDays")

    # 2. Invalid values must all return 400.
    invalid_values = [0, -1, -365, 366, 9999, 1.5, 7.001, "7", "abc", True, False, {}, [], ""]
    rejected = []
    for bad in invalid_values:
        st, body = pb_update_settings(base_url, admin_token, admin_settings_id, {"chartTime": "1h", "retentionDays": bad})
        if st != 400:
            raise AssertionError("expected 400 for retentionDays=%r, got status=%s body=%r" % (bad, st, body))
        rejected.append(repr(bad))
    results["invalid_rejected_count"] = len(rejected)

    # 3. Boundary valid values (1, 365, 7) and omitted/null must return 200.
    for good in (1, 365, 7):
        st, body = pb_update_settings(base_url, admin_token, admin_settings_id, {"chartTime": "1h", "retentionDays": good})
        assert st == 200, "expected 200 for retentionDays=%r, got status=%s body=%r" % (good, st, body)
        assert body["settings"]["retentionDays"] == good, "persisted mismatch for %r: %r" % (good, body["settings"])

    st, body = pb_update_settings(base_url, admin_token, admin_settings_id, {"chartTime": "1h", "retentionDays": None})
    assert st == 200, "expected 200 for retentionDays=null, got %s %r" % (st, body)
    st, body = pb_update_settings(base_url, admin_token, admin_settings_id, {"chartTime": "1h", "retentionDays": 7})
    assert st == 200, "restore retentionDays=7 failed: %s %r" % (st, body)
    results["valid_boundaries_ok"] = True

    # 4. Non-admin member may update unrelated preferences, but NOT retentionDays.
    st, body = pb_update_settings(base_url, member_token, member_settings_id, {"chartTime": "24h"})
    assert st == 200, "member updating chartTime failed: %s %r" % (st, body)
    st, body = pb_update_settings(base_url, member_token, member_settings_id, {"chartTime": "24h", "retentionDays": 3})
    assert st == 403, "expected 403 when non-admin changes retentionDays, got %s %r" % (st, body)
    st, body = pb_update_settings(base_url, member_token, member_settings_id, {"chartTime": "12h", "retentionDays": 365})
    assert st == 403, "expected 403 when non-admin sets retentionDays=365, got %s %r" % (st, body)
    # Non-admin POST create with retentionDays must also be blocked (403).
    st, body = _lib.http_json(
        "POST",
        base_url + "/api/collections/user_settings/records",
        headers=auth_headers(member_token),
        body=json_body({"user": member_user_id, "settings": {"chartTime": "1h", "retentionDays": 365}}),
    )
    assert st == 403, "expected 403 when non-admin creates settings with retentionDays, got %s %r" % (st, body)

    # 5. Readonly user cannot mutate retentionDays either.
    st, body = pb_update_settings(base_url, ro_token, ro_settings_id, {"chartTime": "1h", "retentionDays": 2})
    assert st in (400, 403), "expected 400/403 for readonly user, got %s %r" % (st, body)
    for bad in (None, False, [], "not an object", 42):
        st, body = pb_update_settings(base_url, admin_token, admin_settings_id, bad)
        assert st == 400, (bad, st, body)
    st, body = pb_update_settings(base_url, admin_token, admin_settings_id, {"chartTime": "24h"})
    assert st == 200 and body["settings"]["retentionDays"] == 7, body
    results["rbac_ok"] = True
    return results


def scenario_admin_max(base_url, super_token, admin_token, admin_id, member_token, member_id, db_path, password):
    second = pb_create_user(base_url, super_token, "other-admin@example.com", password, "admin")
    token, _ = pb_auth_user(base_url, second["email"], password)
    settings_id = pb_get_or_create_settings(base_url, token, second["id"])["id"]
    st, _ = pb_update_settings(base_url, token, settings_id, {"retentionDays": 30})
    assert st == 200
    now = datetime.now(timezone.utc)
    conn = sqlite_connect(db_path)
    try:
        conn.execute("UPDATE user_settings SET settings=? WHERE id=?", ('{"retentionDays":365}', member_id))
        sys_id = uuid.uuid4().hex[:15]
        conn.execute("INSERT INTO systems (id,name,host,port,status,users,info) VALUES (?,?,?,?,?,?,?)",
                     (sys_id, "multi-admin", "127.0.0.1", "45899", "paused", json.dumps([second["id"]]), "{}"))
        keep = seed_stat_row(conn, "system_stats", sys_id, "480m", timedelta(days=15), '{"cpu":7}', now)
        drop = seed_stat_row(conn, "system_stats", sys_id, "480m", timedelta(days=31), '{"cpu":7}', now)
        conn.commit()
    finally:
        conn.close()
    st, body = pb_update_settings(base_url, member_token, member_id, {"chartTime": "12h"})
    assert st == 200 and body["settings"]["retentionDays"] == 365, body
    for val in (None, 30):
        st, _ = pb_update_settings(base_url, member_token, member_id, {"retentionDays": val})
        assert st == 403
    st, _ = pb_update_settings(base_url, admin_token, admin_id, {"retentionDays": 1})
    assert st == 200
    wait_for_condition("admin maximum 30 days", 10, 0.1, lambda: not _check_id_exists(db_path, "system_stats", drop))
    assert _check_id_exists(db_path, "system_stats", keep)
    st, _ = pb_update_settings(base_url, token, settings_id, {"retentionDays": 1})
    assert st == 200
    wait_for_condition("both admins at 1 day", 10, 0.1, lambda: not _check_id_exists(db_path, "system_stats", keep))
    st, _ = pb_update_settings(base_url, admin_token, admin_id, {"retentionDays": 7})
    assert st == 200
    return {"admin_max": 30, "member_365_ignored": True}


def scenario_concurrent_api_stress(base_url, admin_token, admin_settings_id, member_token, concurrency, iterations):
    latencies_ms = []
    status_counts = {}
    unexpected_errors = []
    valid_choices = [1, 3, 7, 14, 30, 365]
    invalid_choices = [0, -2, 366, 2.5, "7", "bad"]

    def worker(idx):
        rng = random.Random(20261224 + idx)
        local_lat = []
        local_statuses = {}
        local_errs = []
        for _ in range(iterations):
            op = rng.choice(("valid_set", "invalid_set", "read_stats", "read_alerts", "read_info", "health"))
            t0 = time.monotonic()
            try:
                if op == "valid_set":
                    val = rng.choice(valid_choices)
                    st, _ = pb_update_settings(base_url, admin_token, admin_settings_id, {"chartTime": "1h", "retentionDays": val})
                    expected = (200,)
                elif op == "invalid_set":
                    val = rng.choice(invalid_choices)
                    st, _ = pb_update_settings(base_url, admin_token, admin_settings_id, {"chartTime": "1h", "retentionDays": val})
                    expected = (400,)
                elif op == "read_stats":
                    st, _ = pb_list_records(base_url, member_token, "system_stats", per_page=20)
                    expected = (200,)
                elif op == "read_alerts":
                    st, _ = pb_list_records(base_url, member_token, "alerts_history", per_page=20)
                    expected = (200,)
                elif op == "read_info":
                    st, _ = _lib.http_json("GET", base_url + "/api/beszel/info", headers=auth_headers(admin_token))
                    expected = (200,)
                else:
                    st, _ = _lib.http_request("GET", base_url + "/api/health")
                    expected = (200,)
                elapsed = (time.monotonic() - t0) * 1000.0
                local_lat.append(elapsed)
                local_statuses[str(st)] = local_statuses.get(str(st), 0) + 1
                if st not in expected:
                    local_errs.append("%s returned %s (expected %s)" % (op, st, expected))
            except Exception as exc:
                local_errs.append("%s raised %r" % (op, exc))
        return local_lat, local_statuses, local_errs

    t_start = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        for lat, sts, errs in pool.map(worker, range(concurrency)):
            latencies_ms.extend(lat)
            for k, v in sts.items():
                status_counts[k] = status_counts.get(k, 0) + v
            unexpected_errors.extend(errs)
    duration_s = max(0.001, time.monotonic() - t_start)

    # Restore default retentionDays=7 after stress run.
    st, body = pb_update_settings(base_url, admin_token, admin_settings_id, {"chartTime": "1h", "retentionDays": 7})
    assert st == 200, "failed to restore retentionDays=7 after stress: %s %r" % (st, body)
    assert not unexpected_errors, "concurrent API stress errors (%d): %s" % (len(unexpected_errors), unexpected_errors[:5])

    total_reqs = len(latencies_ms)
    return {
        "concurrency": concurrency,
        "total_requests": total_reqs,
        "duration_s": round(duration_s, 3),
        "rps": round(total_reqs / duration_s, 1),
        "latency_min_ms": round(min(latencies_ms), 2) if latencies_ms else 0.0,
        "latency_p50_ms": round(percentile(latencies_ms, 50), 2),
        "latency_p95_ms": round(percentile(latencies_ms, 95), 2),
        "latency_max_ms": round(max(latencies_ms), 2) if latencies_ms else 0.0,
        "status_counts": status_counts,
    }


def scenario_retention_db_cleanup(base_url, admin_token, admin_settings_id, admin_user_id, db_path):
    now_utc = datetime.now(timezone.utc)
    conn = sqlite_connect(db_path)
    try:
        sys_id = uuid.uuid4().hex[:15]
        conn.execute(
            "INSERT INTO systems (id, name, host, port, status, users, info) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (sys_id, "cleanup-seed-sys", "127.0.0.1", "45899", "paused", json.dumps([admin_user_id]), "{}"),
        )
        stat_json = '{"cpu": 12.5, "m": 64, "mu": 16, "mp": 25}'
        cstat_json = '[{"name": "app", "cpu": 1.0, "m": 10}]'

        # Seed rows across all granularities and alerts_history.
        keep_1m = seed_stat_row(conn, "system_stats", sys_id, "1m", timedelta(minutes=20), stat_json, now_utc)
        drop_1m = seed_stat_row(conn, "system_stats", sys_id, "1m", timedelta(hours=2), stat_json, now_utc)
        keep_10m = seed_stat_row(conn, "system_stats", sys_id, "10m", timedelta(hours=6), stat_json, now_utc)
        drop_10m = seed_stat_row(conn, "system_stats", sys_id, "10m", timedelta(hours=18), stat_json, now_utc)
        keep_20m = seed_stat_row(conn, "system_stats", sys_id, "20m", timedelta(hours=12), stat_json, now_utc)
        drop_20m = seed_stat_row(conn, "system_stats", sys_id, "20m", timedelta(days=2), stat_json, now_utc)
        sys_120_2d = seed_stat_row(conn, "system_stats", sys_id, "120m", timedelta(days=2), stat_json, now_utc)
        sys_120_4d = seed_stat_row(conn, "system_stats", sys_id, "120m", timedelta(days=4), stat_json, now_utc)
        sys_480_2d = seed_stat_row(conn, "system_stats", sys_id, "480m", timedelta(days=2), stat_json, now_utc)
        sys_480_4d = seed_stat_row(conn, "system_stats", sys_id, "480m", timedelta(days=4), stat_json, now_utc)
        sys_480_10d = seed_stat_row(conn, "system_stats", sys_id, "480m", timedelta(days=10), stat_json, now_utc)
        c_480_2d = seed_stat_row(conn, "container_stats", sys_id, "480m", timedelta(days=2), cstat_json, now_utc)
        c_480_4d = seed_stat_row(conn, "container_stats", sys_id, "480m", timedelta(days=4), cstat_json, now_utc)
        recent = [seed_alert_row(conn, admin_user_id, sys_id, timedelta(minutes=i+1), now_utc) for i in range(251)]
        alert_12h = seed_alert_row(conn, admin_user_id, sys_id, timedelta(hours=12), now_utc)
        alert_2d = seed_alert_row(conn, admin_user_id, sys_id, timedelta(days=2), now_utc)
        alert_4d = seed_alert_row(conn, admin_user_id, sys_id, timedelta(days=4), now_utc)
        conn.commit()
    finally:
        conn.close()

    # Phase 1: Change retentionDays from 7 -> 3 and wait for async cleanup.
    st, _ = pb_update_settings(base_url, admin_token, admin_settings_id, {"chartTime": "1h", "retentionDays": 3})
    assert st == 200, "set retentionDays=3 failed: %s" % st

    must_drop_3d_sys = {drop_1m, drop_10m, drop_20m, sys_120_4d, sys_480_4d, sys_480_10d}
    must_keep_3d_sys = {keep_1m, keep_10m, keep_20m, sys_120_2d, sys_480_2d}

    def check_3d():
        c = sqlite_connect(db_path)
        try:
            rem_sys = existing_ids(c, "system_stats", must_drop_3d_sys | must_keep_3d_sys)
            rem_c = existing_ids(c, "container_stats", {c_480_2d, c_480_4d})
            rem_a = existing_ids(c, "alerts_history", {alert_12h, alert_2d, alert_4d})
            return (not (rem_sys & must_drop_3d_sys)) and (c_480_4d not in rem_c) and (alert_4d not in rem_a)
        finally:
            c.close()

    wait_for_condition("retentionDays=3 cleanup", 10.0, 0.2, check_3d)
    conn = sqlite_connect(db_path)
    try:
        rem_sys = existing_ids(conn, "system_stats", must_keep_3d_sys)
        assert rem_sys == must_keep_3d_sys, "unexpectedly dropped recent records at 3d: missing=%s" % (must_keep_3d_sys - rem_sys)
        assert existing_ids(conn, "container_stats", {c_480_2d}) == {c_480_2d}
        assert existing_ids(conn, "alerts_history", set(recent) | {alert_12h, alert_2d}) == set(recent[:200])
        alert_2d = seed_alert_row(conn, admin_user_id, sys_id, timedelta(days=2), now_utc)
        alert_12h = seed_alert_row(conn, admin_user_id, sys_id, timedelta(hours=12), now_utc)
        conn.commit()
    finally:
        conn.close()

    # Phase 2: Tightest boundary retentionDays = 1.
    st, _ = pb_update_settings(base_url, admin_token, admin_settings_id, {"chartTime": "1h", "retentionDays": 1})
    assert st == 200, "set retentionDays=1 failed: %s" % st

    def check_1d():
        c = sqlite_connect(db_path)
        try:
            rem_sys = existing_ids(c, "system_stats", {sys_120_2d, sys_480_2d})
            rem_c = existing_ids(c, "container_stats", {c_480_2d})
            rem_a = existing_ids(c, "alerts_history", {alert_2d})
            return (not rem_sys) and (not rem_c) and (not rem_a)
        finally:
            c.close()

    wait_for_condition("retentionDays=1 cleanup", 10.0, 0.2, check_1d)
    conn = sqlite_connect(db_path)
    try:
        assert existing_ids(conn, "system_stats", {keep_1m, keep_10m, keep_20m}) == {keep_1m, keep_10m, keep_20m}
        assert existing_ids(conn, "alerts_history", {alert_12h}) == {alert_12h}
        # Phase 3: Expand to 30 days and verify 15d record survives while 35d record is purged.
        keep_15d = seed_stat_row(conn, "system_stats", sys_id, "480m", timedelta(days=15), stat_json, now_utc)
        drop_35d = seed_stat_row(conn, "system_stats", sys_id, "480m", timedelta(days=35), stat_json, now_utc)
        conn.commit()
    finally:
        conn.close()

    st, _ = pb_update_settings(base_url, admin_token, admin_settings_id, {"chartTime": "1h", "retentionDays": 30})
    assert st == 200, "set retentionDays=30 failed: %s" % st
    wait_for_condition(
        "retentionDays=30 cleanup",
        10.0,
        0.2,
        lambda: not _check_id_exists(db_path, "system_stats", drop_35d),
    )
    assert _check_id_exists(db_path, "system_stats", keep_15d), "15d 480m record should survive retentionDays=30"

    # Restore default 7d.
    st, _ = pb_update_settings(base_url, admin_token, admin_settings_id, {"chartTime": "1h", "retentionDays": 7})
    assert st == 200
    return {"phases_passed": ["7->3", "3->1", "1->30", "restore->7"]}


def _cbor_head(major, value):
    major_bits = major << 5
    if value < 24:
        return bytes([major_bits | value])
    if value < 256:
        return bytes([major_bits | 24, value])
    if value < 65536:
        return struct.pack(">BH", major_bits | 25, value)
    if value < 1 << 32:
        return struct.pack(">BI", major_bits | 26, value)
    return struct.pack(">BQ", major_bits | 27, value)


def cbor_encode(obj):
    """Minimal RFC 8949 CBOR encoder (int, float, str, dict, list) for test shards."""
    if isinstance(obj, bool):
        return b"\xf5" if obj else b"\xf4"
    if isinstance(obj, int):
        if obj >= 0:
            return _cbor_head(0, obj)
        return _cbor_head(1, -1 - obj)
    if isinstance(obj, float):
        return b"\xfb" + struct.pack(">d", obj)
    if isinstance(obj, str):
        raw = obj.encode("utf-8")
        return _cbor_head(3, len(raw)) + raw
    if isinstance(obj, list):
        return _cbor_head(4, len(obj)) + b"".join(cbor_encode(item) for item in obj)
    if isinstance(obj, dict):
        return _cbor_head(5, len(obj)) + b"".join(cbor_encode(k) + cbor_encode(v) for k, v in obj.items())
    raise TypeError("unsupported CBOR type: %r" % type(obj))


def write_history_shard_samples(history_dir, samples):
    """Write [4B len][CBOR HistorySample] frames into UTC-hour shards matching history_buffer.go."""
    os.makedirs(history_dir, exist_ok=True)
    by_slot = {}
    for ts_sec, cpu in sorted(samples, key=lambda item: item[0]):
        slot = (ts_sec // 3600) % 24
        by_slot.setdefault(slot, []).append((ts_sec, cpu))
    for slot, items in by_slot.items():
        path = os.path.join(history_dir, "%02d.cbor" % slot)
        with open(path, "wb") as fh:
            for index, (ts_sec, cpu) in enumerate(items):
                if index == 1:
                    fh.write(struct.pack(">I", 1) + b"\xff")
                # HistorySample: {0: Ts, 1: Stats{0:Cpu, 2:Mem, 3:MemUsed, 4:MemPct, 9:DiskTotal, 10:DiskUsed, 11:DiskPct}}
                payload = cbor_encode(
                    {
                        0: int(ts_sec),
                        1: {
                            0: float(cpu),
                            2: 64.0,
                            3: 16.0,
                            4: 25.0,
                            9: 500.0,
                            10: 100.0,
                            11: 20.0,
                        },
                    }
                )
                fh.write(struct.pack(">I", len(payload)) + payload)


def _check_id_exists(db_path, table, rec_id):
    c = sqlite_connect(db_path)
    try:
        return bool(existing_ids(c, table, {rec_id}))
    finally:
        c.close()


def scenario_multi_agent_isolation_and_backfill(base_url, admin_token, admin_user_id, pub_key, agent_bin, work_dir, db_path, agent_count, reconnect_rounds):
    agents_root = os.path.join(work_dir, "agents")
    procs = []
    agent_infos = []
    try:
        # Spawn N isolated agents (agent-0..N-2 record history every 1s; last agent disables history).
        for i in range(agent_count):
            port = _lib.free_tcp_port()
            data_dir = os.path.join(agents_root, "user-%d" % i, "data")
            log_path = os.path.join(agents_root, "user-%d" % i, "agent.log")
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            interval = "0" if (i == agent_count - 1 and agent_count > 1) else "1s"
            proc = start_agent(agent_bin, data_dir, port, pub_key, interval, log_path)
            procs.append(proc)
            wait_for_tcp_port(port, timeout_s=15.0, proc=proc)
            agent_infos.append(
                {
                    "index": i,
                    "port": port,
                    "data_dir": data_dir,
                    "log_path": log_path,
                    "interval": interval,
                    "history_dir": os.path.join(data_dir, "history"),
                }
            )

        # Let agents run completely offline so their ring buffers collect real snapshots.
        time.sleep(5.5)

        for info in agent_infos:
            fcount, total_bytes = dir_stats(info["history_dir"])
            info["offline_files"] = fcount
            info["offline_bytes"] = total_bytes
            if info["interval"] == "0":
                assert total_bytes == 0, "agent-%d with HISTORY_INTERVAL=0 must not buffer history (bytes=%d)" % (info["index"], total_bytes)
            else:
                assert fcount >= 1 and total_bytes > 0, "agent-%d did not write offline history shards" % info["index"]
                frames = 0
                for name in os.listdir(info["history_dir"]):
                    with open(os.path.join(info["history_dir"], name), "rb") as stream:
                        while len(header := stream.read(4)) == 4:
                            size = struct.unpack(">I", header)[0]
                            assert 0 < size <= 1 << 20
                            if len(stream.read(size)) == size:
                                frames += 1
                assert frames >= 3, "1s sampling was throttled by the live stats cache"
                assert fcount <= 24, "agent-%d exceeded 24 hourly shards: %d" % (info["index"], fcount)

        # Keep the SSH systems pending until all shards are ready. The last
        # system gets an unreachable SSH port and can only backfill via WebSocket.
        now = datetime.now(timezone.utc)
        now_sec = int(now.timestamp())
        for info in agent_infos:
            i = info["index"]
            procs[i].kill()
            procs[i].wait(timeout=10)
            marker = 20 + i
            samples = [(now_sec - m * 60, marker) for m in range(5, 546)]
            samples += [(now_sec - 86401, 98), (now_sec + 120, 99)]
            write_history_shard_samples(info["history_dir"], samples)
            slot = ((now_sec - 300) // 3600) % 24
            with open(os.path.join(info["history_dir"], "%02d.cbor" % slot), "ab") as fh:
                fh.write(struct.pack(">I", 0x7FFFFFFF) + b"\xff\xfe\xfd")
            empty_slot = ((now_sec // 3600) + 5) % 24
            with open(os.path.join(info["history_dir"], "%02d.cbor" % empty_slot), "wb"):
                pass

        def register(info):
            i = info["index"]
            ws = i == agent_count - 1
            status, record = _lib.http_json(
                "POST", base_url + "/api/collections/systems/records", headers=auth_headers(admin_token),
                body=json_body({"name": "stress-agent-%d" % i, "host": "127.0.0.1",
                                "port": str(_lib.free_tcp_port() if ws else info["port"]), "users": [admin_user_id]}))
            assert status == 200, (status, record)
            info["system"] = record["id"]
            extra = {}
            conn = sqlite_connect(db_path)
            try:
                if not ws:
                    seed_stat_row(conn, "system_stats", record["id"], "1m", timedelta(hours=10), '{"cpu":5}', now)
                else:
                    token = uuid.uuid4().hex
                    conn.execute("INSERT INTO fingerprints (id,system,token,fingerprint) VALUES (?,?,?,?)",
                                 (uuid.uuid4().hex[:15], record["id"], token, ""))
                    extra = {"TOKEN": token, "HUB_URL": base_url}
                conn.commit()
            finally:
                conn.close()
            procs[i] = start_agent(agent_bin, info["data_dir"], info["port"], pub_key,
                                   "invalid-duration" if ws else "1s", info["log_path"], extra)
            if not ws:
                wait_for_tcp_port(info["port"], proc=procs[i])

        with concurrent.futures.ThreadPoolExecutor(max_workers=agent_count) as pool:
            list(pool.map(register, agent_infos))

        def all_backfilled():
            conn = sqlite_connect(db_path)
            try:
                for info in agent_infos:
                    sid = info["system"]
                    if conn.execute("SELECT status FROM systems WHERE id=?", (sid,)).fetchone()[0] != "up":
                        return False
                    rows = conn.execute("SELECT type,stats,created FROM system_stats WHERE system=?", (sid,)).fetchall()
                    marker = 20 + info["index"]
                    coarse = [json.loads(row[1])["cpu"] for row in rows if row[0] == "10m"]
                    raw = [row for row in rows if row[0] == "1m" and json.loads(row[1])["cpu"] == marker]
                    if len(coarse) < 54 or len(raw) < 54:
                        return False
                    assert set(coarse) == {marker}, (sid, set(coarse))
                    assert all(row[2] <= datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.999Z") for row in rows)
                    assert {"20m", "120m", "480m"} <= {row[0] for row in rows}
                return True
            finally:
                conn.close()

        wait_for_condition("all SSH and WebSocket agents backfilled three pages", 55, 0.5, all_backfilled)
        with open(agent_infos[-1]["log_path"], encoding="utf-8", errors="replace") as log:
            content = log.read()
            assert "Invalid HISTORY_INTERVAL" in content and "WebSocket connected" in content
        target = agent_infos[0]
        sys_id = target["system"]

        # Wait a moment after the initial backfill to ensure repeated reconnects stay idempotent.
        time.sleep(2.5)
        c = sqlite_connect(db_path)
        try:
            counts_by_type = dict(
                c.execute("SELECT type, COUNT(*) FROM system_stats WHERE system = ? GROUP BY type", (sys_id,)).fetchall()
            )
            counts_20m_before = counts_by_type.get("20m", 0)
            counts_120m_before = counts_by_type.get("120m", 0)
        finally:
            c.close()

        # Reconnect chaos: kill and restart agent-0 multiple rounds and verify recovery + no crash.
        for r in range(reconnect_rounds):
            procs[0].kill()
            procs[0].wait(timeout=10)
            time.sleep(1.0)
            procs[0] = start_agent(agent_bin, target["data_dir"], target["port"], pub_key, "1s", target["log_path"])
            wait_for_tcp_port(target["port"], timeout_s=15.0, proc=procs[0])

        # Force a fresh poll; a stale up status cannot prove reconnection.
        for state in ("paused", "pending"):
            status, body = _lib.http_json("PATCH", base_url + "/api/collections/systems/records/" + sys_id,
                                          headers=auth_headers(admin_token), body=json_body({"status": state}))
            assert status == 200 and body["status"] == state, body

        # Verify Hub recovers agent-0 to 'up' after chaos restarts and doesn't duplicate buckets.
        def check_recovered():
            st2, sys_rec = _lib.http_json(
                "GET",
                base_url + "/api/collections/systems/records/" + sys_id,
                headers=auth_headers(admin_token),
            )
            return st2 == 200 and isinstance(sys_rec, dict) and sys_rec.get("status") == "up"

        wait_for_condition("agent-0 recovery after chaos restarts", 35.0, 0.5, check_recovered)
        c = sqlite_connect(db_path)
        try:
            counts_after = dict(
                c.execute("SELECT type, COUNT(*) FROM system_stats WHERE system = ? GROUP BY type", (sys_id,)).fetchall()
            )
            assert counts_after.get("20m", 0) <= counts_20m_before + 1, "20m buckets ballooned across reconnects: %r -> %r" % (counts_20m_before, counts_after.get("20m", 0))
            assert counts_after.get("120m", 0) <= counts_120m_before + 1, "120m buckets ballooned across reconnects: %r -> %r" % (counts_120m_before, counts_after.get("120m", 0))
        finally:
            c.close()

        # Verify agent log has no fatal errors / panics.
        log_hits = []
        for info in agent_infos:
            log_hits.extend(check_log_clean(info["log_path"], "agent-%d" % info["index"]))
        assert not log_hits, "Agent logs contained errors: %s" % log_hits[:5]

        # Re-check shard count & total size remain strictly bounded.
        final_stats = []
        for info in agent_infos:
            fcount, total_bytes = dir_stats(info["history_dir"])
            assert fcount <= 24, "agent-%d shard count exceeded 24: %d" % (info["index"], fcount)
            assert total_bytes <= 24 * (4 << 20)
            assert all(os.path.getsize(os.path.join(info["history_dir"], name)) <= 4 << 20
                       for name in os.listdir(info["history_dir"]))
            final_stats.append(
                {
                    "index": info["index"],
                    "interval": info["interval"],
                    "offline_files": info["offline_files"],
                    "offline_bytes": info["offline_bytes"],
                    "final_files": fcount,
                    "final_bytes": total_bytes,
                }
            )

        return {
            "agents": final_stats,
            "samples_per_agent": 541,
            "transports": ["ssh", "websocket"],
            "corrupt_shard_recovery_ok": True,
            "backfilled_counts_by_type": counts_by_type,
            "reconnect_rounds": reconnect_rounds,
        }
    finally:
        for proc in procs:
            if proc is not None and proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass


def main():
    parser = argparse.ArgumentParser(description="Stress and edge-case E2E tests for Beszel history sync & retention.")
    parser.add_argument("--concurrency", type=int, default=16, help="Concurrent worker threads for API stress (1..64)")
    parser.add_argument("--iterations", type=int, default=40, help="Requests per worker thread (1..500)")
    parser.add_argument("--agents", type=int, default=4, help="Isolated agent processes to launch (2..12)")
    parser.add_argument("--reconnect-rounds", type=int, default=3, help="Kill/restart cycles on agent-0 (1..10)")
    args = parser.parse_args()
    if not 1 <= args.concurrency <= 64:
        parser.error("--concurrency must be between 1 and 64")
    if not 1 <= args.iterations <= 500:
        parser.error("--iterations must be between 1 and 500")
    if not 2 <= args.agents <= 12:
        parser.error("--agents must be between 2 and 12")
    if not 1 <= args.reconnect_rounds <= 10:
        parser.error("--reconnect-rounds must be between 1 and 10")

    artifacts_dir = _lib.new_artifacts_dir("history-retention-stress")
    scratch = os.path.join(_lib.REPO_ROOT, ".tmp")
    os.makedirs(scratch, exist_ok=True)
    temp_dir = tempfile.mkdtemp(prefix=TEMP_PREFIX + "-", dir=scratch)
    hub_data_dir = os.path.join(temp_dir, "hub-data")
    hub_log_path = os.path.join(artifacts_dir, "hub.log")
    db_path = os.path.join(hub_data_dir, "data.db")
    hub_port = _lib.free_tcp_port()
    base_url = "http://127.0.0.1:%d" % hub_port

    hub_proc = None
    report = {
        "run_id": os.path.basename(artifacts_dir),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "scenarios": {},
    }
    try:
        print("[1/5] Building isolated hub and agent binaries...")
        _lib.run_native(["go", "test", "-tags=testing", "-count=1", "-run", "^TestHistoryHandlerWireFormat$", "./agent"],
                        cwd=_lib.REPO_ROOT, env=_lib.child_env(GOEXPERIMENT="nojsonv2"))
        hub_bin, agent_bin = build_binaries(os.path.join(temp_dir, "bin"))

        print("[2/5] Starting isolated Hub on %s..." % base_url)
        os.makedirs(hub_data_dir, exist_ok=True)
        hub_env = _lib.child_env(
            APP_URL=base_url,
            CHECK_UPDATES="false",
            BESZEL_LOG_LEVEL="info",
        )
        hub_proc = _lib.popen_hidden(
            [hub_bin, "serve", "--http=127.0.0.1:%d" % hub_port, "--dir=%s" % hub_data_dir],
            cwd=artifacts_dir,
            env=hub_env,
            stdout_path=hub_log_path,
        )
        _lib.wait_for_http(base_url + "/api/health", timeout_s=30.0, poll_s=0.25, process=hub_proc)

        admin_email = "stress-admin@example.com"
        admin_pass = "Beszel-Stress-2026!"
        admin_token, admin_user = pb_create_first_admin(base_url, admin_email, admin_pass)
        super_token = pb_auth_superuser(base_url, admin_email, admin_pass)

        member_user = pb_create_user(base_url, super_token, "stress-member@example.com", admin_pass, "user")
        member_token, _ = pb_auth_user(base_url, "stress-member@example.com", admin_pass)
        ro_user = pb_create_user(base_url, super_token, "stress-ro@example.com", admin_pass, "readonly")
        ro_token, _ = pb_auth_user(base_url, "stress-ro@example.com", admin_pass)

        admin_settings = pb_get_or_create_settings(base_url, admin_token, admin_user["id"])
        member_settings = pb_get_or_create_settings(base_url, member_token, member_user["id"])
        ro_settings = pb_get_or_create_settings(base_url, ro_token, ro_user["id"])

        status, info = _lib.http_json("GET", base_url + "/api/beszel/info", headers=auth_headers(admin_token))
        assert status == 200 and isinstance(info, dict) and info.get("key"), "failed to get hub SSH public key: %s %r" % (status, info)
        pub_key = info["key"]

        print("[3/5] Running retentionDays boundary & RBAC validation...")
        report["scenarios"]["retention_validation"] = scenario_retention_validation(
            base_url, admin_token, admin_settings["id"], member_token, member_user["id"], member_settings["id"], ro_token, ro_settings["id"]
        )

        report["scenarios"]["multi_admin"] = scenario_admin_max(
            base_url, super_token, admin_token, admin_settings["id"], member_token, member_settings["id"], db_path, admin_pass
        )
        print("[4/5] Running concurrent API stress (%d threads x %d reqs)..." % (args.concurrency, args.iterations))
        report["scenarios"]["concurrent_api_stress"] = scenario_concurrent_api_stress(
            base_url, admin_token, admin_settings["id"], member_token, args.concurrency, args.iterations
        )

        print("[5/5] Running DB retention cleanup & %d-agent isolation/backfill stress..." % args.agents)
        report["scenarios"]["retention_db_cleanup"] = scenario_retention_db_cleanup(
            base_url, admin_token, admin_settings["id"], admin_user["id"], db_path
        )
        report["scenarios"]["multi_agent_isolation_and_backfill"] = scenario_multi_agent_isolation_and_backfill(
            base_url,
            admin_token,
            admin_user["id"],
            pub_key,
            agent_bin,
            temp_dir,
            db_path,
            args.agents,
            args.reconnect_rounds,
        )

        log_hits = check_log_clean(hub_log_path, "hub")
        assert not log_hits, "Hub log contained fatal/locking errors: %s" % log_hits[:5]


    except Exception as exc:
        report["ok"] = False
        report["error"] = str(exc)
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        _lib.write_json(os.path.join(artifacts_dir, "report.json"), report)
        raise
    finally:
        if hub_proc is not None and hub_proc.poll() is None:
            hub_proc.kill()
            try:
                hub_proc.wait(timeout=5)
            except Exception:
                pass
        # Windows can retain handles briefly after process termination.
        for attempt in range(20):
            try:
                shutil.rmtree(temp_dir)
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.25)

    report["ok"] = True
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    _lib.write_json(os.path.join(artifacts_dir, "report.json"), report)
    print("Stress & edge-case suite PASSED. Report: %s" % os.path.join(artifacts_dir, "report.json"))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Exception as err:
        _lib.fail("History/retention stress test FAILED: %s" % err)
