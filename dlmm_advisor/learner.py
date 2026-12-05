"""Learns from your CLOSED positions.

For every closed position we rebuild the price path it lived through, calibrate a fee rate
so the model reproduces the fees you actually earned, then replay counterfactuals:

* width grid    - same entry, same placement, wider/narrower range (in volatility units)
* exit grid     - exit after N hours out of range and/or at a stop loss
* rebalance grid- withdraw & re-add centred on price after N hours out of range (minus cost)

Aggregating these across positions (per market regime at entry, shrunk toward the global
answer when samples are few) gives the parameters the live advisor uses.
"""
from __future__ import annotations

import json
import logging
import math
import time
from collections import defaultdict

from .config import Config
from .indicators import snapshot
from .model import Policy, RangeModel, VolumeFees, bins_for, fit_saturation, range_from_width, simulate
from .net import ApiError
from .sources import (MET_SEC, SOL_MINT, STABLE_MINTS, TF_SEC, Candle, Meteora, PoolInfo, Position, PriceFeed,
                      SolUsd, pick_history_tf)
from . import chains as range_ext
from .scalps import aggregate_scalps, build_scalp_sample, context_window, is_scalp
from .shapes import ShapeReader
from .store import Store
from .util import clamp, mean, median, now, stdev, to_float

log = logging.getLogger(__name__)

WIDTH_MULTS = [0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0]
OOR_GRID = [0.5, 1, 2, 4, 8, 12, 24, 48, None]
SL_GRID = [0.03, 0.05, 0.08, 0.12, 0.2, None]
RB_GRID = [0.5, 1, 2, 4, 8, 12, 24]
REGIMES = ("range", "trend_up", "trend_down")
MODEL_VERSION = 3   # bump when the replay model changes: older results are redone automatically
PRE_CANDLES = 120  # live-timeframe candles before entry used for the entry indicators
HOLD_KEY = Policy().key()


def pool_from_portfolio(item: dict) -> PoolInfo:
    return PoolInfo(
        address=item.get("poolAddress", ""),
        name=f"{item.get('tokenX', 'X')}-{item.get('tokenY', 'Y')}",
        mint_x=item.get("tokenXMint", ""), mint_y=item.get("tokenYMint", ""),
        sym_x=item.get("tokenX", "X"), sym_y=item.get("tokenY", "Y"),
        bin_step=int(to_float(item.get("binStep"))), base_fee_pct=to_float(item.get("baseFee")),
    )


# Meteora caps each OHLCV request (~72 candles at 5m). To keep learning fast we pick, per position,
# the candle size that covers its whole life in about one request, and read entry indicators from
# 30m candles (72 x 30m = 36h before entry, also about one request).
NATIVES = [("5m", 300), ("30m", 1800), ("1h", 3600), ("4h", 14400), ("24h", 86400)]
PATH_TARGET = 70
PRE_NATIVE, PRE_SEC, PRE_N = "30m", 1800, 72


VOL_CLASSES = ("low", "mid", "high")


def vol_class(sigma_pct: float | None, tf_sec: int) -> str | None:
    """Pool type by volatility: per-candle sigma scaled to 1 hour. low < 1.5%/h <= mid < 5%/h <= high."""
    if not sigma_pct:
        return None
    s1h = sigma_pct * math.sqrt(3600 / tf_sec)
    return "low" if s1h < 1.5 else "mid" if s1h < 5 else "high"


def path_native(duration_s: int) -> tuple[str, int]:
    for nat, sec in NATIVES:
        if duration_s / sec <= PATH_TARGET:
            return nat, sec
    return NATIVES[-1]


class PoolHistory:
    """Meteora pool candles for one pool: everything its positions need is requested once (windows
    of the same candle size are merged, rebalance chains overlap a lot), then sliced per position."""

    def __init__(self, met: Meteora, pool: str, wanted: list[tuple[str, int, int]]):
        self.met, self.pool = met, pool
        self.data: dict[int, dict[int, Candle]] = defaultdict(dict)
        by: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for nat, s, e in wanted:
            by[nat].append((s, e))
        for nat, wins in by.items():
            sec = dict(NATIVES)[nat]
            for s, e in _merge(wins, gap=12 * sec):
                self.fetch(nat, s, e)

    def fetch(self, nat: str, start: int, end: int) -> None:
        sec = dict(NATIVES)[nat]
        try:
            for c in self.met.ohlcv(self.pool, nat, start, end):
                if c.c > 0:
                    self.data[sec][c.t] = c
        except ApiError as err:
            log.debug("ohlcv %s %s failed: %s", self.pool[:6], nat, err)

    def get(self, start: int, end: int, sec: int) -> list[Candle]:
        d = self.data.get(sec) or {}
        sl = [d[t] for t in sorted(d) if start <= t <= end]
        # illiquid pools skip empty candles: accept partial coverage
        return sl if len(sl) >= max(3, 0.2 * (end - start) / sec) else []

    def window(self, start: int, end: int, sec: int = 300) -> list[Candle]:
        d = self.data.get(sec) or {}
        return [d[t] for t in sorted(d) if start <= t <= end]

    def path(self, created: int, closed: int) -> tuple[list[Candle], str, int]:
        """Price path at the planned size; if Meteora has nothing there, try the next coarser sizes."""
        nat, sec = path_native(closed - created)
        cs = self.get(created - sec, closed, sec)
        if cs:
            return cs, nat, sec
        i = [n for n, _ in NATIVES].index(nat)
        for nat2, sec2 in NATIVES[i + 1:i + 3]:
            self.fetch(nat2, created - sec2, closed)
            cs = self.get(created - sec2, closed, sec2)
            if cs:
                return cs, nat2, sec2
        return [], nat, sec


def _merge(windows: list[tuple[int, int]], gap: int) -> list[tuple[int, int]]:
    out: list[list[int]] = []
    for s, e in sorted(windows):
        if out and s <= out[-1][1] + gap:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


