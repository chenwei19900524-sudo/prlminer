"""Pool client for the Pearl "luckypool-style" Stratum dialect used by PRL pools
(Suprnova, LuckyPool and compatible): no subscribe, named params, mining.notify carries the
76-byte header and a U256 share target, shares are submitted as base64 PlainProofs.
Spec: https://prl.suprnova.cc/stratum-spec.html
"""
from __future__ import annotations

import base64
import gzip
import json
import socket
import ssl
import threading
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import __version__

SALTED_SEED_FORK_HEIGHT = 99000  # mainnet (node/chaincfg/params.go)
MOE_FORK_HEIGHT = 71935


def cert_version_for_height(height: int) -> int:
    if height >= SALTED_SEED_FORK_HEIGHT:
        return 3
    if height >= MOE_FORK_HEIGHT:
        return 2
    return 1


def parse_target(hexstr: str) -> int:
    """The spec calls the field big-endian; accept a little-endian encoding too.
    Real share targets are far below 2^240 (difficulty >= 2^22), which disambiguates."""
    be = int(hexstr, 16)
    if be < (1 << 240):
        return be
    le = int.from_bytes(bytes.fromhex(hexstr), "little")
    return le if le < (1 << 240) else be


@dataclass(frozen=True)
class PoolJob:
    job_id: str
    header: bytes
    height: int
    target: int
    cert_version: int


class StratumClient:
    def __init__(self, url: str, wallet: str, worker: str, password: str, on_job, log, compress: bool = False,
                 cert_override: int | None = None, tls_verify: bool = False):
        u = urlsplit(url if "://" in url else "stratum+tcp://" + url)
        self.host, self.port = u.hostname, u.port or 3333
        self.tls = u.scheme.endswith(("ssl", "tls"))
        self.wallet, self.worker, self.password = wallet, worker, password
        self.on_job, self.log, self.compress, self.cert_override = on_job, log, compress, cert_override
        self.tls_verify = tls_verify
        self._sock = None
        self._wlock = threading.Lock()
        self._id = 1
        self._pending: dict[int, str] = {}
        self.accepted = self.rejected = 0
        self.last_job: PoolJob | None = None
        self.use_gzip = False
        self.stop = threading.Event()
        self.connected = threading.Event()

    # ---- connection loop ----
    def run(self):
        delay = 1
        while not self.stop.is_set():
            try:
                self._session()
                delay = 1
            except Exception as e:  # noqa: BLE001
                self.log(f"pool {self.host}:{self.port}: {e}")
            self.connected.clear()
            if self.stop.wait(delay):
                break
            delay = min(delay * 2, 30)

    def _session(self):
        raw = socket.create_connection((self.host, self.port), timeout=30)
        if self.tls:
            ctx = ssl.create_default_context()
            if not self.tls_verify:  # pools and mining proxies commonly use self-signed certificates
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            raw = ctx.wrap_socket(raw, server_hostname=self.host)
        raw.settimeout(None)
        self._sock = raw
        f = raw.makefile("r", encoding="utf-8")
        self.use_gzip = False
        enc = ["gzip", "plain"] if self.compress else ["plain"]
        self._send("mining.authorize", {"wallet": self.wallet, "worker": self.worker, "pass": self.password,
                                        "agent": f"prlminer/{__version__}", "encoding": enc, "type": "v2"},
                   kind="authorize")
        self.log(f"connected to pool {self.host}:{self.port}{' (TLS)' if self.tls else ''}")
        try:
            for line in f:
                if self.stop.is_set():
                    return
                line = line.strip()
                if line:
                    self._handle(json.loads(line))
        finally:
            try:
                raw.close()
            except OSError:
                pass
            self._sock = None
        raise ConnectionError("connection closed by pool")

    def _send(self, method: str, params: dict, kind: str):
        with self._wlock:
            rid = self._id
            self._id += 1
            self._pending[rid] = kind
            data = json.dumps({"id": rid, "method": method, "params": params}) + "\n"
            if self._sock is None:
                raise ConnectionError("not connected")
            self._sock.sendall(data.encode())

    def _handle(self, msg: dict):
        if msg.get("method") == "mining.notify":
            p = msg.get("params") or {}
            height = int(p["height"])
            cert = self.cert_override or int(p.get("cert_version") or cert_version_for_height(height))
            job = PoolJob(str(p["job_id"]), bytes.fromhex(p["header"]), height, parse_target(p["target"]), cert)
            if len(job.header) != 76:
                self.log(f"pool sent a {len(job.header)}-byte header, expected 76; ignoring job")
                return
            self.last_job = job
            self.connected.set()
            self.on_job(job)
            return
        rid = msg.get("id")
        kind = self._pending.pop(rid, None) if rid is not None else None
        err = msg.get("error")
        if kind == "authorize":
            if err:
                self.log(f"pool rejected login: {err}")
                raise ConnectionError("authorize failed")
            ack = msg.get("encoding") or (msg.get("result") if isinstance(msg.get("result"), dict) else {}).get("encoding")
            self.use_gzip = self.compress and (ack == "gzip" or (isinstance(ack, list) and "gzip" in ack))
            self.log(f"logged in as {self.wallet}.{self.worker}" + ("  (gzip proofs)" if self.use_gzip else ""))
        elif kind == "submit":
            if err:
                self.rejected += 1
                code = err.get("code") if isinstance(err, dict) else None
                text = err.get("msg") or err.get("message") if isinstance(err, dict) else err
                self.log(f"share rejected ({code}: {text})  accepted {self.accepted} rejected {self.rejected}")
                if code == 23 and self.rejected >= 3 and self.accepted == 0:
                    self.log("hint: pool reports low-difficulty shares; this pool may not scale its target by "
                             "tile*k like consensus - please report the pool name")
            else:
                self.accepted += 1
                self.log(f"share accepted  accepted {self.accepted} rejected {self.rejected}")

    def submit(self, job: PoolJob, plain_proof_b64: str):
        if self.use_gzip:
            plain_proof_b64 = base64.b64encode(gzip.compress(base64.b64decode(plain_proof_b64), 1)).decode()
        self._send("mining.submit", {"job_id": job.job_id, "plain_proof": plain_proof_b64}, kind="submit")

    def close(self):
        self.stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass


def difficulty_of(target: int) -> float:
    """Pool difficulty unit of the spec: target = 2^256 / (d * 2^18)."""
    return (1 << 256) / (max(target, 1) * (1 << 18))

