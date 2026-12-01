"""Safety guard. Every automatic action passes through SafetyGuard.check(); every remote shell command passes
through check_command(). Neither can be bypassed by the rule engine or by Codex suggestions."""
from __future__ import annotations

import re
import time
import zlib
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .config import Config
from .db import DB

# action -> properties
ACTIONS: Dict[str, Dict[str, bool]] = {
    "restart_miner":    {"disruptive": True,  "restart": True,  "thermal": False},
    "stop_miner":       {"disruptive": True,  "restart": False, "thermal": True},
    "reboot":           {"disruptive": True,  "restart": True,  "thermal": False},
    "set_power":        {"disruptive": False, "restart": False, "thermal": True},
    "set_fan":          {"disruptive": False, "restart": False, "thermal": True},
    "lock_clocks":      {"disruptive": False, "restart": False, "thermal": False},
    "restore_oc":       {"disruptive": False, "restart": False, "thermal": False},
    "thermal_throttle": {"disruptive": False, "restart": False, "thermal": True},
    "mask_gpu":         {"disruptive": True,  "restart": True,  "thermal": False},
    "net_repair":       {"disruptive": False, "restart": False, "thermal": False},
    "notify_human":     {"disruptive": False, "restart": False, "thermal": False},
}

MODES = ["observe", "canary", "stage25", "stage50", "full"]

# Defence in depth: these never run on a rig, whatever produced the command.
DENY_PATTERNS = [
    r"wallet", r"\bwal\b", r"flight", r"rig\.conf", r"/hive-config/(?!minerops-)", r"\bpool", r"\bfee\b", r"donat",
    r"nvflash", r"atiflash", r"amdvbflash", r"\bbios\b", r"\brom\b",
    r"tailscale\s+(down|up|logout|set|serve|funnel)", r"systemctl\s+\w+\s+(tailscaled|ssh|sshd|networking|NetworkManager|systemd-networkd)",
    r"sshd_config", r"authorized_keys", r"\.ssh/", r"iptables", r"nft\b", r"\bufw\b", r"\bip\s+(route|addr|link|rule)",
    r"netplan", r"/etc/network", r"resolv\.conf", r"wpa_supplicant", r"ifdown", r"ifconfig\s+\S+\s+down",
    r"\brm\s+-[rf]", r"\bmkfs", r"\bdd\s+", r"\bshred\b", r"passwd", r"useradd", r"userdel", r"chpasswd", r"curl\s", r"wget\s",
    r"\bfirstrun\b", r"hive-replace", r"selfupgrade", r"apt(-get)?\s+(install|remove|purge|upgrade)",
]
_DENY = re.compile("|".join(DENY_PATTERNS), re.I)


class UnsafeCommand(Exception):
    pass


def check_command(cmd: str) -> str:
    m = _DENY.search(cmd)
    if m:
        raise UnsafeCommand(f"blocked by safety policy: {m.group(0)!r} in {cmd!r}")
    return cmd


@dataclass
class Decision:
    allowed: bool
    dryrun: bool = False
    defer: bool = False      # temporarily not allowed (rate limit / concurrency) - retry later
    exhausted: bool = False  # per-rig restart budget used up - escalate to a human
    reason: str = ""