class Learner:
    def __init__(self, cfg: Config, met: Meteora, feed: PriceFeed, store: Store):
        self.cfg = cfg
        self.met = met
        self.feed = feed
        self.store = store
        self.met_live: Meteora | None = None   # set by the app: recent checks use the live budget
        self.solusd: SolUsd | None = None      # set by the app: SOL/USD history to measure SOL pairs in USD
        self.shapes: ShapeReader | None = None  # set by the app: reads each position's real liquidity shape
        self.progress: dict = {"running": False}

    # ------------------------------------------------------------------ collect
    def collect(self, wallet: str, days_back: int | None = None, quiet: bool = False,
                met: Meteora | None = None) -> list[dict]:
        """Analyse closed positions not seen before. Returns the new samples.

        days_back=None: the full history window (learn_days_back). A small days_back (e.g. 1) is the
        cheap check run every few minutes to pick up positions you just closed."""
        days = days_back or self.cfg.learn_days_back
        met = met or self.met
        new_samples: list[dict] = []
        if not quiet:
            self.progress.update(running=True, phase="loading your list of closed positions from Meteora")
            self.progress.setdefault("started", time.time())
        try:
            pools = met.closed_portfolio(wallet, days)
        except ApiError as e:
            log.log(logging.DEBUG if quiet else logging.ERROR, "closed portfolio fetch failed: %s", e)
            return []
        total = len(pools)
        changed = 0
        t0 = last_log = time.time()
        if not quiet:
            self.progress.update(running=True, phase="pools", pool=0, total=total, added=0)
            log.info("learning: %d pools with closed positions in the last %d days", total, days)
        for n, item in enumerate(pools, 1):
            if not quiet:
                self.progress.update(pool=n, added=len(new_samples))
            addr = item.get("poolAddress")
            if not addr:
                continue
            # skip pools whose summary did not change since they were fully learned
            sig_key = f"poolsig:{days}:{addr}"
            sig = json.dumps(item, sort_keys=True, default=str)
            if self.store.get(sig_key) == sig:
                continue
            changed += 1
            try:
                positions = met.positions(addr, wallet, "closed")
            except ApiError as e:
                log.warning("positions for pool %s failed: %s", addr[:8], e)
                continue
            todo = [p for p in positions if p.is_closed and self.store.sample_version(p.address) < MODEL_VERSION]
            complete = True
            if todo:
                pool = pool_from_portfolio(item)
                if not pool.bin_step:
                    pool.bin_step = 1
                for p in todo:
                    if not (p.created and p.closed):
                        self._fill_times(p, met)
                wanted = []
                for p in todo:
                    if not (p.created and p.closed):
                        continue
                    if is_scalp(p, self.cfg.scalp_max_minutes):
                        wanted.append(context_window(p))
                    else:
                        nat, sec = path_native(p.closed - p.created)
                        wanted += [(PRE_NATIVE, p.created - PRE_N * PRE_SEC, p.created), (nat, p.created - sec, p.closed)]
                hist = PoolHistory(met, addr, wanted) if wanted else None
                sat = self._fit_pool(pool, todo, hist)
                for pos in todo:
                    try:
                        smp = self.build_sample(pool, pos, hist, sat, met)
                    except ApiError as e:
                        log.warning("sample %s skipped for now (API): %s", pos.address[:8], e)
                        complete = False
                        continue
                    except Exception:
                        log.exception("sample %s failed", pos.address[:8])
                        smp = {"address": pos.address, "pool": pool.address, "skip": "error"}
                    smp["v"] = MODEL_VERSION
                    self.store.put_sample(pos.address, pool.address, pos.closed, smp)
                    new_samples.append(smp)
            if complete:
                self.store.set(sig_key, sig)
            if not quiet and (changed % 10 == 0 or time.time() - last_log > 60):
                last_log = time.time()
                log.info("learning: pool %d/%d, %d new closed positions so far (%.0f min)",
                         n, total, len(new_samples), (time.time() - t0) / 60)
        if not quiet or new_samples:
            log.info("learning: %d pools checked (%d changed), %d new closed positions", total, changed, len(new_samples))
        return new_samples

    def recent_collect(self, wallet: str) -> list[dict]:
        """Positions closed in the last day, checked every few minutes (cheap: one call when nothing changed)."""
        return self.collect(wallet, days_back=1, quiet=True, met=self.met_live or self.met)

    def migrate_model(self) -> None:
        """One-time per model version: forget the 'pool unchanged' marks so every pool is checked again
        and results from the older model are redone (they stay in use until replaced)."""
        key = f"migration:model_v{MODEL_VERSION}"
        if not self.store.get(key):
            self.store.delete_pool_signatures_all()
            self.store.set(key, True)
            log.info("learning model v%d: earlier results will be refreshed on this pass", MODEL_VERSION)

    def migrate_scalps(self) -> int:
        """One-time: positions short enough to be scalps were skipped or replayed as regular positions
        by older versions. Forget them (and their pools' summaries) so they are analysed as scalps."""
        if self.store.get("migration:scalps_v1"):
            return 0
        limit = self.cfg.scalp_max_minutes * 60
        redo = [x for x in self.store.samples() if x.get("kind") != "scalp" and x.get("created") and x.get("closed")
                and x["closed"] - x["created"] <= limit]
        self.store.delete_samples([x["address"] for x in redo])
        self.store.delete_pool_signatures({x["pool"] for x in redo})
        self.store.set("migration:scalps_v1", True)
        if redo:
            log.info("scalps: %d short positions will be re-analysed as scalps", len(redo))
        return len(redo)

    def _fill_times(self, pos: Position, met: Meteora | None = None) -> None:
        if pos.created and pos.closed:
            return
        try:
            ev = (met or self.met).position_events(pos.address)
        except ApiError:
            return
        ts = sorted(int(to_float(e.get("blockTime"))) for e in ev if e.get("blockTime"))
        if ts:
            pos.created = pos.created or ts[0]
            pos.closed = pos.closed or ts[-1]

    def _fit_pool(self, pool: PoolInfo, todo: list[Position], hist: PoolHistory | None) -> tuple[float | None, bool]:
        """How quickly extra concentration stops paying in this pool, fitted from your own positions in it:
        (liquidity per bin, fees per unit of in-range volume) for each position."""
        pts = [(x["L_usd"], x["g"]) for x in self.store.samples_for_pool(pool.address)
               if x.get("L_usd") and x.get("g")]
        for p in todo:
            if hist is None or not (p.created and p.closed) or is_scalp(p, self.cfg.scalp_max_minutes):
                continue
            if p.min_price <= 0 or p.deposits_usd <= 0 or p.fees_total_usd <= 0:
                continue
            cs, _, _ = hist.path(p.created, p.closed)
            m = RangeModel(p.min_price, p.max_price, pool.bin_step or 1)
            u = sum(c.v for c in cs if p.created < c.t <= p.closed and m.in_range(c.c))
            if u > 0:
                pts.append((p.deposits_usd / m.n, p.fees_total_usd / u))
        return fit_saturation(pts)

    def _read_shape(self, pos: Position, met: Meteora | None) -> dict | None:
        """The liquidity shape you chose, decoded from the transaction that first added liquidity."""
        if self.shapes is None:
            return None
        try:
            events = (met or self.met).position_events(pos.address)
            adds = sorted((e for e in events if str(e.get("eventType", "")).lower() == "add" and e.get("signature")),
                          key=lambda e: int(to_float(e.get("blockTime"))))
            if not adds:
                return None
            raw = pos.raw or {}
            lo = pos.lower_bin if raw.get("lowerBinId") is not None else None
            hi = pos.upper_bin if raw.get("upperBinId") is not None else None
            return self.shapes.shape_of(adds[0]["signature"], lo, hi)
        except ApiError as e:
            log.debug("shape of %s not read: %s", pos.address[:8], e)
            return None

    @staticmethod
    def _profile(dec: dict, n: int) -> list[float] | None:
        """Relative liquidity per bin for custom (weight / distribution) adds, stretched to n bins."""
        if "weights" in dec:
            per_bin = dec["weights"]
        elif "dist" in dec:
            per_bin = {b: dx + dy for b, (dx, dy) in dec["dist"].items()}
        else:
            return None
        lo, hi = dec["lower_bin"], dec["upper_bin"]
        src = [float(per_bin.get(b, 0)) for b in range(lo, hi + 1)]
        if not src or sum(src) <= 0:
            return None
        if len(src) == n:
            return src
        return [src[min(len(src) - 1, int(k * len(src) / n))] for k in range(n)]

    def build_sample(self, pool: PoolInfo, pos: Position, hist: PoolHistory | None = None,
                     sat: tuple[float | None, bool] = (None, False), met: Meteora | None = None) -> dict:
        cfg = self.cfg
        self._fill_times(pos)
        base = {
            "address": pos.address, "pool": pool.address, "pool_name": pool.label, "bin_step": pool.bin_step,
            "stable_quote": pool.mint_y in STABLE_MINTS, "created": pos.created, "closed": pos.closed,
            "min_price": pos.min_price, "max_price": pos.max_price, "deposits_usd": pos.deposits_usd,
            "withdrawals_usd": pos.withdrawals_usd, "fees_usd": pos.fees_total_usd, "pnl_usd": pos.pnl_usd,
            "pnl_pct": pos.pnl_pct, "pnl_sol_pct": pos.pnl_sol_pct,
            "lower_bin": pos.lower_bin if (pos.raw or {}).get("lowerBinId") is not None else None,
            "upper_bin": pos.upper_bin if (pos.raw or {}).get("upperBinId") is not None else None,
        }
        # PnL measured in the pool's quote token (what the model simulates)
        if pool.mint_y in STABLE_MINTS:
            base["quote_pnl_pct"] = pos.pnl_pct
        elif pool.mint_y == SOL_MINT and pos.pnl_sol_pct is not None:
            base["quote_pnl_pct"] = pos.pnl_sol_pct
        else:
            base["quote_pnl_pct"] = None
        if pos.created and pos.closed and is_scalp(pos, cfg.scalp_max_minutes):
            ctx = hist.window(pos.created - 2 * 3600, pos.created + 300) if hist is not None else []
            return build_scalp_sample(base, pool, pos, ctx)
        if not (pos.created and pos.closed and pos.min_price > 0 and pos.max_price >= pos.min_price):
            base["skip"] = "missing time or range"
            return base
        duration = pos.closed - pos.created
        base["hours"] = duration / 3600
        base["fee_apr_pct"] = (pos.fees_total_usd / pos.deposits_usd * 8760 / max(base["hours"], 0.25) * 100
                               if pos.deposits_usd > 0 else None)

        # indicators at entry on the live timeframe (so live and learned features match)
        tf_live = cfg.timeframe
        live_sec = TF_SEC[tf_live]
        if hist is not None:
            pre, snap_sec = hist.get(pos.created - PRE_N * PRE_SEC, pos.created, PRE_SEC), PRE_SEC
            src = "meteora"
        else:
            pre, src = self.feed.candles(pool, tf_live, PRE_CANDLES, end=pos.created)
            snap_sec = live_sec
        snap = snapshot(pre, snap_sec or live_sec)
        # volatility per LIVE-timeframe candle (scaled if entry candles were coarser/finer)
        sigma_live = (snap.sigma_pct or 0) * math.sqrt(live_sec / snap_sec) if snap_sec else 0
        base["regime"] = snap.regime
        base["entry"] = {k: getattr(snap, k) for k in
                         ("atr_pct", "vol_pct", "rsi", "adx", "bb_width_pct", "bb_pos", "ema_slope_pct",
                          "change_24h_pct")}
        base["entry_tf_sec"] = snap_sec
        base["vol_class"] = vol_class(sigma_live, live_sec)

        # price path during the position's life
        if hist is not None:
            cs, tf_h, path_sec = hist.path(pos.created, pos.closed)
        else:
            tf_h = pick_history_tf(duration, 800)
            path_sec = TF_SEC[tf_h]
            cs, src = self.feed.candles_between(pool, tf_h, pos.created, pos.closed)
        base["path_tf"], base["path_src"] = tf_h, src
        cs = [c for c in cs if c.c > 0]
        if len(cs) < 3 or duration < 2 * path_sec:
            base["skip"] = "too short or no price data"
            return base
        s_idx = max(i for i, c in enumerate(cs) if c.t <= pos.created) if cs[0].t <= pos.created else 0
        e_idx = max(i for i, c in enumerate(cs) if c.t <= pos.closed)
        if e_idx - s_idx < 2:
            base["skip"] = "too few candles"
            return base
        tfh = path_sec / 3600
        p0, p1 = cs[s_idx].c, cs[e_idx].c
        mid = math.sqrt(pos.min_price * pos.max_price)
        if not (mid / 4 <= p0 <= mid * 4):
            base["skip"] = "price data does not match the position's range units"
            return base

        # the real shape (Spot / Curve / Bid-Ask / custom) and how the deposit was split between the tokens
        dec = self._read_shape(pos, met)
        shape = dec["shape"] if dec else "spot"
        dep_tot = pos.dep_x_usd + pos.dep_y_usd
        xs = pos.dep_x_usd / dep_tot if dep_tot > 0 else None
        probe_m = RangeModel(pos.min_price, pos.max_price, pool.bin_step)
        prof = self._profile(dec, probe_m.n) if dec and shape == "custom" else None
        actual = RangeModel(pos.min_price, pos.max_price, pool.bin_step, p_ref=p0,
                            shape=shape if shape in ("curve", "bidask") else "spot", profile=prof, x_share=xs)
        base["shape"] = actual.shape
        base["shape_src"] = "transaction" if dec else "assumed"
        rel0 = clamp(actual.rel_position(p0), 0.0, 1.0)
        fees_frac = pos.fees_total_usd / pos.deposits_usd if pos.deposits_usd > 0 else 0.0

        # measuring unit: USD (SOL pairs converted with SOL/USD history) or the pool's quote token
        usd = None
        if cfg.measure_in == "usd" and pool.mint_y == SOL_MINT and self.solusd is not None:
            usd = self.solusd.series([c.t for c in cs], tf_h if tf_h in MET_SEC else "5m")
        stable = pool.mint_y in STABLE_MINTS
        base["measured_in"] = "usd" if (usd or stable) else "quote"
        actual_pct = pos.pnl_pct if base["measured_in"] == "usd" else base["quote_pnl_pct"]

        # fees: from the volume traded while in range (calibrated to the fees really earned)
        fm = None
        fee_rate = 0.0
        u = sum(cs[i].v for i in range(s_idx + 1, e_idx + 1) if actual.in_range(cs[i].c))
        if u > 0 and fees_frac > 0:
            b, fitted = sat
            if not fitted:
                prior = cfg.fee_share_prior
                b = (pos.deposits_usd / actual.n) * (1 - prior) / prior
            fm = VolumeFees([c.v for c in cs], 1.0, pos.deposits_usd, pos.deposits_usd * actual.active_share(p0), b)
            probe = simulate(cs, s_idx, e_idx, actual, 0.0, Policy(), tfh, fees_model=fm)
            fm.coef = fees_frac / probe.fees if probe.fees > 0 else 0.0
            base.update({"fee_model": "volume", "fee_share_fitted": fitted,
                         "L_usd": pos.deposits_usd / actual.n, "g": pos.fees_total_usd / u})
        else:
            probe = simulate(cs, s_idx, e_idx, actual, 0.0, Policy(), tfh)
            fee_rate = fees_frac / probe.fee_units if probe.fee_units > 0 else 0.0
            base["fee_model"] = "time"

        def run(model, pol, fr=None):
            return simulate(cs, s_idx, e_idx, model, fee_rate if fr is None else fr, pol, tfh, fees_model=fm, usd=usd)

        hold = run(actual, Policy())

        base.update({
            "p0": p0, "p_exit": p1, "rel0": rel0, "bins": actual.n, "fee_rate_h": fee_rate,
            "width_pct": (pos.max_price / pos.min_price - 1) * 100,
            "inrange_frac": hold.inrange_h / hold.hours if hold.hours else 0.0,
            "exit_side": "in" if actual.in_range(p1) else ("above" if p1 > pos.max_price else "below"),
            "hold_ret": hold.ret, "max_dd": hold.max_dd,
            "model_err_pp": (hold.ret * 100 - actual_pct) if actual_pct is not None else None,
        })

        sigma = sigma_live / 100
        h_candles = duration / live_sec
        sigma_h = sigma * math.sqrt(max(h_candles, 1))
        base["sigma_h"] = sigma_h
        width: dict[str, float] = {}
        if sigma_h > 0:
            base["width_mult_actual"] = actual.log_width / (2 * sigma_h)
            for m in WIDTH_MULTS:
                lw = 2 * m * sigma_h
                pl, pu = range_from_width(p0, lw, rel0)
                n_alt = bins_for(lw, pool.bin_step)
                alt = RangeModel(pl, pu, pool.bin_step, p_ref=p0, x_share=xs,
                                 shape=actual.shape if actual.shape in ("curve", "bidask") else "spot")
                # volume model: your share of each bin follows your liquidity per bin (with saturation);
                # time model fallback: fees scale with concentration
                fr = fee_rate * clamp(actual.n / n_alt, 0.02, 20.0)
                width[f"{m:g}"] = run(alt, Policy(), fr).ret
        exits: dict[str, float] = {}
        for oor in OOR_GRID:
            for sl in SL_GRID:
                pol = Policy(oor_exit_h=oor, stop_loss=sl)
                exits[pol.key()] = run(actual, pol).ret
        reb: dict[str, float] = {}
        cost = cfg.rebalance_cost_pct / 100
        for rb in RB_GRID:
            pol = Policy(rebalance_after_h=rb, rebalance_cost=cost)
            reb[f"{rb:g}"] = run(actual, pol).ret
        base.update({"width": width, "exit": exits, "rebalance": reb, "sim": True})
        return base


