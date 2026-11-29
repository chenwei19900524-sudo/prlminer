"""Unit tests (no root needed):  python3 -m pytest tests/  or  python3 tests/test_mwr.py"""
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from mwr import render, vps  # noqa: E402
from mwr.config import ConfigError, load, parse  # noqa: E402

BASE = {
    "lan": {"interfaces": ["br-lan"]},
    "wans": [{"name": "a", "interface": "eth1"}, {"name": "b", "interface": "ppp0", "gateway": "none"}],
    "policies": [],
}


def cfg(**over):
    raw = {k: (list(v) if isinstance(v, list) else dict(v)) for k, v in BASE.items()}
    raw.update(over)
    return parse(raw)


def raises(fn, text):
    try:
        fn()
    except ConfigError as e:
        assert text in str(e), f"expected {text!r} in {e!r}"
        return
    raise AssertionError(f"expected ConfigError containing {text!r}")


def test_example_config_loads():
    c = load(os.path.join(ROOT, "config.example.yaml"))
    assert [w.table for w in c.wans] == [101, 102, 103]
    assert c.default_wan == "ct"
    assert c.policies[2].dst == ["203.0.113.10/32"]
    assert c.policies[3].dst == ["198.51.100.20/32", "198.51.100.21/32"]
    assert "example-cdn.net" in c.policies[5].domains


def test_table_autoassign_skips_explicit():
    c = cfg(wans=[{"name": "a", "interface": "e1", "table": 102}, {"name": "b", "interface": "e2"},
                  {"name": "c", "interface": "e3"}])
    assert [w.table for w in c.wans] == [102, 101, 103]


def test_validation_errors():
    raises(lambda: cfg(wans=[]), "至少需要配置一个 WAN")
    raises(lambda: cfg(default_wan="zz"), "default_wan")
    raises(lambda: cfg(policies=[{"name": "x", "wan": "a"}]), "至少需要一个匹配条件")
    raises(lambda: cfg(policies=[{"name": "x", "wan": "nope", "src": ["1.1.1.1"]}]), "不存在的 WAN")
    raises(lambda: cfg(policies=[{"name": "x", "wan": "a", "src": ["300.1.1.1"]}]), "不是合法")
    raises(lambda: cfg(policies=[{"name": "x", "wan": "a", "dport": ["9-1"]}]), "端口超出范围")
    raises(lambda: cfg(policies=[{"name": "x", "wan": "a", "proto": "icmp"}]), "proto")
    raises(lambda: cfg(policies=[{"name": "x", "wan": "a", "src_mac": ["zz"]}]), "MAC")
    raises(lambda: cfg(policies=[{"name": "x", "wan": "a", "dst": ["vps:nope"]}]), "未定义的 VPS")
    raises(lambda: cfg(wans=[{"name": "a", "interface": "br-lan"}]), "lan.interfaces")
    raises(lambda: cfg(wans=[{"name": "a", "interface": "e1"}, {"name": "b", "interface": "e1"}]), "多个 WAN")


def test_vps_only_policy_valid_without_resolution():
    raw = dict(BASE, policies=[{"name": "v", "wan": "b", "dst": ["vps:h"]}],
               vps={"hosts": [{"name": "h", "host": "unresolvable.invalid"}]})
    c = parse(raw, resolve_vps=False)  # used by `mwr down` / `mwr vps` — must not need DNS
    assert c.policies[0].dst == []


def test_render_rules():
    c = cfg(policies=[
        {"name": "s", "wan": "b", "src": ["192.168.1.0/24", "192.168.1.5"]},
        {"name": "g", "wan": "a", "src_mac": ["AA:bb:cc:dd:ee:ff"], "dport": [53, "1000-2000"]},
        {"name": "d", "wan": "b", "domains": ["Example.com"]},
    ])
    nft = render.nft_ruleset(c)
    assert "ip saddr @p0_src counter ct mark set 102" in nft
    assert "ether saddr { aa:bb:cc:dd:ee:ff } meta l4proto { tcp, udp } th dport { 53, 1000-2000 }" in nft
    assert "ip daddr @p2_dom counter ct mark set 102" in nft
    assert 'counter ct mark set 101 meta mark set ct mark comment "policy:default"' in nft
    assert 'oifname "ppp0" masquerade' in nft
    assert render.dnsmasq_conf(c).strip().endswith("nftset=/example.com/4#inet#mwr#p2_dom")
    prefs = [p for p, _ in render.ip_rules(c)]
    assert prefs == [9000, 9001, 9002, 9050, 9051]
    assert all(render.RULE_PREF_SUPPRESS <= p <= render.RULE_PREF_MAX for p in prefs)


def test_render_nft_syntax():
    if not shutil.which("nft") or not shutil.which("unshare"):
        print("skip: nft/unshare not available")
        return
    text = render.nft_ruleset(load(os.path.join(ROOT, "config.example.yaml")))
    with tempfile.NamedTemporaryFile("w", suffix=".nft", delete=False) as f:
        f.write(text)
    try:
        r = subprocess.run(["unshare", "-rn", "nft", "-c", "-f", f.name], capture_output=True, text=True)
        if "Operation not permitted" in r.stderr:
            print("skip: cannot create namespace")
            return
        assert r.returncode == 0, r.stderr
    finally:
        os.unlink(f.name)


def test_vps_status_script_runs_locally():
    out = subprocess.run(["sh", "-s"], input=vps.STATUS_SCRIPT, capture_output=True, text=True).stdout
    kv = vps.parse_status(out)
    for k in ("hostname", "uptime", "load", "mem_total", "disk"):
        assert kv.get(k), f"missing {k}: {out}"
    v = vps.Vps(name="x", host="1.2.3.4")
    rows = vps.status_rows([(v, (0, out, "")), (v, (255, "", "ssh: connect timed out"))])
    assert rows[1][2] == "在线" and rows[2][2] == "离线"
    assert "ssh: connect timed out" in rows[2][-1]


def test_vps_select():
    raw = dict(BASE, vps={"hosts": [{"name": "a1", "host": "1.1.1.1", "tags": ["hk"]},
                                    {"name": "b1", "host": "2.2.2.2", "tags": ["jp"]},
                                    {"name": "b2", "host": "3.3.3.3", "tags": ["jp"]}]})
    c = parse(raw)
    assert [v.name for v in vps.select(c, "all")] == ["a1", "b1", "b2"]
    assert [v.name for v in vps.select(c, "tag:jp")] == ["b1", "b2"]
    assert [v.name for v in vps.select(c, "a1,tag:jp,b1")] == ["a1", "b1", "b2"]
    raises(lambda: vps.select(c, "zz"), "未定义的 VPS")


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except Exception as e:  # noqa: BLE001
                fails += 1
                print(f"FAIL {name}: {e!r}")
    sys.exit(1 if fails else 0)
