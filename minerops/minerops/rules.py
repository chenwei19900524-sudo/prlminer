"""Local rule engine: turns a fleet snapshot into findings, separating single-GPU, whole-rig, network,
pool and batch (site-wide) faults so that a pool outage or a site power/network cut never triggers a
mass restart."""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from .baseline import Baselines, peer_median
from .config import Config
from .db import DB
from .gpuprofiles import profile_for, short_model
from .models import Finding, GpuState, RigState

# category -> remediation ladder (tried in order; each step is verified before the next)
PLAYBOOK: Dict[str, List[str]] = {
    "gpu_lost":      ["restart_miner", "reboot", "mask_gpu", "notify_human"],
    "gpu_zero":      ["restart_miner", "reboot", "mask_gpu", "notify_human"],
    "gpu_low_hash":  ["restore_oc", "restart_miner", "notify_human"],
    "gpu_xid":       ["restore_oc", "restart_miner", "reboot", "notify_human"],
    "miner_down":    ["restart_miner", "reboot", "notify_human"],
    "miner_error":   ["restart_miner", "restore_oc", "reboot", "notify_human"],
    "rig_low_hash":  ["restart_miner", "restore_oc", "reboot", "notify_human"],
    "driver_error":  ["reboot", "notify_human"],
    "agent_offline": ["net_repair", "reboot", "notify_human"],
    "rig_down":      ["notify_human"],
    "overheat":      ["set_fan", "set_power", "set_power", "notify_human"],
    "overheat_crit": ["thermal_throttle", "stop_miner", "notify_human"],
    "fan_fault":     ["set_power", "notify_human"],
    "high_reject":   ["restore_oc", "lock_clocks", "restart_miner", "notify_human"],
    "network_fault": ["restart_miner", "net_repair", "notify_human"],
    "share_stall":   ["restart_miner", "net_repair", "notify_human"],
    "power_anomaly": ["restore_oc", "set_power", "notify_human"],
    "pool_fault":    ["notify_human"],
    "batch_offline": ["notify_human"],
}

CATEGORY_CN = {
    "gpu_lost": "掉卡", "gpu_zero": "单卡无算力", "gpu_low_hash": "单卡算力偏低", "gpu_xid": "显卡 Xid 错误",
    "miner_down": "矿工无算力", "miner_error": "矿工报错", "rig_low_hash": "整机算力偏低", "driver_error": "驱动故障",
    "agent_offline": "Hive 离线(SSH 可达)", "rig_down": "矿机宕机/断网", "overheat": "温度过高", "overheat_crit": "持续严重过热",
    "fan_fault": "风扇故障", "high_reject": "拒绝率过高", "network_fault": "网络故障", "share_stall": "份额停止提交",
    "power_anomaly": "功耗异常", "pool_fault": "矿池故障", "batch_offline": "批量掉线",
}
# fault type grouping shown in the UI and reports
FAULT_CLASS = {
    "gpu_lost": "单卡", "gpu_zero": "单卡", "gpu_low_hash": "单卡", "gpu_xid": "单卡", "overheat": "单卡",
    "overheat_crit": "单卡", "fan_fault": "单卡", "power_anomaly": "单卡", "high_reject": "整机",
    "miner_down": "整机", "miner_error": "整机", "rig_low_hash": "整机", "driver_error": "整机", "rig_down": "整机",
    "agent_offline": "网络", "network_fault": "网络", "share_stall": "网络", "pool_fault": "矿池", "batch_offline": "批量",
}
HARDWARE = {"rig_down", "fan_fault"}           # cannot be fixed remotely -> notify immediately
NETWORKISH = {"agent_offline", "rig_down", "share_stall", "network_fault"}
XID_UNSTABLE = {13, 31, 43, 45, 62}             # usually OC / memory instability
XID_BUS = {79, 74, 119}                         # fell off the bus / NVLink / GSP: riser or hardware


