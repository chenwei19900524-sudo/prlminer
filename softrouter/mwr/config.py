"""Load and validate /etc/mwr/config.yaml."""
import ipaddress
import os
import re
import socket
from dataclasses import dataclass, field

import yaml

DEFAULT_CONFIG = os.environ.get("MWR_CONFIG", "/etc/mwr/config.yaml")
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
MAC_RE = re.compile(r"^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")
DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9_-]{1,63}\.)*[A-Za-z0-9-]{1,63}$")
FIRST_TABLE = 101


class ConfigError(Exception):
    pass


@dataclass
class Wan:
    name: str
    interface: str
    gateway: str  # "auto" | "none" | IPv4
    table: int
    probe: str | None = None

    @property
    def mark(self) -> int:
        return self.table

    # health probes use their own mark/table that always points at this WAN's own gateway,
    # even while its main table is failed over to another WAN
    @property
    def probe_mark(self) -> int:
        return 0x10000 + self.table

    @property
    def probe_table(self) -> int:
        return 1000 + self.table


@dataclass
class Policy:
    name: str
    wan: str
    src: list = field(default_factory=list)
    src_mac: list = field(default_factory=list)
    dst: list = field(default_factory=list)
    domains: list = field(default_factory=list)
    proto: str | None = None  # tcp | udp | None (both)
    dport: list = field(default_factory=list)


@dataclass
class Vps:
    name: str
    host: str
    user: str = "root"
    port: int = 22
    identity: str | None = None
    tags: list = field(default_factory=list)


@dataclass
class Config:
    lan_interfaces: list
    wans: list
    default_wan: str
    policies: list
    vps: list
    dnsmasq_conf: str = "/etc/dnsmasq.d/mwr.conf"
    path: str = ""

    def wan(self, name: str) -> Wan:
        for w in self.wans:
            if w.name == name:
                return w
        raise KeyError(name)

    def vps_by_name(self, name: str) -> Vps:
        for v in self.vps:
            if v.name == name:
                return v
        raise KeyError(name)


def _list(v, what):
    if v is None:
        return []
    if isinstance(v, (str, int)):
        return [v]
    if isinstance(v, list):
        return v
    raise ConfigError(f"{what}: 应为列表")


def _read_list_file(path, base):
    p = path if os.path.isabs(path) else os.path.join(base, path)
    try:
        with open(p, encoding="utf-8") as f:
            out = []
            for line in f:
                line = line.split("#", 1)[0].strip()
                if line:
                    out.append(line)
            return out
    except OSError as e:
        raise ConfigError(f"读取列表文件失败 {p}: {e}") from None


def _cidr(s, what):
    try:
        return str(ipaddress.IPv4Network(str(s), strict=False))
    except ValueError:
        raise ConfigError(f"{what}: 不是合法的 IPv4 地址/网段: {s!r}") from None


def _resolve_host(host):
    try:
        return str(ipaddress.IPv4Address(host))
    except ValueError:
        pass
    try:
        return socket.gethostbyname(host)
    except OSError as e:
        raise ConfigError(f"无法解析 VPS 地址 {host!r}: {e}") from None


def _port(p, what):
    s = str(p).strip()
    m = re.fullmatch(r"(\d{1,5})(?:-(\d{1,5}))?", s)
    if not m:
        raise ConfigError(f"{what}: 端口格式错误 {p!r}，应为 443 或 8000-9000")
    a = int(m.group(1))
    b = int(m.group(2) or a)
    if not (1 <= a <= b <= 65535):
        raise ConfigError(f"{what}: 端口超出范围 {p!r}")
    return f"{a}-{b}" if b != a else str(a)


def load(path: str = DEFAULT_CONFIG, resolve_vps: bool = True) -> Config:
    try:
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    except OSError as e:
        raise ConfigError(f"无法读取配置 {path}: {e}") from None
    except yaml.YAMLError as e:
        raise ConfigError(f"YAML 语法错误: {e}") from None
    return parse(raw, base=os.path.dirname(os.path.abspath(path)), path=path, resolve_vps=resolve_vps)


