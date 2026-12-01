"""Normalized fleet state shared by collectors, rules and the engine."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class GpuState:
    idx: int
    bus: Optional[int] = None
    model: str = ""
    hash: float = 0.0
    temp: Optional[float] = None
    memtemp: Optional[float] = None
    fan: Optional[float] = None
    power: Optional[float] = None
    present: bool = True          # reported by Hive / nvidia-smi at all
    masked: bool = False          # excluded by minerops (known bad card)

    @property
    def pci_id(self) -> Optional[str]:
        return None if self.bus is None else "00000000:%02X:00.0" % self.bus


@dataclass
class RigState:
    key: str                      # "<farm_id>:<worker_id>"
    farm_id: int
    worker_id: int
    name: str
    online: bool = False
    stats_age: float = 0.0
    miner: str = ""
    algo: str = ""
    total_hash: float = 0.0
    accepted: Optional[int] = None
    rejected: Optional[int] = None
    power: Optional[float] = None
    gpus: List[GpuState] = field(default_factory=list)
    gpus_offline: int = 0
    problems: List[str] = field(default_factory=list)
    lan_ip: str = ""
    remote_ip: str = ""
    boot_time: Optional[float] = None
    miner_start: Optional[float] = None
    flight_sheet: str = ""
    # filled later
    deep: Dict[str, Any] = field(default_factory=dict)       # last SSH deep check
    pool_hash: Optional[float] = None                         # F2Pool worker hashrate
    pool_last_share: Optional[float] = None                   # F2Pool last share unix time

    def gpu(self, idx: int) -> Optional[GpuState]:
        for g in self.gpus:
            if g.idx == idx:
                return g
        return None

    @property
    def active_gpus(self) -> List[GpuState]:
        return [g for g in self.gpus if not g.masked]


@dataclass
class Finding:
    rig_key: str
    gpu_idx: int                  # -1 = whole rig, -2 = fleet
    category: str
    severity: str                 # info | warn | critical
    summary: str
    evidence: Dict[str, Any] = field(default_factory=dict)

    @property
    def ident(self) -> str:
        return f"{self.rig_key}|{self.gpu_idx}|{self.category}"
