"""Patrol / diagnose / remediate / verify loop."""
from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Set, Tuple

from .actions import Executor
from .baseline import MIN_N, Baselines
from .codex import Codex
from .config import Config
from .db import DB
from .f2pool import F2PoolClient, worker_key
from .gpuprofiles import profile_for, short_model
from .models import Finding, RigState
from .notify import Notifier
from .rules import CATEGORY_CN, FAULT_CLASS, HARDWARE, NETWORKISH, PLAYBOOK, Analyzer
from .safety import ACTIONS, MODES, SafetyGuard

log = logging.getLogger("minerops")

OPEN_STATES = ("open", "acting", "analyzing", "escalated", "suppressed", "observed")
THERMAL_CATS = {"overheat", "overheat_crit", "fan_fault"}
TUNING = {"set_power", "set_fan", "lock_clocks", "restore_oc", "thermal_throttle", "mask_gpu"}
FLEET_CATS = {"batch_offline", "pool_fault"}
ACTION_CN = {
    "restart_miner": "重启矿工", "stop_miner": "停机保护(停止矿工)", "reboot": "重启矿机", "set_power": "降低功耗",
    "set_fan": "提高风扇", "lock_clocks": "降低核心频率", "restore_oc": "恢复稳定超频", "thermal_throttle": "安全降载",
    "mask_gpu": "屏蔽故障显卡", "net_repair": "修复网络/Hive 代理", "notify_human": "通知人工",
}


