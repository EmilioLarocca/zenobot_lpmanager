"""Guarantees that the advisor can share the server, IP and Telegram token with zenobot_alerts."""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dlmm_advisor.config import Config, validate
from dlmm_advisor.net import Http, RateLimited
from dlmm_advisor.notify import Telegram
from dlmm_advisor.sources import Jupiter, Meteora, PriceFeed
from fake_world import POOL_A, POOL_B, WALLET, FakeHttp, World


class Resp:
    def __init__(self, code, data=None, headers=None):
        self.status_code, self._d, self.headers, self.text = code, data or {}, headers or {}, ""

    def json(self):
        return self._d


class TestOwnTelegramBot(unittest.TestCase):
    def test_conflict_409_turns_commands_off(self):
        from dlmm_advisor.net import ApiError
        from dlmm_advisor.notify import TokenConflict
        http = mock.Mock()
        http.get.side_effect = ApiError("api.telegram.org HTTP 409: Conflict: terminated by other getUpdates request")
        with self.assertRaises(TokenConflict):
            Telegram(http, "1:tok", "42").updates(None)

    def test_only_owner_is_answered(self):
        t = Telegram(mock.Mock(), "1:tok", "42")
        self.assertTrue(t.is_owner({"message": {"chat": {"id": 42}}}))
        self.assertFalse(t.is_owner({"message": {"chat": {"id": 99}}}))

    def test_commands(self):
        from dlmm_advisor.app import App
        w = World()
        cfg = Config(wallets=[WALLET], db_path=os.path.join(tempfile.mkdtemp(), "t.db"), telegram_enabled=True,
                     telegram_bot_token="1:x", telegram_chat_id="42")
        validate(cfg)
        app = App(cfg, http=FakeHttp(w))
        for cmd in ("/help", "/learn", "/params", "/status", f"/plan {POOL_A} 500", "/plan", "/nope"):
            n = len(getattr(w, "sent", []))
            app.handle_command(cmd)
            self.assertGreater(len(w.sent), n, cmd)
            for m in w.sent[n:]:
                self.assertNotIn(WALLET, m["text"])
                self.assertEqual(m["chat_id"], "42")

    def test_messages_go_only_to_owner(self):
        sent = []
        http = mock.Mock()
        http.post.side_effect = lambda url, body, **kw: sent.append((url, body))
        Telegram(http, "1:tok", "42").send("hello")
        url, body = sent[0]
        self.assertTrue(url.endswith("/sendMessage"))
        self.assertEqual(body["chat_id"], "42")
        self.assertNotIn("reply_markup", body)


class TestRateLimits(unittest.TestCase):
    def test_429_is_not_retried_and_pauses_host(self):
        h = Http({"api.jup.ag"}, rpm={"api.jup.ag": 600}, penalty_s={"api.jup.ag": 900})
        h.s.request = mock.Mock(return_value=Resp(429))
        with self.assertRaises(RateLimited):
            h.get("https://api.jup.ag/x")
        self.assertEqual(h.s.request.call_count, 1)          # no retry storm
        with self.assertRaises(RateLimited):
            h.get("https://api.jup.ag/y")
        self.assertEqual(h.s.request.call_count, 1)          # paused: no network call at all
        self.assertGreater(h.blocked_for("api.jup.ag"), 800)

    def test_budget_spacing(self):
        h = Http({"api.jup.ag"}, rpm={"api.jup.ag": 600})    # 1 call / 0.1 s
        h.s.request = mock.Mock(return_value=Resp(200, {"ok": 1}))
        t = time.monotonic()
        for _ in range(4):
            h.get("https://api.jup.ag/x")
        self.assertGreaterEqual(time.monotonic() - t, 0.29)

    def test_jupiter_budget_hard_cap(self):
        c = Config(jup_rpm=500)
        validate(c)
        self.assertLessEqual(c.jup_rpm, 12)

    def test_falls_back_to_meteora_when_jupiter_paused(self):
        w = World()
        fh = FakeHttp(w)
        jup = Jupiter(fh, "https://api.jup.ag/_datapi/v2/charts")
        jup.candles = mock.Mock(side_effect=RateLimited("api.jup.ag HTTP 429"))
        met = Meteora(fh, "https://dlmm.datapi.meteora.ag")
        feed = PriceFeed(jup, met, source="jup")
        cs, src = feed.candles(met.pool(POOL_A), "15m", 100)
        self.assertEqual(src, "meteora")
        self.assertGreater(len(cs), 50)

    def test_jupiter_usage_is_small(self):
        w = World()
        fh = FakeHttp(w)
        jup = Jupiter(fh, "https://api.jup.ag/_datapi/v2/charts")
        met = Meteora(fh, "https://dlmm.datapi.meteora.ag")
        feed = PriceFeed(jup, met, source="jup")
        n0 = sum("jup.ag" in u for u in fh.calls)
        cs, src = feed.candles(met.pool(POOL_A), "15m", 300)   # SOL pair: one call (quote=native)
        self.assertEqual(src, "jupiter")
        self.assertEqual(sum("jup.ag" in u for u in fh.calls) - n0, 1)
        cs, src = feed.candles(met.pool(POOL_B), "15m", 300, end=int(time.time()) - 30 * 86400)
        self.assertEqual(src, "meteora")                       # history never uses Jupiter first


