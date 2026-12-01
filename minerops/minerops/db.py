"""SQLite persistence: rigs, GPUs, samples, baselines, incidents, actions, OC backups, knowledge base."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS rigs (
  key TEXT PRIMARY KEY, farm_id INTEGER, worker_id INTEGER, name TEXT,
  first_seen REAL, last_seen REAL, last_online REAL, expected_gpus INTEGER DEFAULT 0,
  miner TEXT, ssh_host TEXT, health REAL DEFAULT 100, state TEXT);
CREATE TABLE IF NOT EXISTS gpus (
  rig_key TEXT, idx INTEGER, bus INTEGER, model TEXT, first_seen REAL, last_seen REAL,
  masked INTEGER DEFAULT 0, masked_reason TEXT, masked_at REAL,
  PRIMARY KEY (rig_key, idx));
CREATE TABLE IF NOT EXISTS samples (
  ts REAL, rig_key TEXT, gpu_idx INTEGER, hash REAL, temp REAL, memtemp REAL, fan REAL, power REAL,
  accepted INTEGER, rejected INTEGER);
CREATE INDEX IF NOT EXISTS samples_rig_ts ON samples (rig_key, gpu_idx, ts);
CREATE TABLE IF NOT EXISTS baselines (
  rig_key TEXT, gpu_idx INTEGER, metric TEXT, mean REAL, var REAL, n INTEGER, updated REAL,
  PRIMARY KEY (rig_key, gpu_idx, metric));
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT, rig_key TEXT, gpu_idx INTEGER, category TEXT, signature TEXT,
  severity TEXT, status TEXT, opened REAL, updated REAL, closed REAL, summary TEXT, evidence TEXT,
  step INTEGER DEFAULT 0, next_at REAL DEFAULT 0, source TEXT DEFAULT 'rules', diagnosis TEXT,
  hash_before REAL, hash_after REAL, absent INTEGER DEFAULT 0, notified REAL DEFAULT 0, resolution TEXT);
CREATE INDEX IF NOT EXISTS incidents_status ON incidents (status);
CREATE TABLE IF NOT EXISTS actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, incident_id INTEGER, rig_key TEXT, gpu_idx INTEGER, action TEXT,
  params TEXT, ts REAL, result TEXT, message TEXT, verify_at REAL, verified INTEGER, verify_detail TEXT,
  hash_before REAL, hash_after REAL, temp_before REAL, temp_after REAL, power_before REAL, power_after REAL,
  accepted_before INTEGER, backup_id INTEGER, disruptive INTEGER DEFAULT 0, signature TEXT, validation INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS actions_rig_ts ON actions (rig_key, ts);
CREATE TABLE IF NOT EXISTS oc_backups (
  id INTEGER PRIMARY KEY AUTOINCREMENT, rig_key TEXT, ts REAL, data TEXT, reason TEXT, restored REAL);
CREATE TABLE IF NOT EXISTS stable_oc (rig_key TEXT, gpu_idx INTEGER, data TEXT, ts REAL, PRIMARY KEY (rig_key, gpu_idx));
CREATE TABLE IF NOT EXISTS knowledge (
  signature TEXT, action TEXT, attempts INTEGER DEFAULT 0, successes INTEGER DEFAULT 0, last_used REAL,
  note TEXT, PRIMARY KEY (signature, action));
CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, severity TEXT, title TEXT, body TEXT, sent INTEGER, channels TEXT);
CREATE TABLE IF NOT EXISTS events (ts REAL, level TEXT, message TEXT);
"""


class DB:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            if path != ":memory:":
                self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    # ---------------------------------------------------------------- helpers
    def x(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, tuple(args))
            self.conn.commit()
            return cur

    def q(self, sql: str, args: Iterable[Any] = ()) -> List[Dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, tuple(args)).fetchall()]

    def q1(self, sql: str, args: Iterable[Any] = ()) -> Optional[Dict[str, Any]]:
        r = self.q(sql, args)
        return r[0] if r else None

    def many(self, sql: str, rows: List[Iterable[Any]]) -> None:
        with self.lock:
            self.conn.executemany(sql, rows)
            self.conn.commit()

    # ---------------------------------------------------------------- kv
    def kv_get(self, key: str, default: Any = None) -> Any:
        r = self.q1("SELECT value FROM kv WHERE key=?", (key,))
        if r is None:
            return default
        try:
            return json.loads(r["value"])
        except ValueError:
            return r["value"]

    def kv_set(self, key: str, value: Any) -> None:
        self.x("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, json.dumps(value)))

    def event(self, level: str, message: str) -> None:
        self.x("INSERT INTO events VALUES(?,?,?)", (time.time(), level, message))

    # ---------------------------------------------------------------- maintenance
    def backup(self, dest: str) -> None:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with self.lock:
            b = sqlite3.connect(dest)
            self.conn.backup(b)
            b.close()

    def prune(self, now: float, sample_days: float = 7, event_days: float = 60) -> None:
        self.x("DELETE FROM samples WHERE ts<?", (now - sample_days * 86400,))
        self.x("DELETE FROM events WHERE ts<?", (now - event_days * 86400,))
        self.x("DELETE FROM notifications WHERE ts<?", (now - event_days * 86400,))
