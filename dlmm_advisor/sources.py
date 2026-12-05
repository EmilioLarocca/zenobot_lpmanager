"""Data sources: Meteora DLMM Data API (positions, pools) and Jupiter charts (token prices).

Every call here is a plain public GET. Nothing is signed, nothing needs a private key.
"""
from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass, field
from typing import Any, Iterator

from .net import ApiError, Http, RateLimited
from .util import norm_ts, now, to_float

log = logging.getLogger(__name__)

TF_SEC = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "2h": 7200, "4h": 14400,
          "12h": 43200, "1d": 86400}
TF_JUP = {"1m": "1_MINUTE", "5m": "5_MINUTE", "15m": "15_MINUTE", "30m": "30_MINUTE",
          "1h": "1_HOUR", "4h": "4_HOUR", "1d": "1_DAY"}
# Meteora OHLCV supports 5m,30m,1h,2h,4h,12h,24h -> native tf used to build the requested one
TF_MET_NATIVE = {"1m": "5m", "5m": "5m", "15m": "5m", "30m": "30m", "1h": "1h", "4h": "4h", "1d": "24h"}
MET_SEC = {"5m": 300, "30m": 1800, "1h": 3600, "2h": 7200, "4h": 14400, "12h": 43200, "24h": 86400}

SOL_MINT = "So11111111111111111111111111111111111111112"
STABLE_MINTS = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo",  # PYUSD
}


@dataclass
class Candle:
    t: int
    o: float
    h: float
    l: float
    c: float
    v: float = 0.0


@dataclass
class PoolInfo:
    address: str
    name: str = ""
    mint_x: str = ""
    mint_y: str = ""
    sym_x: str = "X"
    sym_y: str = "Y"
    bin_step: int = 0
    base_fee_pct: float = 0.0
    dynamic_fee_pct: float = 0.0
    current_price: float = 0.0
    tvl: float = 0.0
    volume_24h: float = 0.0
    fees_24h: float = 0.0
    fees_1h: float = 0.0
    price_x_usd: float = 0.0
    price_y_usd: float = 0.0
    is_blacklisted: bool = False
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def fee_tvl_24h_pct(self) -> float:
        return self.fees_24h / self.tvl * 100 if self.tvl > 0 else 0.0

    @property
    def label(self) -> str:
        return self.name or f"{self.sym_x}-{self.sym_y}"


@dataclass
class Position:
    address: str
    pool: str
    min_price: float
    max_price: float
    lower_bin: int = 0
    upper_bin: int = 0
    is_closed: bool = False
    out_of_range: bool | None = None
    created: int | None = None
    closed: int | None = None
    pnl_usd: float = 0.0
    pnl_pct: float = 0.0
    pnl_sol_pct: float | None = None
    deposits_usd: float = 0.0
    withdrawals_usd: float = 0.0
    fees_claimed_usd: float = 0.0
    dep_x: float = 0.0
    dep_y: float = 0.0
    dep_x_usd: float = 0.0
    dep_y_usd: float = 0.0
    balance_usd: float = 0.0
    unclaimed_fee_usd: float = 0.0
    fee_per_tvl_24h: float = 0.0
    active_price: float = 0.0
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def fees_total_usd(self) -> float:
        return self.fees_claimed_usd + self.unclaimed_fee_usd


def _tok_usd(d: Any) -> float:
    if isinstance(d, dict):
        return to_float(d.get("usd"))
    return 0.0


def _tok_amt(d: Any) -> float:
    if isinstance(d, dict):
        return to_float(d.get("amount"))
    return 0.0


