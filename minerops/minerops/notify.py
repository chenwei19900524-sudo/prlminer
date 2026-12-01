"""Notifications: Telegram, ServerChan (方糖), WeCom, DingTalk, Feishu, generic webhook.
critical -> immediately; warn/info -> collected into the daily report."""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable, List, Optional, Tuple

from .config import Config
from .db import DB


def _post(url: str, payload, form: bool = False, timeout: float = 15) -> None:
    if form:
        data = urllib.parse.urlencode(payload).encode()
        hdr = {"Content-Type": "application/x-www-form-urlencoded"}
    else:
        data = json.dumps(payload).encode()
        hdr = {"Content-Type": "application/json"}
    req = urllib.request.Request(url, data=data, headers=hdr, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        r.read()


class Notifier:
    def __init__(self, cfg: Config, db: DB, clock=time.time, sender: Optional[Callable[[str, str, str], List[str]]] = None):
        self.cfg, self.db, self.clock = cfg, db, clock
        self.sender = sender or self._send_all
        self.lock = threading.Lock()

    def channels(self) -> List[Tuple[str, Callable[[str, str], None]]]:
        c = self.cfg
        ch: List[Tuple[str, Callable[[str, str], None]]] = []
        if c.get("notify", "telegram_bot_token") and c.get("notify", "telegram_chat_id"):
            tok, chat = c.get("notify", "telegram_bot_token"), c.get("notify", "telegram_chat_id")
            ch.append(("telegram", lambda t, b: _post(f"https://api.telegram.org/bot{tok}/sendMessage",
                                                      {"chat_id": chat, "text": f"{t}\n\n{b}"[:4000]})))
        if c.get("notify", "serverchan_key"):
            key = c.get("notify", "serverchan_key")
            ch.append(("serverchan", lambda t, b: _post(f"https://sctapi.ftqq.com/{key}.send", {"title": t[:32], "desp": b}, form=True)))
        if c.get("notify", "wecom_webhook"):
            u = c.get("notify", "wecom_webhook")
            ch.append(("wecom", lambda t, b: _post(u, {"msgtype": "markdown", "markdown": {"content": f"**{t}**\n{b}"[:4000]}})))
        if c.get("notify", "dingtalk_webhook"):
            u = c.get("notify", "dingtalk_webhook")
            ch.append(("dingtalk", lambda t, b: _post(u, {"msgtype": "markdown", "markdown": {"title": t, "text": f"### {t}\n{b}"}})))
        if c.get("notify", "feishu_webhook"):
            u = c.get("notify", "feishu_webhook")
            ch.append(("feishu", lambda t, b: _post(u, {"msg_type": "text", "content": {"text": f"{t}\n{b}"}})))
        if c.get("notify", "webhook_url"):
            u = c.get("notify", "webhook_url")
            ch.append(("webhook", lambda t, b: _post(u, {"title": t, "body": b, "source": "minerops"})))
        return ch

    def _send_all(self, severity: str, title: str, body: str) -> List[str]:
        ok = []
        for name, fn in self.channels():
            try:
                fn(f"[{severity.upper()}] {title}", body)
                ok.append(name)
            except Exception:  # noqa: BLE001
                pass
        return ok

    def notify(self, severity: str, title: str, body: str, immediate: Optional[bool] = None) -> None:
        immediate = severity == "critical" if immediate is None else immediate
        sent: List[str] = []
        if immediate:
            with self.lock:
                sent = self.sender(severity, title, body)
        self.db.x("INSERT INTO notifications(ts, severity, title, body, sent, channels) VALUES(?,?,?,?,?,?)",
                  (self.clock(), severity, title, body, 1 if sent else 0, ",".join(sent)))
