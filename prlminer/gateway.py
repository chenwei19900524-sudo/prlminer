"""Minimal client for the official pearl-gateway miner RPC (newline-delimited JSON-RPC 2.0)."""
from __future__ import annotations

import base64
import json
import socket
import threading
from dataclasses import dataclass


class MiningPaused(Exception):
    pass


@dataclass(frozen=True)
class Job:
    header: bytes          # incomplete header bytes (76)
    target: int            # share (pool) or block (solo) target, before rank adjustment
    cert_version: int

    def to_dict(self) -> dict:
        return {
            "incomplete_header_bytes": base64.b64encode(self.header).decode(),
            "target": self.target,
            "cert_version": self.cert_version,
        }


class GatewayClient:
    def __init__(self, url: str, timeout: float = 30.0):
        """url: uds:/tmp/pearlgw.sock  or  tcp:127.0.0.1:8337"""
        self.url, self.timeout = url, timeout
        self._sock = None
        self._rf = self._wf = None
        self._id = 0
        self._lock = threading.Lock()

    def _connect(self):
        kind, _, rest = self.url.partition(":")
        if kind == "uds":
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(self.timeout)
            s.connect(rest)
        elif kind == "tcp":
            host, _, port = rest.rpartition(":")
            s = socket.create_connection((host, int(port)), timeout=self.timeout)
        else:
            raise ValueError(f"bad gateway url {self.url!r}")
        self._sock = s
        self._rf = s.makefile("r", encoding="utf-8")
        self._wf = s.makefile("w", encoding="utf-8")

    def close(self):
        for f in (self._rf, self._wf, self._sock):
            try:
                f and f.close()
            except OSError:
                pass
        self._sock = self._rf = self._wf = None

    def call(self, method: str, params=None):
        with self._lock:
            for attempt in (0, 1):
                try:
                    if self._sock is None:
                        self._connect()
                    self._id += 1
                    req = {"jsonrpc": "2.0", "method": method, "id": self._id, "params": params or {}}
                    self._wf.write(json.dumps(req) + "\n")
                    self._wf.flush()
                    line = self._rf.readline()
                    if not line:
                        raise ConnectionError("gateway closed the connection")
                    resp = json.loads(line)
                    break
                except (OSError, ConnectionError, json.JSONDecodeError):
                    self.close()
                    if attempt:
                        raise
        if "error" in resp and resp["error"]:
            err = resp["error"]
            if err.get("code") == -32001:
                raise MiningPaused(err.get("message", "mining_paused"))
            raise RuntimeError(f"gateway error {err.get('code')}: {err.get('message')}")
        return resp.get("result")

    def get_job(self) -> Job:
        r = self.call("getMiningInfo")
        return Job(base64.b64decode(r["incomplete_header_bytes"]), int(r["target"]), int(r["cert_version"]))

    def submit(self, plain_proof_b64: str, job: Job):
        return self.call("submitPlainProof", {"plain_proof": plain_proof_b64, "mining_job": job.to_dict()})