class Engine:
    def __init__(self, cfg: Config, db: Optional[DB] = None, hive=None, f2pool: Optional[F2PoolClient] = None, ssh=None,
                 notifier: Optional[Notifier] = None, codex_runner=None, clock=time.time, sync_deep: bool = False):
        self.cfg = cfg
        self.clock = clock
        self.db = db or DB(cfg.db_path)
        self.hive, self.f2pool, self.ssh = hive, f2pool, ssh
        self.base = Baselines(self.db)
        self.guard = SafetyGuard(cfg, self.db, clock)
        self.an = Analyzer(cfg, self.db, self.base)
        self.exe = Executor(cfg, self.db, hive, ssh, clock)
        self.notifier = notifier or Notifier(cfg, self.db, clock)
        self.codex = Codex(cfg, self._codex_result, runner=codex_runner, clock=clock)
        self.rigs: Dict[str, RigState] = {}
        self.deep: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self.deep_inflight: Set[str] = set()
        self.pool: Dict[str, Dict[str, Any]] = {}
        self.pool_ok_ts = 0.0
        self.started = clock()
        self.last_patrol = 0.0
        self.last_patrol_ok = 0.0
        self.hive_fail = 0
        self.blocked_note: Set[str] = set()
        self.sync_deep = sync_deep
        self.pool_exec = None if sync_deep else ThreadPoolExecutor(max(1, cfg.int("ssh", "parallel")), thread_name_prefix="ssh")
        if self.db.kv_get("ai_enabled") is None:
            self.db.kv_set("ai_enabled", cfg.bool("ops", "ai_enabled"))
        if self.db.kv_get("mode") is None:
            self.set_mode(cfg.get("ops", "initial_mode") if cfg.get("ops", "initial_mode") in MODES else "observe", "初始化")
        if self.db.kv_get("estop") is None:
            self.db.kv_set("estop", False)

    # ================================================================== patrol
    def patrol(self) -> bool:
        now = self.clock()
        self.last_patrol = now
        try:
            farm_ids = [int(x) for x in self.cfg.list("hiveos", "farm_ids")]
            rigs = self.hive.fetch_fleet(farm_ids or None, now)
        except Exception as e:  # noqa: BLE001
            self.hive_fail += 1
            log.warning("HiveOS patrol failed (%d): %s", self.hive_fail, e)
            self.db.event("warn", f"HiveOS 巡查失败: {e}")
            if self.hive_fail == 5:
                self.notifier.notify("critical", "HiveOS API 连续 5 次巡查失败",
                                     f"最近错误：{e}\n自动修复已暂停（无数据不动作），恢复后自动继续。")
            return False
        if self.hive_fail >= 5:
            self.notifier.notify("info", "HiveOS API 已恢复", f"中断 {self.hive_fail} 次巡查后恢复")
        self.hive_fail = 0
        self._register(rigs, now)
        for r in rigs:
            d = self.deep.get(r.key)
            if d and now - d[0] < 1800:
                r.deep = d[1]
            pw = self.pool.get(r.name.lower())
            if pw and now - self.pool_ok_ts < 3 * self.cfg.float("f2pool", "interval"):
                ls = pw.get("last_share") or 0
                r.pool_hash = pw["hash"]
                r.pool_last_share = ls if now - 30 * 86400 < ls <= now + 600 else None
        self.rigs = {r.key: r for r in rigs}
        self._store_samples(rigs, now)
        self.an.hold = set((self.db.kv_get("thermal_hold", {}) or {}).keys())
        findings = self.an.analyze(rigs, now, self.guard.managed)
        self._sync_incidents(findings, now)
        self._fleet_flags(now)
        self._verify_due(now)
        self._plan(now)
        self._validation(now)
        self._promote(now)
        self._learn(rigs, now)
        self._health(rigs, now)
        self._schedule_deep(rigs, now)
        self.last_patrol_ok = now
        self.db.kv_set("last_patrol_ok", now)
        self.db.kv_set("patrols_in_mode", int(self.db.kv_get("patrols_in_mode", 0)) + 1)
        return True

    def pool_patrol(self) -> bool:
        if not self.f2pool:
            return False
        ok = False
        for acct in self.cfg.list("f2pool", "accounts"):
            try:
                for w in self.f2pool.workers(acct):
                    self.pool[worker_key(w["name"])] = w
                ok = True
            except Exception as e:  # noqa: BLE001
                log.warning("F2Pool patrol failed for %s: %s", acct, e)
                self.db.event("warn", f"鱼池巡查失败 {acct}: {e}")
        if ok:
            self.pool_ok_ts = self.clock()
            self.db.kv_set("last_pool_ok", self.pool_ok_ts)
        return ok

    # ================================================================== bookkeeping
    def _register(self, rigs: List[RigState], now: float) -> None:
        known = {r["key"]: r for r in self.db.q("SELECT key, name FROM rigs")}
        for r in rigs:
            if r.key not in known:
                self.db.x("INSERT INTO rigs(key, farm_id, worker_id, name, first_seen, last_seen, last_online, miner) VALUES(?,?,?,?,?,?,?,?)",
                          (r.key, r.farm_id, r.worker_id, r.name, now, now, now if r.online else None, r.miner))
                models = ", ".join(sorted({short_model(g.model) for g in r.gpus})) or "-"
                self.db.event("info", f"发现矿机 {r.name}（{len(r.gpus)} 卡: {models}）")
                if known:
                    self.notifier.notify("info", f"新矿机已纳入管理: {r.name}", f"{len(r.gpus)} 张显卡: {models}")
            else:
                self.db.x("UPDATE rigs SET name=?, last_seen=?, miner=COALESCE(NULLIF(?, ''), miner)" + (", last_online=?" if r.online else "") + " WHERE key=?",
                          (r.name, now, r.miner, now, r.key) if r.online else (r.name, now, r.miner, r.key))
            masked = {x["idx"] for x in self.db.q("SELECT idx FROM gpus WHERE rig_key=? AND masked=1", (r.key,))}
            for g in r.gpus:
                g.masked = g.idx in masked
                if g.present:
                    self.db.x("INSERT INTO gpus(rig_key, idx, bus, model, first_seen, last_seen) VALUES(?,?,?,?,?,?) "
                              "ON CONFLICT(rig_key, idx) DO UPDATE SET bus=excluded.bus, model=excluded.model, last_seen=excluded.last_seen",
                              (r.key, g.idx, g.bus, g.model, now, now))

    def _store_samples(self, rigs: List[RigState], now: float) -> None:
        rows = []
        for r in rigs:
            rows.append((now, r.key, -1, r.total_hash if r.online else 0, None, None, None, r.power, r.accepted, r.rejected))
            for g in r.gpus:
                rows.append((now, r.key, g.idx, g.hash, g.temp, g.memtemp, g.fan, g.power, None, None))
        self.db.many("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?,?)", rows)

    def _metric(self, rig: Optional[RigState], gpu_idx: int) -> Dict[str, Optional[float]]:
        if rig is None:
            return {"hash": None, "temp": None, "power": None}
        if gpu_idx >= 0:
            g = rig.gpu(gpu_idx)
            if g is None:
                return {"hash": 0.0, "temp": None, "power": None}
            return {"hash": g.hash, "temp": g.temp, "power": g.power}
        temps = [g.temp for g in rig.gpus if g.temp is not None]
        return {"hash": rig.total_hash if rig.online else 0.0, "temp": max(temps) if temps else None,
                "power": rig.power if rig.power is not None else sum(g.power or 0 for g in rig.gpus) or None}

    # ================================================================== incidents
    def open_incidents(self) -> List[Dict[str, Any]]:
        return self.db.q(f"SELECT * FROM incidents WHERE status IN ({','.join('?' * len(OPEN_STATES))}) ORDER BY id",
                         OPEN_STATES)

    def _sig(self, f: Finding) -> str:
        rig = self.rigs.get(f.rig_key)
        model = "fleet"
        if rig:
            g = rig.gpu(f.gpu_idx) if f.gpu_idx >= 0 else None
            model = short_model(g.model if g else (f.evidence.get("model") or (rig.gpus[0].model if rig.gpus else "")))
        return f"{f.category}|{model}"

    def _sync_incidents(self, findings: List[Finding], now: float) -> None:
        cur = {f"{i['rig_key']}|{i['gpu_idx']}|{i['category']}": i for i in self.open_incidents()}
        seen = set()
        for f in findings:
            seen.add(f.ident)
            inc = cur.get(f.ident)
            if inc:
                self.db.x("UPDATE incidents SET updated=?, absent=0, summary=?, evidence=?, severity=? WHERE id=?",
                          (now, f.summary, json.dumps(f.evidence, ensure_ascii=False, default=str), f.severity, inc["id"]))
                continue
            m = self._metric(self.rigs.get(f.rig_key), f.gpu_idx)
            iid = self.db.x("INSERT INTO incidents(rig_key, gpu_idx, category, signature, severity, status, opened, updated, summary, evidence, hash_before) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (f.rig_key, f.gpu_idx, f.category, self._sig(f), f.severity, "open", now, now, f.summary,
                             json.dumps(f.evidence, ensure_ascii=False, default=str), m["hash"])).lastrowid
            self.db.event("warn" if f.severity != "critical" else "critical", f"新故障 #{iid}: {f.summary}")
            log.info("incident #%s %s", iid, f.summary)
        for ident, inc in cur.items():
            if ident in seen or ident in self.an.candidates:
                continue
            pending = self.db.q1("SELECT id FROM actions WHERE incident_id=? AND result='ok' AND verified IS NULL AND verify_at IS NOT NULL",
                                 (inc["id"],))
            if pending:
                continue
            absent = inc["absent"] + 1
            if absent >= 3 or inc["category"] in FLEET_CATS:
                acted = self.db.q1("SELECT COUNT(*) c FROM actions WHERE incident_id=? AND result='ok' AND action!='notify_human'", (inc["id"],))["c"]
                res = "自动修复后恢复" if acted else "自行恢复（未执行操作）"
                if inc["category"] == "overheat" and (inc["rig_key"] + "|" + str(inc["gpu_idx"]) + "|overheat_crit") in seen:
                    res = "升级为严重过热"
                self._resolve(inc, now, res)
            else:
                self.db.x("UPDATE incidents SET absent=? WHERE id=?", (absent, inc["id"]))

    def _resolve(self, inc: Dict[str, Any], now: float, resolution: str) -> None:
        m = self._metric(self.rigs.get(inc["rig_key"]), inc["gpu_idx"])
        self.db.x("UPDATE incidents SET status='resolved', closed=?, updated=?, resolution=?, hash_after=? WHERE id=?",
                  (now, now, resolution, m["hash"], inc["id"]))
        self.db.event("info", f"故障 #{inc['id']} 已解决：{resolution} - {inc['summary']}")
        if inc["status"] == "escalated" or inc["category"] in FLEET_CATS:
            self.notifier.notify("info", f"故障已恢复: {CATEGORY_CN.get(inc['category'], inc['category'])}",
                                 f"#{inc['id']} {inc['summary']}\n结果：{resolution}", immediate=True)

    def _fleet_flags(self, now: float) -> None:
        cats = {i["category"] for i in self.open_incidents()}
        batch, poolf = "batch_offline" in cats, "pool_fault" in cats
        self.db.kv_set("batch_fault_active", batch)
        self.db.kv_set("pool_fault_active", poolf)
        for inc in self.open_incidents():
            c = inc["category"]
            should = (batch and c in NETWORKISH) or (poolf and c in ("share_stall", "network_fault"))
            if should and inc["status"] in ("open", "observed"):
                self.db.x("UPDATE incidents SET status='suppressed', updated=? WHERE id=?", (now, inc["id"]))
            elif not should and inc["status"] == "suppressed":
                self.db.x("UPDATE incidents SET status='open', next_at=0, updated=? WHERE id=?", (now, inc["id"]))

    def _escalate(self, inc: Dict[str, Any], now: float, reason: str, keep_open_until: Optional[float] = None) -> None:
        rep = self.cfg.float("notify", "repeat_critical_min") * 60
        rig = self.rigs.get(inc["rig_key"])
        tried = [ACTION_CN.get(a["action"], a["action"]) + ("✓" if a["verified"] == 1 else "✗" if a["verified"] == 0 else "")
                 for a in self.db.q("SELECT action, verified FROM actions WHERE incident_id=? AND result='ok' ORDER BY id", (inc["id"],))]
        diag = ""
        if inc.get("diagnosis"):
            try:
                diag = "\nCodex 分析：" + json.loads(inc["diagnosis"]).get("diagnosis", "")
            except ValueError:
                pass
        hw = inc["category"] in HARDWARE or inc["category"] in ("gpu_lost",)
        body = (f"矿机：{rig.name if rig else inc['rig_key']}" + (f"  GPU{inc['gpu_idx']}" if inc["gpu_idx"] >= 0 else "") +
                f"\n故障：{CATEGORY_CN.get(inc['category'], inc['category'])}（{FAULT_CLASS.get(inc['category'], '')}）"
                f"\n详情：{inc['summary']}\n已尝试：{'、'.join(tried) or '无'}\n原因：{reason}" + diag +
                ("\n判断：疑似硬件故障，需要现场处理。" if hw else ""))
        if now - (inc.get("notified") or 0) >= rep:
            self.notifier.notify("critical", f"需要人工处理: {CATEGORY_CN.get(inc['category'], inc['category'])}", body)
            self.db.x("UPDATE incidents SET notified=? WHERE id=?", (now, inc["id"]))
        status = "escalated" if keep_open_until is None else "open"
        self.db.x("UPDATE incidents SET status=?, updated=?, next_at=? WHERE id=?",
                  (status, now, keep_open_until or 0, inc["id"]))

    # ================================================================== planning
    def _params(self, action: str, rig: RigState, gpu_idx: int, inc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        g = rig.gpu(gpu_idx) if gpu_idx >= 0 else None
        if action in ("set_fan", "set_power", "lock_clocks", "thermal_throttle") and g is None:
            return None
        prof = profile_for(g.model) if g else None
        smi = {}
        if g is not None:
            for s in (rig.deep or {}).get("smi", []):
                if g.bus is not None and s.get("bus") == g.bus:
                    smi = s
        if action == "set_fan":
            fan = g.fan if g.fan is not None else smi.get("fan") or 60
            return None if fan >= prof.fan_max - 1 else {"percent": min(prof.fan_max, fan + 20)}
        if action == "set_power":
            pl = smi.get("pl") or ((g.power or 0) * 1.05) or prof.pl_max
            pl = min(pl, prof.pl_max)
            return None if pl <= prof.pl_min + 1 else {"watts": max(prof.pl_min, int(pl * 0.9))}
        if action == "lock_clocks":
            clk = smi.get("clock") or prof.core_max
            return None if clk - 100 < prof.core_min else {"max_mhz": int(clk - 100)}
        if action == "mask_gpu":
            if gpu_idx < 0:
                return None
            known = self.db.q("SELECT idx, masked FROM gpus WHERE rig_key=?", (rig.key,))
            total = max(len(known), len(rig.gpus))
            masked = sum(1 for k in known if k["masked"])
            healthy = [x for x in rig.gpus if not x.masked and x.idx != gpu_idx and x.hash > 0]
            if not healthy or masked + 1 > max(1, total // 2):
                return None      # never mask the last card or more than half a rig: that is a rig problem
            return {"reason": inc["summary"]}
        return {}

    def _kb_useless(self, sig: str, action: str) -> bool:
        r = self.db.q1("SELECT attempts, successes FROM knowledge WHERE signature=? AND action=?", (sig, action))
        return bool(r and r["attempts"] >= 5 and r["successes"] / float(r["attempts"]) < 0.1)

    def _record_action(self, inc: Optional[Dict[str, Any]], rig: RigState, gpu_idx: int, action: str, params: Dict[str, Any],
                       result: str, msg: str, now: float, backup: Optional[int] = None, validation: bool = False) -> int:
        m = self._metric(rig, gpu_idx)
        delay = self.cfg.float("ops", "verify_delay_reboot") if action in ("reboot", "mask_gpu") else self.cfg.float("ops", "verify_delay")
        return self.db.x("INSERT INTO actions(incident_id, rig_key, gpu_idx, action, params, ts, result, message, verify_at, "
                         "hash_before, temp_before, power_before, accepted_before, backup_id, disruptive, signature, validation) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (inc["id"] if inc else None, rig.key, gpu_idx, action, json.dumps(params, ensure_ascii=False), now, result,
                          msg[:500], now + delay if result == "ok" and action != "notify_human" else None, m["hash"], m["temp"], m["power"],
                          rig.accepted, backup, 1 if ACTIONS[action]["disruptive"] else 0,
                          inc["signature"] if inc else "validation", 1 if validation else 0)).lastrowid

    def _plan(self, now: float) -> None:
        fleet_size = max(1, len(self.rigs))
        for i in self.open_incidents():
            if i["status"] == "analyzing" and (i["next_at"] or 0) <= now:
                self.db.x("UPDATE incidents SET status='open', diagnosis=? WHERE id=?",
                          (json.dumps({"diagnosis": "Codex 分析超时", "action": "notify_human"}, ensure_ascii=False), i["id"]))
        incs = [i for i in self.open_incidents() if i["status"] in ("open", "observed") and (i["next_at"] or 0) <= now]
        incs.sort(key=lambda i: (0 if i["severity"] == "critical" else 1, i["id"]))
        for inc in incs:
            cat = inc["category"]
            ladder = PLAYBOOK.get(cat, ["notify_human"])
            step = inc["step"]
            diag = json.loads(inc["diagnosis"]) if inc.get("diagnosis") else {}
            while step < len(ladder) - 1 and self._kb_useless(inc["signature"], ladder[step]):
                step += 1
            if step >= len(ladder):
                step = len(ladder) - 1
            action = ladder[step]
            gpu_idx = inc["gpu_idx"]
            if action == "notify_human" and diag.get("pending_action"):
                action, gpu_idx = diag["pending_action"], int(diag.get("gpu_idx", gpu_idx))
                if gpu_idx < 0 <= inc["gpu_idx"]:
                    gpu_idx = inc["gpu_idx"]
                diag["pending_action"] = None
                self.db.x("UPDATE incidents SET diagnosis=?, source='codex' WHERE id=?", (json.dumps(diag, ensure_ascii=False), inc["id"]))
            if action == "notify_human":
                if (cat not in HARDWARE and cat not in FLEET_CATS and not diag and inc["status"] != "observed"
                        and self.codex.available() and self.guard.ai_enabled and not self.guard.estop):
                    # mark first: the answer may arrive (on the Codex thread) before submit() returns
                    self.db.x("UPDATE incidents SET status='analyzing', next_at=?, updated=? WHERE id=?",
                              (now + self.cfg.float("codex", "timeout") + 120, now, inc["id"]))
                    if self.codex.submit(inc["id"], self._codex_context(inc)):
                        continue
                    self.db.x("UPDATE incidents SET status=? WHERE id=? AND status='analyzing'", (inc["status"], inc["id"]))
                if inc["status"] == "observed":
                    continue
                self._record_action(inc, self.rigs.get(inc["rig_key"]) or _ghost(inc["rig_key"]), inc["gpu_idx"], "notify_human", {}, "ok",
                                    "已通知人工", now)
                self._escalate(inc, now, "自动修复步骤已用尽" if step else "无法远程处理的故障")
                continue
            rig = self.rigs.get(inc["rig_key"])
            if rig is None:
                continue
            params = self._params(action, rig, gpu_idx, inc)
            if params is None:
                self.db.x("UPDATE incidents SET step=?, updated=? WHERE id=?", (step + 1, now, inc["id"]))
                continue
            if cat in ("share_stall", "network_fault") and ACTIONS[action]["disruptive"]:
                similar = [i for i in self.open_incidents() if i["category"] in ("share_stall", "network_fault")]
                cand = sum(1 for c in self.an.candidates if c.endswith("|share_stall") or c.endswith("|network_fault"))
                if max(len(similar), cand) >= 2:
                    # several rigs cannot submit at once: probably the pool or the site uplink. Never restart them in bulk.
                    self.db.x("UPDATE incidents SET next_at=?, updated=? WHERE id=?", (now + 300, now, inc["id"]))
                    continue
            thermal = cat in THERMAL_CATS
            dec = self.guard.check(action, rig.key, rig.name, fleet_size, thermal_emergency=thermal)
            if dec.dryrun:
                if inc["status"] != "observed" or step != inc["step"]:
                    self._record_action(inc, rig, gpu_idx, action, params, "dryrun", dec.reason, now)
                    if inc["severity"] == "critical" and inc["status"] != "observed":
                        self.notifier.notify("critical", f"严重故障（{dec.reason}）: {CATEGORY_CN.get(cat, cat)}",
                                             f"{inc['summary']}\n计划动作：{ACTION_CN.get(action, action)}（未执行）")
                self.db.x("UPDATE incidents SET status='observed', step=?, next_at=?, updated=? WHERE id=?",
                          (step, now + 1800, now, inc["id"]))
                continue
            if not dec.allowed:
                note = f"{inc['id']}|{action}|{dec.reason}"
                if note not in self.blocked_note:
                    self.blocked_note.add(note)
                    self._record_action(inc, rig, gpu_idx, action, params, "blocked", dec.reason, now)
                if dec.exhausted:
                    win = self.cfg.float("ops", "restart_window_min") * 60
                    self._escalate(inc, now, dec.reason, keep_open_until=now + win / 2)
                elif inc["severity"] == "critical" and not dec.defer:
                    self._escalate(inc, now, f"严重故障但无法自动处理：{dec.reason}", keep_open_until=now + 300)
                else:
                    self.db.x("UPDATE incidents SET next_at=?, updated=? WHERE id=?", (now + (60 if dec.defer else 300), now, inc["id"]))
                continue
            ok, msg, backup = self.exe.execute(action, rig, gpu_idx, params)
            aid = self._record_action(inc, rig, gpu_idx, action, params, "ok" if ok else "fail", msg, now, backup)
            self.db.event("info" if ok else "warn", f"#{inc['id']} {rig.name} {ACTION_CN.get(action, action)} -> {'成功' if ok else '失败'}: {msg[:120]}")
            log.info("incident #%s action %s on %s gpu%s: %s %s", inc["id"], action, rig.name, gpu_idx, ok, msg[:120])
            if ok:
                self.db.x("UPDATE incidents SET status='acting', step=?, updated=? WHERE id=?", (step, now, inc["id"]))
                if cat == "overheat_crit" and action == "stop_miner":
                    hold = self.db.kv_get("thermal_hold", {}) or {}
                    hold[rig.key] = now
                    self.db.kv_set("thermal_hold", hold)
                    self._escalate(inc, now, "已执行停机保护（矿工已停止，系统不会自动重新启动），请检查散热后在面板解除停机保护",
                                   keep_open_until=None)
            else:
                if backup:
                    self.exe.rollback(backup, rig)
                self._kb(inc["signature"], action, False, now)
                self.db.x("UPDATE incidents SET status='open', step=?, next_at=?, updated=? WHERE id=?", (step + 1, now + 60, now, inc["id"]))
            _ = aid

    # ================================================================== verification
    def _kb(self, sig: str, action: str, ok: bool, now: float) -> None:
        self.db.x("INSERT INTO knowledge(signature, action, attempts, successes, last_used) VALUES(?,?,1,?,?) "
                  "ON CONFLICT(signature, action) DO UPDATE SET attempts=attempts+1, successes=successes+excluded.successes, last_used=excluded.last_used",
                  (sig, action, 1 if ok else 0, now))

    def _evaluate(self, a: Dict[str, Any], inc: Optional[Dict[str, Any]], rig: RigState, now: float) -> Tuple[bool, str]:
        gi = a["gpu_idx"]
        m = self._metric(rig, gi)
        cur = m["hash"] or 0.0
        if rig.accepted is not None:
            shares_ok = rig.accepted > 0 and (a["accepted_before"] is None or rig.accepted != a["accepted_before"])
        elif rig.pool_last_share is not None:
            shares_ok = rig.pool_last_share >= a["ts"]
        else:
            shares_ok = True
        if not rig.online:
            return False, "矿机仍离线"
        if inc is None:   # canary validation
            ok = cur >= 0.85 * (a["hash_before"] or 0) and shares_ok
            return ok, f"算力 {cur:.4g}（操作前 {a['hash_before']:.4g}），份额{'正常' if shares_ok else '未恢复'}"
        ident = f"{inc['rig_key']}|{inc['gpu_idx']}|{inc['category']}"
        still = ident in self.an.candidates
        if inc["category"] in THERMAL_CATS:
            ok = not still
            return ok, f"温度 {m['temp']}°C，{'已降温' if ok else '仍过热'}，算力 {cur:.4g}"
        if a["action"] == "mask_gpu":
            ok = rig.total_hash > 0 and shares_ok
            return ok, f"已屏蔽 GPU{gi}，其余显卡算力 {rig.total_hash:.4g}，份额{'正常' if shares_ok else '未恢复'}"
        ref = None
        if gi >= 0 and rig.gpu(gi):
            ref = self.an.ref_hash(rig, rig.gpu(gi))
        elif gi < 0:
            ref = self.base.get(rig.key, -1, "hash")
        hash_ok = cur > 0 and (ref is None or cur >= 0.9 * ref)
        ok = (not still) and hash_ok and shares_ok
        return ok, (f"算力 {cur:.4g}" + (f"（基准 {ref:.4g}）" if ref else "") + f"，故障{'仍存在' if still else '已消失'}，"
                    f"份额{'正常提交' if shares_ok else '未恢复'}")

    def _verify_due(self, now: float) -> None:
        for a in self.db.q("SELECT * FROM actions WHERE result='ok' AND verified IS NULL AND verify_at IS NOT NULL AND verify_at<=?", (now,)):
            rig = self.rigs.get(a["rig_key"])
            if rig is None:
                continue
            inc = self.db.q1("SELECT * FROM incidents WHERE id=?", (a["incident_id"],)) if a["incident_id"] else None
            ok, detail = self._evaluate(a, inc, rig, now)
            m = self._metric(rig, a["gpu_idx"])
            self.db.x("UPDATE actions SET verified=?, verify_detail=?, hash_after=?, temp_after=?, power_after=? WHERE id=?",
                      (1 if ok else 0, detail, m["hash"], m["temp"], m["power"], a["id"]))
            self.db.event("info" if ok else "warn", f"验证 {rig.name} {ACTION_CN.get(a['action'], a['action'])}: {'成功' if ok else '未达标'} - {detail}")
            if a["validation"]:
                v = self.db.kv_get("validated", {}) or {}
                v[a["rig_key"]] = {"ok": ok, "ts": now, "detail": detail}
                self.db.kv_set("validated", v)
                continue
            if inc is None:
                continue
            self._kb(inc["signature"], a["action"], ok, now)
            if ok:
                self._resolve(inc, now, f"{ACTION_CN.get(a['action'], a['action'])}后恢复")
                continue
            if (a["action"] in TUNING and a["action"] != "mask_gpu" and inc["category"] not in THERMAL_CATS and a["backup_id"]
                    and (m["hash"] or 0) < 0.95 * (a["hash_before"] or 0)):
                rok, rmsg = self.exe.rollback(a["backup_id"], rig)
                self.db.event("warn", f"{rig.name} {ACTION_CN.get(a['action'])} 后算力下降，已回滚: {'成功' if rok else '失败 ' + rmsg}")
                self.db.x("UPDATE actions SET verify_detail=? WHERE id=?", (detail + f"；已自动回滚（{'成功' if rok else '失败'}）", a["id"]))
            if inc["status"] in ("acting", "open"):
                self.db.x("UPDATE incidents SET status='open', step=step+1, next_at=0, updated=? WHERE id=?", (now, inc["id"]))

    # ================================================================== codex
    def _codex_context(self, inc: Dict[str, Any]) -> Dict[str, Any]:
        rig = self.rigs.get(inc["rig_key"])
        acts = self.db.q("SELECT action, result, message, verified, verify_detail FROM actions WHERE incident_id=? ORDER BY id", (inc["id"],))
        hist = self.db.q("SELECT category, resolution FROM incidents WHERE rig_key=? AND id!=? ORDER BY id DESC LIMIT 10", (inc["rig_key"], inc["id"]))
        kb = self.db.q("SELECT action, attempts, successes FROM knowledge WHERE signature=?", (inc["signature"],))
        ctx: Dict[str, Any] = {"incident": {k: inc[k] for k in ("category", "summary", "gpu_idx", "signature")},
                               "evidence": json.loads(inc["evidence"] or "{}"), "actions_tried": acts, "rig_history": hist, "knowledge": kb}
        if rig:
            ctx["rig"] = {"name": rig.name, "online": rig.online, "miner": rig.miner, "total_hash": rig.total_hash,
                          "gpus": [{"idx": g.idx, "model": g.model, "hash": g.hash, "temp": g.temp, "memtemp": g.memtemp,
                                    "fan": g.fan, "power": g.power, "masked": g.masked} for g in rig.gpus],
                          "xid": (rig.deep or {}).get("xid", [])[-5:], "log_tail": (rig.deep or {}).get("log_tail", [])[-10:],
                          "net_up": (rig.deep or {}).get("net_up")}
        return ctx

    def _codex_result(self, iid: int, res: Dict[str, Any]) -> None:
        inc = self.db.q1("SELECT * FROM incidents WHERE id=?", (iid,))
        if not inc:
            return
        tried = {a["action"] for a in self.db.q("SELECT action FROM actions WHERE incident_id=? AND result='ok'", (iid,))}
        if res.get("error"):
            res = {"diagnosis": f"Codex 不可用（{res['error'][:120]}），已转人工", "action": "notify_human"}
        act = res.get("action", "notify_human")
        restart_like = act in ("restart_miner", "reboot") and act in tried
        if act != "notify_human" and act not in tried and not restart_like and not res.get("hardware_suspected"):
            res["pending_action"] = act
        res["source"] = "codex"
        self.db.x("UPDATE incidents SET diagnosis=?, status=CASE WHEN status='analyzing' THEN 'open' ELSE status END, next_at=0 WHERE id=?",
                  (json.dumps(res, ensure_ascii=False), iid))
        self.db.event("info", f"Codex 分析 #{iid}: {res.get('diagnosis', '')} -> {act}")

    # ================================================================== rollout
    def set_mode(self, mode: str, why: str = "") -> None:
        if mode not in MODES:
            raise ValueError(mode)
        self.db.kv_set("mode", mode)
        self.db.kv_set("mode_since", self.clock())
        self.db.kv_set("patrols_in_mode", 0)
        self.db.x("UPDATE incidents SET next_at=0 WHERE status='observed'")
        self.db.event("info", f"运行阶段切换为 {mode} {why}")

    def pick_canaries(self) -> List[str]:
        names = self.cfg.list("ops", "canary_rigs")
        if names:
            return [r.key for r in self.rigs.values() if r.name in names or r.key in names]
        busy = {i["rig_key"] for i in self.open_incidents()}
        cands = [r for r in self.rigs.values() if r.online and r.key not in busy and self.guard.managed(r.name)
                 and self.base.n(r.key, -1, "hash") >= MIN_N and r.total_hash > 0]
        cands.sort(key=lambda r: (len(r.gpus), r.name))
        return [r.key for r in cands[: self.cfg.int("ops", "canary_count")]]

    def _validation(self, now: float) -> None:
        if self.guard.mode != "canary" or not self.cfg.bool("ops", "canary_validation"):
            return
        if self.db.q1("SELECT id FROM actions WHERE validation=1 AND result='ok' AND verified IS NULL"):
            return
        done = self.db.kv_get("validated", {}) or {}
        busy = {i["rig_key"] for i in self.open_incidents()}
        for key in self.guard.canary_rigs():
            rig = self.rigs.get(key)
            if key in done or rig is None or not rig.online or key in busy or rig.total_hash <= 0:
                continue
            dec = self.guard.check("restart_miner", key, rig.name, len(self.rigs))
            if not dec.allowed or dec.dryrun:
                return
            ok, msg, _ = self.exe.execute("restart_miner", rig, -1, {})
            self._record_action(None, rig, -1, "restart_miner", {"purpose": "canary validation"}, "ok" if ok else "fail", msg, now, validation=True)
            self.db.event("info", f"灰度验证：{rig.name} 重启矿工 -> {'已执行' if ok else '失败 ' + msg}")
            if not ok:
                done[key] = {"ok": False, "ts": now, "detail": msg}
                self.db.kv_set("validated", done)
            return

    def _harmful_since(self, since: float) -> int:
        r = self.db.q1("SELECT COUNT(*) c FROM actions WHERE ts>=? AND verified=0 AND action NOT IN ('notify_human','stop_miner','thermal_throttle','set_power','set_fan') "
                       "AND hash_before>0 AND COALESCE(hash_after,0) < 0.8*hash_before", (since,))
        return int(r["c"]) if r else 0

    def _promote(self, now: float) -> None:
        if not self.cfg.bool("ops", "auto_promote"):
            return
        mode = self.guard.mode
        since = float(self.db.kv_get("mode_since", now) or now)
        age = now - since
        patrols = int(self.db.kv_get("patrols_in_mode", 0))
        nxt = None
        if mode == "observe":
            if age >= self.cfg.float("ops", "observe_hours") * 3600 and patrols >= 10:
                can = self.db.kv_get("canary_rigs") or self.pick_canaries()
                if not can:
                    return
                self.db.kv_set("canary_rigs", can)
                nxt = "canary"
        elif mode in ("canary", "stage25", "stage50"):
            if age < self.cfg.float("ops", "stage_hours") * 3600:
                return
            if mode == "canary" and not self.guard.canary_rigs():
                can = self.pick_canaries()
                if not can:
                    return
                self.db.kv_set("canary_rigs", can)
                self.db.kv_set("mode_since", now)
                return
            if mode == "canary" and self.cfg.bool("ops", "canary_validation"):
                done = self.db.kv_get("validated", {}) or {}
                can = self.guard.canary_rigs()
                if any(k not in done for k in can if k in self.rigs and self.rigs[k].online):
                    return
                bad = [k for k in can if k in done and not done[k]["ok"]]
                if bad:
                    if not self.db.kv_get("hold_notified_" + mode):
                        self.db.kv_set("hold_notified_" + mode, True)
                        self.notifier.notify("critical", "灰度验证未通过，暂停扩大范围",
                                             "\n".join(f"{self.rigs[k].name if k in self.rigs else k}: {done[k]['detail']}" for k in bad))
                    return
            if self._harmful_since(since):
                if not self.db.kv_get("hold_notified_" + mode):
                    self.db.kv_set("hold_notified_" + mode, True)
                    self.notifier.notify("critical", f"阶段 {mode} 出现修复后算力下降的情况，暂停扩大范围", "请在面板查看自动修复记录")
                return
            nxt = MODES[MODES.index(mode) + 1]
        if nxt:
            self.set_mode(nxt, "（自动晋级）")
            names = [self.rigs[k].name for k in self.guard.canary_rigs() if k in self.rigs]
            self.notifier.notify("info", f"自动运维范围扩大到 {nxt}", f"灰度矿机：{', '.join(names) or '-'}", immediate=True)

    # ================================================================== learning & health
    def _learn(self, rigs: List[RigState], now: float) -> None:
        busy: Dict[str, Set[int]] = {}
        for i in self.open_incidents():
            busy.setdefault(i["rig_key"], set()).add(i["gpu_idx"])
        recent_act = {a["rig_key"] for a in self.db.q("SELECT DISTINCT rig_key FROM actions WHERE ts>? AND result='ok'", (now - 900,))}
        last_stable = self.db.kv_get("stable_oc_ts", {}) or {}
        for r in rigs:
            if not r.online or r.key in recent_act or r.total_hash <= 0:
                continue
            b = busy.get(r.key, set())
            if -1 not in b and not b:
                self.base.update(r.key, -1, "hash", r.total_hash, now)
            for g in r.active_gpus:
                if g.idx in b or -1 in b or g.hash <= 0:
                    continue
                self.base.update(r.key, g.idx, "hash", g.hash, now)
                self.base.update(r.key, g.idx, "temp", g.temp, now)
                self.base.update(r.key, g.idx, "power", g.power, now)
            if not b and r.deep.get("smi") and now - last_stable.get(r.key, 0) > 3600:
                recent_inc = self.db.q1("SELECT COUNT(*) c FROM incidents WHERE rig_key=? AND opened>?", (r.key, now - 6 * 3600))["c"]
                if not recent_inc and self.base.n(r.key, -1, "hash") >= 60:
                    for s in r.deep["smi"]:
                        g = next((x for x in r.gpus if x.bus is not None and x.bus == s.get("bus")), None)
                        if g and s.get("pl"):
                            self.db.x("INSERT INTO stable_oc VALUES(?,?,?,?) ON CONFLICT(rig_key,gpu_idx) DO UPDATE SET data=excluded.data, ts=excluded.ts",
                                      (r.key, g.idx, json.dumps({"pl": s["pl"], "clock": s.get("clock")}), now))
                    last_stable[r.key] = now
        self.db.kv_set("stable_oc_ts", last_stable)

    def rig_health(self, r: RigState, incs: List[Dict[str, Any]]) -> float:
        if not r.online:
            return 5.0
        warn = self.cfg.float("ops", "temp_warn")
        scores = []
        for g in r.gpus:
            if g.masked:
                scores.append(0.0)
                continue
            ref = self.an.ref_hash(r, g)
            s = 100.0 * min(1.0, g.hash / ref) if ref else (100.0 if g.hash > 0 else 0.0)
            if g.temp is not None and g.temp > warn - 5:
                s -= (g.temp - (warn - 5)) * 3
            scores.append(max(0.0, s))
        score = sum(scores) / len(scores) if scores else (100.0 if r.total_hash > 0 else 0.0)
        for i in incs:
            score -= 15 if i["severity"] == "critical" else 5
        return round(max(0.0, min(100.0, score)), 1)

    def _health(self, rigs: List[RigState], now: float) -> None:
        by_rig: Dict[str, List[Dict[str, Any]]] = {}
        for i in self.open_incidents():
            by_rig.setdefault(i["rig_key"], []).append(i)
        for r in rigs:
            h = self.rig_health(r, by_rig.get(r.key, []))
            state = {"name": r.name, "online": r.online, "hash": r.total_hash, "ref": self.base.get(r.key, -1, "hash"),
                     "miner": r.miner, "power": r.power, "accepted": r.accepted, "rejected": r.rejected,
                     "in_scope": self.guard.in_scope(r.key, r.name), "managed": self.guard.managed(r.name),
                     "pool_hash": r.pool_hash, "ssh": bool(r.deep.get("reachable")),
                     "gpus": [{"idx": g.idx, "model": short_model(g.model), "hash": g.hash, "ref": self.an.ref_hash(r, g),
                               "temp": g.temp, "memtemp": g.memtemp, "fan": g.fan, "power": g.power, "masked": g.masked,
                               "present": g.present} for g in r.gpus]}
            self.db.x("UPDATE rigs SET health=?, state=? WHERE key=?", (h, json.dumps(state, ensure_ascii=False), r.key))

    # ================================================================== ssh deep checks
    def _schedule_deep(self, rigs: List[RigState], now: float) -> None:
        if not self.ssh or not self.ssh.enabled:
            return
        busy = {i["rig_key"] for i in self.open_incidents()}
        for r in rigs:
            if not self.guard.managed(r.name) or r.key in self.deep_inflight:
                continue
            last = self.deep.get(r.key, (0, {}))[0]
            interval = 120 if (r.key in busy or not r.online) else self.cfg.float("ssh", "deep_check_interval")
            if now - last < interval:
                continue
            self.deep_inflight.add(r.key)
            if self.pool_exec is None:
                self._deep_job(r, now)
            else:
                self.pool_exec.submit(self._deep_job, r, now)

    def _deep_job(self, r: RigState, now: float) -> None:
        try:
            row = self.db.q1("SELECT ssh_host FROM rigs WHERE key=?", (r.key,))
            host = (row or {}).get("ssh_host") or self.ssh.host_for(r.name, r.lan_ip, r.remote_ip)
            if not host:
                self.deep[r.key] = (now, {"reachable": False, "error": "no host"})
                return
            d = self.ssh.deep_check(host)
            if not d.get("reachable") and row and row.get("ssh_host"):
                alt = self.ssh.host_for(r.name, r.lan_ip, r.remote_ip)
                if alt and alt != host:
                    d = self.ssh.deep_check(alt)
                    host = alt
            if d.get("reachable"):
                self.db.x("UPDATE rigs SET ssh_host=? WHERE key=?", (host, r.key))
            self.deep[r.key] = (now, d)
        except Exception as e:  # noqa: BLE001
            self.deep[r.key] = (now, {"reachable": False, "error": str(e)[:200]})
        finally:
            self.deep_inflight.discard(r.key)

    # ================================================================== control API
    def set_ai(self, on: bool, who: str = "web") -> None:
        self.db.kv_set("ai_enabled", bool(on))
        self.db.event("warn", f"AI 自动运维已{'开启' if on else '关闭'}（{who}）")

    def set_estop(self, on: bool, who: str = "web") -> None:
        self.db.kv_set("estop", bool(on))
        self.db.event("critical" if on else "info", f"紧急停止{'开启' if on else '解除'}（{who}）")
        if on:
            self.notifier.notify("critical", "自动运维已紧急停止", f"操作人：{who}。巡查继续，所有自动操作暂停。")

    def release_thermal_hold(self, rig_key: str, who: str = "web") -> bool:
        hold = self.db.kv_get("thermal_hold", {}) or {}
        if rig_key not in hold:
            return False
        del hold[rig_key]
        self.db.kv_set("thermal_hold", hold)
        rig = self.rigs.get(rig_key)
        if rig and self.hive:
            try:
                self.hive.command(rig.farm_id, rig.worker_id, "start_miner")
            except Exception as e:  # noqa: BLE001
                self.db.event("warn", f"解除停机保护后启动矿工失败: {e}")
        self.db.event("info", f"解除停机保护 {rig_key}（{who}）")
        return True

    def unmask_gpu(self, rig_key: str, idx: int) -> None:
        self.db.x("UPDATE gpus SET masked=0, masked_reason=NULL WHERE rig_key=? AND idx=?", (rig_key, idx))
        self.db.event("info", f"人工解除屏蔽 {rig_key} GPU{idx}（如为 prlminer，请同时清除矿机上的 /hive-config/minerops-exclude-gpus）")


def _ghost(key: str) -> RigState:
    fid, _, wid = key.partition(":")
    try:
        return RigState(key=key, farm_id=int(fid), worker_id=int(wid or 0), name=key)
    except ValueError:
        return RigState(key=key, farm_id=0, worker_id=0, name=key)
