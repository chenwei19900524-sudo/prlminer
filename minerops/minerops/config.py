"""Configuration: INI file (/etc/minerops/minerops.conf) + environment overrides.

Existing credentials are reused: HIVE_TOKEN / HIVEOS_TOKEN / HIVE_API_TOKEN, F2POOL_API_SECRET / F2POOL_TOKEN,
either from the environment or from an existing monitor's .env file named in [general] import_env.
"""
from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional

DEFAULT_PATH = os.environ.get("MINEROPS_CONF", "/etc/minerops/minerops.conf")

DEFAULTS = {
    "general": {
        "import_env": "",
        "state_dir": "/var/lib/minerops",
        "log_dir": "/var/log/minerops",
        "log_level": "INFO",
    },
    "hiveos": {
        "token": "",
        "api": "https://api2.hiveos.farm/api/v2",
        "farm_ids": "",
        "interval": "60",
        "max_requests_per_minute": "20",
        "timeout": "20",
    },
    "f2pool": {
        "api_secret": "",
        "api": "https://api.f2pool.com",
        "accounts": "",
        "currency": "pearl",
        "interval": "600",
    },
    "ssh": {
        "enabled": "true",
        "user": "root",
        "port": "22",
        "identity_file": "",
        "use_tailscale": "true",
        "host_map": "",
        "deep_check_interval": "300",
        "connect_timeout": "8",
        "command_timeout": "40",
        "parallel": "4",
    },
    "ops": {
        "ai_enabled": "true",
        "initial_mode": "observe",
        "auto_promote": "true",
        "observe_hours": "1",
        "stage_hours": "12",
        "canary_rigs": "",
        "canary_count": "2",
        "canary_validation": "true",
        "thermal_protection_always": "true",
        "max_restarts_per_rig": "2",
        "restart_window_min": "30",
        "max_concurrent_disruptive": "2",
        "min_seconds_between_reboots": "120",
        "max_fleet_fraction_in_remediation": "0.15",
        "batch_fault_fraction": "0.3",
        "batch_fault_min_rigs": "3",
        "pool_fault_fraction": "0.5",
        "verify_delay": "300",
        "verify_delay_reboot": "600",
        "temp_warn": "80",
        "temp_crit": "88",
        "memtemp_warn": "100",
        "memtemp_crit": "108",
        "overheat_sustain_sec": "180",
        "reject_ratio_warn": "0.05",
        "hash_drop_ratio": "0.7",
        "offline_grace_sec": "300",
        "stale_share_sec": "1200",
        "managed_rigs": "",
        "excluded_rigs": "",
    },
    "codex": {
        "enabled": "auto",
        "command": "codex exec --skip-git-repo-check --sandbox read-only -",
        "timeout": "180",
        "max_calls_per_hour": "6",
    },
    "notify": {
        "webhook_url": "",
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "serverchan_key": "",
        "wecom_webhook": "",
        "dingtalk_webhook": "",
        "feishu_webhook": "",
        "daily_report_hour": "9",
        "repeat_critical_min": "60",
    },
    "web": {
        "listen": "127.0.0.1:8787",
        "extra_listen": "",
        "admin_token": "",
    },
}


def _bool(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _list(v: str) -> List[str]:
    return [x.strip() for x in str(v).replace(";", ",").split(",") if x.strip()]


def load_env_file(path: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[7:].strip()
                out[k] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


ENV_ALIASES = {
    ("hiveos", "token"): ["MINEROPS_HIVE_TOKEN", "HIVE_TOKEN", "HIVEOS_TOKEN", "HIVE_API_TOKEN", "HIVEOS_API_TOKEN"],
    ("hiveos", "farm_ids"): ["MINEROPS_HIVE_FARM_IDS", "HIVE_FARM_ID", "HIVE_FARM_IDS", "HIVEOS_FARM_ID"],
    ("hiveos", "api"): ["MINEROPS_HIVE_API"],
    ("f2pool", "api_secret"): ["MINEROPS_F2POOL_SECRET", "F2POOL_API_SECRET", "F2POOL_TOKEN", "F2P_API_SECRET"],
    ("f2pool", "accounts"): ["MINEROPS_F2POOL_ACCOUNTS", "F2POOL_ACCOUNT", "F2POOL_ACCOUNTS", "F2POOL_USER"],
    ("f2pool", "api"): ["MINEROPS_F2POOL_API"],
    ("f2pool", "currency"): ["MINEROPS_F2POOL_CURRENCY", "F2POOL_CURRENCY"],
    ("web", "admin_token"): ["MINEROPS_ADMIN_TOKEN"],
    ("notify", "telegram_bot_token"): ["TELEGRAM_BOT_TOKEN"],
    ("notify", "telegram_chat_id"): ["TELEGRAM_CHAT_ID"],
    ("notify", "serverchan_key"): ["SERVERCHAN_KEY", "SCKEY"],
    ("notify", "webhook_url"): ["MINEROPS_WEBHOOK_URL"],
}


@dataclass
class Config:
    raw: Dict[str, Dict[str, str]] = field(default_factory=dict)
    path: Optional[str] = None

    def get(self, sec: str, key: str) -> str:
        return self.raw.get(sec, {}).get(key, DEFAULTS.get(sec, {}).get(key, ""))

    def int(self, sec: str, key: str) -> int:
        return int(float(self.get(sec, key)))

    def float(self, sec: str, key: str) -> float:
        return float(self.get(sec, key))

    def bool(self, sec: str, key: str) -> bool:
        return _bool(self.get(sec, key))

    def list(self, sec: str, key: str) -> List[str]:
        return _list(self.get(sec, key))

    def map(self, sec: str, key: str) -> Dict[str, str]:
        out = {}
        for item in self.list(sec, key):
            if "=" in item:
                k, v = item.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def set(self, sec: str, key: str, value: str) -> None:
        self.raw.setdefault(sec, {})[key] = str(value)

    @property
    def db_path(self) -> str:
        return os.path.join(self.get("general", "state_dir"), "minerops.db")


def load(path: Optional[str] = None, env: Optional[Dict[str, str]] = None) -> Config:
    path = path or DEFAULT_PATH
    raw: Dict[str, Dict[str, str]] = {s: dict(v) for s, v in DEFAULTS.items()}
    cp = configparser.ConfigParser(interpolation=None)
    if os.path.exists(path):
        cp.read(path)
        for sec in cp.sections():
            raw.setdefault(sec, {}).update({k: v for k, v in cp.items(sec)})
    env = dict(os.environ if env is None else env)
    imp = raw["general"].get("import_env", "")
    for p in _list(imp):
        file_env = load_env_file(p)
        for k, v in file_env.items():
            env.setdefault(k, v)
    for (sec, key), names in ENV_ALIASES.items():
        explicit = [n for n in names if n.startswith("MINEROPS_") and env.get(n)]
        if explicit:                      # MINEROPS_* always wins
            raw[sec][key] = env[explicit[0]]
            continue
        if raw[sec].get(key):
            continue
        for n in names:
            if env.get(n):
                raw[sec][key] = env[n]
                break
    return Config(raw=raw, path=path)
