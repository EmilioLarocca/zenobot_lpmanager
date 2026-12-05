"""Live analysis of open positions and plans for new ones."""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

from .config import Config
from .indicators import Snapshot, snapshot
from .learner import bbpos_bucket, best_shape, pool_from_portfolio, regime_params, rsi_bucket, vol_class
from .model import RangeModel, bins_for, range_from_width
from .net import ApiError
from .sources import SOL_MINT, TF_SEC, Candle, Meteora, PoolInfo, Position, PriceFeed
from .store import Store
from .util import clamp, fmt_hours, fmt_pct, fmt_price, now

log = logging.getLogger(__name__)

URGENCY = {0: "info", 1: "low", 2: "medium", 3: "HIGH"}
PLACEMENT = {"range": 0.5, "trend_up": 0.35, "trend_down": 0.65, "unknown": 0.5}


@dataclass
class Advice:
    position: str
    pool: str
    pool_name: str
    action: str
    urgency: int
    reasons: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    rec: dict = field(default_factory=dict)

    @property
    def alert_key(self) -> str:
        return f"{self.position}:{self.action}"


def tail_out_of_range_hours(cs: list[Candle], lo: float, hi: float, tf_sec: int) -> float:
    n = 0
    for c in reversed(cs):
        if lo <= c.c <= hi:
            break
        n += 1
    return n * tf_sec / 3600


SHAPE_NAMES = {"spot": "Spot", "curve": "Curve", "bidask": "Bid-Ask"}


def learned_shape(params: dict | None, vclass: str | None) -> str | None:
    """Your best shape for this pool type, from your own results (if one clearly leads)."""
    st = ((params or {}).get("shapes") or {})
    scope = st.get(vclass) if vclass and st.get(vclass) else st.get("all")
    best = best_shape(scope) if scope else None
    if not best:
        return None
    v = scope[best]
    return f"{SHAPE_NAMES[best]} (your best shape here: avg {v['avg_pnl_pct']:+.2f}% over {v['n']} positions)"


def recommend_range(price: float, snap: Snapshot, rp: dict, pool: PoolInfo, cfg: Config) -> dict:
    tf_sec = TF_SEC[cfg.timeframe]
    sigma = (snap.sigma_pct or 0) / 100
    if sigma <= 0 or price <= 0:
        return {}
    h_candles = max(rp["hold_hours"] * 3600 / tf_sec, 1)
    sigma_h = sigma * math.sqrt(h_candles)
    lw = 2 * rp["width_mult"] * sigma_h
    rel = PLACEMENT.get(snap.regime, 0.5)
    pl, pu = range_from_width(price, lw, rel)
    bins = bins_for(lw, pool.bin_step or 1)
    rec = {"lower": pl, "upper": pu, "width_pct": (pu / pl - 1) * 100, "bins": bins, "placement": rel,
           "width_mult": rp["width_mult"], "hold_hours": rp["hold_hours"], "sigma_h_pct": sigma_h * 100,
           "shape": shape_for(snap)}
    if bins > cfg.max_bins_per_position:
        cap_lw = (cfg.max_bins_per_position - 1) * math.log(1 + (pool.bin_step or 1) / 10_000)
        cl, cu = range_from_width(price, cap_lw, rel)
        rec["bins_note"] = (f"needs {bins} bins at bin step {pool.bin_step}, more than one position can hold "
                            f"({cfg.max_bins_per_position}): split it into {math.ceil(bins / cfg.max_bins_per_position)} "
                            f"positions, use a pool with a larger bin step, or take the widest single position "
                            f"{fmt_price(cl)} – {fmt_price(cu)}")
    return rec


def shape_for(snap: Snapshot) -> str:
    if snap.regime == "trend_up":
        return "Spot, placed mostly above price (sells into strength)"
    if snap.regime == "trend_down":
        return "Bid-Ask one-sided in quote below price, or stay out"
    if (snap.bb_width_pct or 0) > 3 * (snap.atr_pct or 1e9):
        return "Bid-Ask (wide swings: earns more at the edges)"
    return "Spot (Curve if the pair is very stable)"


def size_target(rp: dict, cfg: Config) -> tuple[float, str]:
    k = rp.get("kelly")
    if k is None or rp.get("n", 0) < 3:
        return min(10.0, cfg.max_position_pct), "default (not enough history)"
    if k <= 0:
        return cfg.min_position_pct, f"historical edge is negative (Kelly {k:.2f}): keep positions small"
    pct = clamp(cfg.kelly_fraction * k * 100, cfg.min_position_pct, cfg.max_position_pct)
    return pct, f"{cfg.kelly_fraction:g}× Kelly from {rp['n']} closed positions (win rate {rp['win_rate'] * 100:.0f}%)"


