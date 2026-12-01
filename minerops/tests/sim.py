"""Simulated HiveOS farm + F2Pool + rigs reachable over 'SSH', with fault injection."""
from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

from minerops.hiveos import parse_worker

BASE = {"RTX 3090": (120.0, 320), "RTX 5080": (160.0, 330), "RTX 5060 Ti": (60.0, 160), "CMP 50HX": (70.0, 230)}


class Gpu:
    def __init__(self, idx, model, bus):
        self.idx, self.model, self.bus = idx, model, bus
        self.base, self.pl = BASE.get(model, (50.0, 200))
        self.fault: Optional[str] = None      # zero | lost | low | hot | hotcrit | fanfail
        self.fix_by: set = set()              # actions that clear the fault
        self.fan = 60.0
        self.locked = None
        self.temp_override = None

    def stats(self, running: bool) -> Dict[str, Any]:
        h = 0.0 if not running else self.base
        temp = 62.0
        if self.fault == "zero":
            h = 0.0
        if self.fault == "low":
            h = self.base * 0.4
        if self.fault == "hot":
            temp = 84.0 - (self.fan - 60) * 0.15 - (320 - self.pl) * 0.05
        if self.fault == "hotcrit":
            temp = 93.0 if running else 55.0
        if self.fault == "fanfail":
            temp, self.fan = 85.0, 0.0
        if self.temp_override is not None:
            temp = self.temp_override
        return {"bus_number": self.bus, "hash": h, "temp": round(temp, 1), "fan": self.fan, "power": self.pl * 0.95 if h else 30}


class Rig:
    def __init__(self, wid: int, name: str, models: List[str]):
        self.id, self.name = wid, name
        self.gpus = [Gpu(i, m, 3 + i) for i, m in enumerate(models)]
        self.online = True
        self.running = True
        self.accepted = 0
        self.rejected = 0
        self.reject_rate = 0.0
        self.shares_stalled = False
        self.ssh_ok = True
        self.ssh_cmds: List[str] = []
        self.hive_cmds: List[str] = []
        self.miner_fault_fix_by: set = set()
        self.miner_dead = False
        self.excluded: List[int] = []
        self.oc_hurts = False
        self.pool_name = name.lower()
        self.break_on_restart = False

    def tick(self):
        if self.online and self.running and not self.miner_dead and not self.shares_stalled:
            n = sum(1 for g in self.gpus if g.fault not in ("zero", "lost") and g.idx not in self.excluded)
            self.accepted += 10 * n
            self.rejected += int(10 * n * self.reject_rate)

    def apply(self, action: str):
        """A repair action reached the rig."""
        for g in self.gpus:
            if g.fault and action in g.fix_by:
                g.fault = None
        if self.miner_dead and action in self.miner_fault_fix_by:
            self.miner_dead = False
        if action in ("restart_miner", "reboot"):
            self.running = True
            self.accepted = 0
            self.rejected = 0
            if self.break_on_restart and action == "restart_miner":
                self.miner_dead = True
        if action == "stop_miner":
            self.running = False

    def worker(self) -> Dict[str, Any]:
        running = self.running and not self.miner_dead
        gs = [g for g in self.gpus if g.fault != "lost"]
        stats = [g.stats(running and g.idx not in self.excluded) for g in gs]
        return {
            "id": self.id, "name": self.name,
            "stats": {"online": self.online, "stats_time": 0, "power_draw": sum(s["power"] for s in stats)},
            "ip_addresses": [f"10.0.0.{self.id}"],
            "miners_summary": {"hashrates": [{"miner": "prlminer", "algo": "pearlhash", "hash": sum(s["hash"] for s in stats),
                                               "shares": {"accepted": self.accepted, "rejected": self.rejected, "invalid": 0}}]} if running else {"hashrates": []},
            "gpu_info": [{"bus_number": g.bus, "index": g.idx, "brand": "nvidia", "short_name": g.model} for g in gs],
            "gpu_stats": stats,
        }

    # ------------------------------------------------------------ fake ssh
    def ssh(self, cmd: str) -> (int, str):
        if not self.ssh_ok:
            return 255, "ssh: connect to host: Connection timed out"
        self.ssh_cmds.append(cmd)
        if "##SMI" in cmd:
            lines = ["##SMI"]
            for g in self.gpus:
                if g.fault == "lost":
                    continue
                s = g.stats(self.running)
                lines.append(f"{g.idx}, 00000000:{g.bus:02X}:00.0, NVIDIA GeForce {g.model}, {s['temp']}, {g.fan}, {s['power']}, {g.pl}, 100, 400, 1800, 100")
            lines += ["##XID", "##LOG", "/var/log/miner/prlminer/prlminer.log", "share accepted", "##UPTIME", "1000.0", "##NET", "up",
                      "##DNS", "up", "##DRV", "NVRM version: 550", "##EXCL", ",".join(map(str, self.excluded)), "##END"]
            return 0, "\n".join(lines)
        if cmd.startswith("nvidia-smi --query-gpu=index,pci.bus_id,power.limit"):
            return 0, "\n".join(f"{g.idx}, 00000000:{g.bus:02X}:00.0, {g.pl}, 1800" for g in self.gpus)
        for m in re.finditer(r"nvidia-smi -i 00000000:([0-9A-F]{2}):00.0 -pl (\d+)", cmd):
            g = self._bus(int(m.group(1), 16))
            if g:
                g.pl = int(m.group(2))
        for m in re.finditer(r"--setfan (\d+)", cmd):
            for g in self.gpus:
                g.fan = float(m.group(1)) if g.fault != "fanfail" else 0.0
        if "minerops-exclude-gpus" in cmd:
            m = re.search(r"echo '?([\d,]*)'? >", cmd)
            self.excluded = [int(x) for x in m.group(1).split(",") if x]
        if "nvidia-oc" in cmd:
            if self.oc_hurts and "rolled-back" not in cmd:
                for g in self.gpus:
                    g.base *= 0.5
            elif "rolled-back" in cmd and self.oc_hurts:
                for g in self.gpus:
                    g.base *= 2
                self.oc_hurts = False
            self.apply("restore_oc")
        if "miner restart" in cmd:
            self.apply("restart_miner")
        if "agent-screen" in cmd:
            self.apply("net_repair")
        return 0, "ok"

    def _bus(self, bus):
        return next((g for g in self.gpus if g.bus == bus), None)


