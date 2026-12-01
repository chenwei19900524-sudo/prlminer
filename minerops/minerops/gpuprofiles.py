"""Safe operating envelopes per GPU model. Automatic tuning stays inside these bounds and, apart from
restoring a recorded stable configuration, only ever lowers power / clocks or raises fan speed."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    name: str
    pl_min: int          # W
    pl_max: int          # W
    core_min: int        # MHz lower bound for locked clocks
    core_max: int        # MHz upper bound for locked clocks
    fan_min: int = 30
    fan_max: int = 100
    temp_warn: int = 0   # 0 = use global setting
    temp_crit: int = 0
    memtemp_warn: int = 0
    memtemp_crit: int = 0


PROFILES = [
    Profile("RTX 5080", 200, 360, 1200, 2700, memtemp_warn=96, memtemp_crit=104),
    Profile("RTX 5060 Ti", 90, 180, 1200, 2800),
    Profile("RTX 3090", 200, 350, 1100, 1900, memtemp_warn=100, memtemp_crit=108),
    Profile("CMP 50HX", 150, 250, 1000, 1700),
    Profile("RTX 3080", 180, 320, 1100, 1900),
    Profile("RTX 3070", 120, 220, 1100, 1900),
    Profile("RTX 3060 Ti", 110, 200, 1100, 1900),
    Profile("RTX 3060", 100, 170, 1100, 1900),
    Profile("RTX 4090", 250, 450, 1200, 2600),
    Profile("RTX 4080", 200, 320, 1200, 2600),
    Profile("RTX 4070", 120, 200, 1200, 2600),
]
GENERIC = Profile("generic", 100, 250, 1000, 1800)


def _norm(s: str) -> str:
    return " ".join(s.upper().replace("NVIDIA", "").replace("GEFORCE", "").replace("-", " ").split())


def profile_for(model: str) -> Profile:
    m = _norm(model or "")
    best = None
    for p in PROFILES:
        n = _norm(p.name)
        if n in m and (best is None or len(n) > len(_norm(best.name))):
            best = p
    if best is None and "50HX" in m:
        best = PROFILES[3]
    return best or GENERIC


def short_model(model: str) -> str:
    p = profile_for(model)
    return p.name if p is not GENERIC else (_norm(model) or "unknown")


def clamp(v: float, lo: float, hi: float) -> int:
    return int(max(lo, min(hi, v)))
