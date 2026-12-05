from __future__ import annotations

import logging
import time

from .net import ApiError, Http, RateLimited

log = logging.getLogger(__name__)

API = "https://api.telegram.org"

COMMANDS = [
    ("status", "Analyse all open positions now"),
    ("plan", "Plan a new position: /plan <pool> [capital]"),
    ("learn", "Re-learn from closed positions"),
    ("params", "Show the learned rules"),
    ("scalps", "What your quick scalps teach"),
    ("help", "List commands"),
]


class TokenConflict(RuntimeError):
    """Another program is reading updates with this token (e.g. it is zenobot's token)."""


class Telegram:
    """Client for the advisor's OWN bot (never zenobot's: install + startup checks enforce it).

    Only the owner chat (TELEGRAM_CHAT_ID) is answered; every other chat is ignored.
    """

    def __init__(self, http: Http, token: str, chat_id: str, tag: str = ""):
        self.http = http
        self.token = token
        self.chat_id = str(chat_id)
        self.tag = tag

    def _url(self, method: str) -> str:
        return f"{API}/bot{self.token}/{method}"

    def send(self, text: str) -> bool:
        if self.tag:
            text = f"<i>{self.tag}</i>\n{text}"
        ok = True
        for chunk in _chunks(text, 3900):
            ok &= self._send_one(chunk)
        return ok

    def _send_one(self, chunk: str) -> bool:
        body = {"chat_id": self.chat_id, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": True}
        for attempt in range(2):
            try:
                self.http.post(self._url("sendMessage"), body)
                return True
            except RateLimited:
                wait = self.http.blocked_for("api.telegram.org")
                if attempt == 0 and wait < 120:
                    time.sleep(wait + 1)
                    continue
                log.error("telegram flood limit: message dropped")
                return False
            except ApiError as e:
                log.error("telegram send failed: %s", e)
                return False
        return False

    def me(self) -> dict:
        return self.http.get(self._url("getMe"))

    def set_commands(self) -> None:
        try:
            self.http.post(self._url("setMyCommands"),
                           {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})
        except ApiError as e:
            log.warning("could not register the command menu: %s", e)

    def updates(self, offset: int | None, timeout: int = 50) -> list[dict]:
        params = {"timeout": timeout, "allowed_updates": '["message"]'}
        if offset is not None:
            params["offset"] = offset
        try:
            d = self.http.get(self._url("getUpdates"), params, timeout=timeout + 15, retries=0)
        except ApiError as e:
            if "409" in str(e):
                raise TokenConflict("another program is reading updates for this bot token") from e
            raise
        res = d.get("result") if isinstance(d, dict) else None
        return res if isinstance(res, list) else []

    def is_owner(self, update: dict) -> bool:
        chat = (update.get("message") or {}).get("chat") or {}
        return str(chat.get("id")) == self.chat_id


def _chunks(text: str, n: int):
    buf = ""
    for line in text.split("\n"):
        if len(buf) + len(line) + 1 > n:
            if buf:
                yield buf
            buf = line[:n]
        else:
            buf = f"{buf}\n{line}" if buf else line
    if buf:
        yield buf
