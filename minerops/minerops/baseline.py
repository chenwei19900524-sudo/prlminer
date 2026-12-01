"""Per-rig / per-GPU normal-operation baselines (EWMA mean + variance), learned only from healthy samples."""
from __future__ import annotations

import statistics
from typing import Dict, Optional, Tuple

from .db import DB

ALPHA = 0.05
MIN_N = 10


class Baselines:
    def __init__(self, db: DB):
        self.db = db
        self.cache: Dict[Tuple[str, int, str], Tuple[float, float, int]] = {}
        for r in db.q("SELECT * FROM baselines"):
            self.cache[(r["rig_key"], r["gpu_idx"], r["metric"])] = (r["mean"], r["var"], r["n"])

    def get(self, rig: str, gpu: int, metric: str) -> Optional[float]:
        v = self.cache.get((rig, gpu, metric))
        return v[0] if v and v[2] >= MIN_N else None

    def n(self, rig: str, gpu: int, metric: str) -> int:
        v = self.cache.get((rig, gpu, metric))
        return v[2] if v else 0

    def update(self, rig: str, gpu: int, metric: str, x: Optional[float], now: float) -> None:
        if x is None:
            return
        k = (rig, gpu, metric)
        mean, var, n = self.cache.get(k, (x, 0.0, 0))
        a = max(ALPHA, 1.0 / (n + 1))
        d = x - mean
        mean += a * d
        var = (1 - a) * (var + a * d * d)
        n += 1
        self.cache[k] = (mean, var, n)
        self.db.x("INSERT INTO baselines VALUES(?,?,?,?,?,?,?) ON CONFLICT(rig_key,gpu_idx,metric) DO UPDATE SET "
                  "mean=excluded.mean, var=excluded.var, n=excluded.n, updated=excluded.updated",
                  (rig, gpu, metric, mean, var, n, now))


def peer_median(values) -> Optional[float]:
    vals = [v for v in values if v and v > 0]
    return statistics.median(vals) if vals else None