class Analyzer:
    def __init__(self, cfg: Config, db: DB, base: Baselines):
        self.cfg, self.db, self.base = cfg, db, base
        self.streak: Dict[str, Tuple[int, float]] = {}   # ident -> (count, first_ts)
        self.hold: set = set()                            # rigs stopped by thermal protection
        self.candidates: set = set()

    # ----------------------------------------------------------------- persistence
    def _hit(self, f: Finding, now: float, need: int = 1, sustain: float = 0) -> Optional[Finding]:
        c, t0 = self.streak.get(f.ident, (0, now))
        c += 1
        self.seen.add(f.ident)
        self.streak[f.ident] = (c, t0)
        self.candidates.add(f.ident)
        if c >= need and now - t0 >= sustain:
            f.evidence["streak"] = c
            return f
        return None

    def _end_round(self) -> None:
        for k in list(self.streak):
            if k not in self.seen:
                del self.streak[k]

    # ----------------------------------------------------------------- helpers
    def ref_hash(self, rig: RigState, g: GpuState) -> Optional[float]:
        b = self.base.get(rig.key, g.idx, "hash")
        if b:
            return b
        same = [x.hash for x in rig.active_gpus if short_model(x.model) == short_model(g.model) and x.idx != g.idx]
        return peer_median(same)

    def shares_window(self, rig_key: str, now: float, window: float) -> Optional[Tuple[int, int, float]]:
        rows = self.db.q("SELECT ts, accepted, rejected FROM samples WHERE rig_key=? AND gpu_idx=-1 AND ts>=? "
                         "AND accepted IS NOT NULL ORDER BY ts", (rig_key, now - window))
        if len(rows) < 2:
            return None
        acc = rej = 0
        for a, b in zip(rows, rows[1:]):
            da, dr = b["accepted"] - a["accepted"], (b["rejected"] or 0) - (a["rejected"] or 0)
            if da < 0 or dr < 0:          # miner restarted, counters reset
                da, dr = max(b["accepted"], 0), max(b["rejected"] or 0, 0)
            acc += da
            rej += dr
        return acc, rej, rows[-1]["ts"] - rows[0]["ts"]

    # ----------------------------------------------------------------- analysis
    def analyze(self, rigs: List[RigState], now: float, managed) -> List[Finding]:
        self.seen: set = set()
        self.candidates: set = set()
        out: List[Finding] = []
        cfg = self.cfg
        for rig in rigs:
            if not managed(rig.name):
                continue
            out.extend(f for f in self.rig(rig, now) if f)
        out.extend(self.fleet(rigs, out, now))
        self._end_round()
        return out

    def rig(self, rig: RigState, now: float) -> List[Optional[Finding]]:
        cfg = self.cfg
        res: List[Optional[Finding]] = []
        deep = rig.deep or {}
        if rig.key in self.hold:
            return res          # stopped by thermal protection: waits for a human
        offline = (not rig.online) or rig.stats_age > 300
        if offline:
            row = self.db.q1("SELECT last_online FROM rigs WHERE key=?", (rig.key,))
            last = (row or {}).get("last_online") or 0
            if not last:
                return res      # never seen online: not ours to judge yet
            down_for = now - last
            grace = cfg.float("ops", "offline_grace_sec")
            if deep.get("reachable"):
                res.append(self._hit(Finding(rig.key, -1, "agent_offline", "warn",
                                             f"{rig.name} 在 HiveOS 离线 {int(down_for // 60)} 分钟，但 SSH 可达",
                                             {"down_for": down_for, "net_up": deep.get("net_up"), "dns_up": deep.get("dns_up")}),
                                     now, need=1, sustain=0) if down_for >= grace else None)
            elif down_for >= grace:
                res.append(self._hit(Finding(rig.key, -1, "rig_down", "critical",
                                             f"{rig.name} 离线 {int(down_for // 60)} 分钟且无法远程连接（断电/断网/死机）",
                                             {"down_for": down_for, "ssh": deep.get("error", "")}), now))
            return res

        warn, crit = cfg.float("ops", "temp_warn"), cfg.float("ops", "temp_crit")
        mwarn, mcrit = cfg.float("ops", "memtemp_warn"), cfg.float("ops", "memtemp_crit")
        drop = cfg.float("ops", "hash_drop_ratio")
        active = rig.active_gpus
        if deep.get("reachable") and deep.get("smi_ok") is False:
            res.append(self._hit(Finding(rig.key, -1, "driver_error", "critical",
                                         f"{rig.name} nvidia-smi 异常：{deep.get('smi_error', '')[:120]}",
                                         {"smi_error": deep.get("smi_error")}), now, need=2))
            return res
        if active and rig.total_hash <= 0 and all(g.hash <= 0 for g in active):
            res.append(self._hit(Finding(rig.key, -1, "miner_down", "warn", f"{rig.name} 在线但算力为 0（矿工未运行/崩溃）",
                                         {"problems": rig.problems, "log": deep.get("log_counts")}), now, need=2))
            return res

        gpu_problem = False
        xids = deep.get("xid") or []
        # GPUs that were known but are no longer reported at all
        known = self.db.q("SELECT idx, model FROM gpus WHERE rig_key=? AND masked=0 AND last_seen>?", (rig.key, now - 86400))
        present = {g.idx for g in rig.gpus if g.present}
        for k in known:
            if k["idx"] not in present:
                gpu_problem = True
                res.append(self._hit(Finding(rig.key, k["idx"], "gpu_lost", "critical",
                                             f"{rig.name} GPU{k['idx']} ({k['model']}) 掉卡/未被识别", {"model": k["model"]}),
                                     now, need=2))
        for g in active:
            if not g.present:
                continue
            prof = profile_for(g.model)
            gw, gc = prof.temp_warn or warn, prof.temp_crit or crit
            mw, mc = prof.memtemp_warn or mwarn, prof.memtemp_crit or mcrit
            ev = {"model": g.model, "hash": g.hash, "temp": g.temp, "memtemp": g.memtemp, "fan": g.fan, "power": g.power}
            gx = [x for x in xids if g.bus is not None and x.get("bus") == g.bus]
            hot_crit = (g.temp or 0) >= gc or (g.memtemp or 0) >= mc
            hot_warn = (g.temp or 0) >= gw or (g.memtemp or 0) >= mw
            if hot_crit:
                f = self._hit(Finding(rig.key, g.idx, "overheat_crit", "critical",
                                      f"{rig.name} GPU{g.idx} 温度 {g.temp}°C / 显存 {g.memtemp}°C 持续超过临界值", ev),
                              now, need=2, sustain=cfg.float("ops", "overheat_sustain_sec"))
                res.append(f or self._hit(Finding(rig.key, g.idx, "overheat", "warn",
                                                  f"{rig.name} GPU{g.idx} 温度过高 {g.temp}°C", ev), now, need=1))
                gpu_problem = True
            elif hot_warn:
                if g.fan is not None and g.fan <= 5 and g.hash > 0:
                    res.append(self._hit(Finding(rig.key, g.idx, "fan_fault", "critical",
                                                 f"{rig.name} GPU{g.idx} 温度 {g.temp}°C 但风扇 {g.fan}%（风扇故障）", ev), now, need=3))
                else:
                    res.append(self._hit(Finding(rig.key, g.idx, "overheat", "warn",
                                                 f"{rig.name} GPU{g.idx} 温度过高 {g.temp}°C / 显存 {g.memtemp}°C", ev), now, need=2))
                gpu_problem = True
            if any(x["code"] in XID_BUS for x in gx):
                res.append(self._hit(Finding(rig.key, g.idx, "gpu_lost", "critical",
                                             f"{rig.name} GPU{g.idx} Xid {gx[-1]['code']}（掉卡/转接卡/供电）",
                                             {**ev, "xid": gx[-3:]}), now, need=1))
                gpu_problem = True
                continue
            others_ok = any(o.hash > 0 for o in active if o.idx != g.idx)
            if g.hash <= 0 and others_ok:
                res.append(self._hit(Finding(rig.key, g.idx, "gpu_zero", "warn",
                                             f"{rig.name} GPU{g.idx} 无算力，其他显卡正常", ev), now, need=2))
                gpu_problem = True
                continue
            if any(x["code"] in XID_UNSTABLE for x in gx):
                res.append(self._hit(Finding(rig.key, g.idx, "gpu_xid", "warn",
                                             f"{rig.name} GPU{g.idx} Xid {gx[-1]['code']}（超频不稳定）", {**ev, "xid": gx[-3:]}),
                                     now, need=1))
                gpu_problem = True
            ref = self.ref_hash(rig, g)
            if ref and g.hash > 0 and g.hash < drop * ref and not hot_warn:
                ev["ref"] = ref
                res.append(self._hit(Finding(rig.key, g.idx, "gpu_low_hash", "warn",
                                             f"{rig.name} GPU{g.idx} 算力 {g.hash:.4g}，低于基准 {ref:.4g} 的 {int(drop * 100)}%", ev),
                                     now, need=3))
                gpu_problem = True
            pb = self.base.get(rig.key, g.idx, "power")
            if g.power and pb and g.power > pb * 1.15 and g.power > prof.pl_max * 1.03:
                res.append(self._hit(Finding(rig.key, g.idx, "power_anomaly", "warn",
                                             f"{rig.name} GPU{g.idx} 功耗 {g.power}W 异常（基准 {pb:.0f}W）", {**ev, "ref_power": pb}),
                                     now, need=3))

        lc = deep.get("log_counts") or {}
        if lc.get("cuda_error", 0) + lc.get("oom", 0) >= 3 and not gpu_problem:
            res.append(self._hit(Finding(rig.key, -1, "miner_error", "warn", f"{rig.name} 矿工日志出现 CUDA 错误 {lc}",
                                         {"log_tail": deep.get("log_tail", [])[-5:]}), now, need=2))
        if not gpu_problem:
            rb = self.base.get(rig.key, -1, "hash")
            if rb and 0 < rig.total_hash < drop * rb:
                res.append(self._hit(Finding(rig.key, -1, "rig_low_hash", "warn",
                                             f"{rig.name} 整机算力 {rig.total_hash:.4g} 低于基准 {rb:.4g}", {"ref": rb}), now, need=3))
        # shares: rejects and stalls
        win = cfg.float("ops", "stale_share_sec")
        sw = self.shares_window(rig.key, now, win)
        if sw:
            acc, rej, span = sw
            if acc + rej >= 20 and rej / float(acc + rej) > cfg.float("ops", "reject_ratio_warn"):
                res.append(self._hit(Finding(rig.key, -1, "high_reject", "warn",
                                             f"{rig.name} 拒绝率 {rej / float(acc + rej):.1%}（{rej}/{acc + rej}）",
                                             {"accepted": acc, "rejected": rej}), now, need=3))
            if rig.total_hash > 0 and acc == 0 and span >= win * 0.8:
                cat = "network_fault" if (deep.get("net_up") is False or lc.get("pool_conn", 0) >= 3) else "share_stall"
                res.append(self._hit(Finding(rig.key, -1, cat, "warn",
                                             f"{rig.name} {int(span // 60)} 分钟内没有被接受的份额" + ("（网络异常）" if cat == "network_fault" else ""),
                                             {"net_up": deep.get("net_up"), "pool_conn": lc.get("pool_conn")}), now, need=2))
        elif rig.pool_last_share is not None and rig.total_hash > 0 and now - rig.pool_last_share > win:
            res.append(self._hit(Finding(rig.key, -1, "share_stall", "warn",
                                         f"{rig.name} 鱼池超过 {int((now - rig.pool_last_share) // 60)} 分钟未收到份额",
                                         {"pool_last_share": rig.pool_last_share}), now, need=2))
        return res

    def fleet(self, rigs: List[RigState], found: List[Finding], now: float) -> List[Finding]:
        out: List[Finding] = []
        cfg = self.cfg
        total = len(rigs)
        if not total:
            return out
        down = [f for f in found if f.category in ("rig_down", "agent_offline")]
        recent = {r["key"] for r in self.db.q("SELECT key FROM rigs WHERE last_online>?", (now - 1800,))}
        offline_now = [r for r in rigs if not r.online and r.key in recent]
        thr = max(cfg.int("ops", "batch_fault_min_rigs"), int(total * cfg.float("ops", "batch_fault_fraction") + 0.999))
        if len(offline_now) >= thr:
            f = self._hit(Finding("*", -2, "batch_offline", "critical",
                                  f"批量掉线：{len(offline_now)}/{total} 台矿机同时离线，疑似机房断电/断网/HiveOS 故障",
                                  {"rigs": [r.name for r in offline_now][:50], "confirmed_down": len(down)}), now, need=2)
            if f:
                out.append(f)
        online = [r for r in rigs if r.online and r.total_hash > 0]
        stalled = [f for f in found if f.category in ("share_stall", "network_fault")]
        if len(online) >= 2 and len(stalled) >= max(2, int(len(online) * cfg.float("ops", "pool_fault_fraction") + 0.999)):
            f = self._hit(Finding("*", -2, "pool_fault", "critical",
                                  f"矿池故障：{len(stalled)}/{len(online)} 台在线矿机同时无法提交份额，暂停相关重启",
                                  {"rigs": [s.rig_key for s in stalled][:50]}), now, need=1)
            if f:
                out.append(f)
        return out