# ---------------------------------------------------------------------- aggregate
def _score(rets: list[float], lam: float) -> float | None:
    """Mean return minus a penalty on downside deviation (losses hurt, upside variance doesn't)."""
    if not rets:
        return None
    down = math.sqrt(sum(min(r, 0.0) ** 2 for r in rets) / len(rets))
    return (mean(rets) or 0) - lam * down


def _paired_gain(samples: list[dict], field: str, key: str, min_pp: float = 0.2, z: float = 1.0) -> tuple[bool, float]:
    """Is `key` in `field` better than what you actually did (hold_ret), position by position?

    Requires the mean paired improvement to be >= min_pp percentage points AND >= z standard errors.
    """
    diffs = [s[field][key] - s["hold_ret"] for s in samples if key in (s.get(field) or {})]
    if len(diffs) < 3:
        return False, 0.0
    m = mean(diffs) or 0.0
    se = (stdev(diffs) or 0.0) / math.sqrt(len(diffs))
    return (m * 100 >= min_pp and m >= z * se), m * 100


def _grid_scores(samples: list[dict], field: str, lam: float) -> dict[str, tuple[float, int]]:
    acc: dict[str, list[float]] = defaultdict(list)
    for s in samples:
        for k, v in (s.get(field) or {}).items():
            acc[k].append(v)
    return {k: (_score(v, lam), len(v)) for k, v in acc.items() if v}


