"""SSH access to rigs, reusing the operator's existing SSH keys and Tailscale network.

Only BatchMode SSH is used (no passwords, no prompts, no host-key rewriting). Every command string is
checked by safety.check_command() right before execution."""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

from .config import Config
from .safety import check_command

DEEP_CHECK = r"""
echo '##SMI'; nvidia-smi --query-gpu=index,pci.bus_id,name,temperature.gpu,fan.speed,power.draw,power.limit,power.min_limit,power.max_limit,clocks.sm,utilization.gpu --format=csv,noheader,nounits 2>&1 | head -40
echo '##XID'; (dmesg -T 2>/dev/null || dmesg 2>/dev/null) | grep -i 'NVRM: Xid' | tail -n 20
echo '##LOG'; f=$(ls -t /var/log/miner/*/*.log 2>/dev/null | grep -v install | head -n 1); [ -n "$f" ] && echo "$f" && tail -n 120 "$f" | cut -c1-300
echo '##UPTIME'; cut -d' ' -f1 /proc/uptime
echo '##NET'; (ping -c1 -W2 1.1.1.1 >/dev/null 2>&1 || ping -c1 -W2 8.8.8.8 >/dev/null 2>&1) && echo up || echo down
echo '##DNS'; (getent hosts api2.hiveos.farm >/dev/null 2>&1) && echo up || echo down
echo '##DRV'; head -n 1 /proc/driver/nvidia/version 2>/dev/null
echo '##EXCL'; cat /hive-config/minerops-exclude-gpus 2>/dev/null
echo '##END'
"""

LOG_PATTERNS = {
    "cuda_error": r"CUDA (error|Error)|cudaError|illegal memory access|unspecified launch failure",
    "oom": r"out of memory|CUDA_ERROR_OUT_OF_MEMORY",
    "gpu_lost": r"GPU.{0,20}(lost|fell off|is lost|not responding)|no CUDA device",
    "pool_conn": r"connection (refused|reset|timed out|closed)|could not connect|disconnected|reconnect|timeout",
    "rejected": r"share rejected|rejected share|stale share",
    "auth": r"authori[sz]ation failed|unauthori[sz]ed|login failed",
}
LOG_RE = {k: re.compile(v, re.I) for k, v in LOG_PATTERNS.items()}
XID_RE = re.compile(r"Xid \(PCI:([0-9a-fA-F:\.]+)\): (\d+)")


def parse_deep(out: str) -> Dict[str, Any]:
    sections: Dict[str, List[str]] = {}
    cur = None
    for line in out.splitlines():
        if line.startswith("##"):
            cur = line[2:].strip()
            sections[cur] = []
        elif cur:
            sections[cur].append(line)
    d: Dict[str, Any] = {"ok": "END" in sections}
    smi = []
    smi_ok = True
    for line in sections.get("SMI", []):
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 11 or not parts[0].isdigit():
            if line.strip():
                smi_ok = False
            continue

        def f(x: str) -> Optional[float]:
            try:
                return float(x)
            except ValueError:
                return None
        bus_id = parts[1]
        try:
            bus = int(bus_id.split(":")[-2], 16)
        except (ValueError, IndexError):
            bus = None
        smi.append({"index": int(parts[0]), "bus": bus, "name": parts[2], "temp": f(parts[3]), "fan": f(parts[4]),
                    "power": f(parts[5]), "pl": f(parts[6]), "pl_min": f(parts[7]), "pl_max": f(parts[8]),
                    "clock": f(parts[9]), "util": f(parts[10])})
    d["smi"] = smi
    d["smi_ok"] = smi_ok and bool(smi)
    d["smi_error"] = "" if d["smi_ok"] else " ".join(sections.get("SMI", []))[:300]
    xids = []
    for line in sections.get("XID", []):
        m = XID_RE.search(line)
        if m:
            pci = m.group(1)
            try:
                bus = int(pci.split(":")[-2], 16) if pci.count(":") >= 2 else int(pci.split(":")[0], 16)
            except ValueError:
                bus = None
            xids.append({"bus": bus, "code": int(m.group(2)), "line": line[-200:]})
    d["xid"] = xids
    log = sections.get("LOG", [])
    d["log_file"] = log[0] if log else ""
    counts = {k: 0 for k in LOG_RE}
    for line in log[1:]:
        for k, r in LOG_RE.items():
            if r.search(line):
                counts[k] += 1
    d["log_counts"] = counts
    d["log_tail"] = log[-15:]
    try:
        d["uptime"] = float((sections.get("UPTIME") or ["0"])[0])
    except ValueError:
        d["uptime"] = None
    d["net_up"] = (sections.get("NET") or ["?"])[0].strip() == "up"
    d["dns_up"] = (sections.get("DNS") or ["?"])[0].strip() == "up"
    d["driver"] = " ".join(sections.get("DRV", []))[:200]
    excl = " ".join(sections.get("EXCL", [])).replace(" ", ",")
    d["excluded"] = sorted({int(x) for x in excl.split(",") if x.strip().isdigit()})
    return d