class TestWholeRunJupiterBudget(unittest.TestCase):
    def test_learning_plus_report_jupiter_calls(self):
        from dlmm_advisor.app import App
        w = World()
        fh = FakeHttp(w)
        cfg = Config(wallets=[WALLET], db_path=os.path.join(tempfile.mkdtemp(), "t.db"))
        validate(cfg)
        app = App(cfg, http=fh)
        app.learn()
        jup_learn = sum("jup.ag" in u for u in fh.calls)
        app.analyze()
        jup_report = sum("jup.ag" in u for u in fh.calls) - jup_learn
        print(f"\nJupiter calls: learning {jup_learn}, one live check {jup_report}; "
              f"Meteora calls total {sum('meteora' in u for u in fh.calls)}")
        self.assertEqual(jup_learn, 0)
        self.assertEqual(jup_report, 0)          # Meteora-only by default

    def test_meteora_only_never_touches_jupiter_and_is_incremental(self):
        from dlmm_advisor.app import App
        w = World()
        fh = FakeHttp(w)
        cfg = Config(wallets=[WALLET], db_path=os.path.join(tempfile.mkdtemp(), "t.db"))
        validate(cfg)
        self.assertNotIn("api.jup.ag", cfg.allowed_hosts)
        app = App(cfg, http=fh)
        app.analyze()
        first = sum("ohlcv" in u for u in fh.calls)
        app.analyze()                            # next 5-minute check
        second = sum("ohlcv" in u for u in fh.calls) - first
        print(f"\nMeteora OHLCV calls: first check {first}, each later check {second} (2 pools)")
        self.assertLessEqual(second, 2)          # one small call per pool
        self.assertFalse(any("jup.ag" in u for u in fh.calls))
        cs, src = app.feed.candles(app.met.pool(POOL_A), "15m", 300)
        self.assertEqual(src, "meteora")
        self.assertGreaterEqual(len(cs), 250)    # full history still available from the cache


if __name__ == "__main__":
    unittest.main()


class TestJupiterOverIPv6(unittest.TestCase):
    def test_ipv6_adapter_mounted_and_falls_back(self):
        import requests
        from dlmm_advisor.net import SourceAddressAdapter
        h = Http({"api.jup.ag"}, rpm={"api.jup.ag": 6000}, ipv6_hosts={"api.jup.ag": "::"})
        self.assertIsInstance(h.s.get_adapter("https://api.jup.ag/x"), SourceAddressAdapter)
        self.assertNotIsInstance(h.s.get_adapter("https://dlmm.datapi.meteora.ag/x"), SourceAddressAdapter)
        calls = []

        def fake(method, url, **kw):
            calls.append(type(h.s.get_adapter(url)).__name__)
            if len(calls) == 1:
                raise requests.ConnectionError("Network is unreachable")
            return Resp(200, {"ok": 1})
        h.s.request = fake
        self.assertEqual(h.get("https://api.jup.ag/x"), {"ok": 1})
        self.assertEqual(calls, ["SourceAddressAdapter", "HTTPAdapter"])   # IPv6 tried, then IPv4
        self.assertIs(h.ipv6["api.jup.ag"], False)

    def test_ipv6_success_is_recorded(self):
        h = Http({"api.jup.ag"}, rpm={"api.jup.ag": 6000}, ipv6_hosts={"api.jup.ag": "::"})
        h.s.request = mock.Mock(return_value=Resp(200, {"ok": 1}))
        h.get("https://api.jup.ag/x")
        self.assertIs(h.ipv6["api.jup.ag"], True)


class TestIPv6Logging(unittest.TestCase):
    def test_other_hosts_not_marked_ipv6(self):
        h = Http({"api.jup.ag", "dlmm.datapi.meteora.ag"}, rpm={"dlmm.datapi.meteora.ag": 6000},
                 ipv6_hosts={"api.jup.ag": "::"})
        h.s.request = mock.Mock(return_value=Resp(200, {"ok": 1}))
        h.get("https://dlmm.datapi.meteora.ag/x")
        self.assertNotIn("dlmm.datapi.meteora.ag", h.ipv6)


class TestLearnCommandNeverBlocks(unittest.TestCase):
    def test_learn_while_learning_replies_immediately(self):
        import threading
        from dlmm_advisor.app import App
        w = World()
        cfg = Config(wallets=[WALLET], db_path=os.path.join(tempfile.mkdtemp(), "t.db"), telegram_enabled=True,
                     telegram_bot_token="1:x", telegram_chat_id="42")
        validate(cfg)
        app = App(cfg, http=FakeHttp(w))
        gate = threading.Event()
        real = app.learner.collect

        def slow_collect(wallet):
            app.learner.progress = {"running": True, "phase": "pools", "pool": 3, "total": 9, "added": 12, "started": time.time()}
            gate.wait(5)
            app.learner.progress = {"running": False}
            return real(wallet)
        app.learner.collect = slow_collect
        self.assertTrue(app.start_learning())
        time.sleep(0.2)
        n = len(getattr(w, "sent", []))
        t = time.time()
        app.handle_command("/learn")
        app.handle_command("/status")
        self.assertLess(time.time() - t, 3)                      # did not wait for learning
        texts = [m["text"] for m in w.sent[n:]]
        self.assertTrue(any("pool 3/9" in x for x in texts))
        self.assertTrue(any("Learning in progress" in x for x in texts))
        gate.set()
        for _ in range(50):
            if any("Learning finished" in m["text"] for m in w.sent):
                break
            time.sleep(0.1)
        self.assertTrue(any("Learning finished" in m["text"] for m in w.sent))


class TestLearnPhases(unittest.TestCase):
    def test_status_before_pool_counting(self):
        from dlmm_advisor.app import App
        cfg = Config(wallets=[WALLET], db_path=os.path.join(tempfile.mkdtemp(), "t.db"))
        validate(cfg)
        app = App(cfg, http=FakeHttp(World()))
        app.learner.progress = {"running": True, "phase": "loading your list of closed positions from Meteora",
                                "started": time.time()}
        self.assertIn("loading your list", app.learning_status())
        app.learn()
        self.assertEqual(app.learning_status(), "")
