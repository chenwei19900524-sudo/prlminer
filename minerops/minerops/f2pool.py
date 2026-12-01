"""F2Pool API v2 (read-only): per-worker hashrate and last share time."""
from __future__ import annotations

from typing import Any, Dict, List

from .httpx import RateLimiter, request_json


class F2PoolClient:
    def __init__(self, api: str, secret: str, currency: str, timeout: float = 20):
        self.api = api.rstrip("/")
        self.secret = secret
        self.currency = currency
        self.timeout = timeout
        self.limiter = RateLimiter(10)

    def workers(self, account: str) -> List[Dict[str, Any]]:
        d = request_json("POST", self.api + "/v2/hash_rate/worker/list", {"F2P-API-SECRET": self.secret},
                         body={"currency": self.currency, "mining_user_name": account},
                         timeout=self.timeout, limiter=self.limiter)
        out = []
        for w in d.get("workers") or []:
            hi = w.get("hash_rate_info") or {}
            name = str(hi.get("name") or w.get("name") or "")
            out.append({
                "account": account,
                "name": name,
                "hash": float(hi.get("hash_rate") or 0),
                "h1": float(hi.get("h1_hash_rate") or 0),
                "h24": float(hi.get("h24_hash_rate") or 0),
                "last_share": float(w.get("last_share_at") or 0),
                "status": w.get("status"),
            })
        return out


def worker_key(name: str) -> str:
    """F2Pool shows '<account>.<worker>' or just '<worker>'; Hive worker names are matched case-insensitively."""
    n = name.split(".", 1)[1] if "." in name else name
    return n.strip().lower()