def parse_position(pool: str, d: dict) -> Position:
    dep = d.get("allTimeDeposits") or {}
    wd = d.get("allTimeWithdrawals") or {}
    fees = d.get("allTimeFees") or {}
    un = d.get("unrealizedPnl") or {}
    unclaimed = 0.0
    if un:
        unclaimed = sum(_tok_usd(un.get(k)) for k in (
            "unclaimedFeeTokenX", "unclaimedFeeTokenY", "unclaimedRewardTokenX", "unclaimedRewardTokenY"))
    return Position(
        address=d.get("positionAddress", ""),
        pool=pool,
        min_price=to_float(d.get("minPrice")),
        max_price=to_float(d.get("maxPrice")),
        lower_bin=int(to_float(d.get("lowerBinId"))),
        upper_bin=int(to_float(d.get("upperBinId"))),
        is_closed=bool(d.get("isClosed")),
        out_of_range=d.get("isOutOfRange"),
        created=norm_ts(d.get("createdAt")),
        closed=norm_ts(d.get("closedAt")),
        pnl_usd=to_float(d.get("pnlUsd")),
        pnl_pct=to_float(d.get("pnlPctChange")),
        pnl_sol_pct=to_float(d.get("pnlSolPctChange"), None) if d.get("pnlSolPctChange") is not None else None,
        deposits_usd=to_float((dep.get("total") or {}).get("usd")),
        withdrawals_usd=to_float((wd.get("total") or {}).get("usd")),
        fees_claimed_usd=to_float((fees.get("total") or {}).get("usd")),
        dep_x=_tok_amt(dep.get("tokenX")),
        dep_y=_tok_amt(dep.get("tokenY")),
        dep_x_usd=_tok_usd(dep.get("tokenX")),
        dep_y_usd=_tok_usd(dep.get("tokenY")),
        balance_usd=to_float(un.get("balances")) if un else 0.0,
        unclaimed_fee_usd=unclaimed,
        fee_per_tvl_24h=to_float(d.get("feePerTvl24h")),
        active_price=to_float(d.get("poolActivePrice")),
        raw=d,
    )


def parse_pool(d: dict) -> PoolInfo:
    tx = d.get("token_x") or {}
    ty = d.get("token_y") or {}
    cfg = d.get("pool_config") or {}
    vol = d.get("volume") or {}
    fees = d.get("fees") or {}
    return PoolInfo(
        address=d.get("address", ""),
        name=d.get("name", ""),
        mint_x=tx.get("address", ""),
        mint_y=ty.get("address", ""),
        sym_x=tx.get("symbol", "X") or "X",
        sym_y=ty.get("symbol", "Y") or "Y",
        bin_step=int(to_float(cfg.get("bin_step") or d.get("bin_step"))),
        base_fee_pct=to_float(cfg.get("base_fee_pct")),
        dynamic_fee_pct=to_float(d.get("dynamic_fee_pct")),
        current_price=to_float(d.get("current_price")),
        tvl=to_float(d.get("tvl")),
        volume_24h=to_float(vol.get("24h")),
        fees_24h=to_float(fees.get("24h")),
        fees_1h=to_float(fees.get("1h")),
        price_x_usd=to_float(tx.get("price")),
        price_y_usd=to_float(ty.get("price")),
        is_blacklisted=bool(d.get("is_blacklisted")),
        raw=d,
    )


