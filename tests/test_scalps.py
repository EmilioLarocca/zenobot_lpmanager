"""Scalps: recognised automatically, analysed after closing, reported with a card, kept apart."""
import os
import sys
import tempfile
import unittest
import random

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dlmm_advisor.app import App
from dlmm_advisor.config import Config, validate
from dlmm_advisor.scalps import scalps_text
from fake_world import NOW, POOL_A, WALLET, FakeHttp, World


def make(world):
    cfg = Config(wallets=[WALLET], db_path=os.path.join(tempfile.mkdtemp(), "t.db"), telegram_enabled=True,
                 telegram_bot_token="1:x", telegram_chat_id="42")
    validate(cfg)
    return App(cfg, http=FakeHttp(world))


class TestScalps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.w = World()
        cls.app = make(cls.w)
        cls.p = cls.app.learn()
        cls.n_scalps = sum(1 for d in cls.w.closed[POOL_A] if d["positionAddress"].startswith("Scl"))

    def test_recognised_and_kept_apart(self):
        sp = self.p["scalps"]
        self.assertEqual(sp["n"], self.n_scalps)
        swing_total = sum(len(v) for v in self.w.closed.values()) - self.n_scalps
        self.assertEqual(self.p["n"], swing_total)            # swing rules exclude scalps
        kinds = {s["address"]: s.get("kind") for s in self.app.store.samples()}
        self.assertTrue(all(kinds[d["positionAddress"]] == "scalp" for d in self.w.closed[POOL_A]
                            if d["positionAddress"].startswith("Scl")))

    def test_context_and_insights(self):
        scal = [s for s in self.app.store.samples() if s.get("kind") == "scalp"]
        with_ctx = [s for s in scal if s.get("vol_5m") is not None]
        self.assertGreater(len(with_ctx), len(scal) * 0.8)
        self.assertTrue(all(s["bins"] == 17 for s in scal))
        sp = self.p["scalps"]
        self.assertTrue(any("volume" in x.lower() for x in sp["insights"]))
        self.assertTrue(any("Held" in x for x in sp["insights"]))     # longer holds lose in this world
        print("\n" + scalps_text(sp))

    def test_card_after_close(self):
        w = World()
        app = make(w)
        app.learn()
        app._started = NOW - 1000
        n = len(getattr(w, "sent", []))
        w.add_scalp(POOL_A, NOW - 400, 45, random.Random(3))
        app._check_recent_closes()
        texts = [m["text"] for m in w.sent[n:]]
        self.assertEqual(len(texts), 1)
        self.assertIn("Scalp closed", texts[0])
        self.assertIn("Held 45s", texts[0])
        self.assertNotIn(WALLET, texts[0])
        print("\n" + texts[0])
        app._check_recent_closes()                                    # nothing new: no repeat
        self.assertEqual(len(w.sent) - n, 1)

    def test_old_closes_are_not_reported(self):
        w = World()
        app = make(w)
        app._started = NOW
        n = len(getattr(w, "sent", []))
        app._check_recent_closes()                                    # first run finds the whole history
        self.assertEqual(len(getattr(w, "sent", [])) - n, 0)

    def test_migration_reanalyses_old_short_positions(self):
        w = World()
        app = make(w)
        d = w.closed[POOL_A][[x["positionAddress"].startswith("Scl") for x in w.closed[POOL_A]].index(True)]
        app.store.put_sample(d["positionAddress"], POOL_A, d["closedAt"],
                             {"address": d["positionAddress"], "pool": POOL_A, "created": d["createdAt"],
                              "closed": d["closedAt"], "skip": "too short or no price data"})
        app.store.set(f"poolsig:180:{POOL_A}", "stale")
        app.learn()
        s = next(x for x in app.store.samples() if x["address"] == d["positionAddress"])
        self.assertEqual(s.get("kind"), "scalp")


if __name__ == "__main__":
    unittest.main()


class TestRangeExtensions(unittest.TestCase):
    def test_extends(self):
        from dlmm_advisor.chains import extends
        a = {"lower_bin": -8, "upper_bin": 8, "min_price": 0.96, "max_price": 1.04, "bin_step": 50}
        self.assertEqual(extends(a, {**a, "upper_bin": 20, "max_price": 1.10}), "up")
        self.assertEqual(extends(a, {**a, "lower_bin": -20, "min_price": 0.90}), "down")
        self.assertIsNone(extends(a, {**a, "lower_bin": 0, "upper_bin": 20, "min_price": 1.0, "max_price": 1.1}))
        p = {"lower_bin": None, "upper_bin": None, "min_price": 0.96, "max_price": 1.04, "bin_step": 50}
        self.assertEqual(extends(p, {**p, "min_price": 0.9601, "max_price": 1.12}), "up")   # by price, no bin ids

    def _chain_world(self):
        w = World()
        rs = random.Random(5)
        t0 = NOW - 3 * 86400
        a = w.add_scalp(POOL_A, t0, 240, rs)                    # 4-minute step: price ran above the range
        b = w.add_scalp(POOL_A, t0 + 300, 600, rs)              # reopened 1 min later, same bottom, higher top
        b.update({"minPrice": a["minPrice"], "maxPrice": str(float(a["maxPrice"]) * 1.08),
                  "lowerBinId": -8, "upperBinId": 24, "closedAt": t0 + 300 + 6 * 3600})   # then held 6h
        return w, a, b

    def test_learning_merges_extension(self):
        w, a, b = self._chain_world()
        app = make(w)
        p = app.learn()
        self.assertEqual(p["range_extensions"], {"links": 1, "chains": 1})
        scalps = sum(1 for v in w.closed.values() for d in v if d["positionAddress"].startswith("Scl"))
        self.assertEqual(p["scalps"]["n"], scalps - 2)          # neither the step nor the 6h trade is a scalp
        self.assertTrue(any("range extensions" in x for x in p["insights"]))

    def test_card_says_extension_not_scalp(self):
        w = World()
        app = make(w)
        app.learn()
        app._started = NOW - 3000
        rs = random.Random(9)
        a = w.add_scalp(POOL_A, NOW - 1200, 180, rs)
        app.store.set("open_meta", [{"address": "NewPos1111111111111111111111111111111111111", "pool": POOL_A,
                                     "created": NOW - 1200 + 240, "bin_step": 50, "min_price": float(a["minPrice"]),
                                     "max_price": float(a["maxPrice"]) * 1.1, "lower_bin": -8, "upper_bin": 26}])
        n = len(getattr(w, "sent", []))
        app._check_recent_closes()
        texts = [m["text"] for m in w.sent[n:]]
        self.assertEqual(len(texts), 1)
        self.assertIn("Range extended up", texts[0])
        self.assertNotIn("Scalp closed", texts[0])
        print("\n" + texts[0])