def _blend(local: dict, glob: dict, k: float) -> dict[str, float]:
    out = {}
    for key, (gs, _) in glob.items():
        ls, n = local.get(key, (None, 0))
        out[key] = gs if ls is None else (n * ls + k * gs) / (n + k)
    return out


def _parse_policy_key(key: str) -> dict:
    d = {}
    for part in key.split("|"):
        name, val = part.split("=")
        d[name] = None if val == "inf" else float(val)
    return d


def _kelly(pnls_pct: list[float]) -> tuple[float, float, float, float]:
    wins = [p for p in pnls_pct if p > 0]
    losses = [-p for p in pnls_pct if p <= 0]
    if not pnls_pct:
        return 0.0, 0.0, 0.0, 0.0
    p = len(wins) / len(pnls_pct)
    aw = mean(wins) or 0.0
    al = mean(losses) or 0.0
    if al <= 0:
        return p, aw, al, 1.0 if aw > 0 else 0.0
    b = aw / al
    return p, aw, al, (p - (1 - p) / b) if b > 0 else -1.0


def _bucket(v: float | None, edges: list[float], labels: list[str]) -> str | None:
    if v is None:
        return None
    for e, lab in zip(edges, labels):
        if v < e:
            return lab
    return labels[-1]


def rsi_bucket(v):
    return _bucket(v, [30, 45, 55, 70], ["<30", "30-45", "45-55", "55-70", ">70"])


