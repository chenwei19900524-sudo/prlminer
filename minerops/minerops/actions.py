"""Executes authorized actions on rigs via the HiveOS command API or SSH, with automatic backup + rollback
for anything that changes GPU tuning or the GPU exclusion list."""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

from .config import Config
from .db import DB
from .gpuprofiles import clamp, profile_for
from .models import GpuState, RigState
from .safety import ACTIONS, UnsafeCommand

EXCLUDE_FILE = "/hive-config/minerops-exclude-gpus"
EXCLUDE_FILE_ALT = "/etc/minerops-exclude-gpus"
SNAPSHOT_CMD = "nvidia-smi --query-gpu=index,pci.bus_id,power.limit,clocks.sm --format=csv,noheader,nounits"


class Executor:
    def __init__(self, cfg: Config, db: DB, hive, ssh, clock=time.time):
        self.cfg, self.db, self.hive, self.ssh, self.clock = cfg, db, hive, ssh, clock

    # ----------------------------------------------------------------- helpers
    def host(self, rig: RigState) -> Optional[str]:
        r = self.db.q1("SELECT ssh_host FROM rigs WHERE key=?", (rig.key,))
        if r and r["ssh_host"]:
            return r["ssh_host"]
        return self.ssh.host_for(rig.name, rig.lan_ip, rig.remote_ip) if self.ssh and self.ssh.enabled else None

    def _ssh(self, rig: RigState, cmd: str, timeout: Optional[float] = None) -> Tuple[bool, str]:
        h = self.host(rig)
        if not h or not self.ssh or not self.ssh.enabled:
            return False, "无 SSH 通道"
        try:
            rc, out = self.ssh.run(h, cmd, timeout=timeout)
        except UnsafeCommand as e:
            return False, str(e)
        return rc == 0, out.strip()[-400:]

    def _hive(self, rig: RigState, action: str) -> Tuple[bool, str]:
        if not self.hive or not rig.online:
            return False, "HiveOS 不可用或矿机离线"
        try:
            self.hive.command(rig.farm_id, rig.worker_id, action)
            return True, f"HiveOS 命令 {action} 已下发"
        except Exception as e:  # noqa: BLE001
            return False, f"HiveOS 命令失败: {e}"

    @staticmethod
    def gpu_sel(rig: RigState, g: GpuState) -> str:
        """nvidia-smi -i selector: PCI bus id when known (stable across reboots), else index."""
        return g.pci_id or str(nvidia_index(rig, g))

    def snapshot(self, rig: RigState, reason: str, extra: Optional[Dict[str, Any]] = None) -> Optional[int]:
        ok, out = self._ssh(rig, SNAPSHOT_CMD)
        gpus = []
        if ok:
            for line in out.splitlines():
                p = [x.strip() for x in line.split(",")]
                if len(p) >= 4 and p[0].isdigit():
                    try:
                        gpus.append({"index": int(p[0]), "pci": p[1], "pl": float(p[2]), "clock": float(p[3])})
                    except ValueError:
                        pass
        data = {"gpus": gpus, "excluded": list((rig.deep or {}).get("excluded", [])), **(extra or {})}
        cur = self.db.x("INSERT INTO oc_backups(rig_key, ts, data, reason) VALUES(?,?,?,?)",
                        (rig.key, self.clock(), json.dumps(data), reason))
        return cur.lastrowid

    # ----------------------------------------------------------------- execute
    def execute(self, action: str, rig: RigState, gpu_idx: int, params: Dict[str, Any]) -> Tuple[bool, str, Optional[int]]:
        if action not in ACTIONS:
            return False, f"未授权动作 {action}", None
        g = rig.gpu(gpu_idx) if gpu_idx >= 0 else None
        prof = profile_for(g.model if g else (rig.gpus[0].model if rig.gpus else ""))
        backup = None

        if action == "notify_human":
            return True, "已通知人工", None
        if action in ("restart_miner", "stop_miner"):
            ok, msg = self._hive(rig, action)
            if not ok:
                ok, msg = self._ssh(rig, "miner restart" if action == "restart_miner" else "miner stop", timeout=60)
            return ok, msg, None
        if action == "reboot":
            ok, msg = self._hive(rig, "reboot")
            if not ok:
                ok, msg = self._ssh(rig, "(sleep 2; (command -v sreboot >/dev/null && sreboot) || systemctl reboot) >/dev/null 2>&1 &\necho reboot-scheduled", timeout=20)
            return ok, msg, None
        if action == "net_repair":
            cmd = ("(resolvectl flush-caches || systemd-resolve --flush-caches) >/dev/null 2>&1; "
                   "(command -v hello >/dev/null && timeout 40 hello >/dev/null 2>&1); "
                   "(command -v agent-screen >/dev/null && agent-screen restart >/dev/null 2>&1); echo net-repair-done")
            ok, msg = self._ssh(rig, cmd, timeout=90)
            return ok, msg, None

        if action == "mask_gpu" and g is None:
            # card has fallen off the bus: just record the exclusion so the miner stops waiting for it
            backup = self.snapshot(rig, action)
            excl = sorted(set((rig.deep or {}).get("excluded", [])) | {gpu_idx})
            lst = ",".join(str(i) for i in excl)
            ok, msg = self._ssh(rig, f"if [ -d /hive-config ]; then echo {lst} > {EXCLUDE_FILE}; else echo {lst} > {EXCLUDE_FILE_ALT}; fi; echo masked")
            if ok:
                self.db.x("UPDATE gpus SET masked=1, masked_reason=?, masked_at=? WHERE rig_key=? AND idx=?",
                          (params.get("reason", "掉卡"), self.clock(), rig.key, gpu_idx))
                self._hive(rig, "restart_miner") if rig.online else self._ssh(rig, "miner restart", timeout=60)
            return ok, msg, backup

        # ---- tuning actions: always backed up first
        if g is None and action not in ("restore_oc",):
            return False, f"GPU{gpu_idx} 不存在", None
        backup = self.snapshot(rig, action)
        sel = self.gpu_sel(rig, g) if g else None
        if action == "set_power":
            w = clamp(params["watts"], prof.pl_min, prof.pl_max)
            ok, msg = self._ssh(rig, f"nvidia-smi -i {sel} -pl {w}")
            return ok, msg or f"GPU{gpu_idx} 功耗上限 {w}W", backup
        if action == "set_fan":
            pct = clamp(params["percent"], prof.fan_min, prof.fan_max)
            ni = nvidia_index(rig, g)
            cmd = (f"if command -v nvtool >/dev/null; then nvtool -i {ni} --setfan {pct}; "
                   f"else DISPLAY=:0 nvidia-settings -a '[gpu:{ni}]/GPUFanControlState=1' -a '[fan:{ni}]/GPUTargetFanSpeed={pct}'; fi")
            ok, msg = self._ssh(rig, cmd)
            return ok, msg or f"GPU{gpu_idx} 风扇 {pct}%", backup
        if action == "lock_clocks":
            hi = clamp(params["max_mhz"], prof.core_min, prof.core_max)
            ok, msg = self._ssh(rig, f"nvidia-smi -i {sel} -lgc {prof.core_min},{hi}")
            return ok, msg or f"GPU{gpu_idx} 核心锁频 {prof.core_min}-{hi}MHz", backup
        if action == "thermal_throttle":
            ni = nvidia_index(rig, g)
            cmd = (f"nvidia-smi -i {sel} -pl {prof.pl_min}; "
                   f"(command -v nvtool >/dev/null && nvtool -i {ni} --setfan 100) || true")
            ok, msg = self._ssh(rig, cmd)
            return ok, msg or f"GPU{gpu_idx} 降载至 {prof.pl_min}W，风扇 100%", backup
        if action == "restore_oc":
            parts = []
            if g is not None:
                parts.append(f"nvidia-smi -i {sel} -rgc >/dev/null 2>&1")
            else:
                parts.append("nvidia-smi -rgc >/dev/null 2>&1")
            parts.append("(command -v nvidia-oc >/dev/null && nvidia-oc >/dev/null 2>&1) || true")
            stable = self.db.q("SELECT gpu_idx, data FROM stable_oc WHERE rig_key=?", (rig.key,))
            for s in stable:
                if g is not None and s["gpu_idx"] != g.idx:
                    continue
                sg = rig.gpu(s["gpu_idx"])
                d = json.loads(s["data"])
                if sg and d.get("pl"):
                    sp = profile_for(sg.model)
                    parts.append(f"nvidia-smi -i {self.gpu_sel(rig, sg)} -pl {clamp(d['pl'], sp.pl_min, sp.pl_max)}")
            parts.append("echo restored")
            ok, msg = self._ssh(rig, "; ".join(parts), timeout=90)
            return ok, msg, backup
        if action == "mask_gpu":
            excl = sorted(set((rig.deep or {}).get("excluded", [])) | {gpu_idx})
            lst = ",".join(str(i) for i in excl)
            cmd = (f"if [ -d /hive-config ]; then echo {lst} > {EXCLUDE_FILE}; else echo {lst} > {EXCLUDE_FILE_ALT}; fi; "
                   f"nvidia-smi -i {sel} -pl {prof.pl_min} >/dev/null 2>&1; "
                   f"nvidia-smi -i {sel} -lgc {prof.core_min},{prof.core_min} >/dev/null 2>&1; echo masked")
            ok, msg = self._ssh(rig, cmd)
            if ok:
                self.db.x("UPDATE gpus SET masked=1, masked_reason=?, masked_at=? WHERE rig_key=? AND idx=?",
                          (params.get("reason", "持续故障"), self.clock(), rig.key, gpu_idx))
                # miners that honour the exclusion list (prlminer) pick it up on restart
                self._hive(rig, "restart_miner") if rig.online else self._ssh(rig, "miner restart", timeout=60)
            return ok, msg, backup
        return False, f"未实现的动作 {action}", backup

    # ----------------------------------------------------------------- rollback
    def rollback(self, backup_id: int, rig: RigState) -> Tuple[bool, str]:
        b = self.db.q1("SELECT * FROM oc_backups WHERE id=?", (backup_id,))
        if not b:
            return False, "备份不存在"
        data = json.loads(b["data"])
        parts: List[str] = []
        for gp in data.get("gpus", []):
            sel = gp.get("pci") or str(gp["index"])
            parts.append(f"nvidia-smi -i {sel} -rgc >/dev/null 2>&1")
            if gp.get("pl"):
                parts.append(f"nvidia-smi -i {sel} -pl {int(gp['pl'])} >/dev/null 2>&1")
        if b["reason"] == "mask_gpu":
            lst = ",".join(str(i) for i in data.get("excluded", []))
            parts.append(f"if [ -d /hive-config ]; then echo '{lst}' > {EXCLUDE_FILE}; else echo '{lst}' > {EXCLUDE_FILE_ALT}; fi")
        parts.append("(command -v nvidia-oc >/dev/null && nvidia-oc >/dev/null 2>&1) || true")
        parts.append("echo rolled-back")
        ok, msg = self._ssh(rig, "; ".join(parts), timeout=90)
        if ok:
            self.db.x("UPDATE oc_backups SET restored=? WHERE id=?", (self.clock(), backup_id))
            if b["reason"] == "mask_gpu":
                keep = set(data.get("excluded", []))
                for r in self.db.q("SELECT idx FROM gpus WHERE rig_key=? AND masked=1", (rig.key,)):
                    if r["idx"] not in keep:
                        self.db.x("UPDATE gpus SET masked=0 WHERE rig_key=? AND idx=?", (rig.key, r["idx"]))
        return ok, msg


def nvidia_index(rig: RigState, g: GpuState) -> int:
    for s in (rig.deep or {}).get("smi", []):
        if g.bus is not None and s.get("bus") == g.bus:
            return int(s["index"])
    return g.idx