class Advisor:
    def __init__(self, cfg: Config, met: Meteora, feed: PriceFeed, store: Store):
        self.cfg = cfg
        self.met = met
        self.feed = feed
        self.store = store
        self.last_open: list[dict] = []

    def _snap(self, pool: PoolInfo) -> tuple[Snapshot, list[Candle], str]:
        cs, src = self.feed.candles(pool, self.cfg.timeframe, self.cfg.candles)
        return snapshot(cs, TF_SEC[self.cfg.timeframe]), cs, src

    def open_positions(self, wallet: str) -> list[tuple[PoolInfo, Position, dict]]:
        out = []
        for item in self.met.open_portfolio(wallet):
            addr = item.get("poolAddress")
            if not addr:
                continue
            try:
                pool = self.met.pool(addr)
            except ApiError:
                pool = pool_from_portfolio(item)
                pool.current_price = float(item.get("poolPrice") or 0)
            for pos in self.met.positions(addr, wallet, "open"):
                if not pos.is_closed:
                    out.append((pool, pos, item))
        return out

    def analyze_wallet(self, wallet: str, params: dict | None) -> list[Advice]:
        rows = self.open_positions(wallet)
        # what is open now (used to recognise range extensions of positions that just closed)
        self.last_open = [{"address": p.address, "pool": pool.address, "created": p.created, "bin_step": pool.bin_step,
                           "min_price": p.min_price, "max_price": p.max_price,
                           "lower_bin": p.lower_bin if (p.raw or {}).get("lowerBinId") is not None else None,
                           "upper_bin": p.upper_bin if (p.raw or {}).get("upperBinId") is not None else None}
                          for pool, p, _ in rows]
        total = sum(p.balance_usd for _, p, _ in rows)
        bankroll = self.cfg.bankroll_usd or total
        snaps: dict[str, tuple[Snapshot, list[Candle], str]] = {}
        out = []
        for pool, pos, _ in rows:
            try:
                if pool.address not in snaps:
                    snaps[pool.address] = self._snap(pool)
                snap, cs, src = snaps[pool.address]
                out.append(self.analyze_position(pool, pos, snap, cs, src, params, bankroll))
            except ApiError as e:
                log.warning("analysis of %s skipped: %s", pos.address[:8], e)
        return out

    def analyze_position(self, pool: PoolInfo, pos: Position, snap: Snapshot, cs: list[Candle], src: str,
                         params: dict | None, bankroll: float) -> Advice:
        cfg = self.cfg
        tf_sec = TF_SEC[cfg.timeframe]
        price = pool.current_price or pos.active_price or snap.price
        vc = vol_class(snap.sigma_pct, tf_sec)
        rp = regime_params(params, snap.regime, cfg, vc)
        a = Advice(pos.address, pool.address, pool.label, "HOLD", 0)
        if pos.min_price <= 0 or price <= 0:
            a.action, a.urgency = "CHECK", 1
            a.reasons.append("missing range or price data from the API")
            return a
        m = RangeModel(pos.min_price, pos.max_price, pool.bin_step or 1)
        inr = m.in_range(price)
        rel = m.rel_position(price)
        oor_h = 0.0 if inr else tail_out_of_range_hours(cs, pos.min_price, pos.max_price, tf_sec)
        age_h = (now() - pos.created) / 3600 if pos.created else None
        sigma = snap.sigma_pct
        rec = recommend_range(price, snap, rp, pool, cfg)
        cur_mult = None
        if rec:
            cur_mult = m.log_width / (2 * rec["sigma_h_pct"] / 100) if rec["sigma_h_pct"] else None
        pnl = pos.pnl_pct
        # stops are learned in the unit set by measure_in: USD (Meteora's P&L) or the quote token
        sol_quoted = cfg.measure_in == "quote" and pool.mint_y == SOL_MINT and pos.pnl_sol_pct is not None
        stop_pnl = pos.pnl_sol_pct if sol_quoted else pnl
        stop_unit = " (in SOL)" if sol_quoted else ""
        peak = self.store.pnl_peak(pos.address)
        a.metrics = {
            "price": price, "lower": pos.min_price, "upper": pos.max_price, "in_range": inr, "rel": rel,
            "dist_lower_pct": (price / pos.min_price - 1) * 100, "dist_upper_pct": (pos.max_price / price - 1) * 100,
            "dist_lower_atr": (math.log(price / pos.min_price) / (sigma / 100)) if sigma else None,
            "dist_upper_atr": (math.log(pos.max_price / price) / (sigma / 100)) if sigma else None,
            "oor_hours": oor_h, "age_hours": age_h, "pnl_pct": pnl, "pnl_usd": pos.pnl_usd,
            "balance_usd": pos.balance_usd, "unclaimed_fee_usd": pos.unclaimed_fee_usd,
            "fees_usd": pos.fees_total_usd, "bins": m.n, "width_pct": (pos.max_price / pos.min_price - 1) * 100,
            "width_mult": cur_mult, "regime": snap.regime, "rsi": snap.rsi, "adx": snap.adx, "atr_pct": snap.atr_pct,
            "change_1h_pct": snap.change_1h_pct, "change_24h_pct": snap.change_24h_pct,
            "pool_fee_tvl_24h_pct": pool.fee_tvl_24h_pct, "pool_tvl": pool.tvl, "price_src": src,
            "pnl_peak_pct": peak, "learned": rp["learned"], "samples": rp["n"], "group": rp.get("group"),
            "not_used": rp.get("not_used"),
            "stop_loss_pct": rp["stop_loss_pct"], "oor_limit_hours": rp["oor_hours"], "oor_action": rp["oor_action"],
        }
        ls = learned_shape(params, vc)
        if rec and ls:
            rec["shape"] = ls
        a.rec = rec
        side = None if inr else ("above" if price > pos.max_price else "below")
        trending_away = (side == "below" and snap.regime == "trend_down") or (side == "above" and snap.regime == "trend_up")
        strong = (snap.adx or 0) >= 30

        # 1) hard risk exits
        if snap.change_1h_pct is not None and snap.change_1h_pct <= -cfg.crash_1h_pct:
            a.action, a.urgency = "EXIT", 3
            a.reasons.append(f"price {snap.change_1h_pct:+.1f}% in the last hour: crash or rug risk")
        elif stop_pnl <= -rp["stop_loss_pct"]:
            a.action, a.urgency = "EXIT", 3
            a.reasons.append(f"PnL {fmt_pct(stop_pnl)}{stop_unit} is past your stop of -{rp['stop_loss_pct']:.1f}%"
                             f"{' (learned)' if rp['learned'] else ' (default)'}")
        elif pool.is_blacklisted:
            a.action, a.urgency = "EXIT", 3
            a.reasons.append("Meteora has blacklisted this pool")
        # 2) out of range
        elif not inr:
            limit = rp["oor_hours"]
            pref = rp["oor_action"] or ("rebalance" if snap.regime == "range" else "exit")
            early = trending_away and strong and oor_h >= limit / 2
            where = f"{side} range for {fmt_hours(oor_h)}"
            if oor_h >= limit or early:
                why = f"out of range ({where}), limit {fmt_hours(limit)}" + (", strong trend away" if early else "")
                if pref == "rebalance" and not (trending_away and side == "below"):
                    a.action, a.urgency = "REBALANCE", 2
                    a.reasons.append(why)
                    a.reasons.append("your history says re-centring beat exiting here" if rp["oor_action"] == "rebalance"
                                     else "the market is ranging, so re-centring should keep earning fees")
                    self._rebalance_economics(a, pool, rec)
                elif pref == "hold" and not trending_away:
                    a.action, a.urgency = "WATCH", 1
                    a.reasons.append(why + ". Historically, waiting for price to return paid best")
                else:
                    a.action, a.urgency = "EXIT", 3 if side == "below" else 2
                    a.reasons.append(why)
                    if side == "below":
                        a.reasons.append(f"you are now 100% {pool.sym_x} and price is still falling")
                    else:
                        a.reasons.append(f"you are 100% {pool.sym_y}; fees stopped. Re-enter higher only if the trend holds")
            else:
                a.action, a.urgency = "WATCH", 1
                a.reasons.append(f"{where}; decide at {fmt_hours(limit)}"
                                 f"{' (learned)' if rp['learned'] else ' (default)'}")
                if trending_away:
                    a.reasons.append(f"trend is moving away ({snap.regime}, ADX {snap.adx:.0f})")
        # 3) in range: reshape / quality checks
        else:
            edge = cfg.edge_warning_pct / 100
            near_low, near_high = rel < edge, rel > 1 - edge
            if (near_low and snap.regime == "trend_down") or (near_high and snap.regime == "trend_up"):
                a.action, a.urgency = "RESHAPE", 1
                which = "lower" if near_low else "upper"
                a.reasons.append(f"price is in the last {cfg.edge_warning_pct:.0f}% of your range near the {which} edge "
                                 f"and trending that way ({snap.regime})")
                a.reasons.append("withdraw and re-add with the suggested range before it goes out of range")
                self._rebalance_economics(a, pool, rec)
            elif near_low or near_high:
                a.notes.append(f"price is close to the {'lower' if near_low else 'upper'} edge "
                               f"({fmt_pct(a.metrics['dist_lower_pct'] if near_low else a.metrics['dist_upper_pct'], sign=False)} left)")

        # 4) notes that do not change the action
        if peak is not None and peak > 3 and pnl < peak - max(5.0, rp["stop_loss_pct"] / 2) and a.urgency < 2:
            a.notes.append(f"PnL fell from a peak of {fmt_pct(peak)} to {fmt_pct(pnl)}: consider taking profit")
            if a.action == "HOLD":
                a.action, a.urgency = "TAKE_PROFIT", 1
        if cur_mult and rec:
            if cur_mult < 0.5 * rp["width_mult"]:
                a.notes.append(f"range is tight for current volatility ({cur_mult:.2f}× vs {rp['width_mult']:.2f}× "
                               f"suggested): expect frequent out-of-range")
            elif cur_mult > 2 * rp["width_mult"]:
                a.notes.append(f"range is wide for current volatility ({cur_mult:.2f}× vs {rp['width_mult']:.2f}×): "
                               f"fees are spread thin; tightening could earn more")
        if pool.tvl > 0 and pool.fee_tvl_24h_pct < cfg.min_pool_fee_tvl_24h_pct:
            a.notes.append(f"pool fee/TVL 24h is only {pool.fee_tvl_24h_pct:.2f}%: capital may earn more elsewhere")
        if bankroll > 0 and pos.balance_usd > 0:
            target, why = size_target(rp, cfg)
            share = pos.balance_usd / bankroll * 100
            a.metrics["size_pct"], a.metrics["size_target_pct"] = share, target
            if share > target * 1.5:
                a.notes.append(f"position is {share:.0f}% of bankroll, target ≈{target:.0f}% ({why})")
        if snap.n < 60:
            a.notes.append(f"only {snap.n} candles available: indicators are less reliable")
        return a

    def _rebalance_economics(self, a: Advice, pool: PoolInfo, rec: dict) -> None:
        daily = pool.fee_tvl_24h_pct
        cost = self.cfg.rebalance_cost_pct
        if daily > 0:
            be = cost / daily * 24
            a.reasons.append(f"pool earns ≈{daily:.2f}%/day on TVL; rebalance cost ≈{cost:.2f}% → breaks even in "
                             f"≈{fmt_hours(be)} in range")

    # ----------------------------------------------------------------- planning
    def plan(self, pool_address: str, capital: float | None, params: dict | None) -> Advice:
        cfg = self.cfg
        pool = self.met.pool(pool_address)
        snap, cs, src = self._snap(pool)
        rp = regime_params(params, snap.regime, cfg, vol_class(snap.sigma_pct, TF_SEC[cfg.timeframe]))
        price = pool.current_price or snap.price
        a = Advice("(new)", pool.address, pool.label, "ENTER", 0)
        a.rec = recommend_range(price, snap, rp, pool, cfg)
        ls = learned_shape(params, vol_class(snap.sigma_pct, TF_SEC[cfg.timeframe]))
        if a.rec and ls:
            a.rec["shape"] = ls
        a.metrics = {"price": price, "regime": snap.regime, "rsi": snap.rsi, "adx": snap.adx, "atr_pct": snap.atr_pct,
                     "bb_pos": snap.bb_pos, "change_1h_pct": snap.change_1h_pct, "change_24h_pct": snap.change_24h_pct,
                     "pool_fee_tvl_24h_pct": pool.fee_tvl_24h_pct, "pool_tvl": pool.tvl, "volume_24h": pool.volume_24h,
                     "dynamic_fee_pct": pool.dynamic_fee_pct, "bin_step": pool.bin_step, "price_src": src,
                     "learned": rp["learned"], "samples": rp["n"], "group": rp.get("group"),
                     "stop_loss_pct": rp["stop_loss_pct"],
                     "oor_limit_hours": rp["oor_hours"], "oor_action": rp["oor_action"]}
        score = 0
        r = snap.rsi
        if snap.regime == "range":
            score += 1
            a.reasons.append("market is ranging: the best condition for DLMM fees")
        elif snap.regime == "trend_up":
            a.reasons.append("uptrend: price may run through the range; place it mostly above price")
        elif snap.regime == "trend_down":
            score -= 2
            a.reasons.append("downtrend: two-sided liquidity turns into the falling token")
        if r is not None:
            if r > 75:
                score -= 1
                a.reasons.append(f"RSI {r:.0f} is overbought: wait for a pullback or go one-sided above price")
            elif r < 25:
                score -= 1
                a.reasons.append(f"RSI {r:.0f} is oversold: bounces are likely but trends can extend")
            elif 35 <= r <= 65:
                score += 1
        hist = (params or {}).get("entry", {})
        for label, fn, val in (("RSI", rsi_bucket, r), ("Bollinger", bbpos_bucket, snap.bb_pos)):
            b = fn(val)
            st = hist.get("rsi" if label == "RSI" else "bb_pos", {}).get(b) if b else None
            if st and st["n"] >= 3:
                score += 1 if st["avg_pnl_pct"] > 0 else -1
                a.reasons.append(f"your past entries with {label} {b}: {st['n']} positions, avg {fmt_pct(st['avg_pnl_pct'])}, "
                                 f"win rate {st['win_rate'] * 100:.0f}%")
        if pool.tvl > 0:
            if pool.fee_tvl_24h_pct >= 2 * cfg.min_pool_fee_tvl_24h_pct:
                score += 1
            elif pool.fee_tvl_24h_pct < cfg.min_pool_fee_tvl_24h_pct:
                score -= 1
            a.reasons.append(f"pool fee/TVL 24h {pool.fee_tvl_24h_pct:.2f}% (TVL ${pool.tvl:,.0f})")
        if snap.change_1h_pct is not None and abs(snap.change_1h_pct) > cfg.crash_1h_pct / 2:
            score -= 2
            a.reasons.append(f"price moved {snap.change_1h_pct:+.1f}% in 1h: wait for it to settle")
        a.metrics["entry_score"] = score
        if score >= 2:
            a.action = "ENTER"
        elif score >= 0:
            a.action, a.urgency = "ENTER_SMALL", 1
        else:
            a.action, a.urgency = "WAIT", 1
        target, why = size_target(rp, cfg)
        bankroll = capital or cfg.bankroll_usd
        a.metrics["size_target_pct"] = target
        a.notes.append(f"size: ≈{target:.0f}% of bankroll ({why})"
                       + (f" → ≈${bankroll * target / 100:,.0f}" if bankroll else ""))
        if a.action == "ENTER_SMALL":
            a.notes.append("mixed signals: use half size")
        a.notes.append(f"exit plan: stop at -{rp['stop_loss_pct']:.1f}%, act after {fmt_hours(rp['oor_hours'])} out of range "
                       f"({rp['oor_action'] or 'regime-based'})")
        return a


