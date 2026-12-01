"""Optional Codex analysis for complex faults. Runs in a background thread with a hard timeout.
If Codex is missing, logged out, or out of quota, minerops keeps running on local rules only.
Codex output is advisory: only an action from the authorized whitelist can be taken, and it still
goes through the safety guard."""
from __future__ import annotations

import json
import os
import queue
import re
import shlex
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Optional

from .config import Config
from .safety import ACTIONS

PROMPT = """You are the diagnostic assistant of an unattended GPU mining farm operations system.
Analyse the fault below and answer with ONE JSON object only, no prose, of the form:
{{"diagnosis": "<short Chinese explanation>", "fault_class": "gpu|rig|network|pool|batch|hardware",
  "action": "<one of: {actions}>", "gpu_idx": <int or -1>, "confidence": <0..1>, "hardware_suspected": <true|false>}}
Rules: never suggest changing wallets, pools, fees, flight sheets, BIOS, SSH, Tailscale or network configuration.
Prefer "notify_human" when a hardware fault is likely or you are unsure.

FAULT CONTEXT:
{context}
"""


class Codex:
    def __init__(self, cfg: Config, on_result: Callable[[int, Dict[str, Any]], None], runner=None, clock=time.time):
        self.cfg, self.on_result, self.clock = cfg, on_result, clock
        self.runner = runner or self._run
        self.q: "queue.Queue[tuple]" = queue.Queue()
        self.calls: list = []
        self.unavailable_until = 0.0
        self.last_error = ""
        self.thread: Optional[threading.Thread] = None

    @property
    def enabled(self) -> bool:
        v = self.cfg.get("codex", "enabled").lower()
        if v in ("false", "0", "no", "off"):
            return False
        if v == "auto":
            exe = shlex.split(self.cfg.get("codex", "command"))[0]
            return any(os.access(os.path.join(p, exe), os.X_OK) for p in os.environ.get("PATH", "").split(":")) or os.path.isabs(exe)
        return True

    def available(self) -> bool:
        now = self.clock()
        if not self.enabled or now < self.unavailable_until:
            return False
        self.calls = [t for t in self.calls if now - t < 3600]
        return len(self.calls) < self.cfg.int("codex", "max_calls_per_hour")

    def submit(self, incident_id: int, context: Dict[str, Any]) -> bool:
        if not self.available():
            return False
        self.calls.append(self.clock())
        self.q.put((incident_id, context))
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._loop, name="codex", daemon=True)
            self.thread.start()
        return True

    def _loop(self) -> None:
        while True:
            try:
                iid, ctx = self.q.get(timeout=5)
            except queue.Empty:
                return
            self.process(iid, ctx)

    def process(self, iid: int, ctx: Dict[str, Any]) -> None:
        prompt = PROMPT.format(actions=", ".join(sorted(ACTIONS)), context=json.dumps(ctx, ensure_ascii=False, indent=1)[:12000])
        try:
            out = self.runner(prompt, self.cfg.float("codex", "timeout"))
            res = parse_answer(out)
        except Exception as e:  # noqa: BLE001
            self.last_error = str(e)[:300]
            low = self.last_error.lower()
            backoff = 3 * 3600 if any(k in low for k in ("quota", "rate limit", "usage limit", "login", "unauthorized", "401", "429")) else 1800
            self.unavailable_until = self.clock() + backoff
            res = {"error": self.last_error}
        self.on_result(iid, res)

    def _run(self, prompt: str, timeout: float) -> str:
        cmd = shlex.split(self.cfg.get("codex", "command"))
        with tempfile.TemporaryDirectory() as d:
            last = os.path.join(d, "last.txt")
            args = cmd[:-1] + ["--output-last-message", last, cmd[-1]] if cmd[-1] == "-" else cmd + ["--output-last-message", last]
            p = subprocess.run(args, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=d)
            if p.returncode != 0:
                raise RuntimeError(f"codex exit {p.returncode}: {(p.stderr or p.stdout)[-300:]}")
            if os.path.exists(last):
                with open(last) as f:
                    return f.read()
            return p.stdout


def parse_answer(text: str) -> Dict[str, Any]:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("codex returned no JSON")
    d = json.loads(m.group(0))
    act = str(d.get("action", "notify_human"))
    if act not in ACTIONS:
        d["rejected_action"] = act
        act = "notify_human"
    d["action"] = act
    try:
        d["gpu_idx"] = int(d.get("gpu_idx", -1))
    except (TypeError, ValueError):
        d["gpu_idx"] = -1
    d["diagnosis"] = str(d.get("diagnosis", ""))[:500]
    return d
