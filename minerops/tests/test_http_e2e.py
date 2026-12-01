import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from helpers import World, fleet
from sim import Farm, serve_http

from minerops.f2pool import F2PoolClient
from minerops.hiveos import HiveClient
from minerops.httpx import HttpError
from minerops.web import make_handler

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def get(url, token=None, body=None):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **({"X-Admin-Token": token} if token else {})},
                                 method="GET" if body is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if r.headers.get("Content-Type", "").startswith("application/json") else raw.decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


class HttpClients(unittest.TestCase):
    def test_hive_pagination_auth_429(self):
        farm = Farm(fleet(5))
        srv, st = serve_http(farm, page_size=2)
        api = f"http://127.0.0.1:{srv.server_address[1]}/api/v2"
        c = HiveClient(api, "T", per_minute=600)
        rigs = c.fetch_fleet()
        self.assertEqual(len(rigs), 5)
        self.assertEqual(sum(len(r.gpus) for r in rigs), 16)
        self.assertTrue(all(r.online and r.total_hash > 0 for r in rigs))
        st["force429"] = 2
        rigs = c.fetch_fleet()
        self.assertEqual(len(rigs), 5)
        self.assertEqual(st["n429"], 2)
        with self.assertRaises(HttpError):
            HiveClient(api, "wrong").farms()
        c.command(1, 2, "restart_miner")
        self.assertEqual(farm.rigs[2].hive_cmds, ["restart_miner"])
        srv.shutdown()

    def test_rate_limiter_spacing(self):
        farm = Farm(fleet(2))
        srv, _ = serve_http(farm, page_size=10)
        c = HiveClient(f"http://127.0.0.1:{srv.server_address[1]}/api/v2", "T", per_minute=60)
        t0 = time.time()
        for _ in range(25):
            c.farms()
        self.assertGreater(time.time() - t0, 9.0)      # bucket of 15, then 1/s
        srv.shutdown()

    def test_f2pool(self):
        farm = Farm(fleet(3))
        srv, _ = serve_http(farm)
        c = F2PoolClient(f"http://127.0.0.1:{srv.server_address[1]}", "S", "pearl")
        ws = c.workers("sawey123")
        self.assertEqual(sorted(w["name"] for w in ws), ["rig1", "rig2", "rig3"])
        srv.shutdown()