def describe(a: Advice, sym_hint: str = "") -> list[str]:
    """Plain-text lines (shared by console and Telegram formatting)."""
    m = a.metrics
    lines = []
    if "lower" in m:
        state = "IN RANGE" if m["in_range"] else "OUT OF RANGE"
        lines.append(f"Range {fmt_price(m['lower'])} – {fmt_price(m['upper'])} | price {fmt_price(m['price'])} | {state}")
        lines.append(f"PnL {fmt_pct(m['pnl_pct'])} (${m['pnl_usd']:,.2f}) | value ${m['balance_usd']:,.2f} | "
                     f"unclaimed fees ${m['unclaimed_fee_usd']:,.2f}")
        lines.append(f"Distance: lower {fmt_pct(m['dist_lower_pct'], sign=False)} / upper "
                     f"{fmt_pct(m['dist_upper_pct'], sign=False)} | age {fmt_hours(m['age_hours'])}")
    elif "price" in m:
        lines.append(f"Price {fmt_price(m['price'])} | fee/TVL 24h {m['pool_fee_tvl_24h_pct']:.2f}% | "
                     f"TVL ${m['pool_tvl']:,.0f} | bin step {m['bin_step']}")
    ind = [f"regime {m.get('regime')}"]
    if m.get("rsi") is not None:
        ind.append(f"RSI {m['rsi']:.0f}")
    if m.get("adx") is not None:
        ind.append(f"ADX {m['adx']:.0f}")
    if m.get("atr_pct") is not None:
        ind.append(f"ATR {m['atr_pct']:.2f}%")
    if m.get("change_24h_pct") is not None:
        ind.append(f"24h {fmt_pct(m['change_24h_pct'])}")
    lines.append(" | ".join(ind))
    return lines
