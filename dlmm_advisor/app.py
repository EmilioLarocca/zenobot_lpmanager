"""Wiring + the 24/7 loop."""
from __future__ import annotations

import logging
import signal
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .advisor import Advice, Advisor
from .config import Config
from .learner import Learner, aggregate
from .net import BROWSER_UA, ApiError, Http
from .notify import Telegram, TokenConflict
from .report import advice_text, digest_text, params_text
from .sources import Jupiter, Meteora, PriceFeed
from .store import Store
from .util import esc, mask, now
from urllib.parse import urlparse

log = logging.getLogger("dlmm_advisor")


class App:
    def __init__(self, cfg: Config, http: Http | None = None):
        self.cfg = cfg
        jup_host = urlparse(cfg.jup_base).hostname
        met_host = urlparse(cfg.meteora_base).hostname
        headers = {jup_host: {"User-Agent": BROWSER_UA}}
        if cfg.jup_api_key:
            headers[jup_host]["x-api-key"] = cfg.jup_api_key
        self.http = http or Http(
            cfg.allowed_hosts - {"api.telegram.org"},
            rpm={jup_host: cfg.jup_rpm, met_host: cfg.meteora_rpm},
            penalty_s={jup_host: cfg.jup_penalty_minutes * 60, met_host: 300},
            extra_headers=headers,
            ipv6_hosts={jup_host: cfg.jup_ipv6_source} if cfg.jup_ipv6 and cfg.uses_jupiter else None)
        self.met = Meteora(self.http, cfg.meteora_base)
        self.jup = Jupiter(self.http, cfg.jup_base)
        self.feed = PriceFeed(self.jup if cfg.uses_jupiter else None, self.met, cfg.price_source, cfg.history_price_source,
                              live_ttl=max(60, cfg.poll_minutes * 60 - 30))
        self.store = Store(cfg.db_path)
        self.learner = Learner(cfg, self.met, self.feed, self.store)
        self.advisor = Advisor(cfg, self.met, self.feed, self.store)
        # the advisor's OWN bot. Sending and command polling use separate sessions (two threads).
        tg_http = http or Http({"api.telegram.org"}, rpm={"api.telegram.org": 20}, penalty_s={"api.telegram.org": 30})
        poll_http = http or Http({"api.telegram.org"}, rpm={"api.telegram.org": 30}, penalty_s={"api.telegram.org": 30})
        self.tg = poll = None
        if cfg.telegram_enabled:
            self.tg = Telegram(tg_http, cfg.telegram_bot_token, cfg.telegram_chat_id, cfg.telegram_tag)
            poll = Telegram(poll_http, cfg.telegram_bot_token, cfg.telegram_chat_id)
        self.tg_poll = poll
        self._stop = threading.Event()
        self._learn_lock = threading.Lock()

    # ------------------------------------------------------------------ actions
    def learn(self, wait: bool = True) -> dict | None:
        """wait=False: if a learning pass is already running, return the latest params immediately."""
        if not self._learn_lock.acquire(blocking=wait):
            return self.store.latest_params()
        try:
            return self._learn()
        finally:
            self._learn_lock.release()

    def _learn(self) -> dict:
        added = 0
        for w in self.cfg.wallets:
            added += self.learner.collect(w)
        since = now() - self.cfg.learn_days_back * 86400
        params = aggregate(self.store.samples(since), self.cfg)
        params["new_samples"] = added
        self.store.save_params(params)
        log.info("learning done: %d new closed positions, %d usable", added, params["n_sim"])
        return params

    def analyze(self) -> list[Advice]:
        params = self.store.latest_params()
        out = []
        for w in self.cfg.wallets:
            out += self.advisor.analyze_wallet(w, params)
        return out

    def notify(self, text: str) -> None:
        if self.tg:
            self.tg.send(text)

    # ------------------------------------------------------------------ loop
    def tick(self) -> list[Advice]:
        advices = self.analyze()
        open_now = {a.position for a in advices}
        before = set(self.store.get("open_positions", []))
        for a in advices:
            m = a.metrics
            self.store.snapshot(a.position, a.pool, bool(m.get("in_range")), m.get("price", 0), m.get("pnl_pct", 0),
                                m.get("balance_usd", 0), a.action)
            self._maybe_alert(a)
        closed = before - open_now
        new = open_now - before
        self.store.set("open_positions", sorted(open_now))
        if before and new:
            for a in advices:
                if a.position in new:
                    self.notify("🆕 <b>New position detected</b>\n" + advice_text(a, html=True))
        if closed and before:
            log.info("%d position(s) closed: re-learning", len(closed))
            params = self.learn(wait=False) or {}
            msgs = [f"✅ <b>{len(closed)} position(s) closed</b>"]
            for addr in closed:
                s = next((x for x in self.store.samples() if x.get("address") == addr), None)
                if s:
                    msgs.append(esc(f"{s.get('pool_name', '')} {mask(addr)}: PnL {s.get('pnl_pct', 0):+.2f}% "
                                    f"(${s.get('pnl_usd', 0):,.2f}), fees ${s.get('fees_usd', 0):,.2f}, "
                                    f"held {s.get('hours', 0):.1f}h"))
            msgs.append("")
            msgs += ["• " + esc(x) for x in params.get("insights", [])[:4]]
            self.notify("\n".join(msgs))
        return advices

    def _maybe_alert(self, a: Advice) -> None:
        last = self.store.last_alert(a.position)
        prev_action = last[0] if last else "HOLD"
        changed = prev_action != a.action
        stale = last is not None and now() - last[1] >= self.cfg.repeat_urgent_hours * 3600
        send = False
        if a.urgency >= 2 and (changed or stale):
            send = True
        elif a.urgency == 1 and changed:
            send = True
        elif a.action == "HOLD" and changed and prev_action != "HOLD":
            send = True
        if send:
            self.notify(advice_text(a, html=True))
            self.store.set_alert(a.position, a.action)
        elif a.action == "HOLD" and last is None:
            self.store.set_alert(a.position, "HOLD")

    def _digest_due(self) -> bool:
        tz = ZoneInfo(self.cfg.timezone)
        t = datetime.now(tz)
        today = t.strftime("%Y-%m-%d")
        return t.hour >= self.cfg.digest_hour and self.store.get("last_digest") != today

    def digest(self, advices: list[Advice]) -> None:
        params = self.learn(wait=False)
        self.notify(digest_text(advices, params, html=True))
        self.store.set("last_digest", datetime.now(ZoneInfo(self.cfg.timezone)).strftime("%Y-%m-%d"))

    def run(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_: self._stop.set())
        signal.signal(signal.SIGINT, lambda *_: self._stop.set())
        log.info("starting: %d wallet(s) %s, every %d min, timeframe %s", len(self.cfg.wallets),
                 ", ".join(mask(w) for w in self.cfg.wallets), self.cfg.poll_minutes, self.cfg.timeframe)
        p = self.store.latest_params()
        if not p or now() - p.get("created", 0) > 86400:
            # learn in the background: monitoring starts immediately with the rules learned so far
            def _bg():
                try:
                    self.learn()
                except Exception:
                    log.exception("background learning failed (will retry at the daily digest)")
            threading.Thread(target=_bg, daemon=True, name="learn").start()
        if self.tg_poll and self.cfg.telegram_commands:
            self.tg_poll.set_commands()
            threading.Thread(target=self._commands, daemon=True, name="tg-commands").start()
        self.notify("▶️ DLMM advisor started (read-only). Send /help for commands.")
        failures = 0
        while not self._stop.is_set():
            started = time.time()
            try:
                advices = self.tick()
                if self.tg and self._digest_due():
                    self.digest(advices)
                failures = 0
            except ApiError as e:
                failures += 1
                log.warning("tick failed (%d): %s", failures, e)
            except Exception:
                failures += 1
                log.exception("tick crashed (%d)", failures)
            if failures == 5:
                self.notify("⚠️ DLMM advisor: 5 failed checks in a row (APIs down?). Still retrying.")
            wait = self.cfg.poll_minutes * 60 * (1 if failures < 3 else 2) - (time.time() - started)
            self._stop.wait(max(5, wait))
        log.info("stopped")

    # ------------------------------------------------------------------ telegram commands
    def _commands(self) -> None:
        offset = self.store.get("tg_offset")
        while not self._stop.is_set():
            try:
                ups = self.tg_poll.updates(offset)
            except TokenConflict:
                log.error("Telegram: another program is reading updates with this token. Commands are OFF. "
                          "Use a separate bot for the advisor (never zenobot's token).")
                return
            except ApiError as e:
                log.debug("getUpdates: %s", e)
                self._stop.wait(15)
                continue
            for u in ups:
                offset = u["update_id"] + 1
                self.store.set("tg_offset", offset)
                if not self.tg_poll.is_owner(u):
                    log.warning("ignored a message from an unknown chat")
                    continue
                text = ((u.get("message") or {}).get("text") or "").strip()
                try:
                    self.handle_command(text)
                except Exception as e:
                    log.exception("command failed")
                    self.notify(f"command failed: {esc(e)}")

    def handle_command(self, text: str) -> None:
        parts = text.split()
        if not parts:
            return
        cmd = parts[0].split("@")[0].lower()
        if cmd in ("/start", "/help"):
            self.notify("<b>Commands</b>\n/status: analyse all open positions\n/plan &lt;pool&gt; [capital]: plan a "
                        "new position\n/learn: re-learn from closed positions\n/params: show learned rules")
        elif cmd == "/status":
            adv = self.analyze()
            self.notify("\n\n".join(advice_text(a, html=True) for a in adv) or "No open positions.")
        elif cmd == "/plan":
            if len(parts) < 2:
                self.notify("Usage: /plan &lt;pool address&gt; [capital in USD]")
                return
            cap = float(parts[2]) if len(parts) > 2 else None
            self.notify(advice_text(self.advisor.plan(parts[1], cap, self.store.latest_params()), html=True))
        elif cmd == "/learn":
            self.notify("Learning from closed positions…")
            self.notify(params_text(self.learn(), html=True))
        elif cmd == "/params":
            self.notify(params_text(self.store.latest_params(), html=True))
        else:
            self.notify("Unknown command. Send /help.")
