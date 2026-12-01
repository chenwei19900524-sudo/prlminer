"""Dashboard data and the daily report."""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List

from .db import DB
from .engine import ACTION_CN, OPEN_STATES
from .rules import CATEGORY_CN, FAULT_CLASS, PLAYBOOK

REAL = "action NOT IN ('notify_human') AND validation=0"


def success_rate(db: DB, since: float = 0) -> Dict[str, Any]:
    r = db.q1(f"SELECT COUNT(*) n, SUM(verified) ok FROM actions WHERE result='ok' AND verified IS NOT NULL AND {REAL} AND ts>=?", (since,))
    n, ok = int(r["n"] or 0), int(r["ok"] or 0)
    inc = db.q1("SELECT COUNT(*) n, SUM(CASE WHEN resolution LIKE '%后恢复' AND resolution!='自行恢复（未执行操作）' THEN 1 ELSE 0 END) fixed "
                "FROM incidents WHERE status='resolved' AND closed>=? AND id IN (SELECT incident_id FROM actions WHERE result='ok' AND action!='notify_human')",
                (since,))
    return {"actions_verified": n, "actions_ok": ok, "action_rate": (ok / n) if n else None,
            "incidents_acted": int(inc["n"] or 0), "incidents_fixed": int(inc["fixed"] or 0),
            "incident_rate": (int(inc["fixed"] or 0) / int(inc["n"])) if inc["n"] else None}


def overview(engine) -> Dict[str, Any]:
    db: DB = engine.db
    now = engine.clock()
    rigs = db.q("SELECT key, name, health, state, last_seen FROM rigs WHERE last_seen>?", (now - 3600,))
    states = [json.loads(r["state"]) for r in rigs if r["state"]]
    gpus = sum(len(s.get("gpus", [])) for s in states)
    open_inc = engine.open_incidents()
    faulty = faulty_gpus(engine)
    return {
        "now": now, "ai_enabled": engine.guard.ai_enabled, "estop": engine.guard.estop, "mode": engine.guard.mode,
        "mode_since": db.kv_get("mode_since"), "canary": [engine.rigs[k].name for k in engine.guard.canary_rigs() if k in engine.rigs],
        "batch_fault": db.kv_get("batch_fault_active", False), "pool_fault": db.kv_get("pool_fault_active", False),
        "rigs": len(rigs), "rigs_online": sum(1 for s in states if s.get("online")), "gpus": gpus, "faulty_gpus": len(faulty),
        "fleet_health": round(sum(r["health"] or 0 for r in rigs) / len(rigs), 1) if rigs else None,
        "open_incidents": len(open_inc), "escalated": sum(1 for i in open_inc if i["status"] == "escalated"),
        "success_7d": success_rate(db, now - 7 * 86400), "success_all": success_rate(db, 0),
        "last_patrol_ok": db.kv_get("last_patrol_ok"), "last_pool_ok": db.kv_get("last_pool_ok"),
        "codex": {"enabled": engine.codex.enabled, "available": engine.codex.available(), "last_error": engine.codex.last_error},
        "thermal_hold": list((db.kv_get("thermal_hold", {}) or {}).keys()),
        "validated": db.kv_get("validated", {}) or {},
    }


def rigs_view(engine) -> List[Dict[str, Any]]:
    out = []
    by: Dict[str, int] = {}
    for i in engine.open_incidents():
        by[i["rig_key"]] = by.get(i["rig_key"], 0) + 1
    for r in engine.db.q("SELECT key, name, health, state, ssh_host, last_seen, last_online FROM rigs ORDER BY health, name"):
        st = json.loads(r["state"]) if r["state"] else {}
        out.append({"key": r["key"], "name": r["name"], "health": r["health"], "open": by.get(r["key"], 0),
                    "last_online": r["last_online"], **st})
    return out


def _rig_name(engine, key: str) -> str:
    if key == "*":
        return "全场"
    r = engine.rigs.get(key)
    if r:
        return r.name
    row = engine.db.q1("SELECT name FROM rigs WHERE key=?", (key,))
    return row["name"] if row else key