def parse(raw: dict, base: str = ".", path: str = "", resolve_vps: bool = True) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("配置顶层应为字典")

    # ---- VPS (parsed first so policies can reference vps:<name>)
    vraw = raw.get("vps") or {}
    vdef = vraw.get("defaults") or {}
    vps, seen = [], set()
    for i, h in enumerate(vraw.get("hosts") or []):
        what = f"vps.hosts[{i}]"
        name = str(h.get("name", ""))
        if not NAME_RE.match(name):
            raise ConfigError(f"{what}: name 只能包含字母数字 _ -，最长 24")
        if name in seen:
            raise ConfigError(f"{what}: VPS 名称重复 {name}")
        seen.add(name)
        if not h.get("host"):
            raise ConfigError(f"{what}: 缺少 host")
        ident = h.get("identity", vdef.get("identity"))
        vps.append(Vps(
            name=name,
            host=str(h["host"]),
            user=str(h.get("user", vdef.get("user", "root"))),
            port=int(h.get("port", vdef.get("port", 22))),
            identity=os.path.expanduser(ident) if ident else None,
            tags=[str(t) for t in _list(h.get("tags"), f"{what}.tags")],
        ))

    # ---- LAN
    lan = raw.get("lan") or {}
    lan_ifs = [str(x) for x in _list(lan.get("interfaces"), "lan.interfaces")]
    if not lan_ifs:
        raise ConfigError("lan.interfaces 不能为空")

    # ---- WANs
    wans, names, tables, ifaces = [], set(), set(), set()
    next_table = FIRST_TABLE
    for i, w in enumerate(raw.get("wans") or []):
        what = f"wans[{i}]"
        name = str(w.get("name", ""))
        if not NAME_RE.match(name):
            raise ConfigError(f"{what}: name 只能包含字母数字 _ -，最长 24")
        if name in names:
            raise ConfigError(f"{what}: WAN 名称重复 {name}")
        iface = w.get("interface")
        if not iface:
            raise ConfigError(f"{what}: 缺少 interface")
        if iface in ifaces:
            raise ConfigError(f"{what}: 接口 {iface} 被多个 WAN 使用")
        if iface in lan_ifs:
            raise ConfigError(f"{what}: 接口 {iface} 同时出现在 lan.interfaces 中")
        gw = str(w.get("gateway", "auto"))
        if gw not in ("auto", "none"):
            gw = str(ipaddress.IPv4Address(gw)) if _is_ip(gw) else _bad(f"{what}.gateway 应为 auto / none / IPv4 地址")
        if "table" in w:
            table = int(w["table"])
        else:
            while next_table in tables:
                next_table += 1
            table = next_table
        if not (1 <= table <= 252):
            raise ConfigError(f"{what}: table 应在 1-252 之间")
        if table in tables:
            raise ConfigError(f"{what}: 路由表 {table} 重复")
        probe = w.get("probe")
        if probe is not None:
            probe = _resolve_host(str(probe)) if not _is_ip(str(probe)) else str(probe)
        names.add(name)
        tables.add(table)
        ifaces.add(iface)
        wans.append(Wan(name=name, interface=str(iface), gateway=gw, table=table, probe=probe))
    if not wans:
        raise ConfigError("至少需要配置一个 WAN")

    default_wan = str(raw.get("default_wan", wans[0].name))
    if default_wan not in names:
        raise ConfigError(f"default_wan 指向不存在的 WAN: {default_wan}")

    # ---- Policies
    policies, pnames = [], set()
    vps_names = {v.name: v for v in vps}
    for i, p in enumerate(raw.get("policies") or []):
        what = f"policies[{i}]"
        name = str(p.get("name", f"p{i}"))
        if not NAME_RE.match(name):
            raise ConfigError(f"{what}: name 只能包含字母数字 _ -，最长 24")
        if name in pnames:
            raise ConfigError(f"{what}: 策略名称重复 {name}")
        pnames.add(name)
        wan = str(p.get("wan", ""))
        if wan not in names:
            raise ConfigError(f"{what}: wan 指向不存在的 WAN: {wan!r}")

        src = [_cidr(x, f"{what}.src") for x in _list(p.get("src"), f"{what}.src")]
        macs = [str(x).lower() for x in _list(p.get("src_mac"), f"{what}.src_mac")]
        for m in macs:
            if not MAC_RE.match(m):
                raise ConfigError(f"{what}.src_mac: MAC 格式错误 {m!r}")

        dst = []
        for x in _list(p.get("dst"), f"{what}.dst"):
            x = str(x)
            if x.startswith("vps:"):
                vn = x[4:]
                if vn == "*":
                    targets = vps
                elif vn.startswith("tag:"):
                    targets = [v for v in vps if vn[4:] in v.tags]
                elif vn in vps_names:
                    targets = [vps_names[vn]]
                else:
                    raise ConfigError(f"{what}.dst: 未定义的 VPS {x!r}")
                if resolve_vps:
                    dst += [_resolve_host(v.host) + "/32" for v in targets]
            else:
                dst.append(_cidr(x, f"{what}.dst"))
        for fpath in _list(p.get("dst_file"), f"{what}.dst_file"):
            dst += [_cidr(x, f"{what}.dst_file") for x in _read_list_file(str(fpath), base)]

        domains = [str(d).strip().lstrip(".").lower() for d in _list(p.get("domains"), f"{what}.domains")]
        for fpath in _list(p.get("domain_file"), f"{what}.domain_file"):
            domains += [d.lstrip(".").lower() for d in _read_list_file(str(fpath), base)]
        for d in domains:
            if not DOMAIN_RE.match(d):
                raise ConfigError(f"{what}: 域名格式错误 {d!r}")

        proto = p.get("proto")
        if proto is not None:
            proto = str(proto).lower()
            if proto not in ("tcp", "udp"):
                raise ConfigError(f"{what}.proto 只能是 tcp 或 udp（省略表示两者）")
        dport = [_port(x, f"{what}.dport") for x in _list(p.get("dport"), f"{what}.dport")]

        has_dst = bool(dst or p.get("dst"))  # vps:* targets are left unresolved when resolve_vps=False
        if not (src or macs or has_dst or domains or proto or dport):
            raise ConfigError(f"{what}: 至少需要一个匹配条件 (src/src_mac/dst/dst_file/domains/domain_file/proto/dport)")
        if dst and domains:
            raise ConfigError(f"{what}: dst 与 domains 请拆成两条策略（它们是“与”关系，几乎不会同时命中）")
        policies.append(Policy(name=name, wan=wan, src=_uniq(src), src_mac=_uniq(macs), dst=_uniq(dst),
                               domains=_uniq(domains), proto=proto, dport=_uniq(dport)))

    dns = raw.get("dnsmasq") or {}
    return Config(lan_interfaces=lan_ifs, wans=wans, default_wan=default_wan, policies=policies, vps=vps,
                  dnsmasq_conf=str(dns.get("conf", "/etc/dnsmasq.d/mwr.conf")), path=path)


def _uniq(xs):
    return list(dict.fromkeys(xs))


def _is_ip(s):
    try:
        ipaddress.IPv4Address(s)
        return True
    except ValueError:
        return False


def _bad(msg):
    raise ConfigError(msg)
