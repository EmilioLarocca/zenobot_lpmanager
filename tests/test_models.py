"""Candle cache, volume-based fees with saturation, USD measurement, pool-type rules, validation."""
import math
import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dlmm_advisor.app import App
from dlmm_advisor.config import Config, validate
from dlmm_advisor.learner import regime_params
from dlmm_advisor.model import VolumeFees, fit_saturation
from fake_world import POOL_A, POOL_SOL, WALLET, FakeHttp, World


def make(world, **kw):
    cfg = Config(wallets=[WALLET], db_path=os.path.join(tempfile.mkdtemp(), "t.db"), **kw)
    validate(cfg)
    return App(cfg, http=FakeHttp(world))


class TestCandleCache(unittest.TestCase):
    def test_second_learn_downloads_no_candles(self):
        w = World()
        app = make(w)
        app.learn()
        first = sum("ohlcv" in u for u in app.http.calls)
        app.store.reset_learning()                       # forget the analysis, keep the candles
        n = len(app.http.calls)
        p = app.learn()
        again = sum("ohlcv" in u for u in app.http.calls[n:])
        print(f"\nOHLCV downloads: first learn {first}, re-learn after reset {again}")
        self.assertGreater(first, 10)
        self.assertLessEqual(again, 3)                   # only the SOL/USD tail near 'now' at most
        self.assertGreater(p["n_sim"], 30)


class TestFees(unittest.TestCase):
    def test_saturation_fit_recovers_pool_depth(self):
        rnd = random.Random(1)
        B = 400.0
        pts = []
        for _ in range(30):
            L = rnd.choice([50, 100, 200, 400, 800, 1600])
            pts.append((L, 0.002 * L / (L + B) * math.exp(rnd.gauss(0, 0.1))))
        b, fitted = fit_saturation(pts)
        self.assertTrue(fitted)
        self.assertTrue(B / 2 < b < B * 2, b)
        self.assertEqual(fit_saturation(pts[:3]), (None, False))               # too few positions
        self.assertEqual(fit_saturation([(100, 1)] * 6), (None, False))         # no variety in size

    def test_diminishing_returns(self):
        f = VolumeFees([1.0], 1.0, dep=1000, L0=50.0, b=50.0)                # others hold as much as you
        self.assertAlmostEqual(f.ratio_for(50.0), 1.0)
        self.assertAlmostEqual(f.ratio_for(100.0), (100 / 150) / (50 / 100), 6)   # 2x liquidity: x1.33, not x2
        self.assertAlmostEqual(VolumeFees([1.0], 1, 1000, 50.0, None).ratio_for(100.0), 2.0)   # proportional
        self.assertAlmostEqual(VolumeFees([1.0], 1, 1000, 50.0, 0.0).ratio_for(100.0), 1.0)    # you own the bin

    def test_replays_use_volume_and_match_real_fees(self):
        w = World()
        app = make(w)
        p = app.learn()
        sims = [s for s in app.store.samples() if s.get("sim")]
        self.assertGreater(sum(s.get("fee_model") == "volume" for s in sims), len(sims) * 0.8)
        self.assertLess(p["calibration"]["median_abs_err_pp"], 1.0)


class TestUsd(unittest.TestCase):
    def test_sol_pairs_measured_in_usd(self):
        w = World()
        app = make(w)
        app.learn()
        a = [s for s in app.store.samples() if s.get("pool") == POOL_A and s.get("sim")]
        self.assertTrue(a and all(s["measured_in"] == "usd" for s in a))
        self.assertEqual(app.store.get("sol_usd_pool")[0], POOL_SOL)
        q = make(World(), measure_in="quote")
        q.learn()
        a2 = [s for s in q.store.samples() if s.get("pool") == POOL_A and s.get("sim")]
        self.assertTrue(all(s["measured_in"] == "quote" for s in a2))


class TestPoolTypesAndValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = make(World())
        cls.p = cls.app.learn()

    def test_pool_type_groups(self):
        groups = [k for k in self.p["regimes"] if k.startswith("vol:")]
        self.assertTrue(groups)
        vc = groups[0].split("|")[0][4:]
        rp = regime_params(self.p, "range", self.app.cfg, vc)
        self.assertTrue(rp["learned"])
        self.assertIsNotNone(rp["group"])

    def test_validation_present(self):
        v = self.p["validation"]
        self.assertGreater(v.get("test_n", 0), 5)
        self.assertTrue(any(x.startswith("Out-of-sample") for x in self.p["insights"]))

    def test_rules_that_failed_validation_are_not_used(self):
        p = dict(self.p)
        p["validation"] = {"width": {"gain_pp": -1.0}, "exit": {"gain_pp": -0.5}}
        rp = regime_params(p, "range", self.app.cfg)
        self.assertIn("range width", rp["not_used"])
        self.assertIn("stop and exit timing", rp["not_used"])
        self.assertEqual(rp["stop_loss_pct"], self.app.cfg.default_stop_loss_pct)




class TestModelUpgrade(unittest.TestCase):
    def test_old_results_are_redone(self):
        w = World()
        app = make(w)
        app.learn()
        s = next(x for x in app.store.samples() if x.get("sim"))
        old = {k: v for k, v in s.items() if k not in ("v", "fee_model", "measured_in")}
        app.store.put_sample(s["address"], s["pool"], s["closed"], old)          # looks like a v1 result
        from dlmm_advisor.learner import MODEL_VERSION
        app.store.set(f"migration:model_v{MODEL_VERSION}", False)
        app.learn()
        again = next(x for x in app.store.samples() if x["address"] == s["address"])
        self.assertEqual(again.get("v"), MODEL_VERSION)
        self.assertIn("fee_model", again)


if __name__ == "__main__":
    unittest.main()