def incidents_view(engine, status: str = "open", limit: int = 200) -> List[Dict[str, Any]]:
    if status == "open":
        rows = engine.open_incidents()
    else:
        rows = engine.db.q("SELECT * FROM incidents ORDER BY id DESC LIMIT ?", (limit,))
    out = []
    for i in rows:
        ladder = PLAYBOOK.get(i["category"], ["notify_human"])
        acts = engine.db.q("SELECT action, result, verified FROM actions WHERE incident_id=? ORDER BY id", (i["id"],))
        diag = json.loads(i["diagnosis"]).get("diagnosis") if i.get("diagnosis") else None
        out.append({"id": i["id"], "rig": _rig_name(engine, i["rig_key"]), "rig_key": i["rig_key"], "gpu": i["gpu_idx"],
                    "category": i["category"], "category_cn": CATEGORY_CN.get(i["category"], i["category"]),
                    "class": FAULT_CLASS.get(i["category"], ""), "severity": i["severity"], "status": i["status"],
                    "summary": i["summary"], "opened": i["opened"], "closed": i["closed"], "resolution": i["resolution"],
                    "step": i["step"], "ladder": [ACTION_CN.get(a, a) for a in ladder],
                    "progress": [{"action": ACTION_CN.get(a["action"], a["action"]), "result": a["result"], "verified": a["verified"]} for a in acts],
                    "diagnosis": diag, "source": i["source"], "hash_before": i["hash_before"], "hash_after": i["hash_after"]})
    return out


def actions_view(engine, limit: int = 200) -> List[Dict[str, Any]]:
    rows = engine.db.q("SELECT * FROM actions ORDER BY id DESC LIMIT ?", (limit,))
    out = []
    for a in rows:
        hb, ha = a["hash_before"], a["hash_after"]
        out.append({"id": a["id"], "ts": a["ts"], "incident": a["incident_id"], "rig": _rig_name(engine, a["rig_key"]), "gpu": a["gpu_idx"],
                    "action": a["action"], "action_cn": ACTION_CN.get(a["action"], a["action"]), "result": a["result"],
                    "message": a["message"], "verified": a["verified"], "verify_detail": a["verify_detail"],
                    "hash_before": hb, "hash_after": ha, "temp_before": a["temp_before"], "temp_after": a["temp_after"],
                    "power_before": a["power_before"], "power_after": a["power_after"], "validation": bool(a["validation"]), "verifiable": a["verify_at"] is not None,
                    "delta": ((ha - hb) / hb) if (hb and ha is not None) else None})
    return out


def faulty_gpus(engine) -> List[Dict[str, Any]]:
    out = []
    seen = set()
    for i in engine.open_incidents():
        if i["gpu_idx"] < 0:
            continue
        k = (i["rig_key"], i["gpu_idx"])
        row = engine.db.q1("SELECT model, bus FROM gpus WHERE rig_key=? AND idx=?", k)
        out.append({"rig": _rig_name(engine, i["rig_key"]), "rig_key": i["rig_key"], "gpu": i["gpu_idx"], "model": (row or {}).get("model"),
                    "bus": (row or {}).get("bus"), "fault": CATEGORY_CN.get(i["category"], i["category"]), "status": i["status"],
                    "since": i["opened"], "masked": False, "summary": i["summary"]})
        seen.add(k)
    for g in engine.db.q("SELECT * FROM gpus WHERE masked=1"):
        k = (g["rig_key"], g["idx"])
        if k in seen:
            for o in out:
                if (o["rig_key"], o["gpu"]) == k:
                    o["masked"] = True
            continue
        out.append({"rig": _rig_name(engine, g["rig_key"]), "rig_key": g["rig_key"], "gpu": g["idx"], "model": g["model"], "bus": g["bus"],
                    "fault": "已屏蔽", "status": "masked", "since": g["masked_at"], "masked": True, "summary": g["masked_reason"]})
    return out