class SafetyGuard:
    def __init__(self, cfg: Config, db: DB, clock=time.time):
        self.cfg, self.db, self.clock = cfg, db, clock

    # ------------------------------------------------------------------ switches
    @property
    def estop(self) -> bool:
        return bool(self.db.kv_get("estop", False))

    @property
    def ai_enabled(self) -> bool:
        return bool(self.db.kv_get("ai_enabled", self.cfg.bool("ops", "ai_enabled")))

    @property
    def mode(self) -> str:
        m = self.db.kv_get("mode", self.cfg.get("ops", "initial_mode"))
        return m if m in MODES else "observe"

    @property
    def batch_fault(self) -> bool:
        return bool(self.db.kv_get("batch_fault_active", False))

    def canary_rigs(self) -> List[str]:
        return list(self.db.kv_get("canary_rigs", []) or [])

    def in_scope(self, rig_key: str, rig_name: str = "") -> bool:
        mode = self.mode
        if mode == "full":
            return True
        if mode == "observe":
            return False
        canary = self.canary_rigs()
        if rig_key in canary or (rig_name and rig_name in canary):
            return True
        if mode.startswith("stage"):
            pct = int(mode[5:])
            return zlib.crc32(rig_key.encode()) % 100 < pct
        return False

    def managed(self, rig_name: str) -> bool:
        managed = self.cfg.list("ops", "managed_rigs")
        excluded = self.cfg.list("ops", "excluded_rigs")
        if rig_name in excluded:
            return False
        return not managed or rig_name in managed

    # ------------------------------------------------------------------ counters
    def restarts_in_window(self, rig_key: str, now: float) -> int:
        win = self.cfg.float("ops", "restart_window_min") * 60
        names = [a for a, p in ACTIONS.items() if p["restart"]]
        r = self.db.q1(f"SELECT COUNT(*) c FROM actions WHERE rig_key=? AND ts>? AND result='ok' AND action IN ({','.join('?' * len(names))})",
                       [rig_key, now - win, *names])
        return int(r["c"]) if r else 0

    def inflight_disruptive(self, now: float) -> List[Dict[str, Any]]:
        horizon = now - max(self.cfg.float("ops", "verify_delay_reboot"), self.cfg.float("ops", "verify_delay")) - 60
        return self.db.q("SELECT rig_key, action, ts FROM actions WHERE disruptive=1 AND result='ok' AND verified IS NULL AND ts>?",
                         (horizon,))

    # ------------------------------------------------------------------ main check
    def check(self, action: str, rig_key: str, rig_name: str = "", fleet_size: int = 1,
              thermal_emergency: bool = False) -> Decision:
        now = self.clock()
        props = ACTIONS.get(action)
        if props is None:
            return Decision(False, reason=f"动作 {action} 不在授权白名单内")
        if action == "notify_human":
            return Decision(True)
        if self.estop:
            return Decision(False, reason="紧急停止已开启，所有自动操作暂停")
        thermal = thermal_emergency and props["thermal"] and self.cfg.bool("ops", "thermal_protection_always")
        if not self.ai_enabled and not thermal:
            return Decision(False, reason="AI 自动运维已关闭")
        if not self.managed(rig_name):
            return Decision(False, reason=f"矿机 {rig_name} 不在授权管理范围内")
        if not thermal and not self.in_scope(rig_key, rig_name):
            return Decision(True, dryrun=True, reason=f"当前阶段 {self.mode}：该矿机仅演练不执行")
        if props["disruptive"] and self.batch_fault and not thermal:
            return Decision(False, defer=True, reason="检测到批量故障，暂停所有重启类操作")
        if props["restart"]:
            n = self.restarts_in_window(rig_key, now)
            lim = self.cfg.int("ops", "max_restarts_per_rig")
            if n >= lim:
                return Decision(False, exhausted=True,
                                reason=f"{self.cfg.get('ops', 'restart_window_min')} 分钟内已自动重启 {n} 次（上限 {lim}）")
        if props["disruptive"] and not thermal:
            inflight = self.inflight_disruptive(now)
            others = [a for a in inflight if a["rig_key"] != rig_key]
            if len(others) >= self.cfg.int("ops", "max_concurrent_disruptive"):
                return Decision(False, defer=True, reason=f"已有 {len(others)} 台矿机在重启/验证中，限流等待")
            frac_cap = max(1, int(fleet_size * self.cfg.float("ops", "max_fleet_fraction_in_remediation")))
            rigs_busy = {a["rig_key"] for a in others}
            if len(rigs_busy) >= frac_cap:
                return Decision(False, defer=True, reason=f"处理中矿机已达全场 {frac_cap} 台上限，限流等待")
            if action == "reboot":
                last = self.db.q1("SELECT MAX(ts) t FROM actions WHERE action='reboot' AND result='ok'")
                gap = self.cfg.float("ops", "min_seconds_between_reboots")
                if last and last["t"] and now - last["t"] < gap:
                    return Decision(False, defer=True, reason=f"两次整机重启需间隔 {int(gap)} 秒")
        return Decision(True)
