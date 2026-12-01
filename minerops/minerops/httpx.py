"""Tiny stdlib HTTP JSON client with a token-bucket rate limiter and 429/5xx backoff."""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional


class RateLimiter:
    def __init__(self, per_minute: float, clock=time.monotonic, sleep=time.sleep):
        self.rate = max(per_minute, 1) / 60.0
        self.capacity = max(1.0, per_minute / 4.0)
        self.tokens = self.capacity
        self.t = clock()
        self.clock, self.sleep = clock, sleep
        self.lock = threading.Lock()
        self.blocked_until = 0.0

    def acquire(self) -> None:
        with self.lock:
            while True:
                now = self.clock()
                if now < self.blocked_until:
                    self.sleep(self.blocked_until - now)
                    continue
                self.tokens = min(self.capacity, self.tokens + (now - self.t) * self.rate)
                self.t = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                self.sleep((1 - self.tokens) / self.rate)

    def penalize(self, seconds: float) -> None:
        self.blocked_until = max(self.blocked_until, self.clock() + seconds)


class HttpError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status, self.body = status, body


def request_json(method: str, url: str, headers: Dict[str, str], body: Any = None, timeout: float = 20,
                 limiter: Optional[RateLimiter] = None, retries: int = 2) -> Any:
    data = None if body is None else json.dumps(body).encode()
    hdrs = {"Accept": "application/json", "User-Agent": "minerops/1.0", **headers}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    last: Exception = RuntimeError("no attempt")
    for attempt in range(retries + 1):
        if limiter:
            limiter.acquire()
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            txt = e.read().decode("utf-8", "replace") if e.fp else ""
            last = HttpError(e.code, txt)
            if e.code == 429:
                ra = e.headers.get("Retry-After") if e.headers else None
                wait = float(ra) if ra and ra.replace(".", "").isdigit() else 30.0 * (attempt + 1)
                if limiter:
                    limiter.penalize(wait)
                else:
                    time.sleep(min(wait, 5))
                continue
            if e.code >= 500 and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise last
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    raise last
