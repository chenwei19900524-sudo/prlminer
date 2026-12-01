"""Dashboard + JSON API. GET endpoints are read-only; POST endpoints need the admin token
(header X-Admin-Token). Bind to localhost / the Tailscale address only."""
from __future__ import annotations

import hmac
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, List, Tuple
from urllib.parse import parse_qs, urlparse

from . import report

STATIC = os.path.join(os.path.dirname(__file__), "static")


def make_handler(engine, token: str):
    class H(BaseHTTPRequestHandler):
        server_version = "minerops"

        def log_message(self, *a):  # quiet
            pass

        def _send(self, code: int, body: Any, ctype: str = "application/json; charset=utf-8") -> None:
            data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body, ensure_ascii=False, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self):
            self._send(204, b"")

        def do_GET(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            p = u.path.rstrip("/") or "/"
            try:
                if p in ("/", "/index.html"):
                    return self._file("dashboard.html", "text/html; charset=utf-8")
                if p == "/embed.js":
                    return self._file("embed.js", "application/javascript; charset=utf-8")
                if p == "/healthz":
                    # liveness of the patrol loop itself (a HiveOS outage is reported, not "fixed" by restarting us)
                    age = engine.clock() - max(engine.last_patrol, engine.started)
                    ok = age < 5 * max(engine.cfg.float("hiveos", "interval"), 60)
                    return self._send(200 if ok else 503, {"ok": ok, "last_patrol_age": round(age, 1),
                                                           "hive_failures": engine.hive_fail,
                                                           "last_patrol_ok": engine.db.kv_get("last_patrol_ok")})
                routes = {
                    "/api/overview": lambda: report.overview(engine),
                    "/api/rigs": lambda: report.rigs_view(engine),
                    "/api/incidents": lambda: report.incidents_view(engine, qs.get("status", ["open"])[0]),
                    "/api/actions": lambda: report.actions_view(engine, int(qs.get("limit", ["200"])[0])),
                    "/api/faulty-gpus": lambda: report.faulty_gpus(engine),
                    "/api/kb": lambda: report.kb_view(engine),
                    "/api/events": lambda: engine.db.q("SELECT * FROM events ORDER BY ts DESC LIMIT 200"),
                    "/api/report": lambda: {"markdown": report.daily_report(engine)},
                }
                if p in routes:
                    return self._send(200, routes[p]())
                self._send(404, {"error": "not found"})
            except Exception as e:  # noqa: BLE001
                self._send(500, {"error": str(e)})

        def _file(self, name: str, ctype: str) -> None:
            with open(os.path.join(STATIC, name), "rb") as f:
                self._send(200, f.read(), ctype)

        def do_POST(self):
            if not token or not hmac.compare_digest(self.headers.get("X-Admin-Token", ""), token):
                return self._send(401, {"error": "需要管理令牌 (admin_token)"})
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            except ValueError:
                return self._send(400, {"error": "bad json"})
            p = urlparse(self.path).path.rstrip("/")
            who = f"web {self.client_address[0]}"
            try:
                if p == "/api/ai":
                    engine.set_ai(bool(body.get("enabled")), who)
                elif p == "/api/estop":
                    engine.set_estop(bool(body.get("on")), who)
                elif p == "/api/mode":
                    if body.get("canary_rigs") is not None:
                        names = body["canary_rigs"]
                        keys = [r.key for r in engine.rigs.values() if r.name in names or r.key in names]
                        engine.db.kv_set("canary_rigs", keys)
                    engine.set_mode(str(body.get("mode")), f"（{who}）")
                elif p == "/api/unmask":
                    engine.unmask_gpu(str(body["rig_key"]), int(body["gpu"]))
                elif p == "/api/thermal-release":
                    engine.release_thermal_hold(str(body["rig_key"]), who)
                else:
                    return self._send(404, {"error": "not found"})
            except (KeyError, ValueError) as e:
                return self._send(400, {"error": str(e)})
            self._send(200, report.overview(engine))

    return H


def parse_listen(s: str) -> Tuple[str, int]:
    host, _, port = s.rpartition(":")
    return host or "127.0.0.1", int(port)


def serve(engine, cfg) -> List[ThreadingHTTPServer]:
    token = cfg.get("web", "admin_token")
    servers = []
    for addr in [cfg.get("web", "listen")] + cfg.list("web", "extra_listen"):
        try:
            srv = ThreadingHTTPServer(parse_listen(addr), make_handler(engine, token))
        except OSError as e:
            engine.db.event("warn", f"Web 监听 {addr} 失败: {e}")
            continue
        threading.Thread(target=srv.serve_forever, name=f"web-{addr}", daemon=True).start()
        servers.append(srv)
    return servers
