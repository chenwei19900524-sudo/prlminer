"""Central management of many VPS over plain OpenSSH (parallel)."""
import re
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor

from .config import Config, ConfigError, Vps

STATUS_SCRIPT = r"""
export LC_ALL=C
echo "hostname=$(hostname)"
echo "os=$( (. /etc/os-release 2>/dev/null && echo "$PRETTY_NAME") || uname -s)"
echo "kernel=$(uname -r)"
echo "cpus=$(nproc 2>/dev/null || echo ?)"
echo "uptime=$(cut -d. -f1 /proc/uptime)"
echo "load=$(cut -d' ' -f1-3 /proc/loadavg)"
awk '/^MemTotal:/{t=$2} /^MemAvailable:/{a=$2} END{print "mem_total=" t; print "mem_avail=" a}' /proc/meminfo
echo "disk=$(df -P / | awk 'NR==2{print $5}')"
dev=$(ip -4 route show default 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="dev"){print $(i+1); exit}}')
echo "dev=$dev"
if [ -n "$dev" ] && [ -r /sys/class/net/$dev/statistics/rx_bytes ]; then
  echo "rx=$(cat /sys/class/net/$dev/statistics/rx_bytes)"
  echo "tx=$(cat /sys/class/net/$dev/statistics/tx_bytes)"
fi
"""


def select(cfg: Config, target: str):
    """target: all | name | tag:<t> | comma separated mix."""
    if not cfg.vps:
        raise ConfigError("配置里没有 vps.hosts")
    chosen = []
    for part in target.split(","):
        part = part.strip()
        if part in ("all", "*"):
            chosen += cfg.vps
        elif part.startswith("tag:"):
            hit = [v for v in cfg.vps if part[4:] in v.tags]
            if not hit:
                raise ConfigError(f"没有带标签 {part[4:]} 的 VPS")
            chosen += hit
        else:
            try:
                chosen.append(cfg.vps_by_name(part))
            except KeyError:
                raise ConfigError(f"未定义的 VPS: {part}") from None
    return list({v.name: v for v in chosen}.values())


def ssh_base(v: Vps, timeout=8):
    cmd = ["ssh", "-p", str(v.port), "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}",
           "-o", "StrictHostKeyChecking=accept-new", "-o", "ServerAliveInterval=10"]
    if v.identity:
        cmd += ["-i", v.identity]
    return cmd + [f"{v.user}@{v.host}"]


def run_ssh(v: Vps, remote_cmd: str, timeout=60, stdin=None):
    try:
        r = subprocess.run(ssh_base(v) + [remote_cmd], input=stdin, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"超时 ({timeout}s)"
    except FileNotFoundError:
        return 127, "", "未安装 ssh 客户端 (apt install openssh-client)"


def parallel(hosts, fn, workers=16):
    with ThreadPoolExecutor(max_workers=min(workers, max(1, len(hosts)))) as ex:
        return list(zip(hosts, ex.map(fn, hosts)))


def _human(n):
    n = float(n)
    for u in ("B", "K", "M", "G", "T"):
        if n < 1024:
            return f"{n:.0f}{u}" if u == "B" else f"{n:.1f}{u}"
        n /= 1024
    return f"{n:.1f}P"


def _uptime(sec):
    sec = int(sec)
    d, h = sec // 86400, sec % 86400 // 3600
    return f"{d}d{h}h" if d else f"{h}h{sec % 3600 // 60}m"


def parse_status(text):
    kv = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    return kv


def status_rows(results):
    rows = [("NAME", "HOST", "STATE", "UPTIME", "LOAD", "MEM", "DISK", "RX/TX", "OS")]
    for v, (rc, out, err) in results:
        if rc != 0:
            msg = (err.strip().splitlines() or ["?"])[-1][:60]
            rows.append((v.name, v.host, "离线", "-", "-", "-", "-", "-", msg))
            continue
        kv = parse_status(out)
        try:
            mt, ma = int(kv.get("mem_total", 0)), int(kv.get("mem_avail", 0))
            mem = f"{(mt - ma) * 100 // mt}% of {_human(mt * 1024)}" if mt else "?"
        except ValueError:
            mem = "?"
        rxtx = f"{_human(kv['rx'])}/{_human(kv['tx'])}" if kv.get("rx", "").isdigit() and kv.get("tx", "").isdigit() else "-"
        up = _uptime(kv["uptime"]) if kv.get("uptime", "").isdigit() else "?"
        rows.append((v.name, v.host, "在线", up, kv.get("load", "?"), mem, kv.get("disk", "?"), rxtx,
                     kv.get("os", "?")))
    return rows


def table(rows):
    widths = [max(_w(str(r[i])) for r in rows) for i in range(len(rows[0]))]
    lines = []
    for r in rows:
        lines.append("  ".join(str(c) + " " * (widths[i] - _w(str(c))) for i, c in enumerate(r)).rstrip())
    return "\n".join(lines)


def _w(s):
    # CJK characters take two terminal columns
    return sum(2 if re.match(r"[ᄀ-￿]", ch) else 1 for ch in s)


def status(cfg, target):
    hosts = select(cfg, target)
    return table(status_rows(parallel(hosts, lambda v: run_ssh(v, "sh -s", timeout=30, stdin=STATUS_SCRIPT))))


def exec_cmd(cfg, target, command, timeout=300):
    hosts = select(cfg, target)
    results = parallel(hosts, lambda v: run_ssh(v, command, timeout=timeout))
    worst = 0
    for v, (rc, out, err) in results:
        print(f"===== {v.name} ({v.host}) exit={rc} =====")
        if out:
            print(out.rstrip())
        if err:
            print(err.rstrip())
        worst = max(worst, rc)
    return worst


def push(cfg, target, local, remote, timeout=600):
    hosts = select(cfg, target)

    def one(v):
        cmd = ["scp", "-q", "-P", str(v.port), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
        if v.identity:
            cmd += ["-i", v.identity]
        cmd += ["-r", local, f"{v.user}@{v.host}:{remote}"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stderr
        except subprocess.TimeoutExpired:
            return 124, "超时"

    worst = 0
    for v, (rc, err) in parallel(hosts, one):
        print(f"{v.name:<16} {'OK' if rc == 0 else 'FAIL'} {err.strip()}")
        worst = max(worst, rc)
    return worst


def probe(cfg, target, runner):
    """Latency from every WAN to every selected VPS (runs `ping` on the router, needs root)."""
    from . import system
    hosts = select(cfg, target)
    jobs = [(v, w) for v in hosts for w in cfg.wans]

    def one(job):
        v, w = job
        try:
            from .config import _resolve_host
            ip = _resolve_host(v.host)
        except ConfigError:
            return None
        return system.ping(runner, w, ip, count=3)

    res = dict(zip(jobs, ThreadPoolExecutor(max_workers=16).map(one, jobs)))
    rows = [("VPS", "HOST") + tuple(w.name for w in cfg.wans) + ("BEST",)]
    for v in hosts:
        vals = [res[(v, w)] for w in cfg.wans]
        ok = [(x, w.name) for x, w in zip(vals, cfg.wans) if x is not None]
        best = min(ok)[1] if ok else "-"
        rows.append((v.name, v.host) + tuple(f"{x:.1f}ms" if x is not None else "超时" for x in vals) + (best,))
    return table(rows)


def shell(cfg, name):
    v = select(cfg, name)[0]
    cmd = ssh_base(v)
    cmd.insert(1, "-t")
    return subprocess.call(cmd)


def quote_cmd(argv):
    return " ".join(shlex.quote(a) for a in argv)