class WebApi(unittest.TestCase):
    def test_dashboard_and_controls(self):
        from http.server import ThreadingHTTPServer
        w = World(fleet(3))
        w.warm(12)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(w.eng, "ADMIN"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        code, html = get(base + "/")
        self.assertEqual(code, 200)
        self.assertIn("紧急停止自动运维", html)
        self.assertIn("AI 自动运维", html)
        code, js = get(base + "/embed.js")
        self.assertIn("mo-stop", js)
        code, ov = get(base + "/api/overview")
        self.assertEqual((ov["rigs"], ov["rigs_online"], ov["gpus"]), (3, 3, 10))
        self.assertGreaterEqual(ov["fleet_health"], 95)
        for p in ("/api/rigs", "/api/incidents", "/api/incidents?status=all", "/api/actions", "/api/faulty-gpus", "/api/kb", "/api/events", "/api/report"):
            self.assertEqual(get(base + p)[0], 200, p)
        self.assertEqual(get(base + "/api/estop", body={"on": True})[0], 401)
        self.assertEqual(get(base + "/api/estop", token="bad", body={"on": True})[0], 401)
        code, ov = get(base + "/api/estop", token="ADMIN", body={"on": True})
        self.assertEqual(code, 200)
        self.assertTrue(ov["estop"])
        code, ov = get(base + "/api/ai", token="ADMIN", body={"enabled": False})
        self.assertFalse(ov["ai_enabled"])
        code, ov = get(base + "/api/mode", token="ADMIN", body={"mode": "canary", "canary_rigs": ["rig2"]})
        self.assertEqual((ov["mode"], ov["canary"]), ("canary", ["rig2"]))
        self.assertEqual(get(base + "/api/mode", token="ADMIN", body={"mode": "yolo"})[0], 400)
        code, hz = get(base + "/healthz")
        self.assertEqual(code, 200)
        srv.shutdown()


class EndToEnd(unittest.TestCase):
    """Runs the real service process (python -m minerops run) against the HTTP mock of HiveOS + F2Pool."""

    def test_service_process(self):
        farm = Farm(fleet(5))
        srv, _ = serve_http(farm, page_size=3)
        stop = threading.Event()

        def ticker():
            while not stop.is_set():
                farm.tick()
                time.sleep(1)
        threading.Thread(target=ticker, daemon=True).start()
        tmp = tempfile.mkdtemp(prefix="minerops-e2e-")
        port = free_port()
        conf = os.path.join(tmp, "minerops.conf")
        with open(conf, "w") as f:
            f.write(f"""[general]
state_dir = {tmp}/state
log_dir = {tmp}/log
[hiveos]
token = T
api = http://127.0.0.1:{srv.server_address[1]}/api/v2
interval = 5
max_requests_per_minute = 600
[f2pool]
api_secret = S
api = http://127.0.0.1:{srv.server_address[1]}
accounts = sawey123
interval = 5
[ssh]
enabled = false
[ops]
initial_mode = full
auto_promote = false
verify_delay = 12
verify_delay_reboot = 12
[codex]
enabled = false
[web]
listen = 127.0.0.1:{port}
admin_token = ADMIN
""")
        env = dict(os.environ, PYTHONPATH=ROOT)
        p = subprocess.Popen([sys.executable, "-m", "minerops", "-c", conf, "run"], env=env, cwd=tmp,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        base = f"http://127.0.0.1:{port}"
        try:
            for _ in range(60):
                try:
                    if get(base + "/healthz")[0] == 200 and get(base + "/api/overview")[1].get("rigs") == 5:
                        break
                except OSError:
                    pass
                time.sleep(0.5)
            code, ov = get(base + "/api/overview")
            self.assertEqual((code, ov["rigs"], ov["gpus"]), (200, 5, 16))
            self.assertIsNotNone(ov["last_pool_ok"])
            # inject a crashed miner that a restart fixes
            farm.rigs[4].miner_dead, farm.rigs[4].miner_fault_fix_by = True, {"restart_miner"}
            deadline = time.time() + 90
            inc = []
            while time.time() < deadline:
                inc = [i for i in get(base + "/api/incidents?status=all")[1] if i["category"] == "miner_down"]
                if inc and inc[0]["status"] == "resolved":
                    break
                time.sleep(1)
            self.assertTrue(inc and inc[0]["status"] == "resolved", inc)
            self.assertEqual(farm.rigs[4].hive_cmds, ["restart_miner"])
            acts = get(base + "/api/actions")[1]
            self.assertEqual([(a["action"], a["verified"]) for a in acts], [("restart_miner", 1)],
                             json.dumps([acts, get(base + "/api/incidents?status=all")[1]], ensure_ascii=False, indent=0)[:6000])
            self.assertEqual(get(base + "/api/overview")[1]["success_7d"]["incident_rate"], 1.0)
            # CLI against the same database while the service runs
            out = subprocess.run([sys.executable, "-m", "minerops", "-c", conf, "status"], env=env, capture_output=True, text=True, timeout=30)
            self.assertIn("矿机 5/5 在线", out.stdout)
            out = subprocess.run([sys.executable, "-m", "minerops", "-c", conf, "estop", "on"], env=env, capture_output=True, text=True, timeout=30)
            self.assertTrue(get(base + "/api/overview")[1]["estop"])
            out = subprocess.run([sys.executable, "-m", "minerops", "-c", conf, "report"], env=env, capture_output=True, text=True, timeout=30)
            self.assertIn("运维日报", out.stdout)
            self.assertIn("重启矿工", out.stdout)
            self.assertTrue(os.path.exists(os.path.join(tmp, "log", "minerops.log")))
            self.assertTrue(os.listdir(os.path.join(tmp, "state", "backups")))
        finally:
            p.send_signal(signal.SIGTERM)
            try:
                rc = p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()
                rc = -9
            stop.set()
            srv.shutdown()
        self.assertEqual(rc, 0, p.stdout.read() if p.stdout else "")


if __name__ == "__main__":
    unittest.main()
