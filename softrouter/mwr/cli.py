"""mwr — multi-WAN policy router + VPS manager for Debian/Ubuntu."""
import argparse
import os
import sys

from . import __version__, render, system, vps
from .config import DEFAULT_CONFIG, ConfigError, load


def _need_root(args):
    if os.geteuid() != 0 and not getattr(args, "dry_run", False):
        sys.exit("需要 root 权限（或加 --dry-run 只看要执行的命令）")


def cmd_check(args):
    cfg = load(args.config, resolve_vps=True)
    print(f"配置正确: {len(cfg.wans)} 个 WAN, {len(cfg.policies)} 条策略, {len(cfg.vps)} 台 VPS")
    for w in cfg.wans:
        print(f"  WAN {w.name:<12} {w.interface:<10} gateway={w.gateway:<15} table/mark={w.table}"
              + (" [默认]" if w.name == cfg.default_wan else ""))
    for p in cfg.policies:
        conds = []
        if p.src: conds.append(f"src×{len(p.src)}")
        if p.src_mac: conds.append(f"mac×{len(p.src_mac)}")
        if p.dst: conds.append(f"dst×{len(p.dst)}")
        if p.domains: conds.append(f"域名×{len(p.domains)}")
        if p.proto: conds.append(p.proto)
        if p.dport: conds.append("dport " + ",".join(p.dport[:5]) + ("…" if len(p.dport) > 5 else ""))
        print(f"  策略 {p.name:<16} -> {p.wan:<10} {' '.join(conds)}")


def cmd_render(args):
    cfg = load(args.config)
    print("### nftables (" + os.path.join(system.RUN_DIR, "mwr.nft") + ")")
    print(render.nft_ruleset(cfg))
    print("### ip rules")
    for pref, a in render.ip_rules(cfg):
        print(f"ip -4 rule add pref {pref} " + " ".join(a))
    print("\n### per-WAN routes (网关在 apply/refresh 时实时探测)")
    for w in cfg.wans:
        via = "" if w.gateway == "none" else ("via <自动> " if w.gateway == "auto" else f"via {w.gateway} ")
        print(f"ip -4 route replace default {via}dev {w.interface} table {w.table}")
    if render.has_domains(cfg):
        print(f"\n### dnsmasq ({cfg.dnsmasq_conf})")
        print(render.dnsmasq_conf(cfg), end="")


def cmd_apply(args):
    _need_root(args)
    cfg = load(args.config)
    r = system.Runner(dry_run=args.dry_run, verbose=args.verbose)
    states = system.apply(r, cfg)
    print("已应用。" if not args.dry_run else "(dry-run 结束)")
    _print_wans(r, cfg, states)


def cmd_refresh(args):
    _need_root(args)
    cfg = load(args.config)
    r = system.Runner(dry_run=args.dry_run, verbose=args.verbose)
    system.ensure_rules(r, cfg)
    system.refresh(r, cfg, quiet=args.quiet)


def cmd_down(args):
    _need_root(args)
    cfg = load(args.config, resolve_vps=False)
    system.down(system.Runner(dry_run=args.dry_run, verbose=args.verbose), cfg)
    print("已撤销 mwr 的所有规则，流量回到系统默认路由。")


def _print_wans(r, cfg, states):
    rows = [("WAN", "接口", "状态", "网关", "表", "当前路由", "探测", "说明")]
    for st in states:
        w = st.wan
        route = system.table_route(r, w) or "-"
        rows.append((w.name + (" *" if w.name == cfg.default_wan else ""), w.interface,
                     "正常" if st.ok else "故障", st.route_desc() if st.ok else "-", str(w.table), route,
                     f"{st.rtt_ms:.1f}ms" if st.rtt_ms is not None else ("-" if not w.probe else "超时"),
                     st.reason + (f"，已切到 {st.via.wan.name}" if st.via else "")))
    print(vps.table(rows))


def cmd_status(args):
    cfg = load(args.config)
    r = system.Runner()
    states = [system.wan_state(r, cfg, w) for w in cfg.wans]
    system.assign_failover(cfg, states)
    _print_wans(r, cfg, states)
    print("(* = 默认出口；故障线路的流量自动切到第一条正常线路，默认出口优先)\n")
    counters = system.policy_counters(r)
    if not counters:
        print("未找到 nft 表 inet mwr —— 还没有执行 `mwr apply`？")
        return
    rows = [("策略", "出口", "连接数", "流量", "域名IP")]
    for i, p in enumerate(cfg.policies):
        pk, by = counters.get(p.name, (0, 0))
        rows.append((p.name, p.wan, str(pk), vps._human(by), str(system.domain_set_size(r, i)) if p.domains else "-"))
    pk, by = counters.get("default", (0, 0))
    rows.append(("(默认)", cfg.default_wan, str(pk), vps._human(by), "-"))
    print(vps.table(rows))
    print("(计数为新建连接的首包，执行 apply 后清零)")


