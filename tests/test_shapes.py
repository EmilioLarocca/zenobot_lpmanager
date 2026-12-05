"""Liquidity shapes read from transactions, and the shape-aware replay model."""
import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dlmm_advisor.app import App
from dlmm_advisor.config import Config, validate
from dlmm_advisor.model import RangeModel
from dlmm_advisor.shapes import _disc, b58decode, b58encode, decode_instruction
from fake_world import WALLET, FakeHttp, World


def make(world, **kw):
    cfg = Config(wallets=[WALLET], db_path=os.path.join(tempfile.mkdtemp(), "t.db"), **kw)
    validate(cfg)
    return App(cfg, http=FakeHttp(world))


class TestDecoding(unittest.TestCase):
    def test_base58_roundtrip(self):
        for b in (b"", b"\x00\x00abc", bytes(range(40))):
            self.assertEqual(b58decode(b58encode(b)), b)

    def test_strategy_layouts(self):
        d = decode_instruction(_disc("add_liquidity_by_strategy") + struct.pack("<QQiiiiB", 5, 7, 100, 3, 80, 148, 4))
        self.assertEqual((d["shape"], d["lower_bin"], d["upper_bin"], d["active_bin"]), ("curve", 80, 148, 100))
        d = decode_instruction(_disc("add_liquidity_by_strategy_one_side") + struct.pack("<QiiiiB", 9, 100, 3, 101, 169, 2))
        self.assertEqual((d["shape"], d["lower_bin"], d["upper_bin"]), ("bidask", 101, 169))
        w = _disc("add_liquidity_by_weight") + struct.pack("<QQiiI", 1, 1, 10, 3, 3) + b"".join(
            struct.pack("<iH", b, wt) for b, wt in ((9, 1), (10, 5), (11, 1)))
        d = decode_instruction(w)
        self.assertEqual((d["shape"], d["weights"]), ("custom", {9: 1, 10: 5, 11: 1}))
        self.assertIsNone(decode_instruction(b"\x01" * 40))          # not an add-liquidity instruction


class TestShapeModel(unittest.TestCase):
    def test_shapes_change_loss_and_fee_share(self):
        sp, cu, ba = (RangeModel(90, 110, 25, p_ref=100, shape=s) for s in ("spot", "curve", "bidask"))
        self.assertLess(cu.value(95), sp.value(95))                  # curve: more loss when price moves
        self.assertGreater(ba.value(95), sp.value(95))               # bid-ask: less
        self.assertGreater(cu.active_share(100), sp.active_share(100) * 1.5)   # curve earns more per trade
        self.assertLess(ba.active_share(100), sp.active_share(100) / 5)
        x, y = cu.composition(100)
        self.assertAlmostEqual(x * 100 + y, 1.0, 9)

    def test_deposit_split_respected(self):
        m = RangeModel(90, 110, 25, p_ref=100, shape="curve", x_share=0.8)
        x, y = m.composition(100)
        self.assertAlmostEqual(x * 100, 0.8, 1)


class TestLearningWithShapes(unittest.TestCase):
    def test_shapes_read_and_used(self):
        w = World()
        app = make(w)
        p = app.learn()
        swing = [s for s in app.store.samples() if s.get("sim")]
        read = [s for s in swing if s.get("shape_src") == "transaction"]
        self.assertGreater(len(read), len(swing) * 0.9)
        self.assertEqual({s["shape"] for s in read}, {"spot", "curve", "bidask"})
        self.assertTrue(p["shapes"].get("all"))
        self.assertLess(p["calibration"]["median_abs_err_pp"], 2.0)

    def test_rpc_down_falls_back_to_spot(self):
        w = World()
        w.rpc_down = True
        app = make(w)
        app.learn()
        swing = [s for s in app.store.samples() if s.get("sim")]
        self.assertTrue(swing and all(s["shape_src"] == "assumed" and s["shape"] == "spot" for s in swing))

    def test_shapes_off(self):
        app = make(World(), read_shapes=False)
        self.assertNotIn("api.mainnet-beta.solana.com", app.cfg.allowed_hosts)
        app.learn()
        self.assertTrue(all(s.get("shape_src") != "transaction" for s in app.store.samples()))


if __name__ == "__main__":
    unittest.main()
