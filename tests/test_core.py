import logging
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dlmm_advisor import indicators as ind
from dlmm_advisor.config import Config, validate
from dlmm_advisor.model import Policy, RangeModel, hodl_return, simulate
from dlmm_advisor.net import Http, HostNotAllowed
from dlmm_advisor.sources import Candle, ratio_candles, resample
from dlmm_advisor.util import Redactor, SecretError, validate_public_address

WALLET = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"


def walk(n, p0=100.0, step=0.01, seed=1):
    import random
    r = random.Random(seed)
    out, p = [], p0
    for i in range(n):
        o = p
        p *= math.exp(r.gauss(0, step))
        out.append(Candle(i * 900, o, max(o, p) * 1.002, min(o, p) * 0.998, p, 10))
    return out


class TestSecurity(unittest.TestCase):
    def test_public_address_ok(self):
        self.assertEqual(validate_public_address(WALLET), WALLET)

    def test_private_key_rejected(self):
        pk = "5" * 88
        with self.assertRaises(SecretError):
            validate_public_address(pk)
        with self.assertRaises(SecretError):
            validate_public_address("[12,34,56]")
        with self.assertRaises(SecretError):
            validate_public_address(" ".join(["abandon"] * 12))

    def test_config_rejects_secret(self):
        c = Config(wallets=["4" * 87])
        with self.assertRaises(SystemExit):
            validate(c)

    def test_host_allowlist(self):
        h = Http({"dlmm.datapi.meteora.ag"})
        with self.assertRaises(HostNotAllowed):
            h.get("https://evil.example.com/x")
        with self.assertRaises(HostNotAllowed):
            h.get("http://dlmm.datapi.meteora.ag/pools")  # plain http refused

    def test_redactor(self):
        r = Redactor([WALLET, "123:SECRET"])
        rec = logging.LogRecord("x", logging.INFO, "", 0, "wallet %s bot %s", (WALLET, "123:SECRET"), None)
        r.filter(rec)
        self.assertNotIn(WALLET, rec.msg)
        self.assertNotIn("SECRET", rec.msg)


class TestIndicators(unittest.TestCase):
    def test_rsi_bounds(self):
        up = [100 + i for i in range(50)]
        self.assertGreater(ind.rsi(up), 95)
        dn = [100 - i * 0.5 for i in range(50)]
        self.assertLess(ind.rsi(dn), 5)

    def test_ema(self):
        self.assertAlmostEqual(ind.ema([1, 1, 1, 1], 3)[-1], 1.0)

    def test_regimes(self):
        trend = [Candle(i * 900, 100 * 1.004 ** i, 100 * 1.004 ** i * 1.003, 100 * 1.004 ** (i - 1) * 0.999,
                        100 * 1.004 ** i) for i in range(200)]
        self.assertEqual(ind.snapshot(trend, 900).regime, "trend_up")
        down = [Candle(c.t, 1 / c.o, 1 / c.l, 1 / c.h, 1 / c.c) for c in trend]
        self.assertEqual(ind.snapshot(down, 900).regime, "trend_down")
        s = ind.snapshot(walk(300, step=0.003, seed=4), 900)
        self.assertIsNotNone(s.atr_pct)
        self.assertIn(s.regime, ("range", "trend_up", "trend_down"))

    def test_resample_and_ratio(self):
        cs = [Candle(i * 300, 1, 2, 0.5, 1.5, 1) for i in range(6)]
        r = resample(cs, 900)
        self.assertEqual(len(r), 2)
        self.assertEqual(r[0].v, 3)
        x = [Candle(0, 10, 11, 9, 10)]
        y = [Candle(0, 2, 2, 2, 2)]
        self.assertAlmostEqual(ratio_candles(x, y)[0].c, 5)


class TestModel(unittest.TestCase):
    def test_value_properties(self):
        m = RangeModel(90, 110, 25, p_ref=100)
        self.assertAlmostEqual(m.value(100), 1.0)
        self.assertAlmostEqual(m.value(200), m.value(111))          # all quote above range
        self.assertAlmostEqual(m.value(40) / m.value(80), 0.5, 6)   # all base below range: linear
        for p in (80, 95, 105, 120):                                # concave: never beats HODL
            self.assertLessEqual(m.value(p) - 1, hodl_return(m, 100, p) + 1e-9)
        x, y = m.composition(100)
        self.assertAlmostEqual(x * 100 + y, 1.0)

    def test_one_sided(self):
        m = RangeModel(80, 99, 10, p_ref=100)   # range entirely below price: only quote token
        x, y = m.composition(100)
        self.assertAlmostEqual(x, 0.0)
        self.assertAlmostEqual(y, 1.0)

    def test_simulate_policies(self):
        cs = [Candle(i * 3600, 0, 0, 0, 100 * (0.98 ** i)) for i in range(40)]  # steady dump
        m = RangeModel(95, 105, 25, p_ref=100)
        hold = simulate(cs, 0, 39, m, 0.001, Policy(), 1)
        sl = simulate(cs, 0, 39, m, 0.001, Policy(stop_loss=0.05), 1)
        oor = simulate(cs, 0, 39, m, 0.001, Policy(oor_exit_h=2), 1)
        self.assertEqual(sl.exit_reason, "stop_loss")
        self.assertEqual(oor.exit_reason, "out_of_range")
        self.assertGreater(sl.ret, hold.ret)
        self.assertGreater(oor.ret, hold.ret)
        rb = simulate(cs, 0, 39, m, 0.001, Policy(rebalance_after_h=2, rebalance_cost=0.004), 1)
        self.assertGreater(rb.rebalances, 0)

    def test_fees_only_in_range(self):
        flat = [Candle(i * 3600, 0, 0, 0, 100) for i in range(25)]
        m = RangeModel(95, 105, 25, p_ref=100)
        r = simulate(flat, 0, 24, m, 0.001, Policy(), 1)
        self.assertAlmostEqual(r.ret, 0.024, 4)
        m2 = RangeModel(120, 130, 25, p_ref=100)
        r2 = simulate(flat, 0, 24, m2, 0.001, Policy(), 1)
        self.assertAlmostEqual(r2.ret, 0.0, 6)


if __name__ == "__main__":
    unittest.main()