def bbpos_bucket(v):
    return _bucket(v, [0.2, 0.8], ["low band", "mid band", "high band"])


def aggregate(samples: list[dict], cfg: Config, open_meta: list[dict] | None = None,
              with_validation: bool = True) -> dict:
    lam, k = cfg.risk_aversion, cfg.shrinkage_k
    usable = [s for s in samples if not s.get("skip") and s.get("deposits_usd", 0) > 0]
    # range extensions (close + reopen keeping one edge) are steps of one trade, not trades of their own
    usable, chain_info = range_ext.apply(usable, open_meta or [], cfg.chain_gap_minutes, cfg.scalp_max_minutes)
    scalps = [s for s in usable if s.get("kind") == "scalp"]
    valid = [s for s in usable if s.get("kind") != "scalp"]      # regular positions: scalps have their own rules
    sims = [s for s in valid if s.get("sim")]
    out: dict = {"created": now(), "n": len(valid), "n_sim": len(sims),
                 "provisional": len(sims) < cfg.min_samples, "regimes": {}, "insights": []}

    g_hold = [s["hold_ret"] for s in sims]

    def scores(gs: list[dict], field: str, parent: dict[str, float] | None) -> dict[str, float]:
        local = _grid_scores(gs, field, lam)
        if parent is None:
            return {kk: v for kk, (v, _) in local.items()}
        res = {}
        for key, pv in parent.items():
            ls, n = local.get(key, (None, 0))
            res[key] = pv if ls is None else (n * ls + k * pv) / (n + k)   # few positions: lean on the parent
        return res

    def rules(grp: list[dict], parent: tuple | None) -> tuple[dict, tuple]:
        gs = [s for s in grp if s.get("sim")]
        w = scores(gs, "width", parent[0] if parent else None)
        ex = scores(gs, "exit", parent[1] if parent else None)
        rb = scores(gs, "rebalance", parent[2] if parent else None)
        pnls = [s["pnl_pct"] for s in grp]
        p, aw, al, kelly = _kelly(pnls)
        hours = [s["hours"] for s in grp if s.get("hours")]
        reg: dict = {
            "n": len(grp), "n_sim": len(gs), "win_rate": p, "avg_win_pct": aw, "avg_loss_pct": al,
            "kelly": kelly, "avg_pnl_pct": mean(pnls), "total_pnl_usd": sum(s["pnl_usd"] for s in grp),
            "hold_hours": median(hours), "fee_apr_pct": median([s["fee_apr_pct"] for s in grp if s.get("fee_apr_pct")]),
            "inrange_frac": mean([s["inrange_frac"] for s in gs if "inrange_frac" in s]),
            "width_mult_actual": median([s["width_mult_actual"] for s in gs if s.get("width_mult_actual")]),
        }
        test_set = gs if len(gs) >= 5 else sims
        if w:
            best_m = max(w, key=w.get)
            ok, gain = _paired_gain(test_set, "width", best_m)
            reg["width_curve"] = {kk: round(v * 100, 3) for kk, v in sorted(w.items(), key=lambda x: float(x[0]))}
            reg["width_best_grid"] = float(best_m)
            reg["width_gain_pp"] = gain
            reg["width_changed"] = ok
            # only move away from your own habit when the evidence is clear
            reg["width_mult"] = float(best_m) if ok else (reg["width_mult_actual"] or cfg.default_width_mult)
        if ex:
            best_ex = max(ex, key=ex.get)
            ok_ex, gain_ex = _paired_gain(test_set, "exit", best_ex) if best_ex != HOLD_KEY else (False, 0.0)
            pol = _parse_policy_key(best_ex) if ok_ex else {"oor": None, "sl": None}
            reg["exit_policy"] = best_ex if ok_ex else HOLD_KEY
            reg["exit_gain_pp"] = gain_ex
            reg["stop_loss_pct"] = pol["sl"] * 100 if pol["sl"] is not None else None
            reg["oor_exit_hours"] = pol["oor"]
            oor_only = {kk: v for kk, v in ex.items() if _parse_policy_key(kk)["oor"] is not None
                        and _parse_policy_key(kk)["sl"] is None}
            best_oor = max(oor_only, key=oor_only.get) if oor_only else None
            best_rb = max(rb, key=rb.get) if rb else None
            options = {"hold": (ex.get(HOLD_KEY), True)}
            if best_oor:
                options["exit"] = (oor_only[best_oor], _paired_gain(test_set, "exit", best_oor)[0])
            if best_rb:
                options["rebalance"] = (rb[best_rb], _paired_gain(test_set, "rebalance", best_rb)[0])
            valid_opts = {kk: v for kk, (v, sig) in options.items() if v is not None and sig}
            choice = max(valid_opts, key=valid_opts.get) if valid_opts else "hold"
            reg["oor_action"] = choice
            reg["oor_options_pct"] = {kk: round(v * 100, 3) for kk, (v, _) in options.items() if v is not None}
            reg["oor_hours"] = (float(best_rb) if choice == "rebalance" else
                                _parse_policy_key(best_oor)["oor"] if choice == "exit" and best_oor else None)
            reg["rebalance_curve"] = {kk: round(v * 100, 3) for kk, v in sorted(rb.items(), key=lambda x: float(x[0]))}
        return reg, (w, ex, rb)

    # hierarchy: all -> market type, all -> pool volatility class -> class x market type
    reg_all, sc_all = rules(valid, None)
    out["regimes"]["all"] = reg_all
    for r in REGIMES:
        out["regimes"][r], _ = rules([s for s in valid if s.get("regime") == r], sc_all)
    for vc in VOL_CLASSES:
        grp_c = [s for s in valid if s.get("vol_class") == vc]
        if not grp_c:
            continue
        reg_c, sc_c = rules(grp_c, sc_all)
        out["regimes"][f"vol:{vc}"] = reg_c
        for r in REGIMES:
            grp_cr = [s for s in grp_c if s.get("regime") == r]
            if grp_cr:
                out["regimes"][f"vol:{vc}|{r}"], _ = rules(grp_cr, sc_c)

    # results by liquidity shape (only positions whose shape was read from their transaction)
    shapes: dict = {}
    for scope in ("all",) + VOL_CLASSES:
        grp = [s for s in valid if s.get("shape_src") == "transaction" and (scope == "all" or s.get("vol_class") == scope)]
        by = defaultdict(list)
        for s_ in grp:
            by[s_.get("shape", "spot")].append(s_["pnl_pct"])
        if by:
            shapes[scope] = {sh: {"n": len(v), "avg_pnl_pct": mean(v), "win_rate": sum(x > 0 for x in v) / len(v)}
                             for sh, v in by.items()}
    out["shapes"] = shapes
    out["shapes_read"] = sum(1 for s in valid if s.get("shape_src") == "transaction")

    # entry timing statistics (actual results)
    entry: dict = {}
    for label, fn, key in (("rsi", rsi_bucket, "rsi"), ("bb_pos", bbpos_bucket, "bb_pos")):
        acc = defaultdict(list)
        for s in valid:
            b = fn((s.get("entry") or {}).get(key))
            if b:
                acc[b].append(s["pnl_pct"])
        entry[label] = {b: {"n": len(v), "avg_pnl_pct": mean(v), "win_rate": sum(x > 0 for x in v) / len(v)}
                        for b, v in acc.items()}
    out["entry"] = entry

    # model calibration
    errs = [abs(s["model_err_pp"]) for s in sims if s.get("model_err_pp") is not None]
    out["calibration"] = {"n": len(errs), "median_abs_err_pp": median(errs)}

    # pools
    by_pool = defaultdict(list)
    for s in valid:
        by_pool[s.get("pool_name") or s["pool"][:6]].append(s)
    ranked = sorted(((n, sum(x["pnl_usd"] for x in v), len(v), mean([x["pnl_pct"] for x in v]))
                     for n, v in by_pool.items()), key=lambda x: x[1])
    out["pools"] = {"worst": ranked[:3], "best": ranked[::-1][:3]}

    # rebalance chains (close + reopen in same pool within 30 min)
    chains = 0
    srt = sorted((s for s in valid if s.get("created") and s.get("closed")), key=lambda s: (s["pool"], s["created"]))
    for a, b in zip(srt, srt[1:]):
        if a["pool"] == b["pool"] and 0 <= b["created"] - a["closed"] <= 1800:
            chains += 1
    out["manual_rebalances"] = chains

    # exit side breakdown
    sides = defaultdict(list)
    for s in sims:
        sides[s["exit_side"]].append(s["pnl_pct"])
    out["exit_sides"] = {kk: {"n": len(v), "avg_pnl_pct": mean(v)} for kk, v in sides.items()}

    out["insights"] = insights(out, sims, g_hold, cfg)
    out["scalps"] = aggregate_scalps(scalps)
    if with_validation:
        out["validation"] = validate_rules(samples, cfg, open_meta)
        out["insights"] += out["validation"].get("insights", [])
    out["range_extensions"] = chain_info
    if chain_info["links"]:
        out["insights"].append(f"{chain_info['links']} range extensions (closed and reopened with the same "
                               f"bottom or top) were merged into {chain_info['chains']} trades and not counted "
                               f"as separate positions or scalps.")
    return out