class Farm:
    def __init__(self, rigs: List[Rig], farm_id: int = 1):
        self.farm_id = farm_id
        self.rigs = {r.id: r for r in rigs}
        self.down = False
        self.requests = 0

    def tick(self):
        for r in self.rigs.values():
            r.tick()

    def workers_json(self) -> List[Dict[str, Any]]:
        return [r.worker() for r in self.rigs.values()]

    def by_host(self, host: str) -> Optional[Rig]:
        for r in self.rigs.values():
            if host in (f"10.0.0.{r.id}", r.name):
                return r
        return None


class FakeHive:
    """In-process stand-in for HiveClient."""
    def __init__(self, farm: Farm):
        self.farm = farm
        self.requests = 0

    def fetch_fleet(self, farm_ids=None, now=0.0):
        if self.farm.down:
            raise OSError("HiveOS API unreachable")
        self.requests += 2
        out = []
        for w in self.farm.workers_json():
            w["stats"]["stats_time"] = now
            out.append(parse_worker(self.farm.farm_id, w, now))
        return out

    def command(self, farm_id, worker_id, action):
        r = self.farm.rigs[worker_id]
        if not r.online:
            raise OSError("worker offline")
        r.hive_cmds.append(action)
        r.apply(action)
        if action == "start_miner":
            r.running = True
        return {}


class FakeSSH:
    enabled = True

    def __init__(self, farm: Farm):
        self.farm = farm

    def host_for(self, name, lan_ip="", remote_ip=""):
        return lan_ip or name

    def run(self, host, cmd, timeout=None, checked=True):
        from minerops.safety import check_command
        if checked:
            check_command(cmd)
        r = self.farm.by_host(host)
        if r is None or not r.online:
            return 255, "unreachable"
        return r.ssh(cmd)

    def deep_check(self, host):
        from minerops.sshexec import DEEP_CHECK, parse_deep
        rc, out = self.run(host, DEEP_CHECK, checked=False)
        if rc != 0:
            return {"ok": False, "reachable": False, "error": out}
        d = parse_deep(out)
        d["reachable"] = True
        return d


class FakeF2Pool:
    def __init__(self, farm: Farm):
        self.farm = farm

    def workers(self, account):
        return [{"name": f"{account}.{r.pool_name}", "hash": 1.0, "h1": 1, "h24": 1, "last_share": 0, "status": 0}
                for r in self.farm.rigs.values()]


# ---------------------------------------------------------------- HTTP mock of the real APIs
def serve_http(farm: Farm, token: str = "T", page_size: int = 2, f2_secret: str = "S"):
    state = {"n429": 0}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _j(self, code, obj, hdrs=None):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            for k, v in (hdrs or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            farm.requests += 1
            if self.headers.get("Authorization") != f"Bearer {token}":
                return self._j(401, {"message": "Unauthenticated"})
            if state.get("force429", 0) > 0:
                state["force429"] -= 1
                state["n429"] += 1
                return self._j(429, {"message": "Too Many Attempts"}, {"Retry-After": "0.2"})
            if self.path.startswith("/api/v2/farms/") and "/workers" in self.path:
                import time as _t
                m = re.search(r"[?&]page=(\d+)", self.path)
                page = int(m.group(1)) if m else 1
                ws = farm.workers_json()
                for w in ws:
                    w["stats"]["stats_time"] = _t.time()
                tp = max(1, (len(ws) + page_size - 1) // page_size)
                return self._j(200, {"data": ws[(page - 1) * page_size: page * page_size],
                                     "pagination": {"total": len(ws), "total_pages": tp, "current_page": page}})
            if self.path.startswith("/api/v2/farms"):
                return self._j(200, {"data": [{"id": farm.farm_id, "name": "Farm A"}]})
            self._j(404, {})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            if self.path.startswith("/v2/hash_rate/worker/list"):
                if self.headers.get("F2P-API-SECRET") != f2_secret:
                    return self._j(401, {"code": 401})
                return self._j(200, {"workers": [{"hash_rate_info": {"name": r.pool_name, "hash_rate": 1e12, "h24_hash_rate": 1e12},
                                                  "last_share_at": __import__("time").time() - 30, "status": 0} for r in farm.rigs.values()]})
            m = re.match(r"/api/v2/farms/(\d+)/workers/(\d+)/command", self.path)
            if m:
                r = farm.rigs[int(m.group(2))]
                act = {("miner", "restart"): "restart_miner", ("miner", "stop"): "stop_miner", ("miner", "start"): "start_miner",
                       ("reboot", None): "reboot"}[(body["command"], (body.get("data") or {}).get("action"))]
                r.hive_cmds.append(act)
                r.apply(act)
                return self._j(200, {})
            self._j(404, {})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, state
