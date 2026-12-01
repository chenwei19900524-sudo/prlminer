"""minerops command line."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request

from . import __version__, config, report


def _engine(cfg, with_clients: bool = False):
    from .engine import Engine
    if with_clients:
        from .service import build_engine
        return build_engine(cfg)
    return Engine(cfg)


def cmd_discover(cfg, a) -> int:
    """Read-only inventory of everything minerops can see and reach. Changes nothing anywhere."""
    from .f2pool import F2PoolClient, worker_key
    from .gpuprofiles import profile_for, short_model
    from .hiveos import HiveClient
    from .sshexec import SSH
    out = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "hiveos": {}, "rigs": [], "f2pool": {}, "codex": {}, "tailscale": {}}
    tok = cfg.get("hiveos", "token")
    print(f"minerops {__version__} 只读检测（不会修改任何矿机或配置）\n")
    if not tok:
        print("✗ HiveOS: 未找到 API 令牌（[hiveos] token / HIVE_TOKEN / import_env）")
        rigs = []
    else:
        hive = HiveClient(cfg.get("hiveos", "api"), tok, cfg.int("hiveos", "max_requests_per_minute"))
        try:
            farms = hive.farms()
            print(f"✓ HiveOS: 可访问 {len(farms)} 个矿场: " + ", ".join(f"{f.get('name')}({f.get('id')})" for f in farms))
            ids = [int(x) for x in cfg.list("hiveos", "farm_ids")]
            rigs = hive.fetch_fleet(ids or None)
            out["hiveos"] = {"farms": [{"id": f.get("id"), "name": f.get("name")} for f in farms], "requests": hive.requests}
        except Exception as e:  # noqa: BLE001
            print(f"✗ HiveOS: {e}")
            rigs = []
    ssh = SSH(cfg)
    ts = ssh.tailscale_hosts() if cfg.bool("ssh", "use_tailscale") else {}
    out["tailscale"] = ts
    print(f"{'✓' if ts else '·'} Tailscale: {len(ts)} 个节点" + (f" ({', '.join(sorted(ts)[:10])}…)" if ts else "（未发现，使用局域网 IP / host_map）"))
    models = {}
    for r in rigs:
        rec = {"key": r.key, "name": r.name, "online": r.online, "miner": r.miner, "hash": r.total_hash,
               "gpus": [{"idx": g.idx, "model": g.model, "profile": profile_for(g.model).name, "hash": g.hash, "temp": g.temp,
                         "fan": g.fan, "power": g.power} for g in r.gpus]}
        for g in r.gpus:
            models[short_model(g.model)] = models.get(short_model(g.model), 0) + 1
        if ssh.enabled and not a.no_ssh:
            host = ssh.host_for(r.name, r.lan_ip, r.remote_ip)
            d = ssh.deep_check(host) if host else {"reachable": False, "error": "无地址"}
            rec["ssh"] = {"host": host, "reachable": d.get("reachable"), "smi_ok": d.get("smi_ok"), "driver": d.get("driver"),
                          "xid": d.get("xid"), "net_up": d.get("net_up"), "error": d.get("error")}
        out["rigs"].append(rec)
        s = rec.get("ssh", {})
        print(f"  {'●' if r.online else '○'} {r.name:<20} {r.miner or '-':<12} {len(r.gpus)} 卡 "
              f"[{', '.join(short_model(g.model) for g in r.gpus)}]"
              + (f"  SSH {s.get('host')}: {'可达' if s.get('reachable') else '不可达'}" if s else ""))
    if rigs:
        print(f"\n共 {len(rigs)} 台矿机，{sum(1 for r in rigs if r.online)} 台在线；显卡型号：" + ", ".join(f"{k}×{v}" for k, v in models.items()))
    if cfg.get("f2pool", "api_secret") and cfg.list("f2pool", "accounts"):
        f2 = F2PoolClient(cfg.get("f2pool", "api"), cfg.get("f2pool", "api_secret"), cfg.get("f2pool", "currency"))
        for acct in cfg.list("f2pool", "accounts"):
            try:
                ws = f2.workers(acct)
                names = {worker_key(w["name"]) for w in ws}
                matched = sum(1 for r in rigs if r.name.lower() in names)
                print(f"✓ 鱼池 {acct}: {len(ws)} 个矿工，与 Hive 匹配 {matched} 台")
                out["f2pool"][acct] = {"workers": len(ws), "matched": matched}
            except Exception as e:  # noqa: BLE001
                print(f"✗ 鱼池 {acct}: {e}")
                out["f2pool"][acct] = {"error": str(e)}
    else:
        print("· 鱼池: 未配置 API（[f2pool] api_secret / accounts）")
    from .codex import Codex
    cx = Codex(cfg, lambda *_: None)
    out["codex"] = {"enabled": cx.enabled}
    print(f"{'✓' if cx.enabled else '·'} Codex: {'已找到，复杂故障将交给 Codex 分析' if cx.enabled else '未安装/未启用，仅使用本地规则引擎'}")
    if a.json:
        os.makedirs(os.path.dirname(a.json) or ".", exist_ok=True)
        with open(a.json, "w") as f:
            json.dump(out, f, ensure_ascii=False, indent=1, default=str)
        print(f"\n详细结果已写入 {a.json}")
    return 0


def cmd_status(cfg, a) -> int:
    e = _engine(cfg)
    o = report.overview(e)
    if a.json:
        print(json.dumps(o, ensure_ascii=False, indent=1, default=str))
        return 0
    lp = o["last_patrol_ok"]
    print(f"阶段 {o['mode']} | AI {'开' if o['ai_enabled'] else '关'} | 紧急停止 {'是' if o['estop'] else '否'} | "
          f"最近巡查 {int(time.time() - lp) if lp else '-'} 秒前")
    print(f"矿机 {o['rigs_online']}/{o['rigs']} 在线 | 显卡 {o['gpus']} | 故障显卡 {o['faulty_gpus']} | 健康评分 {o['fleet_health']}")
    s = o["success_7d"]
    print(f"7天：操作验证 {s['actions_ok']}/{s['actions_verified']} | 故障修复 {s['incidents_fixed']}/{s['incidents_acted']}")
    for i in report.incidents_view(e):
        print(f"  #{i['id']} [{i['status']}] {i['rig']} GPU{i['gpu']} {i['category_cn']}: {i['summary']}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="minerops", description="24/7 AI operations for HiveOS mining farms")
    ap.add_argument("-c", "--config", default=config.DEFAULT_PATH)
    ap.add_argument("--version", action="version", version=f"minerops {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="run the service (systemd)")
    d = sub.add_parser("discover", help="read-only detection of farms, rigs, GPUs, SSH/Tailscale, F2Pool, Codex")
    d.add_argument("--no-ssh", action="store_true")
    d.add_argument("--json", default="")
    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true")
    x = sub.add_parser("ai", help="turn automatic remediation on/off")
    x.add_argument("state", choices=["on", "off"])
    x = sub.add_parser("estop", help="emergency stop on/off")
    x.add_argument("state", choices=["on", "off"])
    x = sub.add_parser("mode", help="rollout stage")
    x.add_argument("mode", choices=["observe", "canary", "stage25", "stage50", "full"])
    x.add_argument("--canary", default="", help="comma separated rig names for the canary stage")
    x = sub.add_parser("report", help="print (and optionally send) the daily report")
    x.add_argument("--send", action="store_true")
    x = sub.add_parser("unmask", help="re-enable a masked GPU after repair")
    x.add_argument("rig_key")
    x.add_argument("gpu", type=int)
    x = sub.add_parser("release-hold", help="release thermal shutdown protection of a rig")
    x.add_argument("rig_key")
    sub.add_parser("healthcheck", help="check the service; restart it if stuck (systemd timer)")
    sub.add_parser("backup", help="back up the database now")
    sub.add_parser("test-notify", help="send a test notification")
    a = ap.parse_args(argv)
    cfg = config.load(a.config)

    if a.cmd == "run":
        from .service import run
        return run(cfg)
    if a.cmd == "discover":
        return cmd_discover(cfg, a)
    if a.cmd == "status":
        return cmd_status(cfg, a)
    if a.cmd == "healthcheck":
        return healthcheck(cfg)
    e = _engine(cfg)
    if a.cmd == "ai":
        e.set_ai(a.state == "on", "cli")
    elif a.cmd == "estop":
        e.set_estop(a.state == "on", "cli")
    elif a.cmd == "mode":
        if a.canary:
            names = [x.strip() for x in a.canary.split(",") if x.strip()]
            keys = [r["key"] for r in e.db.q("SELECT key, name FROM rigs") if r["name"] in names or r["key"] in names]
            e.db.kv_set("canary_rigs", keys)
            print("灰度矿机:", keys)
        e.set_mode(a.mode, "（cli）")
    elif a.cmd == "report":
        text = report.daily_report(e)
        print(text)
        if a.send:
            e.notifier.notify("info", "矿场 AI 运维日报", text, immediate=True)
    elif a.cmd == "unmask":
        e.unmask_gpu(a.rig_key, a.gpu)
    elif a.cmd == "release-hold":
        e.release_thermal_hold(a.rig_key, "cli")
    elif a.cmd == "backup":
        from .service import backup_db
        print(backup_db(e))
    elif a.cmd == "test-notify":
        chans = [n for n, _ in e.notifier.channels()]
        e.notifier.notify("critical", "minerops 测试通知", "如果你收到这条消息，告警通道工作正常。")
        print("通道:", chans or "未配置任何通知通道")
    print("ok")
    return 0


def healthcheck(cfg) -> int:
    """Run by minerops-healthcheck.timer as root. Restarts the service if its patrol loop is stuck."""
    from .web import parse_listen
    host, port = parse_listen(cfg.get("web", "listen"))
    host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=10) as r:
            js = json.loads(r.read())
            if js.get("ok"):
                print("healthy", js)
                return 0
            reason = f"巡查停滞 {js.get('last_patrol_age')} 秒"
    except Exception as ex:  # noqa: BLE001
        reason = f"健康检查失败: {ex}"
    print("unhealthy:", reason)
    from .db import DB
    from .notify import Notifier
    db = DB(cfg.db_path)
    db.event("critical", f"服务健康检查失败（{reason}），自动重启服务")
    subprocess.run(["systemctl", "restart", "minerops.service"], check=False)
    Notifier(cfg, db).notify("critical", "minerops 服务异常，已自动重启", reason)
    return 1


if __name__ == "__main__":
    sys.exit(main())
