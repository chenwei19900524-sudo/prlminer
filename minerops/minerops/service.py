"""Long-running service: schedules HiveOS (60 s) and F2Pool (10 min) patrols, SSH deep checks, verification,
daily reports, DB backups; talks to systemd (READY / WATCHDOG)."""
from __future__ import annotations

import glob
import logging
import logging.handlers
import os
import signal
import socket
import sys
import time

from . import __version__, report
from .config import Config
from .engine import Engine
from .f2pool import F2PoolClient
from .hiveos import HiveClient
from .sshexec import SSH
from .web import serve

log = logging.getLogger("minerops")


def sd_notify(msg: str) -> None:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except OSError:
        pass


def setup_logging(cfg: Config) -> None:
    root = logging.getLogger("minerops")
    root.setLevel(cfg.get("general", "log_level").upper())
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    h = logging.StreamHandler(sys.stderr)
    h.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    root.addHandler(h)
    d = cfg.get("general", "log_dir")
    try:
        os.makedirs(d, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(os.path.join(d, "minerops.log"), maxBytes=10 << 20, backupCount=10)
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError as e:
        log.warning("file logging disabled: %s", e)


def build_engine(cfg: Config) -> Engine:
    hive = HiveClient(cfg.get("hiveos", "api"), cfg.get("hiveos", "token"), cfg.int("hiveos", "max_requests_per_minute"),
                      cfg.float("hiveos", "timeout"))
    f2 = None
    if cfg.get("f2pool", "api_secret") and cfg.list("f2pool", "accounts"):
        f2 = F2PoolClient(cfg.get("f2pool", "api"), cfg.get("f2pool", "api_secret"), cfg.get("f2pool", "currency"))
    ssh = SSH(cfg)
    return Engine(cfg, hive=hive, f2pool=f2, ssh=ssh)


def backup_db(engine: Engine, keep: int = 14) -> str:
    d = os.path.join(engine.cfg.get("general", "state_dir"), "backups")
    dest = os.path.join(d, time.strftime("minerops-%Y%m%d-%H%M.db"))
    engine.db.backup(dest)
    files = sorted(glob.glob(os.path.join(d, "minerops-*.db")))
    for f in files[:-keep]:
        try:
            os.remove(f)
        except OSError:
            pass
    return dest


def run(cfg: Config) -> int:
    setup_logging(cfg)
    engine = build_engine(cfg)
    if not cfg.get("hiveos", "token"):
        log.error("no HiveOS token configured: set [hiveos] token or HIVE_TOKEN / import_env")
        engine.db.event("critical", "未配置 HiveOS API 令牌")
    servers = serve(engine, cfg)
    log.info("minerops %s started, mode=%s ai=%s estop=%s, web=%s", __version__, engine.guard.mode, engine.guard.ai_enabled,
             engine.guard.estop, [s.server_address for s in servers])
    engine.db.event("info", f"服务启动 v{__version__}，阶段 {engine.guard.mode}")
    stop = {"flag": False}

    def _term(*_a):
        stop["flag"] = True
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    sd_notify("READY=1")
    hive_iv = max(5.0, cfg.float("hiveos", "interval"))
    pool_iv = max(5.0, cfg.float("f2pool", "interval"))
    next_hive = next_pool = time.time()
    next_prune = time.time() + 600
    while not stop["flag"]:
        now = time.time()
        try:
            if now >= next_pool and engine.f2pool:
                next_pool = now + pool_iv
                engine.pool_patrol()
            if now >= next_hive:
                next_hive = now + hive_iv
                t0 = time.time()
                engine.patrol()
                log.debug("patrol %.1fs", time.time() - t0)
            if now >= next_prune:
                next_prune = now + 3600
                engine.db.prune(now)
            last_bk = engine.db.kv_get("last_backup", 0) or 0
            if now - last_bk > 86400:
                p = backup_db(engine)
                engine.db.kv_set("last_backup", now)
                log.info("database backup %s", p)
            lt = time.localtime(now)
            today = time.strftime("%Y-%m-%d", lt)
            if lt.tm_hour == cfg.int("notify", "daily_report_hour") and engine.db.kv_get("last_report_date") != today:
                text = report.daily_report(engine)
                path = report.save_report(engine, text)
                engine.notifier.notify("info", "矿场 AI 运维日报", text, immediate=True)
                engine.db.kv_set("last_report_date", today)
                log.info("daily report %s", path)
        except Exception:  # noqa: BLE001 - the loop must survive anything
            log.exception("main loop error")
            engine.db.event("warn", "主循环异常（已自动继续）")
        sd_notify("WATCHDOG=1")
        sd_notify(f"STATUS=mode={engine.guard.mode} last_patrol={int(time.time() - engine.last_patrol_ok)}s ago")
        time.sleep(1.0)
    log.info("stopping")
    sd_notify("STOPPING=1")
    for s in servers:
        s.shutdown()
    return 0
