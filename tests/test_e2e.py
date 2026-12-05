"""End-to-end against the fake world: learn -> analyse -> plan -> alerts."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dlmm_advisor.app import App
from dlmm_advisor.config import Config, validate
from dlmm_advisor.report import advice_text, digest_text, params_text
from fake_world import POOL_A, WALLET, FakeHttp, World

WORLD = World()


def make_app(tmp, **kw):
    cfg = Config(wallets=[WALLET], db_path=os.path.join(tmp, "t.db"), timeframe="15m", candles=300,
                 telegram_enabled=True, telegram_bot_token="1:x", telegram_chat_id="42", **kw)
    validate(cfg)
    return App(cfg, http=FakeHttp(WORLD))


class TestE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.app = make_app(cls.tmp)
        cls.params = cls.app.learn()

    def test_learn(self):
        p = self.params
        n_closed = sum(1 for v in WORLD.closed.values() for d in v if not d["positionAddress"].startswith("Scl"))
        self.assertEqual(p["n"], n_closed)
        self.assertGreater(p["n_sim"], n_closed * 0.8)
        a = p["regimes"]["all"]
        self.assertIn(a["oor_action"], ("hold", "exit", "rebalance"))
        self.assertIn("width_mult", a)
        # model must reproduce the fake world's PnL on the USD-quoted pool
        self.assertLess(p["calibration"]["median_abs_err_pp"], 1.0)
        print("\n" + params_text(p))

    def test_relearn_is_incremental(self):
        n = len(self.app.http.calls)
        p2 = self.app.learn()
        self.assertEqual(p2["new_samples"], 0)
        # unchanged pools are skipped entirely: only the portfolio list is fetched again
        self.assertLessEqual(len(self.app.http.calls) - n, 2)

    def test_meteora_window_adapts(self):
        from dlmm_advisor.learner import NATIVES
        from dlmm_advisor.sources import Meteora
        w = World()
        w.max_candles = 40                      # stricter than our 70-candle target: must adapt
        app = make_app(tempfile.mkdtemp())
        app.http = FakeHttp(w)
        app.learner.met = Meteora(app.http, "https://dlmm.datapi.meteora.ag")
        p = app.learn()
        self.assertGreater(p["n_sim"], p["n"] * 0.8)
        for nat, span in app.learner.met._span.items():
            self.assertLessEqual(span // dict(NATIVES)[nat], 40)

    def test_report(self):
        adv = self.app.analyze()
        self.assertEqual(len(adv), 2)
        for a in adv:
            self.assertIn(a.action, ("HOLD", "WATCH", "REBALANCE", "RESHAPE", "EXIT", "TAKE_PROFIT"))
            self.assertTrue(a.rec)
            txt = advice_text(a, html=True)
            self.assertNotIn(WALLET, txt)
            print("\n" + advice_text(a))

    def test_plan(self):
        a = self.app.advisor.plan(POOL_A, 1000, self.params)
        self.assertIn(a.action, ("ENTER", "ENTER_SMALL", "WAIT"))
        self.assertLess(a.rec["lower"], a.metrics["price"])
        print("\n" + advice_text(a))

    def test_tick_and_alerts(self):
        tmp = tempfile.mkdtemp()
        app = make_app(tmp)
        app.store.save_params(self.params)
        app.tick()
        first = len(getattr(WORLD, "sent", []))
        app.tick()  # same state: no duplicate low-urgency alerts
        second = len(getattr(WORLD, "sent", []))
        self.assertLessEqual(second - first, 2)
        for msg in getattr(WORLD, "sent", []):
            self.assertNotIn(WALLET, msg["text"])
            self.assertEqual(msg["chat_id"], "42")

    def test_digest(self):
        t = digest_text(self.app.analyze(), self.params)
        self.assertIn("digest", t)


if __name__ == "__main__":
    unittest.main()
