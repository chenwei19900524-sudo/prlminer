"""Wiring test without GPU/pearl_mining: fake engine + fake proof builder + a local fake Pearl Stratum pool."""
import hashlib
import json
import socket
import sys
import threading
import time
import types

sys.path.insert(0, __file__.rsplit("/tests/", 1)[0])

# stand-ins for optional native/python deps
sys.modules.setdefault("blake3", types.SimpleNamespace(blake3=lambda d: types.SimpleNamespace(digest=lambda: hashlib.sha256(d).digest())))
sys.modules["pearl_mining"] = types.ModuleType("pearl_mining")

from prlminer import engine as E, main as M, protocol as P, proof as PR  # noqa: E402

E.device_count = lambda: 1
E.device_info = lambda d: ("Fake RTX 3090", 8, 6, 82)
P.official_config = lambda k: types.SimpleNamespace(to_bytes=lambda: P.mining_config_bytes(k))
jobs_seen = []


class FakeEngine:
    def __init__(self, dev, m, n, k, A, Bt):
        self.n = 0
        self.seq = None

    def set_nonce(self, x):
        pass

    def set_job(self, key, tgt, salted, seq):
        assert len(key) == 32 and len(tgt) == 32 and salted
        self.seq = seq
        jobs_seen.append(seq)

    def step(self):
        time.sleep(0.01)
        self.n += 1
        if self.n < 3:
            return None
        hit = [(64 * (self.n % 4), 2 * (self.n % 4))] if self.n % 7 == 0 else []
        return E.StepResult(self.n, self.seq, hit, len(hit))

    def drain(self):
        pass

    def close(self):
        pass


class FakeBuilder:
    def __init__(self, A, Bt, k):
        pass

    def build(self, key, nonce, tr, tc):
        assert tr % 64 < 8 and tc % 64 in (0, 2, 4, 6)
        return types.SimpleNamespace(to_base64=lambda: "UFJPT0Y=")

    def verify(self, cert, header, proof, nbits):
        assert cert == 3 and len(header) == 76 and nbits > 0
        return True, "ok"


E.Engine = FakeEngine
PR.ProofBuilder = FakeBuilder

received = {"auth": None, "submits": 0}


def pool_server(srv):
    conn, _ = srv.accept()
    f = conn.makefile("r")
    auth = json.loads(f.readline())
    received["auth"] = auth
    assert auth["method"] == "mining.authorize" and isinstance(auth["params"], dict)
    tgt = ((1 << 256) // (4194304 << 18)).to_bytes(32, "big").hex()

    def notify(jid):
        msg = {"id": None, "method": "mining.notify",
               "params": {"cert_version": 3, "header": (b"\x01" * 76).hex(), "height": 120000, "job_id": jid, "target": tgt}}
        conn.sendall((json.dumps(msg) + "\n").encode())

    notify("0000abcd_1")
    conn.sendall((json.dumps({"id": auth["id"], "error": None, "result": True, "encoding": "gzip"}) + "\n").encode())
    t0 = time.time()
    sent2 = False
    conn.settimeout(0.2)
    buf = ""
    while time.time() - t0 < 3:
        if not sent2 and time.time() - t0 > 1.2:
            notify("0000abce_2")
            sent2 = True
        try:
            data = conn.recv(65536).decode()
        except socket.timeout:
            continue
        if not data:
            break
        buf += data
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            req = json.loads(line)
            assert req["method"] == "mining.submit" and req["params"]["job_id"].startswith("0000abc")
            received["submits"] += 1
            err = None if received["submits"] % 3 else {"code": 21, "msg": "stale"}
            conn.sendall((json.dumps({"id": req["id"], "error": err, "result": err is None}) + "\n").encode())
    conn.close()


srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(1)
port = srv.getsockname()[1]
threading.Thread(target=pool_server, args=(srv,), daemon=True).start()
threading.Timer(3.5, M.STOP.set).start()
try:
    M.main(["--pool", f"stratum+tcp://127.0.0.1:{port}", "--wallet", "test123", "--gzip", "--value-range", "2", "--worker", "rig1",
            "--m", "128", "--n", "256", "--k", "2048", "--stats-file", "/tmp/prl-test-stats.json"])
except SystemExit as e:
    code = e.code
stats = json.load(open("/tmp/prl-test-stats.json"))
print("auth params:", received["auth"]["params"])
print("jobs set on engine:", jobs_seen, "submits at pool:", received["submits"], "stats:", {k: stats[k] for k in ("submitted", "accepted", "rejected", "stale", "invalid")})
ok = (code == 0 and received["submits"] >= 5 and jobs_seen[:2] == [1, 2] and stats["accepted"] > 0 and stats["rejected"] > 0
      and stats["invalid"] == 0 and received["auth"]["params"]["wallet"] == "test123" and received["auth"]["params"]["encoding"] == ["gzip", "plain"])
print("PIPELINE OK" if ok else "PIPELINE FAILED")
sys.exit(0 if ok else 1)
