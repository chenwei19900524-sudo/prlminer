import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from minerops import config  # noqa: E402
from minerops.db import DB  # noqa: E402
from minerops.engine import Engine  # noqa: E402
from minerops.notify import Notifier  # noqa: E402
from sim import Farm, FakeHive, FakeSSH, Rig  # noqa: E402


class Clock:
    def __init__(self, t=1_700_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class World:
    def __init__(self, rigs, mode="full", codex_runner=None, **ops):
        self.tmp = tempfile.mkdtemp(prefix="minerops-test-")
        cfg = config.load("/nonexistent/minerops.conf", env={})
        cfg.set("general", "state_dir", self.tmp)
        cfg.set("general", "log_dir", self.tmp)
        cfg.set("ops", "initial_mode", mode)
        cfg.set("ops", "auto_promote", "false")
        cfg.set("codex", "enabled", "true" if codex_runner else "false")
        for k, v in ops.items():
            sec, _, key = k.partition("__")
            if key:
                cfg.set(sec, key, str(v))
            else:
                cfg.set("ops", k, str(v))
        self.cfg = cfg
        self.clock = Clock()
        self.farm = Farm(rigs)
        self.db = DB(":memory:")
        self.notes = []
        self.notifier = Notifier(cfg, self.db, self.clock, sender=lambda s, t, b: self.notes.append((s, t, b)) or ["test"])
        self.eng = Engine(cfg, db=self.db, hive=FakeHive(self.farm), ssh=FakeSSH(self.farm), notifier=self.notifier,
                          codex_runner=codex_runner, clock=self.clock, sync_deep=True)

    def step(self, n=1, dt=60):
        for _ in range(n):
            self.farm.tick()
            self.clock.t += dt
            self.eng.patrol()
            if self.eng.codex.thread:
                self.eng.codex.thread.join(timeout=5)

    def warm(self, n=15):
        self.step(n)

    def actions(self, result="ok"):
        return self.db.q("SELECT * FROM actions WHERE result=? ORDER BY id", (result,))

    def incidents(self, **where):
        rows = self.db.q("SELECT * FROM incidents ORDER BY id")
        return [r for r in rows if all(r[k] == v for k, v in where.items())]

    def crit(self):
        return [n for n in self.notes if n[0] == "critical"]


def fleet(n=3):
    models = [["RTX 3090"] * 4, ["RTX 5080", "RTX 5080", "RTX 5060 Ti"], ["CMP 50HX"] * 3, ["RTX 5060 Ti"] * 4, ["RTX 3090"] * 2,
              ["RTX 3090", "CMP 50HX"], ["RTX 5080"] * 2, ["RTX 3090"] * 3]
    return [Rig(i + 1, f"rig{i + 1}", models[i % len(models)]) for i in range(n)]