def cmd_paths(args):
    """One ftun -path spec per WAN: bound to the WAN's interface and marked with its probe mark, so tunnel
    traffic always leaves through that WAN's own gateway even while mwr has failed its LAN traffic over."""
    cfg = load(args.config, resolve_vps=False)
    for w in cfg.wans:
        if w.interface in args.exclude or w.name in args.exclude:
            continue
        print(f"{w.name}:dev={w.interface},mark={hex(w.probe_mark)}")


def cmd_vps(args):
    cfg = load(args.config, resolve_vps=False)
    a = args.vps_cmd
    if a == "list":
        rows = [("NAME", "HOST", "PORT", "USER", "TAGS")]
        for v in cfg.vps:
            rows.append((v.name, v.host, str(v.port), v.user, ",".join(v.tags)))
        print(vps.table(rows))
    elif a == "status":
        print(vps.status(cfg, args.target))
    elif a == "exec":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            sys.exit("用法: mwr vps exec <目标> -- <命令>")
        sys.exit(vps.exec_cmd(cfg, args.target, vps.quote_cmd(command) if len(command) > 1 else command[0],
                              timeout=args.timeout))
    elif a == "push":
        sys.exit(vps.push(cfg, args.target, args.local, args.remote))
    elif a == "probe":
        print(vps.probe(cfg, args.target, system.Runner()))
    elif a == "ssh":
        sys.exit(vps.shell(cfg, args.name))


def build_parser():
    ap = argparse.ArgumentParser(prog="mwr", description="多 WAN 策略分流软路由 + 多 VPS 集中管理")
    ap.add_argument("-c", "--config", default=DEFAULT_CONFIG, help=f"配置文件 (默认 {DEFAULT_CONFIG})")
    ap.add_argument("-V", "--version", action="version", version=f"mwr {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def with_run_opts(p):
        p.add_argument("-n", "--dry-run", action="store_true", help="只打印将要执行的命令")
        p.add_argument("-v", "--verbose", action="store_true")
        return p

    sub.add_parser("check", help="校验配置").set_defaults(fn=cmd_check)
    sub.add_parser("render", help="打印生成的 nftables / ip rule / dnsmasq 配置").set_defaults(fn=cmd_render)
    with_run_opts(sub.add_parser("apply", help="应用配置（nft + 策略路由 + dnsmasq）")).set_defaults(fn=cmd_apply)
    p = with_run_opts(sub.add_parser("refresh", help="重新探测各 WAN 网关/连通性并更新路由（定时器调用）"))
    p.add_argument("-q", "--quiet", action="store_true")
    p.set_defaults(fn=cmd_refresh)
    with_run_opts(sub.add_parser("down", help="撤销所有 mwr 规则")).set_defaults(fn=cmd_down)
    sub.add_parser("status", help="查看 WAN 状态和各策略命中情况").set_defaults(fn=cmd_status)

    p = sub.add_parser("paths", help="为 ftun 隧道输出每条 WAN 的 -path 参数")
    p.add_argument("--exclude", action="append", default=[], help="排除的 WAN 名称或接口（如隧道自己的 wg-ftun）")
    p.set_defaults(fn=cmd_paths)

    vp = sub.add_parser("vps", help="VPS 集中管理")
    vs = vp.add_subparsers(dest="vps_cmd", required=True)
    vs.add_parser("list", help="列出配置中的 VPS")
    s = vs.add_parser("status", help="并发查看 VPS 状态")
    s.add_argument("target", nargs="?", default="all", help="all | 名称 | tag:标签 | 逗号分隔")
    s = vs.add_parser("exec", help="在 VPS 上并发执行命令")
    s.add_argument("target")
    s.add_argument("command", nargs=argparse.REMAINDER)
    s.add_argument("--timeout", type=int, default=300)
    s = vs.add_parser("push", help="把本地文件/目录复制到 VPS")
    s.add_argument("target")
    s.add_argument("local")
    s.add_argument("remote")
    s = vs.add_parser("probe", help="测每条 WAN 到每台 VPS 的延迟（需 root）")
    s.add_argument("target", nargs="?", default="all")
    s = vs.add_parser("ssh", help="交互式登录某台 VPS")
    s.add_argument("name")
    vp.set_defaults(fn=cmd_vps)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        args.fn(args)
    except ConfigError as e:
        sys.exit(f"配置错误: {e}")
    except RuntimeError as e:
        sys.exit(f"错误: {e}")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
