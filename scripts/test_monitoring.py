"""Run after building internal/site/dist. Requires cbor2, playwright and Chromium."""
import json
import os
import secrets
import socket
import struct
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, ProxyHandler, build_opener

import cbor2
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
EXE = ".exe" if os.name == "nt" else ""
VERSION = "0.21.2-om.1"
ENV = {k: v for k, v in os.environ.items() if not k.startswith("BESZEL_") and k not in {
    "TOKEN", "TOKEN_FILE", "KEY", "KEY_FILE", "HUB_URL", "SHARE_ALL_SYSTEMS", "GPU_INTERVAL",
    "SKIP_GPU", "TRUSTED_AUTH_HEADER", "DATA_DIR", "HOST_PROC", "CONFIG", "USER_EMAIL",
}}
ENV.update(GOEXPERIMENT="nojsonv2", CGO_ENABLED="0", CHECK_UPDATES="false")


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(check, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {check.__name__}")


def seed_history(directory):
    directory.mkdir(parents=True)
    start = (int(time.time()) // 600 - 4) * 600
    for i in range(30):
        ts = start + 60 * i
        stats = {0: 22.5, 2: 64, 3: 16, 4: 25, 9: 500, 10: 100, 11: 20,
                 13: 2, 32: [0, 2097152], 35: [0, 3, 8, 0, 6, 120]}
        if i % 10:
            stats.update({38: [i, 3, 2, i / 2, 1, 0.5], 39: [0, i * 2]})
        data = cbor2.dumps({0: ts, 1: stats})
        with (directory / f"{ts // 3600 % 24:02d}.cbor").open("ab") as handle:
            handle.write(struct.pack(">I", len(data)) + data)


class Monitoring(unittest.TestCase):
    @classmethod
    def start(cls, name, command, **env):
        log = (cls.work / (name + ".log")).open("wb")
        cls.addClassCleanup(log.close)
        proc = subprocess.Popen(command, cwd=cls.work, env={**ENV, **env}, stdout=log,
                                stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

        def stop():
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=10)
        cls.addClassCleanup(stop)

    @classmethod
    def api(cls, path, token="", data=None, expected=200):
        req = Request(cls.url + "/api/" + path,
                      data=json.dumps(data).encode() if data is not None else None,
                      headers={"Authorization": token, "Content-Type": "application/json"})
        try:
            res = build_opener(ProxyHandler({})).open(req, timeout=10)
        except HTTPError as exc:
            res = exc
        with res:
            if res.code != expected:
                raise AssertionError(f"{path} expected {expected}, got {res.code}: {res.read()[:200]!r}")
            if path == "beszel/info" and "no-store" not in res.headers.get("Cache-Control", ""):
                raise AssertionError("Authenticated response allowed shared caching")
            return None if res.code == 204 else json.load(res)

    @classmethod
    def rows(cls, period="1m", token=None):
        return cls.api(f"collections/system_stats/records?perPage=100&sort=created&filter=type%3D%27{period}%27",
                       token or cls.admin["token"])["items"]

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="beszel-monitor-")
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name)
        cls.url = f"http://127.0.0.1:{port()}"
        cls.password = secrets.token_urlsafe(24)
        bins = Path(os.environ.get("MONITOR_BIN", tmp.name)).resolve()
        hub, agent = [bins / (name + EXE) for name in ("beszel", "beszel-agent")]
        if "MONITOR_BIN" not in os.environ:
            for binary, name in [(hub, "hub"), (agent, "agent")]:
                subprocess.run(["go", "build", "-o", binary, "./internal/cmd/" + name],
                               env=ENV, cwd=ROOT, check=True)
        cls.start("hub", [hub, "serve", "--http=" + cls.url.split("//")[1], "--dir=hub"], APP_URL=cls.url)

        def health():
            try:
                return cls.api("health")
            except OSError:
                return False
        wait_for(health)
        email = "admin@example.org"
        cls.api("beszel/create-user", data={"email": email, "password": cls.password})

        def login(account, collection="users"):
            return cls.api(f"collections/{collection}/auth-with-password",
                           data={"identity": account, "password": cls.password})
        cls.admin = login(email)
        root = login(email, "_superusers")["token"]
        member = "member@example.org"
        cls.api("collections/users/records", root, {"email": member, "password": cls.password,
                "passwordConfirm": cls.password, "verified": True, "role": "user"})
        cls.member = login(member)
        for account in (cls.member, cls.admin):
            cls.api("collections/user_settings/records", account["token"],
                    {"user": account["record"]["id"], "settings": {"chartTime": "1h"}})
        cls.info = cls.api("beszel/info", cls.admin["token"])
        seed_history(cls.work / "agent" / "history")
        gpu = cls.work / "nvidia-smi.go"
        gpu.write_text("""package main
import ("fmt"; "os"; "strings"; "time")
func main(){
    os.WriteFile("gpu-args",[]byte(strings.Join(os.Args[1:]," ")),0600)
    fmt.Println("0, NVIDIA Test, 40, 10, 100, 35, 45")
    for {if _,err:=os.Stat("running"); err!=nil {return}; time.Sleep(100*time.Millisecond)}
}
""", encoding="utf8")
        subprocess.run(["go", "build", "-o", cls.work / ("nvidia-smi" + EXE), gpu],
                       cwd=ROOT, env=ENV, check=True)
        running = cls.work / "running"
        running.touch()

        def finish_fixture():
            running.unlink(missing_ok=True)
            time.sleep(0.3)
        cls.addClassCleanup(finish_fixture)
        agent_port = port()
        cls.start("agent", [agent], KEY=cls.info["key"], LISTEN=f"127.0.0.1:{agent_port}",
                  DATA_DIR=str(cls.work / "agent"), GPU_COLLECTOR="nvidia-smi", DISABLE_SYSTEMD="true",
                  HISTORY_INTERVAL="60s", PATH=str(cls.work) + os.pathsep + ENV["PATH"])
        wait_for((cls.work / "gpu-args").exists)
        cls.system = cls.api("collections/systems/records", cls.admin["token"], {
            "host": "127.0.0.1", "port": str(agent_port), "name": "monitor-test",
            "users": [cls.admin["record"]["id"]]})["id"]

        def backfilled():
            return len([r for r in cls.rows() if "psi" in r["stats"]]) >= 27
        wait_for(backfilled, 60)

    def test_gpu(self):
        args = (self.work / "gpu-args").read_text().split()
        self.assertEqual(args[args.index("-l") + 1], "15")
        self.assertTrue(any(row["stats"].get("g") for row in self.rows()))

    def test_storage_and_pressure(self):
        raw = [r["stats"] for r in self.rows() if r["stats"].get("dio") == [0, 2097152]]
        self.assertEqual(len(raw), 30)
        self.assertTrue(all("dw" not in s for s in raw))
        self.assertNotIn("psi", raw[0])
        self.assertEqual(raw[1]["iops"], [0, 2])
        self.assertEqual(raw[1]["psi"], [1, 3, 2, 0.5, 1, 0.5])
        buckets = [r["stats"] for r in self.rows("10m") if "psi" in r["stats"]]
        self.assertEqual(len(buckets), 3)
        for i, stats in enumerate(buckets):
            self.assertEqual(stats["psi"][0], 10 * i + 5)
            self.assertEqual(stats["psim"][0], 10 * i + 9)
            self.assertEqual(stats["iopsm"], [0, 2 * (10 * i + 9)])
            self.assertEqual(stats["iops"], [0, 2 * (10 * i + 5)])

    def test_isolation_under_load(self):
        def query(i):
            user = self.member if i % 2 else self.admin
            return {r["system"] for r in self.rows(token=user["token"])}
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(query, range(120)))
        self.assertEqual(results, [{self.system}, set()] * 60)
        member = self.member["token"]
        self.assertEqual(self.api("collections/systems/records", member)["items"], [])
        self.api("beszel/smart/refresh?system=" + self.system, member, {}, expected=404)
        self.api("beszel/systemd/info?service=test&system=" + self.system, member, expected=404)

    def test_realtime_membership(self):
        topic = "rt_metrics?options=" + quote(json.dumps({"query": {"system": self.system}}))

        def listen(account):
            with build_opener(ProxyHandler({})).open(self.url + "/api/realtime", timeout=5) as stream:
                def payload():
                    for line in stream:
                        if line.startswith(b"data:"):
                            return json.loads(line[5:])
                    self.fail("Realtime connection closed unexpectedly")

                client = payload()["clientId"]
                self.api("realtime", account["token"], {"clientId": client, "subscriptions": [topic]}, 204)
                try:
                    return payload()
                except TimeoutError:
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            admin, member = pool.map(listen, [self.admin, self.member])
        self.assertIsNotNone(admin)
        self.assertIn("stats", admin)
        self.assertIsNone(member)

    def test_ui_bursts(self):
        self.assertEqual(self.info["v"], VERSION)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("MONITOR_CHROMIUM"))
            page = browser.new_page(locale="en-US")
            page.set_default_timeout(8000)
            errors, queries = [], []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.on("response", lambda res: errors.append(str(res.status)) if res.status >= 500 else None)
            page.on("request", lambda req: queries.append(req.url) if "/system_stats/records" in req.url else None)
            page.goto(self.url)
            page.locator('input[name=email]').fill("admin@example.org")
            page.locator('input[name=password]').fill(self.password)
            page.locator("form button").first.click()
            expect(page.get_by_text("oh-my-beszel " + VERSION, exact=True)).to_be_visible(timeout=15000)
            page.goto(self.url + "/system/" + self.system)
            psi = page.get_by_text("Host I/O pressure (PSI)", exact=True)
            expect(psi).to_be_visible(timeout=15000)
            expect(page.get_by_text("IOPS", exact=True).first).to_be_visible()
            baseline = len(queries)
            if out := os.environ.get("MONITOR_SCREENSHOTS"):
                psi.evaluate("el => el.scrollIntoView({block:'center'})")
                page.wait_for_timeout(600)
                page.screenshot(path=str(Path(out) / "monitor-start.png"))
            for width in (1366, 390):
                page.set_viewport_size({"width": width, "height": 860})
                psi.scroll_into_view_if_needed()
                buttons = [page.get_by_role("button", name=name, exact=True) for name in ("10s", "60s", "300s")]
                for i in range(30):
                    buttons[i % 3].click()
                expect(buttons[2]).to_have_attribute("aria-pressed", "true")
                buttons[0].evaluate("""el => {
                    const windows = el.parentElement.querySelectorAll('button')
                    for (let i = 0; i < 302; ++i) windows[i % 3].click()
                }""")
                expect(buttons[1]).to_have_attribute("aria-pressed", "true")
                expect(page.get_by_text("Some tasks stalled", exact=True).first).to_be_visible()
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                trigger = page.get_by_role("button", name="Disk I/O · View more", exact=True)
                for _ in range(4):
                    trigger.click()
                    dialog = page.get_by_role("dialog", name="Disk I/O")
                    expect(dialog).to_be_visible()
                    expect(dialog.get_by_text("I/O Await", exact=True)).to_be_visible()
                    self.assertTrue(dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1"))
                    page.keyboard.press("Escape")
                    expect(dialog).to_be_hidden()
                if out := os.environ.get("MONITOR_SCREENSHOTS"):
                    psi.evaluate("el => el.scrollIntoView({block:'center'})")
                    page.wait_for_timeout(450)
                    page.screenshot(path=str(Path(out) / f"monitor-{width}.png"))
            self.assertEqual(len(queries), baseline)
            page.evaluate("localStorage.setItem('lang','zh-CN')")
            page.reload()
            expect(page.get_by_text("主机 I/O 压力 (PSI)", exact=True)).to_be_visible(timeout=15000)
            expect(page.get_by_text("每秒读写操作数", exact=True).first).to_be_visible()
            self.assertEqual(errors, [])
            browser.close()

    def test_z_logs(self):
        for name in ["hub", "agent"]:
            log = (self.work / (name + ".log")).read_text(encoding="utf8", errors="replace")
            for issue in ("panic:", "fatal error:", "database is locked", "SQLITE_BUSY", "DATA RACE"):
                self.assertNotIn(issue, log, msg=f"{name}: {issue}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