def insights(p: dict, sims: list[dict], hold: list[float], cfg: Config) -> list[str]:
    msgs = []
    a = p["regimes"].get("all", {})
    if not sims:
        return ["No closed positions with usable price history yet. Using default parameters."]
    if p["provisional"]:
        msgs.append(f"Only {len(sims)} closed positions analysed (need {cfg.min_samples}). "
                    f"Learned values are blended with defaults.")
    wa, wb = a.get("width_mult_actual"), a.get("width_best_grid")
    if wa and wb and a.get("width_changed"):
        kind = "wider ranges stay in range longer" if wb > wa else "tighter ranges concentrate fees"
        msgs.append(f"Your ranges were typically {wa:.2f}× volatility; {wb:g}× would have added "
                    f"{a['width_gain_pp']:+.2f} pts per position ({kind}).")
    elif wa:
        msgs.append(f"Your typical range ({wa:.2f}× volatility) was not clearly beaten by any other width: keeping it.")
    if a.get("exit_gain_pp") and a.get("exit_policy") != HOLD_KEY:
        pol = _parse_policy_key(a["exit_policy"])
        parts = []
        if pol["oor"] is not None:
            parts.append(f"leaving after {pol['oor']:g}h out of range")
        if pol["sl"] is not None:
            parts.append(f"a {pol['sl'] * 100:g}% stop")
        msgs.append(f"An exit rule ({' and '.join(parts)}) would have added {a['exit_gain_pp']:+.2f} pts per position.")
    elif a.get("exit_policy") == HOLD_KEY and sims:
        msgs.append("No stop/exit rule clearly beat what you actually did; a safety stop is still applied.")
    if a.get("oor_action"):
        opts = a.get("oor_options_pct", {})
        listing = ", ".join(f"{k} {v:+.2f}%" for k, v in opts.items())
        top = max(opts, key=opts.get) if opts else None
        if a["oor_action"] == "hold" and top and top != "hold":
            msgs.append(f"When out of range, {top} scored a little better than waiting ({listing}), but not "
                        f"consistently across your positions, so the advisor keeps waiting as the default.")
        else:
            msgs.append(f"When out of range, the best historical response was: {a['oor_action'].upper()} ({listing}).")
    below = p.get("exit_sides", {}).get("below")
    if below and below["n"] >= 2 and (below["avg_pnl_pct"] or 0) < 0:
        msgs.append(f"{below['n']} positions ended below range (token dumped) with avg {below['avg_pnl_pct']:+.1f}%: "
                    f"this is where most losses come from.")
    rsi = p.get("entry", {}).get("rsi", {})
    for b, st in rsi.items():
        if st["n"] >= 3 and (st["avg_pnl_pct"] or 0) < -2:
            msgs.append(f"Entries with RSI {b} averaged {st['avg_pnl_pct']:+.1f}% ({st['n']} positions): avoid them.")
    names = {"spot": "Spot", "curve": "Curve", "bidask": "Bid-Ask", "custom": "custom shapes"}
    for scope, st in (p.get("shapes") or {}).items():
        best = best_shape(st)
        if best:
            where = "all pools" if scope == "all" else {"low": "calm pools", "mid": "medium-volatility pools",
                                                        "high": "high-volatility pools"}[scope]
            rest = ", ".join(f"{names.get(k, k)} {v['avg_pnl_pct']:+.2f}% ({v['n']})" for k, v in st.items()
                             if k != best and v["n"] >= 10)
            msgs.append(f"In {where}, {names.get(best, best)} did best: avg {st[best]['avg_pnl_pct']:+.2f}% "
                        f"({st[best]['n']} positions) vs {rest}.")
    cal = p.get("calibration", {})
    if cal.get("median_abs_err_pp") is not None:
        msgs.append(f"Model check: replaying {cal['n']} positions reproduces their actual PnL "
                    f"within {cal['median_abs_err_pp']:.1f} pts (median).")
    return msgs




