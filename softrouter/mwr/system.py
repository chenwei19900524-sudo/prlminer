"""Side-effecting operations: nft, ip rule/route, sysctl, dnsmasq."""
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass

from . import render
from .config import Config, Wan

RUN_DIR = "/run/mwr"


class Runner:
    def __init__(self, dry_run=False, verbose=False):
        self.dry_run = dry_run
        self.verbose = verbose

    def run(self, cmd, check=True, input=None, mutate=True):
        """Run a command. Read-only commands (mutate=False) also run in dry-run mode."""
        if self.dry_run and mutate:
            print("[dry-run] " + " ".join(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if self.verbose:
            print("+ " + " ".join(cmd))
        r = subprocess.run(cmd, input=input, capture_output=True, text=True)
        if check and r.returncode != 0:
            raise RuntimeError(f"命令失败 ({r.returncode}): {' '.join(cmd)}\n{r.stderr.strip()}")
        return r

    def json(self, cmd):
        r = self.run(cmd, check=False, mutate=False)
        if r.returncode != 0 or not r.stdout.strip():
            return []
        try:
            return json.loads(r.stdout)
        except json.JSONDecodeError:
            return []

    def write(self, path, content, mode=0o644):
        if self.dry_run:
            print(f"[dry-run] write {path} ({len(content)} bytes)")
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)


# ---------------------------------------------------------------- WAN state

@dataclass
class WanState:
    wan: Wan
    exists: bool = False
    up: bool = False
    gateway: str | None = None  # None with ok=True means point-to-point ("default dev X")
    ok: bool = False
    reason: str = ""
    rtt_ms: float | None = None

    reachable: bool = False  # link up and next hop known (probe not yet considered)
    via: "WanState | None" = None  # failed over to this WAN

    def route_args(self, table):
        args = ["default"]
        if self.gateway:
            args += ["via", self.gateway]
        return args + ["dev", self.wan.interface, "table", str(table)]

    def route_desc(self):
        return f"via {self.gateway}" if self.gateway else "dev (点对点)"


def wan_state(r: Runner, cfg: Config, w: Wan, probe=True, install_probe_route=False) -> WanState:
    st = WanState(w)
    links = r.json(["ip", "-j", "link", "show", "dev", w.interface])
    if not links:
        st.reason = "接口不存在"
        return st
    st.exists = True
    flags = links[0].get("flags", [])
    st.up = "UP" in flags and "LOWER_UP" in flags
    if not st.up:
        st.reason = "接口未连接 (DOWN / 无载波)"
        return st

    if w.gateway == "none" or (w.gateway == "auto" and "POINTOPOINT" in flags):
        st.gateway = None
    elif w.gateway != "auto":
        st.gateway = w.gateway
    else:
        st.gateway = detect_gateway(r, cfg, w)
        if not st.gateway:
            st.reason = "找不到网关（DHCP 未拿到默认路由？可在配置里写死 gateway）"
            return st

    st.ok = st.reachable = True
    if install_probe_route:
        r.run(["ip", "-4", "route", "replace"] + st.route_args(w.probe_table))
    if probe and w.probe:
        st.rtt_ms = ping(r, w, w.probe)
        if st.rtt_ms is None:
            st.ok = False
            st.reason = f"探测 {w.probe} 失败"
    return st


def detect_gateway(r: Runner, cfg: Config, w: Wan):
    ours = {str(x.table) for x in cfg.wans}
    routes = r.json(["ip", "-j", "-4", "route", "show", "table", "all", "default", "dev", w.interface])
    # prefer the main table, never trust our own (possibly stale) per-WAN tables
    routes.sort(key=lambda x: 0 if x.get("table", "main") == "main" else 1)
    for rt in routes:
        if str(rt.get("table", "main")) in ours:
            continue
        if rt.get("gateway"):
            return rt["gateway"]
    return None


def ping(r: Runner, w: Wan, target: str, count=2):
    res = r.run(["ping", "-n", "-q", "-c", str(count), "-W", "1", "-m", str(w.probe_mark), "-I", w.interface, target],
                check=False, mutate=False)
    m = re.search(r"= [\d.]+/([\d.]+)/", res.stdout)
    return float(m.group(1)) if res.returncode == 0 and m else None


# ---------------------------------------------------------------- apply / refresh / down

def sysctls(r: Runner, cfg: Config):
    keys = {"net.ipv4.ip_forward": "1",
            "net.ipv4.conf.all.rp_filter": "2",
            "net.ipv4.conf.default.rp_filter": "2"}
    for w in cfg.wans:
        if os.path.isdir(f"/proc/sys/net/ipv4/conf/{w.interface}"):
            keys[f"net.ipv4.conf.{w.interface}.rp_filter"] = "2"
    for k, v in keys.items():
        r.run(["sysctl", "-q", "-w", f"{k}={v}"])


def load_nft(r: Runner, cfg: Config):
    text = render.nft_ruleset(cfg)
    path = os.path.join(RUN_DIR, "mwr.nft")
    r.write(path, text)
    if not r.dry_run:
        r.run(["nft", "-c", "-f", path], mutate=False)
    r.run(["nft", "-f", path])


def our_rule_prefs(r: Runner):
    prefs = []
    for rule in r.json(["ip", "-j", "-4", "rule", "show"]):
        p = rule.get("priority")
        if p is not None and render.RULE_PREF_SUPPRESS <= p <= render.RULE_PREF_MAX:
            prefs.append(p)
    return prefs


def install_rules(r: Runner, cfg: Config):
    for p in our_rule_prefs(r):
        r.run(["ip", "-4", "rule", "del", "pref", str(p)], check=False)
    for pref, args in render.ip_rules(cfg):
        r.run(["ip", "-4", "rule", "add", "pref", str(pref)] + args)


def ensure_rules(r: Runner, cfg: Config):
    want = {p for p, _ in render.ip_rules(cfg)}
    if set(our_rule_prefs(r)) != want:
        install_rules(r, cfg)


def _load_state():
    try:
        with open(os.path.join(RUN_DIR, "state.json")) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def assign_failover(cfg: Config, states):
    healthy = sorted((s for s in states if s.ok), key=lambda s: s.wan.name != cfg.default_wan)
    for st in states:
        st.via = None if st.ok or not healthy else healthy[0]


def refresh(r: Runner, cfg: Config, quiet=False):
    """Detect gateways + probe each WAN, then point every WAN's table at itself if healthy, otherwise at the
    first healthy WAN (default WAN preferred). Returns list[WanState]."""
    prev = _load_state()
    states = [wan_state(r, cfg, w, install_probe_route=True) for w in cfg.wans]
    for st in states:
        if not st.reachable:
            r.run(["ip", "-4", "route", "flush", "table", str(st.wan.probe_table)], check=False)
    assign_failover(cfg, states)
    new = {}
    for st in states:
        w = st.wan
        if st.ok:
            r.run(["ip", "-4", "route", "replace"] + st.route_args(w.table))
            new[w.name] = "up " + st.route_desc()
        elif st.via:
            r.run(["ip", "-4", "route", "replace"] + st.via.route_args(w.table))
            new[w.name] = f"down ({st.reason}), 流量切到 {st.via.wan.name}"
        else:
            # nothing healthy: empty table => falls through to the system's main routing table
            r.run(["ip", "-4", "route", "flush", "table", str(w.table)], check=False)
            new[w.name] = f"down ({st.reason}), 无可用线路, 走系统默认路由"
        if prev.get(w.name) != new[w.name] and not quiet:
            print(f"WAN {w.name}: {prev.get(w.name, '(初始)')} -> {new[w.name]}")
    r.write(os.path.join(RUN_DIR, "state.json"), json.dumps(new, ensure_ascii=False))
    return states


def dnsmasq_supports_nftset(r: Runner):
    if not shutil.which("dnsmasq"):
        return False
    out = r.run(["dnsmasq", "--version"], check=False, mutate=False).stdout
    return "nftset" in out and "no-nftset" not in out


def sync_dnsmasq(r: Runner, cfg: Config):
    path = cfg.dnsmasq_conf
    if render.has_domains(cfg):
        if not dnsmasq_supports_nftset(r):
            print("警告: 未找到支持 nftset 的 dnsmasq (需要 >= 2.87)，域名分流不会生效")
            return
        r.write(path, render.dnsmasq_conf(cfg))
        # the nft table was recreated (domain sets emptied) -> restart so the DNS cache doesn't hide lookups
        r.run(["systemctl", "restart", "dnsmasq"], check=False)
    elif os.path.exists(path):
        if r.dry_run:
            print(f"[dry-run] rm {path}")
        else:
            os.remove(path)
        r.run(["systemctl", "restart", "dnsmasq"], check=False)


def apply(r: Runner, cfg: Config):
    sysctls(r, cfg)
    load_nft(r, cfg)
    install_rules(r, cfg)
    states = refresh(r, cfg, quiet=True)
    sync_dnsmasq(r, cfg)
    return states


def down(r: Runner, cfg: Config):
    r.run(["nft", "delete", "table", "inet", render.TABLE], check=False)
    for p in our_rule_prefs(r):
        r.run(["ip", "-4", "rule", "del", "pref", str(p)], check=False)
    for w in cfg.wans:
        r.run(["ip", "-4", "route", "flush", "table", str(w.table)], check=False)
        r.run(["ip", "-4", "route", "flush", "table", str(w.probe_table)], check=False)
    if os.path.exists(cfg.dnsmasq_conf):
        if r.dry_run:
            print(f"[dry-run] rm {cfg.dnsmasq_conf}")
        else:
            os.remove(cfg.dnsmasq_conf)
        r.run(["systemctl", "restart", "dnsmasq"], check=False)
    if not r.dry_run:
        try:
            os.remove(os.path.join(RUN_DIR, "state.json"))
        except OSError:
            pass


# ---------------------------------------------------------------- status

def policy_counters(r: Runner):
    data = r.json(["nft", "-j", "list", "chain", "inet", render.TABLE, "classify"])
    out = {}
    for item in (data.get("nftables", []) if isinstance(data, dict) else []):
        rule = item.get("rule")
        if not rule:
            continue
        c = (rule.get("comment") or "")
        if not c.startswith("policy:"):
            continue
        for e in rule.get("expr", []):
            if "counter" in e:
                out[c[7:]] = (e["counter"].get("packets", 0), e["counter"].get("bytes", 0))
    return out


def domain_set_size(r: Runner, idx: int):
    data = r.json(["nft", "-j", "list", "set", "inet", render.TABLE, render.set_names(idx)["dom"]])
    for item in (data.get("nftables", []) if isinstance(data, dict) else []):
        if "set" in item:
            return len(item["set"].get("elem", []))
    return 0


def table_route(r: Runner, w: Wan):
    routes = r.json(["ip", "-j", "-4", "route", "show", "table", str(w.table), "default"])
    if not routes:
        return None
    rt = routes[0]
    return f"via {rt['gateway']}" if rt.get("gateway") else f"dev {rt.get('dev', '?')}"
