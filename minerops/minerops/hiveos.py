"""HiveOS API v2 client (read: farms/workers; write: only miner restart/stop/start and reboot commands).

The client deliberately has NO methods for flight sheets, wallets, worker deletion, OC profile editing or
any other configuration write. Those operations are impossible through minerops by construction.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from .httpx import RateLimiter, request_json
from .models import GpuState, RigState

ALLOWED_COMMANDS = {
    "restart_miner": {"command": "miner", "data": {"action": "restart"}},
    "stop_miner": {"command": "miner", "data": {"action": "stop"}},
    "start_miner": {"command": "miner", "data": {"action": "start"}},
    "reboot": {"command": "reboot"},
}


class HiveClient:
    def __init__(self, api: str, token: str, per_minute: int = 20, timeout: float = 20):
        self.api = api.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.limiter = RateLimiter(per_minute)
        self.requests = 0

    def _h(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def get(self, path: str) -> Any:
        self.requests += 1
        return request_json("GET", self.api + path, self._h(), timeout=self.timeout, limiter=self.limiter)

    def farms(self) -> List[Dict[str, Any]]:
        return self.get("/farms").get("data", [])

    def workers(self, farm_id: int) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        page = 1
        while page <= 20:
            d = self.get(f"/farms/{farm_id}/workers?per_page=100&page={page}")
            items = d.get("data", []) if isinstance(d, dict) else d
            out.extend(items)
            pg = d.get("pagination") or {} if isinstance(d, dict) else {}
            if not pg or page >= int(pg.get("total_pages", 1) or 1):
                break
            page += 1
        return out

    def command(self, farm_id: int, worker_id: int, action: str) -> Any:
        if action not in ALLOWED_COMMANDS:
            raise ValueError(f"HiveOS command {action!r} is not allowed")
        self.requests += 1
        return request_json("POST", f"{self.api}/farms/{farm_id}/workers/{worker_id}/command", self._h(),
                            body=ALLOWED_COMMANDS[action], timeout=self.timeout, limiter=self.limiter, retries=0)

    def fetch_fleet(self, farm_ids: Optional[List[int]] = None, now: Optional[float] = None) -> List[RigState]:
        now = time.time() if now is None else now
        farms = self.farms()
        rigs: List[RigState] = []
        for f in farms:
            fid = int(f["id"])
            if farm_ids and fid not in farm_ids:
                continue
            for w in self.workers(fid):
                rigs.append(parse_worker(fid, w, now))
        return rigs


def _num(v: Any) -> Optional[float]:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_worker(farm_id: int, w: Dict[str, Any], now: float) -> RigState:
    st = w.get("stats") or {}
    rig = RigState(key=f"{farm_id}:{w.get('id')}", farm_id=farm_id, worker_id=int(w.get("id", 0)),
                   name=str(w.get("name") or w.get("id")))
    rig.online = bool(st.get("online", False))
    stime = _num(st.get("stats_time"))
    rig.stats_age = max(0.0, now - stime) if stime else 0.0
    rig.boot_time = _num(st.get("boot_time"))
    rig.miner_start = _num(st.get("miner_start_time"))
    rig.power = _num(st.get("power_draw"))
    rig.gpus_offline = int(_num(st.get("gpus_offline")) or 0)
    rig.problems = [str(p) for p in (st.get("problems") or [])]
    ips = w.get("ip_addresses") or []
    rig.lan_ip = str(ips[0]) if ips else ""
    ra = w.get("remote_address") or {}
    rig.remote_ip = str(ra.get("ip", "")) if isinstance(ra, dict) else str(ra)
    fs = w.get("flight_sheet") or {}
    rig.flight_sheet = str(fs.get("name", "")) if isinstance(fs, dict) else ""

    ms = (w.get("miners_summary") or {}).get("hashrates") or []
    if ms:
        rig.miner = str(ms[0].get("miner", ""))
        rig.algo = str(ms[0].get("algo", ""))
        acc = rej = 0
        have = False
        for h in ms:
            rig.total_hash += _num(h.get("hash")) or 0.0
            sh = h.get("shares") or {}
            if sh:
                have = True
                acc += int(_num(sh.get("accepted")) or 0)
                rej += int(_num(sh.get("rejected")) or 0) + int(_num(sh.get("invalid")) or 0)
        if have:
            rig.accepted, rig.rejected = acc, rej

    info = w.get("gpu_info") or []
    stats = w.get("gpu_stats") or []
    by_bus: Dict[int, Dict[str, Any]] = {}
    for s in stats:
        b = s.get("bus_number", s.get("bus_num"))
        if b is not None:
            by_bus[int(b)] = s
    # per-GPU hashes from miners_stats (ordered by bus_numbers) when gpu_stats has none
    hs_by_bus: Dict[int, float] = {}
    for m in (w.get("miners_stats") or {}).get("hashrates") or []:
        buses = m.get("bus_numbers") or []
        for a in m.get("algos") or []:
            for i, hv in enumerate(a.get("hashes") or []):
                if i < len(buses) and buses[i] is not None:
                    hs_by_bus[int(buses[i])] = hs_by_bus.get(int(buses[i]), 0.0) + (_num(hv) or 0.0)
    nvidia_info = [g for g in info if str(g.get("brand", "nvidia")).lower() in ("nvidia", "")] or info
    for pos, g in enumerate(nvidia_info):
        bus = g.get("bus_number")
        bus = int(bus) if bus is not None else None
        s = by_bus.get(bus, {}) if bus is not None else (stats[pos] if pos < len(stats) else {})
        model = str(g.get("short_name") or g.get("model") or (g.get("details") or {}).get("model") or "")
        h = _num(s.get("hash"))
        if h is None:
            h = hs_by_bus.get(bus, 0.0) if bus is not None else 0.0
        gs = GpuState(idx=int(g.get("index", pos)), bus=bus, model=model, hash=h,
                      temp=_num(s.get("temp")), memtemp=_num(s.get("memtemp")), fan=_num(s.get("fan")),
                      power=_num(s.get("power")), present=bool(s))
        rig.gpus.append(gs)
    if not rig.total_hash:
        rig.total_hash = sum(g.hash for g in rig.gpus)
    return rig