def best_shape(st: dict, min_n: int = 10, lead_pp: float = 0.5) -> str | None:
    """The shape with the best average result, if it leads the next one clearly (enough positions each)."""
    rows = sorted(((k, v) for k, v in (st or {}).items() if v["n"] >= min_n and k != "custom"),
                  key=lambda kv: kv[1]["avg_pnl_pct"], reverse=True)
    if len(rows) < 2 or rows[0][1]["avg_pnl_pct"] - rows[1][1]["avg_pnl_pct"] < lead_pp:
        return None
    return rows[0][0]


def regime_params(params: dict | None, regime: str, cfg: Config, vclass: str | None = None) -> dict:
    """Rules for this market type and pool type: the most specific group with enough positions
    (pool type x market type, then pool type, then market type, then everything), with defaults
    blended in while history is short."""
    d = {
        "width_mult": cfg.default_width_mult, "oor_action": None, "oor_hours": cfg.default_oor_exit_hours,
        "stop_loss_pct": cfg.default_stop_loss_pct, "hold_hours": cfg.default_hold_hours,
        "win_rate": None, "kelly": None, "n": 0, "learned": False, "group": None,
    }
    if not params:
        return d
    reg = params.get("regimes", {})
    order = ([f"vol:{vclass}|{regime}", f"vol:{vclass}"] if vclass else []) + [regime, "all"]
    src, used = None, None
    for key in order:
        g = reg.get(key)
        if g and g.get("n_sim", 0) >= 5:
            src, used = g, key
            break
    if src is None:
        src, used = reg.get("all"), "all"
    if not src or not src.get("n_sim"):
        return d
    d["group"] = used
    w = min(1.0, src["n_sim"] / max(cfg.min_samples, 1))  # trust grows with samples

    def mix(learned, default):
        if learned is None:
            return default
        return w * learned + (1 - w) * default

    d["width_mult"] = mix(src.get("width_mult"), cfg.default_width_mult)
    d["oor_action"] = src.get("oor_action")
    d["oor_hours"] = mix(src.get("oor_hours"), cfg.default_oor_exit_hours) if src.get("oor_hours") else cfg.default_oor_exit_hours
    sl = src.get("stop_loss_pct")
    d["stop_loss_pct"] = mix(sl, cfg.default_stop_loss_pct) if sl is not None else cfg.default_stop_loss_pct * 1.5
    d["hold_hours"] = mix(src.get("hold_hours"), cfg.default_hold_hours)
    d["win_rate"] = src.get("win_rate")
    d["kelly"] = src.get("kelly")
    d["n"] = src.get("n_sim", 0)
    d["learned"] = True
    # a rule that made recent (unseen) positions worse is not used: back to your habit / the default
    val = params.get("validation") or {}
    d["not_used"] = []
    if (val.get("width") or {}).get("gain_pp", 0) < -0.2:
        d["width_mult"] = src.get("width_mult_actual") or cfg.default_width_mult
        d["not_used"].append("range width")
    if (val.get("exit") or {}).get("gain_pp", 0) < -0.2:
        d["stop_loss_pct"], d["oor_hours"] = cfg.default_stop_loss_pct, cfg.default_oor_exit_hours
        if d["oor_action"] == "exit":
            d["oor_action"] = None
        d["not_used"].append("stop and exit timing")
    if (val.get("oor") or {}).get("gain_pp", 0) < -0.2 and d["oor_action"] == "rebalance":
        d["oor_action"] = None
        d["not_used"].append("rebalance timing")
    return d