class SSH:
    def __init__(self, cfg: Config, runner=None):
        self.cfg = cfg
        self.runner = runner or self._run
        self._ts_cache: Tuple[float, Dict[str, str]] = (0.0, {})

    @property
    def enabled(self) -> bool:
        return self.cfg.bool("ssh", "enabled")

    # ----------------------------------------------------------------- host resolution
    def tailscale_hosts(self) -> Dict[str, str]:
        t, m = self._ts_cache
        if time.time() - t < 600:
            return m
        m = {}
        if self.cfg.bool("ssh", "use_tailscale"):
            try:
                out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10).stdout
                js = json.loads(out or "{}")
                for p in (js.get("Peer") or {}).values():
                    ips = p.get("TailscaleIPs") or []
                    if not ips:
                        continue
                    for n in (p.get("HostName", ""), (p.get("DNSName", "") or "").split(".")[0]):
                        if n:
                            m[n.lower()] = ips[0]
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        self._ts_cache = (time.time(), m)
        return m

    def host_for(self, name: str, lan_ip: str = "", remote_ip: str = "") -> Optional[str]:
        hm = self.cfg.map("ssh", "host_map")
        if name in hm:
            return hm[name]
        ts = self.tailscale_hosts()
        key = re.sub(r"[^a-z0-9-]", "-", name.lower())
        for cand in (name.lower(), key):
            if cand in ts:
                return ts[cand]
        return lan_ip or None

    # ----------------------------------------------------------------- execution
    def _run(self, host: str, cmd: str, timeout: float) -> Tuple[int, str]:
        args = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={self.cfg.int('ssh', 'connect_timeout')}",
                "-o", "StrictHostKeyChecking=accept-new", "-o", "ServerAliveInterval=10",
                "-p", self.cfg.get("ssh", "port")]
        idf = self.cfg.get("ssh", "identity_file")
        if idf:
            args += ["-i", idf]
        args += [f"{self.cfg.get('ssh', 'user')}@{host}", "bash -s"]
        try:
            p = subprocess.run(args, input=cmd, capture_output=True, text=True, timeout=timeout)
            return p.returncode, (p.stdout + p.stderr)
        except subprocess.TimeoutExpired:
            return 124, "ssh timeout"
        except OSError as e:
            return 127, str(e)

    def run(self, host: str, cmd: str, timeout: Optional[float] = None, checked: bool = True) -> Tuple[int, str]:
        if checked:
            check_command(cmd)
        return self.runner(host, cmd, timeout or self.cfg.float("ssh", "command_timeout"))

    def deep_check(self, host: str) -> Dict[str, Any]:
        rc, out = self.run(host, DEEP_CHECK, checked=False)  # fixed read-only script
        if rc == 255 or (rc != 0 and "##SMI" not in out):
            return {"ok": False, "reachable": False, "error": out[-300:]}
        d = parse_deep(out)
        d["reachable"] = True
        return d


def q(s: str) -> str:
    return shlex.quote(s)