def kb_view(engine) -> List[Dict[str, Any]]:
    rows = engine.db.q("SELECT * FROM knowledge ORDER BY attempts DESC")
    for r in rows:
        cat = r["signature"].split("|")[0]
        r["category_cn"] = CATEGORY_CN.get(cat, cat)
        r["action_cn"] = ACTION_CN.get(r["action"], r["action"])
        r["rate"] = r["successes"] / float(r["attempts"]) if r["attempts"] else None
    return rows


def daily_report(engine, hours: float = 24) -> str:
    db = engine.db
    now = engine.clock()
    since = now - hours * 3600
    ov = overview(engine)
    inc = db.q("SELECT * FROM incidents WHERE opened>=? OR (closed>=?) ORDER BY id", (since, since))
    acts = db.q("SELECT * FROM actions WHERE ts>=? AND result IN ('ok','fail') ORDER BY id", (since,))
    sr = success_rate(db, since)
    lines = [f"# 矿场 AI 运维日报 {time.strftime('%Y-%m-%d %H:%M', time.localtime(now))}", "",
             f"- 运行阶段：{ov['mode']}　AI 自动运维：{'开' if ov['ai_enabled'] else '关'}　紧急停止：{'是' if ov['estop'] else '否'}",
             f"- 矿机：{ov['rigs_online']}/{ov['rigs']} 在线，显卡 {ov['gpus']} 张，故障显卡 {ov['faulty_gpus']} 张",
             f"- 全场健康评分：{ov['fleet_health']}",
             f"- 过去 {int(hours)} 小时：新故障 {sum(1 for i in inc if i['opened'] >= since)} 起，自动操作 {len(acts)} 次，"
             f"验证成功率 {('%.0f%%' % (sr['action_rate'] * 100)) if sr['action_rate'] is not None else '-'}，"
             f"故障修复率 {('%.0f%%' % (sr['incident_rate'] * 100)) if sr['incident_rate'] is not None else '-'}", ""]
    by: Dict[str, int] = {}
    for i in inc:
        if i["opened"] >= since:
            by[CATEGORY_CN.get(i["category"], i["category"])] = by.get(CATEGORY_CN.get(i["category"], i["category"]), 0) + 1
    if by:
        lines += ["## 故障分类", ""] + [f"- {k}：{v}" for k, v in sorted(by.items(), key=lambda x: -x[1])] + [""]
    if acts:
        lines += ["## 自动修复记录", "", "| 时间 | 矿机 | GPU | 操作 | 结果 | 修复前算力 | 修复后算力 |", "|---|---|---|---|---|---|---|"]
        for a in acts[-60:]:
            res = {1: "✅", 0: "❌"}.get(a["verified"], "⏳") if a["result"] == "ok" else "执行失败"
            lines.append(f"| {time.strftime('%H:%M', time.localtime(a['ts']))} | {_rig_name(engine, a['rig_key'])} | "
                         f"{a['gpu_idx'] if a['gpu_idx'] >= 0 else '-'} | {ACTION_CN.get(a['action'], a['action'])} | {res} | "
                         f"{_fmt(a['hash_before'])} | {_fmt(a['hash_after'])} |")
        lines.append("")
    still = [i for i in engine.open_incidents() if i["status"] in ("escalated",)]
    if still:
        lines += ["## 需要人工处理", ""] + [f"- #{i['id']} {_rig_name(engine, i['rig_key'])}：{i['summary']}" for i in still] + [""]
    fg = faulty_gpus(engine)
    if fg:
        lines += ["## 故障显卡清单", ""] + [f"- {g['rig']} GPU{g['gpu']} {g['model'] or ''}：{g['fault']}{'（已屏蔽）' if g['masked'] else ''}" for g in fg] + [""]
    return "\n".join(lines)


def _fmt(v) -> str:
    if v is None:
        return "-"
    for unit, div in (("T", 1e12), ("G", 1e9), ("M", 1e6), ("k", 1e3)):
        if abs(v) >= div:
            return f"{v / div:.2f}{unit}"
    return f"{v:.2f}"


def save_report(engine, text: str) -> str:
    d = os.path.join(engine.cfg.get("general", "state_dir"), "reports")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, time.strftime("%Y-%m-%d.md", time.localtime(engine.clock())))
    with open(p, "w") as f:
        f.write(text)
    return p