# ---------------------------------------------------------------------- validation
def _nearest(v: float | None, grid: list) -> float | None:
    vals = [g for g in grid if g is not None]
    return None if v is None else min(vals, key=lambda g: abs(math.log(g / v)) if v > 0 else abs(g - v))


def validate_rules(samples: list[dict], cfg: Config, open_meta: list[dict] | None = None,
                   train_share: float = 0.7) -> dict:
    """Out-of-sample check: learn the rules from your OLDER positions only, then apply them to your
    most RECENT ones (which the rules never saw) and compare with what you actually did.
    It answers "would following the advice have helped on new trades?", not "does it fit the past?".
    Gains are measured on the replays (the same model as the rules), so read them together with the
    model check."""
    timed = sorted((s for s in samples if s.get("closed")), key=lambda s: s["closed"])
    usable = [s for s in timed if not s.get("skip") and s.get("deposits_usd", 0) > 0]
    usable, _ = range_ext.apply(usable, open_meta or [], cfg.chain_gap_minutes, cfg.scalp_max_minutes)
    sims = [s for s in usable if s.get("sim") and s.get("kind") != "scalp"]
    scal = [s for s in usable if s.get("kind") == "scalp"]
    res: dict = {"insights": []}
    if len(sims) < 20 and len(scal) < 20:
        res["note"] = "needs at least 20 replayed positions (or 20 scalps)"
        return res
    pool_for_cut = sims if len(sims) >= 20 else scal
    cut_t = pool_for_cut[int(len(pool_for_cut) * train_share) - 1]["closed"]
    train = [s for s in timed if s["closed"] <= cut_t]
    p_train = aggregate(train, cfg, open_meta, with_validation=False)
    res["cut"] = cut_t

    test = [s for s in sims if s["closed"] > cut_t]
    if len(sims) >= 20 and test:
        res["test_n"], res["train_n"] = len(test), len(sims) - len(test)
        diffs: dict[str, list[float]] = {"width": [], "exit": [], "oor": []}
        for s in test:
            rp = regime_params(p_train, s.get("regime") or "unknown", cfg, s.get("vol_class"))
            if not rp["learned"]:
                continue
            base_ret = s["hold_ret"]
            key_w = f"{_nearest(rp['width_mult'], WIDTH_MULTS):g}"
            if key_w in (s.get("width") or {}):
                diffs["width"].append(s["width"][key_w] - base_ret)
            sl = _nearest(rp["stop_loss_pct"] / 100, SL_GRID)
            oor = _nearest(rp["oor_hours"], OOR_GRID) if rp.get("oor_action") == "exit" else None
            key_e = Policy(oor_exit_h=oor, stop_loss=sl).key()
            if key_e in (s.get("exit") or {}):
                diffs["exit"].append(s["exit"][key_e] - base_ret)
            if rp.get("oor_action") == "rebalance":
                key_r = f"{_nearest(rp['oor_hours'], RB_GRID):g}"
                if key_r in (s.get("rebalance") or {}):
                    diffs["oor"].append(s["rebalance"][key_r] - base_ret)
        names = {"width": "suggested range width", "exit": "stop-loss and out-of-range exit",
                 "oor": "rebalancing when out of range"}
        for kname, d in diffs.items():
            if len(d) < 5:
                continue
            gain = (mean(d) or 0) * 100
            better = sum(x > 0.0005 for x in d) / len(d)
            worse = sum(x < -0.0005 for x in d) / len(d)
            res[kname] = {"n": len(d), "gain_pp": gain, "improved": better, "worsened": worse}
            verdict = "helped" if gain > 0.2 else "hurt" if gain < -0.2 else "made little difference"
            res["insights"].append(
                f"Out-of-sample check, {names[kname]}: on your {len(d)} most recent positions (not used for "
                f"learning) it {verdict}: {gain:+.2f} pts per position, better in {better * 100:.0f}%, "
                f"worse in {worse * 100:.0f}%." + (" So this rule is not used: the advisor keeps your usual "
                                                    "approach / the default." if gain < -0.2 else ""))

    test_sc = [s for s in scal if s["closed"] > cut_t]
    sp = p_train.get("scalps") or {}
    vol = (sp.get("dims") or {}).get("volume", {})
    good = {b for b, st in vol.items() if st["n"] >= 3 and (st["avg_pnl_pct"] or 0) > 0}
    bad = {b for b, st in vol.items() if st["n"] >= 3 and (st["avg_pnl_pct"] or 0) <= 0}
    if test_sc and good and bad:
        from .scalps import DIMENSIONS
        g = [s["pnl_pct"] for s in test_sc if DIMENSIONS["volume"][1](s) in good]
        b = [s["pnl_pct"] for s in test_sc if DIMENSIONS["volume"][1](s) in bad]
        if len(g) >= 3 and len(b) >= 3:
            res["scalp_volume"] = {"good_n": len(g), "good_avg": mean(g), "bad_n": len(b), "bad_avg": mean(b)}
            res["insights"].append(
                f"Out-of-sample check, scalps: on your recent scalps, those in volume levels your older "
                f"scalps said to take averaged {mean(g):+.2f}% ({len(g)}), the ones to skip {mean(b):+.2f}% ({len(b)}).")
    return res
