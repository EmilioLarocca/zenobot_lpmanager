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
from . import chains as range_ext
from .report import advice_text, closed_card, digest_text, extension_card, params_text
from .scalps import scalps_text
from .shapes import ShapeReader
from .sources import Jupiter, Meteora, PriceFeed, SolUsd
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
            rpm={jup_host: cfg.jup_rpm, met_host: cfg.meteora_live_rpm},
            penalty_s={jup_host: cfg.jup_penalty_minutes * 60, met_host: 300},
            extra_headers=headers,
            ipv6_hosts={jup_host: cfg.jup_ipv6_source} if cfg.jup_ipv6 and cfg.uses_jupiter else None)
        # learning gets its OWN client and budget, so background learning never delays live checks or commands
        self.http_learn = http or Http({met_host}, rpm={met_host: cfg.meteora_rpm}, penalty_s={met_host: 300})
        self.store = Store(cfg.db_path)
        self.met = Meteora(self.http, cfg.meteora_base, cache=self.store)
        self.met_learn = Meteora(self.http_learn, cfg.meteora_base, cache=self.store)
        self.jup = Jupiter(self.http, cfg.jup_base)
        self.feed = PriceFeed(self.jup if cfg.uses_jupiter else None, self.met, cfg.price_source, cfg.history_price_source,
                              live_ttl=max(60, cfg.poll_minutes * 60 - 30))
        self.learner = Learner(cfg, self.met_learn, self.feed, self.store)
        self.learner.met_live = self.met
        self.learner.solusd = SolUsd(self.met_learn, self.store)
        if cfg.read_shapes:
            rpc_host = urlparse(cfg.rpc_url).hostname
            self.http_rpc = http or Http({rpc_host}, rpm={rpc_host: cfg.rpc_rpm}, penalty_s={rpc_host: 120})
            self.learner.shapes = ShapeReader(self.http_rpc, cfg.rpc_url)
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
        self._cmd_slots = threading.BoundedSemaphore(3)
        self._recent_lock = threading.Lock()
        self._started = now()

    # ------------------------------------------------------------------ actions
    def learn(self, wait: bool = True) -> dict | None:
        """wait=False: if a learning pass is already running, return the latest params immediately."""
        if not self._learn_lock.acquire(blocking=wait):
            return self.store.latest_params()
        try:
            return self._learn()
        finally:
            self._learn_lock.release()

    def start_learning(self, notify_done: bool = True) -> bool:
        """Learn in a background thread. Returns False if a pass is already running."""
        if self._learn_lock.locked():
            return False
        self.learner.progress = {"running": True, "phase": "starting", "started": time.time()}

        def _bg():
            try:
                p = self.learn(wait=False)
                if notify_done and p and not self.learner.progress.get("running"):
                    lines = [f"✅ <b>Learning finished</b>: {p.get('n', 0)} closed positions analysed, "
                             f"{p.get('n_sim', 0)} replayed. Send /params for the full rules."]
                    val = [x for x in p.get("insights", []) if x.startswith("Out-of-sample")]
                    lines += ["• " + esc(x) for x in [x for x in p.get("insights", []) if x not in val][:3]]
                    lines += ["🧪 " + esc(x) for x in val]
                    self.notify("\n".join(lines))
            except Exception:
                log.exception("background learning failed (will retry at the daily digest)")
        threading.Thread(target=_bg, daemon=True, name="learn").start()
        return True

    def learning_status(self) -> str:
        pr = self.learner.progress
        if not pr.get("running"):
            return ""
        mins = (time.time() - pr.get("started", time.time())) / 60
        if pr.get("phase") != "pools":
            return f"Learning in progress: {pr.get('phase', 'starting')} ({mins:.0f} min so far)."
        return (f"Learning in progress: pool {pr.get('pool', 0)}/{pr.get('total', 0)}, "
                f"{pr.get('added', 0)} new closed positions analysed ({mins:.0f} min so far).")

    def _learn(self) -> dict:
        self.learner.progress = {"running": True, "phase": "starting", "started": time.time()}
        try:
            self.learner.migrate_model()
            self.learner.migrate_scalps()
            added = 0
            for w in self.cfg.wallets:
                added += len(self.learner.collect(w))
            self.learner.progress.update(phase="computing the rules from all analysed positions")
            since = now() - self.cfg.learn_days_back * 86400
            params = aggregate(self.store.samples(since), self.cfg, self.store.get("open_meta", []))
            params["new_samples"] = added
            self.store.save_params(params)
            log.info("learning done: %d new closed positions, %d usable", added, params["n_sim"])
            return params
        finally:
            self.learner.progress = {"running": False}

    def analyze(self) -> list[Advice]:
        params = self.store.latest_params()
        out, meta = [], []
        for w in self.cfg.wallets:
            out += self.advisor.analyze_wallet(w, params)
            meta += self.advisor.last_open
        self.store.set("open_meta", meta)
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
        new = open_now - before
        self.store.set("open_positions", sorted(open_now))
        self._check_recent_closes()            # first, so a just-closed position is known
        if before and new:
            ext = self._extension_targets()
            for a in advices:
                if a.position in new and a.position not in ext:   # extensions get their own card
                    self.notify("🆕 <b>New position detected</b>\n" + advice_text(a, html=True))
        return advices

    CARD_DELAY_S = 180   # wait a little: a range extension (reopen with the same edge) may follow the close

    def _check_recent_closes(self) -> None:
        """Every check: one cheap call for pools with positions closed in the last day. Anything new is
        analysed right away (scalps included) and reported with a card a few minutes later, once it is
        clear whether it was a real trade or just a step of a range extension."""
        if not self._recent_lock.acquire(blocking=False):
            return
        try:
            self.learner.migrate_scalps()
            fresh: list[dict] = []
            for w in self.cfg.wallets:
                fresh += self.learner.recent_collect(w)
            open_meta = self.store.get("open_meta", [])
            if fresh:
                params = aggregate(self.store.samples(now() - self.cfg.learn_days_back * 86400), self.cfg, open_meta)
                params["new_samples"] = len(fresh)
                self.store.save_params(params)
            pending = self.store.get("pending_cards", [])
            for smp in fresh:
                if smp.get("skip") == "error" or (smp.get("closed") or 0) < self._started - 600:
                    continue   # only report what closed while the advisor was running
                pending.append({"address": smp["address"], "due": max(now(), (smp.get("closed") or 0) + self.CARD_DELAY_S)})
            due = [p for p in pending if p["due"] <= now()]
            if due:
                self._send_cards([p["address"] for p in due], open_meta)
            self.store.set("pending_cards", [p for p in pending if p["due"] > now()])
        except ApiError as e:
            log.debug("recent closes check: %s", e)
        finally:
            self._recent_lock.release()

    def _extension_targets(self) -> set[str]:
        """Open positions that continue a just-closed one (range extension)."""
        recent = [x for x in self.store.samples(now() - 86400) if x.get("created") and x.get("closed")]
        links = range_ext.find_links(recent, self.store.get("open_meta", []), self.cfg.chain_gap_minutes)
        return {nxt for nxt, _ in links.values()}

    def _send_cards(self, addresses: list[str], open_meta: list[dict]) -> None:
        samples = self.store.samples(now() - self.cfg.learn_days_back * 86400)
        by_addr = {s["address"]: s for s in samples}
        timed = [s for s in samples if s.get("created") and s.get("closed")]
        links, combined = range_ext.combine(timed, open_meta, self.cfg.chain_gap_minutes)
        link_to = range_ext.find_links(timed, open_meta, self.cfg.chain_gap_minutes)
        nxt_meta = {x["address"]: x for x in timed + list(open_meta)}
        params = self.store.latest_params()
        for addr in addresses:
            smp = by_addr.get(addr)
            if not smp:
                continue
            if addr in links:
                nxt, direction = link_to[addr]
                self.notify(extension_card(smp, nxt_meta.get(nxt, {}), direction))
                continue
            if addr in combined:
                smp = {**smp, **combined[addr], "chained": True}
            self.notify(closed_card(smp, params))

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
            self.start_learning(notify_done=True)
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
                # each command runs on its own so a slow one never blocks the others
                threading.Thread(target=self._safe_command, args=(text,), daemon=True).start()

    def _safe_command(self, text: str) -> None:
        with self._cmd_slots:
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
                        "new position\n/learn: re-learn from closed positions\n/params: show learned rules\n"
                        "/scalps: what your quick scalps teach")
        elif cmd == "/status":
            n = len(self.store.get("open_positions", []))
            self.notify(f"🔎 Analysing{f' {n}' if n else ''} open positions…")
            adv = self.analyze()
            st = self.learning_status()
            body = "\n\n".join(advice_text(a, html=True) for a in adv) or "No open positions."
            self.notify(body + (f"\n\n⏳ {esc(st)} Rules still use defaults until it finishes." if st else ""))
        elif cmd == "/plan":
            if len(parts) < 2:
                self.notify("Usage: /plan &lt;pool address&gt; [capital in USD]")
                return
            cap = float(parts[2]) if len(parts) > 2 else None
            self.notify(advice_text(self.advisor.plan(parts[1], cap, self.store.latest_params()), html=True))
        elif cmd == "/learn":
            st = self.learning_status()
            if st:
                self.notify(f"⏳ {esc(st)}\nI'll message you when it's done.")
            elif self.start_learning(notify_done=True):
                self.notify("⏳ Learning from closed positions started. Send /learn again to see progress. "
                            "I'll message you when it's done.")
            else:
                self.notify("⏳ Learning is starting up. Send /learn again in a minute to see progress.")
        elif cmd == "/scalps":
            p = self.store.latest_params() or {}
            self.notify(scalps_text(p.get("scalps"), html=True))
        elif cmd == "/params":
            st = self.learning_status()
            self.notify((f"⏳ {esc(st)}\n\n" if st else "") + params_text(self.store.latest_params(), html=True))
        else:
            self.notify("Unknown command. Send /help.")
