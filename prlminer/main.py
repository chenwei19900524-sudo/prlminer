"""prlminer — zero-fee Pearl (PRL) GPU miner for RTX 3090 (sm_86) and other Ampere+ NVIDIA cards.

Two ways to get work:
  pool mode     --pool HOST:PORT --wallet prl1...   (Suprnova/LuckyPool-style Pearl Stratum; shares are
                                                     plain proofs, the pool does the ZK proving)
  gateway mode  --gateway uds:/tmp/pearlgw.sock     (official pearl-gateway: solo on your own pearld)

Every share is built and checked with the official verifier (pearl_mining) before submission.
There is no dev fee: the miner never mines to any address but yours.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field

import numpy as np

from . import __version__
from . import engine as E
from . import protocol as P

STOP = threading.Event()


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def blake3_fn():
    try:
        import blake3

        return lambda data: blake3.blake3(data).digest()
    except ImportError:
        sys.exit("python package 'blake3' is missing: run install.sh")


@dataclass
class JobState:
    seq: int
    header: bytes
    cert_version: int
    job_key: bytes
    engine_target: int     # bound the GPU compares each jackpot hash against
    verify_nbits: int      # compact target for the official verifier (nbits_override)
    ctx: object            # PoolJob or gateway Job, needed to submit

    @property
    def salted(self) -> bool:
        return self.cert_version >= 3


@dataclass
class Stats:
    started: float = field(default_factory=time.time)
    iters: dict = field(default_factory=dict)
    found: int = 0
    submitted: int = 0
    invalid: int = 0
    stale: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add_iter(self, dev, macs):
        now = time.time()
        with self.lock:
            q = self.iters.setdefault(dev, [])
            q.append((now, macs))
            while q and now - q[0][0] > 60:
                q.pop(0)

    def rate(self, dev) -> float:
        with self.lock:
            q = self.iters.get(dev, [])
            if len(q) < 2:
                return 0.0
            dt = q[-1][0] - q[0][0]
            return sum(x for _, x in q[1:]) / dt if dt > 0 else 0.0


class Feed:
    """Holds the newest job; subclasses fill it from a pool or the gateway."""

    def __init__(self, k: int):
        self.k = k
        self.b3 = blake3_fn()
        self.cond = threading.Condition()
        self.current: JobState | None = None
        self.recent: dict[int, JobState] = {}
        self._seq = 0

    def publish(self, header, cert_version, engine_target, verify_nbits, ctx) -> JobState:
        self._seq += 1
        st = JobState(self._seq, header, cert_version, P.job_key(self.b3, header, self.k),
                      min(engine_target, P.U256_MAX), verify_nbits, ctx)
        with self.cond:
            self.current = st
            self.recent[st.seq] = st
            for s in [s for s in self.recent if s < st.seq - 8]:
                del self.recent[s]
            self.cond.notify_all()
        return st

    def wait_job(self) -> JobState | None:
        with self.cond:
            while self.current is None and not STOP.is_set():
                self.cond.wait(1.0)
            return self.current

    def is_current(self, js: JobState) -> bool:
        cur = self.current
        return cur is not None and cur.header == js.header and cur.ctx == js.ctx

    def submit(self, js: JobState, proof_b64: str) -> None:
        raise NotImplementedError


class PoolFeed(Feed):
    def __init__(self, k, args):
        super().__init__(k)
        from .stratum import StratumClient

        self.client = StratumClient(args.pool, args.wallet, args.worker, args.password, self._on_job, log,
                                    compress=not args.no_gzip, cert_override=args.cert_version,
                                    tls_verify=args.tls_verify)
        self.thread = threading.Thread(target=self.client.run, daemon=True)

    def start(self):
        self.thread.start()

    def _on_job(self, job):
        from .stratum import difficulty_of

        if job.cert_version not in (2, 3):
            log(f"pool job at height {job.height} needs certificate v{job.cert_version}; supported: 2, 3")
            return
        cur = self.current
        if cur is not None and cur.ctx == job:
            return
        # Pools verify shares with the official verifier and nbits_override = their share target, so the
        # bound per jackpot is scaled by tile*k exactly like consensus (same as MiningJob.adjust_target).
        # (Unscaled, a 3090 would see ~1 share per months at the spec's starting difficulty.)
        self.publish(job.header, job.cert_version, P.adjusted_target(job.target, self.k),
                     P.target_to_compact(job.target), job)
        log(f"job {job.job_id} height {job.height} difficulty {difficulty_of(job.target):,.0f}")

    def submit(self, js, proof_b64):
        self.client.submit(js.ctx, proof_b64)

    def stop(self):
        self.client.close()


class GatewayFeed(Feed):
    def __init__(self, k, args):
        super().__init__(k)
        from .gateway import GatewayClient

        self.client = GatewayClient(args.gateway)
        self.sub_client = GatewayClient(args.gateway)
        self.interval = args.poll
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def _run(self):
        from .gateway import MiningPaused

        paused_logged = False
        while not STOP.is_set():
            try:
                job = self.client.get_job()
                paused_logged = False
                cur = self.current
                if cur is None or cur.ctx != job:
                    if job.cert_version not in (2, 3):
                        log(f"gateway asks for certificate v{job.cert_version}; supported: 2, 3")
                    else:
                        self.publish(job.header, job.cert_version, P.adjusted_target(job.target, self.k),
                                     P.target_to_compact(job.target), job)
                        log(f"new job: cert v{job.cert_version}, target 2^{job.target.bit_length()}")
            except MiningPaused:
                if not paused_logged:
                    log("gateway: mining paused (node syncing or no template yet)")
                    paused_logged = True
            except Exception as e:  # noqa: BLE001
                log(f"gateway {self.client.url} unreachable: {e}")
                STOP.wait(2)
            STOP.wait(self.interval)

    def submit(self, js, proof_b64):
        self.sub_client.submit(proof_b64, js.ctx)

    def stop(self):
        self.client.close()


class Submitter(threading.Thread):
    def __init__(self, feed: Feed, stats: Stats, verify: bool):
        super().__init__(daemon=True)
        self.feed, self.stats, self.verify = feed, stats, verify
        self.q: queue.Queue = queue.Queue(maxsize=256)

    def run(self):
        while not STOP.is_set():
            try:
                builder, js, nonce, tr, tc = self.q.get(timeout=1)
            except queue.Empty:
                continue
            try:
                if not self.feed.is_current(js):
                    self.stats.stale += 1
                    continue
                proof = builder.build(js.job_key, nonce, tr, tc)
                if self.verify:
                    ok, msg = builder.verify(js.cert_version, js.header, proof, js.verify_nbits)
                    if not ok:
                        self.stats.invalid += 1
                        log(f"share failed local verification, not submitted: {msg}")
                        continue
                self.feed.submit(js, proof.to_base64())
                self.stats.submitted += 1
            except (ConnectionError, OSError):
                self.stats.stale += 1  # pool/gateway connection down: the job is gone anyway
            except Exception as e:  # noqa: BLE001
                self.stats.invalid += 1
                log(f"share submission failed: {e}")


def make_matrices(m, n, k, seed, r=64):
    rng = np.random.default_rng(seed)
    A = rng.integers(-r, r, size=(m, k), dtype=np.int8)
    Bt = rng.integers(-r, r, size=(n, k), dtype=np.int8)
    return A, Bt


class GpuWorker(threading.Thread):
    def __init__(self, dev, args, feed: Feed | None, sub: Submitter | None, stats: Stats):
        super().__init__(daemon=True)
        self.dev, self.args, self.feed, self.sub, self.stats = dev, args, feed, sub, stats
        self.error: Exception | None = None

    def run(self):
        try:
            self._run()
        except Exception as e:  # noqa: BLE001
            self.error = e
            log(f"GPU{self.dev}: fatal: {e}")
            STOP.set()

    def _run(self):
        a = self.args
        A, Bt = make_matrices(a.m, a.n, a.k, int.from_bytes(os.urandom(8), "little"), a.value_range)
        eng = E.Engine(self.dev, a.m, a.n, a.k, A, Bt)
        eng.set_nonce(int.from_bytes(os.urandom(8), "little"))
        builder = None
        if self.sub is not None:
            from .proof import ProofBuilder

            builder = ProofBuilder(A, Bt, a.k)
        macs = a.m * a.n * a.k
        my_seq = -1
        if self.feed is None:  # benchmark: random key, impossible target
            eng.set_job(os.urandom(32), bytes(32), True, 0)
        while not STOP.is_set():
            if self.feed is not None:
                js = self.feed.current or self.feed.wait_job()
                if js is None:
                    continue
                if js.seq != my_seq:
                    eng.set_job(js.job_key, js.engine_target.to_bytes(32, "little"), js.salted, js.seq)
                    my_seq = js.seq
            r = eng.step()
            if r is None:
                continue
            self.stats.add_iter(self.dev, macs)
            if r.count and self.sub is not None:
                js_r = self.feed.recent.get(r.job_seq)
                if js_r is None:
                    continue
                self.stats.found += r.count
                if r.count > len(r.hits):
                    log(f"GPU{self.dev}: {r.count} shares in one batch, kept {len(r.hits)} (share difficulty too low)")
                for tr, tc in r.hits:
                    try:
                        self.sub.q.put_nowait((builder, js_r, r.nonce, tr, tc))
                    except queue.Full:
                        log("submit queue full - dropping share")
        eng.drain()
        eng.close()


def write_stats(path, stats: Stats, devs, extra):
    hs = [stats.rate(d) for d in devs]
    doc = {"miner": "prlminer", "ver": __version__, "algo": "pearlhash", "uptime": int(time.time() - stats.started),
           "devices": devs, "hs": hs, "hs_units": "MAC/s", "total": sum(hs), "found": stats.found,
           "submitted": stats.submitted, "invalid": stats.invalid, "stale": stats.stale, **extra}
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f)
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="prlminer", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_argument_group("pool mode")
    g.add_argument("--pool", default=os.environ.get("PRL_POOL"), help="stratum+tcp://host:port or stratum+ssl://host:port")
    g.add_argument("--wallet", default=os.environ.get("PRL_WALLET"), help="prl1... address, or your F2Pool account name")
    g.add_argument("--worker", default=os.environ.get("PRL_WORKER", socket.gethostname()))
    g.add_argument("--password", default=os.environ.get("PRL_PASSWORD", "x"), help="e.g. x or d=<difficulty>")
    g.add_argument("--no-gzip", action="store_true", help="do not offer gzip proof compression (used only if the pool accepts it)")
    g.add_argument("--gzip", action="store_true", help=argparse.SUPPRESS)
    g.add_argument("--tls-verify", action="store_true", help="verify the pool's TLS certificate (off by default: self-signed certs are common)")
    g.add_argument("--cert-version", type=int, default=None, help="override certificate version (default: from height)")
    g2 = ap.add_argument_group("gateway (solo) mode")
    g2.add_argument("--gateway", default=os.environ.get("PRL_GATEWAY"), help="uds:/tmp/pearlgw.sock or tcp:127.0.0.1:8337")
    g2.add_argument("--poll", type=float, default=0.5, help="gateway poll interval (s)")
    t = ap.add_argument_group("tuning")
    t.add_argument("--devices", default=os.environ.get("PRL_DEVICES", "all"), help="GPU indices, e.g. 0,1")
    t.add_argument("--m", type=int, default=16384, help="rows of A per iteration (multiple of 128)")
    t.add_argument("--n", type=int, default=16384, help="columns of B per iteration (multiple of 256)")
    t.add_argument("--k", type=int, default=4096, help="common dimension (multiple of 128, 2048..8192)")
    t.add_argument("--value-range", type=int, default=2, choices=[2, 4, 8, 16, 32, 64],
                   help="A/B entries drawn from [-r, r-1]; small r makes proofs compress well (default 2)")
    ap.add_argument("--no-verify", action="store_true", help="skip local verification of shares (not recommended)")
    ap.add_argument("--stats-file", default=os.environ.get("PRL_STATS", "/tmp/prlminer-stats.json"))
    ap.add_argument("--selftest", action="store_true", help="check the GPU kernels against the CPU reference and exit")
    ap.add_argument("--bench", type=float, metavar="SEC", help="benchmark for SEC seconds, no pool needed")
    ap.add_argument("--version", action="version", version=f"prlminer {__version__}")
    a = ap.parse_args(argv)

    if not (2048 <= a.k <= 8192 and a.k % 128 == 0):
        sys.exit("--k must be a multiple of 128 between 2048 and 8192")
    ndev = E.device_count()
    if ndev == 0:
        sys.exit("no CUDA device found (is the NVIDIA driver loaded?)")
    devs = list(range(ndev)) if a.devices == "all" else [int(x) for x in a.devices.split(",")]
    for d in devs:
        name, ma, mi, sms = E.device_info(d)
        log(f"GPU{d}: {name} sm_{ma}{mi}, {sms} SMs")

    if a.selftest:
        sys.exit(0 if all(E.selftest(d) for d in devs) else 1)

    signal.signal(signal.SIGINT, lambda *_: STOP.set())
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    stats = Stats()
    feed = None
    if a.bench:
        workers = [GpuWorker(d, a, None, None, stats) for d in devs]
    else:
        if bool(a.pool) == bool(a.gateway):
            sys.exit("choose exactly one of --pool (with --wallet) or --gateway")
        if a.pool and not a.wallet:
            sys.exit("--wallet is required in pool mode (prl1... address, or your account name on F2Pool)")
        if a.pool and "f2pool" not in a.pool and not a.wallet.startswith(("prl1", "tprl1")):
            log(f"note: wallet '{a.wallet}' is not a prl1 address - fine for account-based pools like F2Pool")
        try:
            from .proof import ProofBuilder  # noqa: F401
            import pearl_mining  # noqa: F401
        except ImportError:
            sys.exit("python package 'pearl_mining' is missing: run install.sh (builds the official bindings)")
        if bytes(P.official_config(a.k).to_bytes()) != P.mining_config_bytes(a.k):
            sys.exit("internal error: mining configuration differs from the official bindings")
        feed = PoolFeed(a.k, a) if a.pool else GatewayFeed(a.k, a)
        feed.start()
        sub = Submitter(feed, stats, verify=not a.no_verify)
        sub.start()
        log("waiting for the first job ...")
        workers = [GpuWorker(d, a, feed, sub, stats) for d in devs]

    for w in workers:
        w.start()
    t_end = time.time() + a.bench if a.bench else None
    last = 0.0
    while not STOP.is_set():
        STOP.wait(1.0)
        now = time.time()
        if now - last >= 10:
            last = now
            rates = [stats.rate(d) for d in devs]
            parts = "  ".join(f"GPU{d} {r / 1e12:.1f}" for d, r in zip(devs, rates))
            extra = {}
            msg = f"speed {sum(rates) / 1e12:.1f} TH/s [{parts}]"
            if isinstance(feed, PoolFeed):
                extra = {"accepted": feed.client.accepted, "rejected": feed.client.rejected}
                msg += f"  accepted {feed.client.accepted} rejected {feed.client.rejected}"
            elif feed is not None:
                msg += f"  submitted {stats.submitted}"
            if stats.invalid or stats.stale:
                msg += f"  invalid {stats.invalid} stale {stats.stale}"
            log(msg)
            try:
                write_stats(a.stats_file, stats, devs, extra)
            except OSError:
                pass
        if t_end and now >= t_end:
            STOP.set()
    if feed is not None:
        feed.stop()
    for w in workers:
        w.join(timeout=30)
    if a.bench:
        rates = [stats.rate(d) for d in devs]
        print(json.dumps({"bench_ths": [round(r / 1e12, 2) for r in rates], "total_ths": round(sum(rates) / 1e12, 2)}))
    sys.exit(1 if any(w.error for w in workers) else 0)


if __name__ == "__main__":
    main()
