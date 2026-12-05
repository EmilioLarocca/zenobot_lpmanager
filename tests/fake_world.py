"""A deterministic fake Meteora + Jupiter, so the whole pipeline can be tested offline."""
from __future__ import annotations

import math
import random
import re
import time

from dlmm_advisor.model import Policy, RangeModel, simulate
from dlmm_advisor.sources import TF_SEC, Candle, resample

SOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
TOKA = "TokA1111111111111111111111111111111111111111"
TOKB = "TokB1111111111111111111111111111111111111111"
POOL_A = "PoolA111111111111111111111111111111111111111"
POOL_B = "PoolB111111111111111111111111111111111111111"
WALLET = "Wa11et1111111111111111111111111111111111111"
POOL_SOL = "Poo1So1Usdc11111111111111111111111111111111"

STEP = 300
NOW = (int(time.time()) // STEP) * STEP
START = NOW - 70 * 86400


def _path(seed, p0, drift, vol, regime_flip=None):
    rnd = random.Random(seed)
    n = (NOW - START) // STEP + 1
    out, p, anchor = [], p0, p0
    for i in range(n):
        # mean reverting around a slowly drifting anchor
        anchor *= math.exp(drift)
        p *= math.exp(rnd.gauss(0, vol) + 0.02 * math.log(anchor / p))
        out.append(p)
    return out


class World:
    max_candles = 200

    def __init__(self):
        self.sol = _path(1, 200.0, 0.0, 0.002)
        self.a_in_sol = _path(2, 0.001, 0.0, 0.006)          # ranging token/SOL
        self.b_usd = _path(3, 2.0, -0.00025, 0.004)          # downtrending token/USDC
        self.closed: dict[str, list[dict]] = {POOL_A: [], POOL_B: []}
        self.open: dict[str, list[dict]] = {POOL_A: [], POOL_B: []}
        self._make_positions()

    # -- prices -----------------------------------------------------------
    def idx(self, t):
        return max(0, min(len(self.sol) - 1, (t - START) // STEP))

    def pool_price(self, pool, t):
        i = self.idx(t)
        if pool == POOL_SOL:
            return self.sol[i]
        return self.a_in_sol[i] if pool == POOL_A else self.b_usd[i]

    def usd(self, mint, t):
        i = self.idx(t)
        if mint == SOL:
            return self.sol[i]
        if mint == TOKA:
            return self.a_in_sol[i] * self.sol[i]
        if mint == TOKB:
            return self.b_usd[i]
        return 1.0

    def candles5(self, fn, start, end):
        out = []
        t = max(START, start // STEP * STEP)
        while t <= min(end, NOW):
            o = fn(t - STEP) if t > START else fn(t)
            c = fn(t)
            mid = [fn(t - STEP + k * 60) for k in range(1, 5)]
            vol = 20_000 + (int(t // STEP) * 7919 % 13) * 60_000     # deterministic 20k..740k per 5m
            out.append(Candle(t, o, max([o, c] + mid), min([o, c] + mid), c, float(vol)))
            t += STEP
        return out

    # -- positions ----------------------------------------------------------
    def _pos(self, pool, created, closed, width, rel, deposit, bin_step, fee_day):
        p0 = self.pool_price(pool, created)
        pl = p0 * math.exp(-rel * width)
        pu = pl * math.exp(width)
        end = closed or NOW
        cs = self.candles5(lambda t: self.pool_price(pool, t), created, end)
        m = RangeModel(pl, pu, bin_step, p_ref=cs[0].c)
        # fee per in-range hour so that ~fee_day per day in range
        sim = simulate(cs, 0, len(cs) - 1, m, fee_day / 24, Policy(), STEP / 3600)
        ret = sim.ret
        fees = sim.fees * deposit
        d = {
            "positionAddress": f"Pos{pool[4]}{created}".ljust(44, "1")[:44],
            "minPrice": str(pl), "maxPrice": str(pu), "lowerBinId": -10, "upperBinId": 10,
            "isClosed": closed is not None, "isOutOfRange": not m.in_range(cs[-1].c),
            "feePerTvl24h": "0.5", "pnlUsd": str(ret * deposit), "pnlPctChange": str(ret * 100),
            "allTimeDeposits": {"tokenX": {"amount": "1", "usd": str(deposit)}, "tokenY": {"amount": "1", "usd": "0"},
                                "total": {"usd": str(deposit)}},
            "allTimeWithdrawals": {"tokenX": {"amount": "0", "usd": "0"}, "tokenY": {"amount": "0", "usd": "0"},
                                   "total": {"usd": str(deposit * (1 + ret) - fees) if closed else "0"}},
            "allTimeFees": {"tokenX": {"amount": "0", "usd": "0"}, "tokenY": {"amount": "0", "usd": "0"},
                            "total": {"usd": str(fees if closed else 0)}},
            "unrealizedPnl": None if closed else {
                "balances": deposit * (1 + ret) - fees, "balanceTokenX": {"amount": "0", "usd": "0"},
                "balanceTokenY": {"amount": "0", "usd": "0"},
                "unclaimedFeeTokenX": {"amount": "0", "usd": str(fees)},
                "unclaimedFeeTokenY": {"amount": "0", "usd": "0"},
                "unclaimedRewardTokenX": {"amount": "0", "usd": "0"},
                "unclaimedRewardTokenY": {"amount": "0", "usd": "0"}},
            "createdAt": created, "closedAt": closed, "poolActivePrice": str(cs[-1].c),
        }
        (self.closed if closed else self.open)[pool].append(d)

    def _make_positions(self):
        rnd = random.Random(7)
        t = START + 3 * 86400
        while t < NOW - 4 * 86400:
            pool = POOL_A if rnd.random() < 0.6 else POOL_B
            dur = rnd.choice([6, 12, 24, 36, 48]) * 3600
            self._pos(pool, t, t + dur, rnd.choice([0.04, 0.08, 0.15, 0.3]), rnd.choice([0.5, 0.5, 1.0]),
                      rnd.choice([200, 500, 1000]), 50 if pool == POOL_A else 20, 0.03 if pool == POOL_A else 0.01)
            t += dur + rnd.choice([1, 3, 12]) * 3600
        # scalps: seconds to minutes, tight ranges; fees vs price loss depend on volume at entry
        rs = random.Random(11)
        t = START + 5 * 86400
        while t < NOW - 2 * 86400:
            self.add_scalp(POOL_A, t, rs.choice([30, 45, 60, 90, 150, 300, 600, 1200]), rs)
            t += rs.choice([3, 5, 8]) * 3600
        self._pos(POOL_A, NOW - 30 * 3600, None, 0.10, 0.5, 800, 50, 0.03)
        self._pos(POOL_B, NOW - 40 * 3600, None, 0.04, 0.5, 400, 20, 0.01)

    def add_scalp(self, pool, created, secs, rs):
        vol = 20_000 + (int((created // STEP - 1)) * 7919 % 13) * 60_000
        fee = min(3.0, vol / 300_000 * 0.6 * (secs / 60) ** 0.5)      # more volume, more fees
        price = -abs(rs.gauss(0, 0.4)) * (secs / 60) ** 0.6            # longer holds lose more to price
        dep = rs.choice([300, 800, 2000])
        pnl = fee + price
        p0 = self.pool_price(pool, created)
        d = {
            "positionAddress": f"Scl{pool[4]}{created}".ljust(44, "1")[:44],
            "minPrice": str(p0 * 0.96), "maxPrice": str(p0 * 1.04), "lowerBinId": -8, "upperBinId": 8,
            "isClosed": True, "pnlUsd": str(pnl / 100 * dep), "pnlPctChange": str(pnl),
            "allTimeDeposits": {"total": {"usd": str(dep)}, "tokenX": {"amount": "1"}, "tokenY": {"amount": "1"}},
            "allTimeWithdrawals": {"total": {"usd": str(dep * (1 + pnl / 100))}},
            "allTimeFees": {"total": {"usd": str(fee / 100 * dep)}},
            "unrealizedPnl": None, "createdAt": created, "closedAt": created + secs, "poolActivePrice": str(p0),
        }
        self.closed[pool].append(d)
        return d

    # -- HTTP routing ----------------------------------------------------------
    def pool_json(self, pool):
        if pool == POOL_SOL:
            return {"address": POOL_SOL, "name": "SOL-USDC", "token_x": {"address": SOL, "symbol": "SOL"},
                    "token_y": {"address": USDC, "symbol": "USDC"}, "pool_config": {"bin_step": 4},
                    "current_price": self.sol[-1], "tvl": 5e6, "volume": {"24h": 1e7}, "fees": {"24h": 4000}}
        if pool == POOL_A:
            tx = {"address": TOKA, "symbol": "TOKA", "price": self.usd(TOKA, NOW)}
            ty = {"address": SOL, "symbol": "SOL", "price": self.usd(SOL, NOW)}
            bs, fees = 50, 3000.0
        else:
            tx = {"address": TOKB, "symbol": "TOKB", "price": self.usd(TOKB, NOW)}
            ty = {"address": USDC, "symbol": "USDC", "price": 1.0}
            bs, fees = 20, 150.0
        return {"address": pool, "name": f"{tx['symbol']}-{ty['symbol']}", "token_x": tx, "token_y": ty,
                "pool_config": {"bin_step": bs, "base_fee_pct": 0.2}, "current_price": self.pool_price(pool, NOW),
                "tvl": 100000.0, "volume": {"24h": fees * 400}, "fees": {"24h": fees, "1h": fees / 24},
                "dynamic_fee_pct": 0.25, "is_blacklisted": False}

    def shape_type(self, addr):
        import hashlib
        return int(hashlib.md5(addr.encode()).hexdigest(), 16) % 6   # 0..5: Spot/Curve/Bid-Ask, one-sided and balanced

    def rpc(self, body):
        import struct
        from dlmm_advisor.shapes import DLMM_PROGRAM, _disc, b58encode
        if body["method"] == "getSlot":
            return {"result": 123}
        sig = body["params"][0]
        if getattr(self, "rpc_down", False):
            return {"error": {"message": "rate limited"}}
        addr = sig[3:]
        d = next((x for v in list(self.closed.values()) + list(self.open.values()) for x in v
                  if x["positionAddress"] == addr), None)
        if d is None:
            return {"result": None}
        data = _disc("add_liquidity_by_strategy") + struct.pack(
            "<QQiiiiB", 10**9, 10**9, 0, 5, int(d["lowerBinId"]), int(d["upperBinId"]), self.shape_type(addr))
        return {"result": {"transaction": {"message": {
            "accountKeys": [WALLET, "ComputeBudget111111111111111111111111111111", DLMM_PROGRAM],
            "instructions": [{"programIdIndex": 1, "accounts": [], "data": "3gJqkocMWaMm"},
                             {"programIdIndex": 2, "accounts": [0], "data": b58encode(data)}]}},
            "meta": {"innerInstructions": [], "loadedAddresses": {"writable": [], "readonly": []}}}}

    def route(self, method, url, params=None, json_body=None):
        params = params or {}
        if "solana.com" in url:
            return self.rpc(json_body)
        if "api.telegram.org" in url:
            self.sent = getattr(self, "sent", []) + [json_body]
            return {"ok": True, "result": {"username": "testbot"}}
        m = re.search(r"/v2/charts/([A-Za-z0-9]+)$", url)
        if m:
            mint = m.group(1)
            tf = {v: k for k, v in {"1m": "1_MINUTE", "5m": "5_MINUTE", "15m": "15_MINUTE", "30m": "30_MINUTE",
                                    "1h": "1_HOUR", "4h": "4_HOUR", "1d": "1_DAY"}.items()}[params["interval"]]
            to = int(params["to"]) // 1000
            n = int(params["candles"])
            step = TF_SEC[tf]
            start = to - n * step
            if params.get("quote") == "native":
                fn = lambda t: self.usd(mint, t) / self.usd(SOL, t)
            else:
                fn = lambda t: self.usd(mint, t)
            cs = resample(self.candles5(fn, start, to), step)
            cs = [c for c in cs if c.t + step <= to + step][-n:]
            return {"candles": [{"time": c.t, "open": c.o, "high": c.h, "low": c.l, "close": c.c, "volume": c.v}
                                for c in cs]}
        path = url.split("meteora.ag", 1)[1]
        if path == "/portfolio/open":
            pools = [{"poolAddress": p, "listPositions": [x["positionAddress"] for x in v]}
                     for p, v in self.open.items() if v]
            return {"pools": pools, "hasNext": False}
        if path == "/portfolio":
            pools = []
            for p, v in self.closed.items():
                if not v:
                    continue
                pj = self.pool_json(p)
                pools.append({"poolAddress": p, "tokenX": pj["token_x"]["symbol"], "tokenY": pj["token_y"]["symbol"],
                              "tokenXMint": pj["token_x"]["address"], "tokenYMint": pj["token_y"]["address"],
                              "binStep": str(pj["pool_config"]["bin_step"]), "positions": len(v)})
            return {"pools": pools, "hasNext": False}
        m = re.match(r"/positions/(\w+)/historical", path)
        if m:
            addr = m.group(1)
            d = next((x for v in list(self.closed.values()) + list(self.open.values()) for x in v
                      if x["positionAddress"] == addr), None)
            return {"events": [{"eventType": "add", "signature": f"Sig{addr}", "blockTime": d["createdAt"]}] if d else []}
        m = re.match(r"/positions/(\w+)/pnl", path)
        if m:
            pool = m.group(1)
            st = params.get("status", "all")
            rows = (self.open[pool] if st in ("open", "all") else []) + (self.closed[pool] if st in ("closed", "all") else [])
            return {"positions": rows, "hasNext": False}
        m = re.match(r"/pools/(\w+)/ohlcv", path)
        if m:
            pool = m.group(1)
            st, et = int(params["start_time"]), int(params["end_time"])
            step = {"5m": 300, "30m": 1800, "1h": 3600, "4h": 14400, "24h": 86400}[params["timeframe"]]
            if (et - st) / step > self.max_candles:      # like the real API: undocumented range cap
                from dlmm_advisor.net import ApiError
                raise ApiError('dlmm.datapi.meteora.ag/ohlcv HTTP 400: {"message":"time range too large"}')
            self.ohlcv_calls = getattr(self, "ohlcv_calls", 0) + 1
            cs = self.candles5(lambda t: self.pool_price(pool, t), st, et)
            cs = resample(cs, step)
            return {"data": [{"timestamp": c.t, "timestamp_str": "", "open": c.o, "high": c.h, "low": c.l,
                              "close": c.c, "volume": c.v} for c in cs]}
        m = re.match(r"/pools/(\w+)$", path)
        if m:
            return self.pool_json(m.group(1))
        if path == "/pools":
            self.pool_queries = getattr(self, "pool_queries", 0) + 1
            fb = (params or {}).get("filter_by", "")
            if f"token_x={SOL}" in fb and f"token_y={USDC}" in fb:
                return {"data": [self.pool_json(POOL_SOL)]}
            if "token_x=" in fb:
                return {"data": []}
            return {"data": [self.pool_json(POOL_A)]}
        raise AssertionError(f"unrouted {url}")


class FakeHttp:
    def __init__(self, world: World):
        self.w = world
        self.calls = []

    def get(self, url, params=None, ttl=0, **kw):
        self.calls.append(url)
        return self.w.route("GET", url, params)

    def post(self, url, json_body, **kw):
        self.calls.append(url)
        return self.w.route("POST", url, None, json_body)