class Meteora:
    def __init__(self, http: Http, base: str, cache=None):
        self.http = http
        self.base = base.rstrip("/")
        self._span: dict[str, int] = {}
        self.cache = cache   # a Store: finished candles are kept on disk and never downloaded twice

    def _paged(self, path: str, params: dict, list_key: str, page_size: int, ttl: float = 0) -> Iterator[dict]:
        page = 1
        while True:
            data = self.http.get(f"{self.base}{path}", {**params, "page": page, "page_size": page_size}, ttl=ttl)
            items = data.get(list_key) or []
            yield from items
            if not data.get("hasNext") or not items or page >= 100:
                break
            page += 1

    def open_portfolio(self, user: str) -> list[dict]:
        return list(self._paged("/portfolio/open", {"user": user}, "pools", 50, ttl=30))

    def closed_portfolio(self, user: str, days_back: int = 180) -> list[dict]:
        return list(self._paged("/portfolio", {"user": user, "days_back": max(1, min(days_back, 365))},
                                "pools", 50, ttl=600))

    def positions(self, pool: str, user: str, status: str = "all") -> list[Position]:
        ttl = 30 if status == "open" else 600
        return [parse_position(pool, d) for d in
                self._paged(f"/positions/{pool}/pnl", {"user": user, "status": status}, "positions", 100, ttl=ttl)]

    def pool(self, address: str) -> PoolInfo:
        return parse_pool(self.http.get(f"{self.base}/pools/{address}", ttl=120))

    def position_events(self, position: str) -> list[dict]:
        d = self.http.get(f"{self.base}/positions/{position}/historical", {"order_direction": "asc"}, ttl=3600)
        return d.get("events") or []

    def ohlcv(self, pool: str, native_tf: str, start: int, end: int) -> list[Candle]:
        """Candles from the on-disk cache where already downloaded; only the gaps are requested."""
        if self.cache is None:
            return self._ohlcv_net(pool, native_tf, start, end)
        step = MET_SEC[native_tf]
        final_end = min(end, now() - 2 * step)          # candles older than this will never change
        gaps, cur = [], start
        for a, b in self.cache.cached_ranges(pool, step):
            if b < cur or a > end:
                continue
            if a > cur:
                gaps.append((cur, a))
            cur = max(cur, b)
        if cur < end:
            gaps.append((cur, end))
        for gs, ge in gaps:
            cs = self._ohlcv_net(pool, native_tf, gs, ge)
            covered = (gs, min(ge, final_end)) if min(ge, final_end) > gs else None
            self.cache.put_candles(pool, step, [(c.t, c.o, c.h, c.l, c.c, c.v) for c in cs], covered)
        return [Candle(*r) for r in self.cache.get_candles(pool, step, start, end)]

    def _ohlcv_net(self, pool: str, native_tf: str, start: int, end: int) -> list[Candle]:
        """Pool OHLCV between start and end. Meteora caps the range per request (undocumented), so
        the window starts at 72 candles (what it accepts today) and halves on "time range too large";
        the working size is remembered per timeframe."""
        step = MET_SEC[native_tf]
        out: dict[int, Candle] = {}
        s = start
        while s < end:
            span = self._span.get(native_tf, step * 72)   # Meteora accepts ~72 candles per request
            e = min(end, s + span)
            try:
                d = self.http.get(f"{self.base}/pools/{pool}/ohlcv",
                                  {"timeframe": native_tf, "start_time": s, "end_time": e}, ttl=60)
            except ApiError as err:
                if "too large" in str(err) and span > step * 12:
                    self._span[native_tf] = max(step * 12, span // 2)
                    log.info("Meteora OHLCV %s: window reduced to %d candles", native_tf, self._span[native_tf] // step)
                    continue
                raise
            for r in d.get("data") or []:
                t = norm_ts(r.get("timestamp"))
                if t is None:
                    continue
                out[t] = Candle(t, to_float(r.get("open")), to_float(r.get("high")), to_float(r.get("low")),
                                to_float(r.get("close")), to_float(r.get("volume")))
            s = e
        return [out[k] for k in sorted(out)]


class Jupiter:
    MAX_PER_CALL = 500

    def __init__(self, http: Http, base: str):
        self.http = http
        self.base = base.rstrip("/")

    def candles(self, mint: str, tf: str, count: int, end: int | None = None, quote: str = "usd",
                live_ttl: float = 60) -> list[Candle]:
        """quote="usd" (USD price) or "native" (price in SOL), the same options zenobot uses."""
        interval = TF_JUP[tf]
        step = TF_SEC[tf]
        end = end or now()
        out: dict[int, Candle] = {}
        to_ms = end * 1000 if end < now() - step else (end // 60 * 60) * 1000  # stable cache key per minute
        remaining = count
        guard = 0
        while remaining > 0 and guard < 20:
            guard += 1
            n = min(remaining, self.MAX_PER_CALL)
            ttl = live_ttl if end >= now() - step else 3600
            d = self.http.get(f"{self.base}/{mint}", {"interval": interval, "to": to_ms, "candles": n,
                                                      "type": "price", "quote": quote}, ttl=ttl)
            rows = d.get("candles") if isinstance(d, dict) else d
            if not rows:
                break
            batch = []
            for r in rows:
                t = norm_ts(r.get("time") or r.get("timestamp"))
                if t is None:
                    continue
                batch.append(Candle(t, to_float(r.get("open")), to_float(r.get("high")), to_float(r.get("low")),
                                    to_float(r.get("close")), to_float(r.get("volume"))))
            new = [c for c in batch if c.t not in out]
            for c in batch:
                out[c.t] = c
            if not new:
                break
            remaining -= len(new)
            earliest = min(c.t for c in batch)
            to_ms = earliest * 1000 - 1
        return [out[k] for k in sorted(out)]


def resample(candles: list[Candle], step: int) -> list[Candle]:
    if not candles:
        return []
    out: list[Candle] = []
    cur: Candle | None = None
    for c in candles:
        b = c.t // step * step
        if cur is None or cur.t != b:
            if cur:
                out.append(cur)
            cur = Candle(b, c.o, c.h, c.l, c.c, c.v)
        else:
            cur.h = max(cur.h, c.h)
            cur.l = min(cur.l, c.l)
            cur.c = c.c
            cur.v += c.v
    if cur:
        out.append(cur)
    return out


def ratio_candles(cx: list[Candle], cy: list[Candle] | None) -> list[Candle]:
    """Pool price candles (Y per X) from two USD candle series. cy=None means Y is a USD stable."""
    if cy is None:
        return [Candle(c.t, c.o, c.h, c.l, c.c, c.v) for c in cx]
    ymap = {c.t: c for c in cy}
    ys = sorted(ymap)
    out = []
    j = 0
    last_y: Candle | None = None
    for c in cx:
        while j < len(ys) and ys[j] <= c.t:
            last_y = ymap[ys[j]]
            j += 1
        y = ymap.get(c.t) or last_y
        if y is None or y.c <= 0 or y.o <= 0:
            continue
        ymid = (y.o + y.h + y.l + y.c) / 4 or y.c
        o, cl = c.o / y.o, c.c / y.c
        hi = max(o, cl, c.h / ymid)
        lo = min(o, cl, c.l / ymid)
        out.append(Candle(c.t, o, hi, lo, cl, c.v))
    return out


class PriceFeed:
    """Pool price candles in pool units (Y per X), the same units as DLMM bin prices.

    Live analysis prefers Jupiter charts (as requested); history/learning prefers Meteora's pool
    OHLCV so the bulk of calls never touches Jupiter (whose quota the alert bot shares by IP).
    Each source falls back to the other.
    """

    def __init__(self, jup: Jupiter | None, met: Meteora, source: str = "meteora", history_source: str = "meteora",
                 mismatch_tol: float = 0.08, live_ttl: float = 60):
        self.jup = jup
        self.met = met
        self.source = source
        self.history_source = history_source
        self.tol = mismatch_tol
        self.live_ttl = live_ttl
        self._bad_jup: set[str] = set()
        # live Meteora candles kept in memory: each check only downloads the newest ones
        self._live: dict[tuple[str, str], dict[int, Candle]] = {}
        self._live_lock = threading.Lock()

    def _jup_pair(self, pool: PoolInfo, tf: str, count: int, end: int | None) -> list[Candle]:
        kw = {"live_ttl": self.live_ttl}
        if pool.mint_y == SOL_MINT:   # one call: token priced directly in SOL
            return ratio_candles(self.jup.candles(pool.mint_x, tf, count, end, quote="native", **kw), None)
        cx = self.jup.candles(pool.mint_x, tf, count, end, **kw)
        cy = None if pool.mint_y in STABLE_MINTS else self.jup.candles(pool.mint_y, tf, count, end, **kw)
        return ratio_candles(cx, cy)

    def _met_pair(self, pool: PoolInfo, tf: str, start: int, end: int, live: bool = False) -> list[Candle]:
        native = TF_MET_NATIVE[tf]
        nsec = MET_SEC[native]
        if live:
            with self._live_lock:
                return self._met_live(pool, tf, native, nsec, start, end)
        cs = self.met.ohlcv(pool.address, native, start, end)
        if TF_SEC[tf] > nsec:
            cs = resample(cs, TF_SEC[tf])
        return cs

    def _met_live(self, pool: PoolInfo, tf: str, native: str, nsec: int, start: int, end: int) -> list[Candle]:
        cache = self._live.setdefault((pool.address, native), {})
        # cache already covers the start: fetch only from the last two candles (the last one was partial)
        fetch_from = max(cache) - nsec if cache and min(cache) <= start + nsec else start
        for c in self.met.ohlcv(pool.address, native, fetch_from, end):
            cache[c.t] = c
        for t in [t for t in cache if t < start - 2 * nsec]:
            del cache[t]
        cs = [cache[t] for t in sorted(cache) if start - nsec <= t <= end]
        if TF_SEC[tf] > nsec:
            cs = resample(cs, TF_SEC[tf])
        return cs

    def _try_jup(self, pool: PoolInfo, tf: str, count: int, end: int, live: bool) -> list[Candle] | None:
        if self.jup is None or pool.address in self._bad_jup or not pool.mint_x:
            return None
        try:
            cs = self._jup_pair(pool, tf, count, end)
        except RateLimited as e:
            log.info("%s: Jupiter paused (%s), using Meteora OHLCV", pool.label, e)
            return None
        except (ApiError, KeyError) as e:
            log.warning("%s: Jupiter charts failed (%s), using Meteora OHLCV", pool.label, e)
            return None
        if cs and live and not self._consistent(pool, cs):
            log.warning("%s: Jupiter price %.6g differs from pool price %.6g; using Meteora OHLCV for this pool",
                        pool.label, cs[-1].c, pool.current_price)
            self._bad_jup.add(pool.address)
            return None
        return cs or None

    def _try_met(self, pool: PoolInfo, tf: str, start: int, end: int, live: bool = False) -> list[Candle] | None:
        try:
            return self._met_pair(pool, tf, start, end, live) or None
        except ApiError as e:
            log.warning("%s: Meteora OHLCV failed: %s", pool.label, e)
            return None

    def candles(self, pool: PoolInfo, tf: str, count: int, end: int | None = None,
                prefer: str | None = None) -> tuple[list[Candle], str]:
        live = end is None or end >= now() - 2 * TF_SEC[tf]
        end = end or now()
        start = end - count * TF_SEC[tf]
        order = prefer or (self.source if live else self.history_source)
        sources = ("jup", "meteora") if order == "jup" else ("meteora", "jup")
        for src in sources:
            cs = (self._try_jup(pool, tf, count, end, live) if src == "jup"
                  else self._try_met(pool, tf, start, end, live))
            if cs:
                return cs, "jupiter" if src == "jup" else "meteora"
        return [], "none"

    def candles_between(self, pool: PoolInfo, tf: str, start: int, end: int) -> tuple[list[Candle], str]:
        count = int(math.ceil((end - start) / TF_SEC[tf])) + 1
        cs, src = self.candles(pool, tf, count, end)
        return [c for c in cs if c.t >= start - TF_SEC[tf]], src

    def mark_bad(self, pool_address: str) -> None:
        self._bad_jup.add(pool_address)

    def _consistent(self, pool: PoolInfo, cs: list[Candle]) -> bool:
        if pool.current_price <= 0:
            return True
        return abs(cs[-1].c / pool.current_price - 1) <= self.tol


class SolUsd:
    """SOL's USD price history from Meteora's deepest SOL-USDC DLMM pool (found automatically,
    candles cached on disk). Used to measure SOL-pair positions in USD."""

    USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

    def __init__(self, met: Meteora, store=None):
        self.met = met
        self.store = store
        self._pool: tuple[str, bool] | None = None
        self._failed_at = 0

    def pool(self) -> tuple[str, bool] | None:
        """(address, inverted). inverted=True when the pool is USDC-SOL (price = SOL per USDC)."""
        if self._pool:
            return self._pool
        if self.store is not None:
            hit = self.store.get("sol_usd_pool")
            if hit:
                self._pool = (hit[0], bool(hit[1]))
                return self._pool
        if now() - self._failed_at < 3600:
            return None
        for x, y, inv in ((SOL_MINT, self.USDC, False), (self.USDC, SOL_MINT, True)):
            try:
                d = self.met.http.get(f"{self.met.base}/pools",
                                      {"filter_by": f"token_x={x} && token_y={y} && is_blacklisted=false",
                                       "sort_by": "tvl:desc", "page": 1, "page_size": 1}, ttl=3600)
            except ApiError as e:
                log.warning("SOL/USD pool lookup failed: %s", e)
                continue
            rows = d.get("data") or []
            if rows and rows[0].get("address"):
                self._pool = (rows[0]["address"], inv)
                if self.store is not None:
                    self.store.set("sol_usd_pool", [self._pool[0], inv])
                log.info("SOL/USD prices from Meteora pool %s (%s)", self._pool[0][:8], rows[0].get("name"))
                return self._pool
        self._failed_at = now()
        return None

    def series(self, times: list[int], native: str = "5m") -> list[float] | None:
        """SOL/USD at each timestamp (last candle close at or before it)."""
        pl = self.pool()
        if not pl or not times:
            return None
        step = MET_SEC[native]
        try:
            cs = self.met.ohlcv(pl[0], native, times[0] - step, times[-1])
        except ApiError:
            return None
        if not cs:
            return None
        out, j, last = [], 0, cs[0].c
        for t in times:
            while j < len(cs) and cs[j].t <= t:
                last = cs[j].c
                j += 1
            out.append((1 / last if pl[1] else last) if last > 0 else 0.0)
        return out


def pick_history_tf(duration_s: int, max_candles: int = 1000) -> str:
    for tf in ("5m", "30m", "1h", "4h", "1d"):  # Meteora-native multiples only
        if duration_s / TF_SEC[tf] <= max_candles:
            return tf
    return "1d"
