"""DLMM position value model and equity-path simulator.

Model (first-order, 'Spot' shape): every bin k in [lower, upper] carries the same value v
measured in token Y at its own bin price q_k. Bins above the active price hold X, bins at
or below hold Y. Crossing a bin swaps its content at q_k, so per-bin value at its own price
is conserved (fees aside). Position value at price p (in Y):

    V(p) = v * ( j(p) + p * sum_{k >= j(p)} 1/q_k )

with j(p) = number of bins whose price <= p. The sum is geometric -> O(1).
Prices are pool prices (Y per X), the same units as Meteora's min/max price.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict

from .sources import Candle


def shape_profile(shape: str, n: int, ja: int) -> list[float]:
    """Relative liquidity per bin for a Meteora strategy shape, with the active bin at index ja.
    Spot: flat. Curve: highest at the active bin, falling linearly to the edges. Bid-Ask: lowest at
    the active bin, rising to the edges."""
    if shape not in ("curve", "bidask") or n <= 1:
        return [1.0] * n
    ja = max(0, min(n - 1, ja))
    D = max(ja, n - 1 - ja) or 1
    if shape == "curve":
        return [float(D - abs(k - ja) + 1) for k in range(n)]
    return [float(abs(k - ja) + 1) for k in range(n)]


class RangeModel:
    def __init__(self, pl: float, pu: float, bin_step_bps: int, p_ref: float | None = None, capital: float = 1.0,
                 shape: str = "spot", profile: list[float] | None = None, x_share: float | None = None):
        """`shape` spot|curve|bidask (profile built around p_ref), or `profile`: relative liquidity per
        bin (custom). `x_share`: value share deposited in the base token (bins above the price), used to
        balance the two sides as the real deposit was."""
        if pl <= 0:
            raise ValueError("lower price must be > 0")
        self.pl = pl
        self.pu = max(pu, pl)
        self.bin_step = max(int(bin_step_bps), 1)
        self.r = 1 + self.bin_step / 10_000
        self.lnr = math.log(self.r)
        self.n = max(1, int(round(math.log(self.pu / self.pl) / self.lnr)) + 1)
        self.v = 1.0
        self.shape = shape if profile is None else "custom"
        self.x_share = x_share
        self.w: list[float] | None = None
        ja = self._j(p_ref) - 1 if p_ref else 0
        if profile is not None and len(profile) == self.n and sum(profile) > 0:
            w = list(profile)
        elif shape in ("curve", "bidask") and p_ref:
            w = shape_profile(shape, self.n, ja)
        else:
            w = None
        if w is not None and x_share is not None and p_ref:
            w = self._balance(w, ja, x_share)
        if w is not None:
            tot = sum(w)
            self.w = [x / tot for x in w]
            self.q = [self.pl * self.r ** k for k in range(self.n)]
            self.A = [0.0]
            for x in self.w:
                self.A.append(self.A[-1] + x)
            self.S = [0.0] * (self.n + 1)
            for k in range(self.n - 1, -1, -1):
                self.S[k] = self.S[k + 1] + self.w[k] / self.q[k]
        if p_ref:
            self.set_value(p_ref, capital)

    def _balance(self, w: list[float], ja: int, xs: float) -> list[float]:
        up = [k for k in range(self.n) if k > ja]
        dn = [k for k in range(self.n) if k < ja]
        su, sd = sum(w[k] for k in up), sum(w[k] for k in dn)
        if not up or not dn or su <= 0 or sd <= 0 or not 0 < xs < 1:
            return w
        out = list(w)
        mid = w[ja] if 0 <= ja < self.n else 0
        for k in up:
            out[k] = w[k] / su * xs
        for k in dn:
            out[k] = w[k] / sd * (1 - xs)
        if 0 <= ja < self.n:
            out[ja] = mid / (su + sd + mid) if (su + sd + mid) else 0
        return out

    @property
    def log_width(self) -> float:
        return math.log(self.pu / self.pl)

    def _j(self, p: float) -> int:
        if p < self.pl:
            return 0
        k = int(math.floor(math.log(p / self.pl) / self.lnr + 1e-9)) + 1
        return min(k, self.n)

    def _inv_sum(self, j: int) -> float:
        if j >= self.n:
            return 0.0
        if self.w is not None:
            return self.S[j]
        return (self.r ** -j - self.r ** -self.n) / (1 - 1 / self.r) / self.pl

    def _below(self, j: int) -> float:
        return self.A[j] if self.w is not None else float(j)

    def raw(self, p: float) -> float:
        j = self._j(p)
        return self._below(j) + p * self._inv_sum(j)

    def value(self, p: float) -> float:
        return self.v * self.raw(p)

    def set_value(self, p: float, capital: float) -> None:
        self.v = capital / self.raw(p)

    def composition(self, p: float) -> tuple[float, float]:
        """(amount X, amount Y) held at price p."""
        j = self._j(p)
        return self.v * self._inv_sum(j), self.v * self._below(j)

    def active_share(self, p: float) -> float:
        """Share of the position's liquidity sitting in the bin the price is in (what earns fees)."""
        if self.w is None:
            return 1.0 / self.n
        k = max(0, min(self.n - 1, self._j(p) - 1))
        return self.w[k]

    def in_range(self, p: float) -> bool:
        return self.pl <= p <= self.pu

    def rel_position(self, p: float) -> float:
        """0 = price at lower edge, 1 = upper edge (can be outside 0..1)."""
        w = self.log_width
        return math.log(p / self.pl) / w if w > 0 else 0.5

    def recentered(self, p: float, capital: float, rel: float = 0.5) -> "RangeModel":
        w = self.log_width
        pl = p * math.exp(-rel * w)
        shape = self.shape if self.shape in ("curve", "bidask") else "spot"
        return RangeModel(pl, pl * math.exp(w), self.bin_step, p_ref=p, capital=capital, shape=shape)


def range_from_width(p: float, log_width: float, rel: float = 0.5) -> tuple[float, float]:
    """Range of given log width placed so that price sits at `rel` (0=lower edge, 1=upper edge)."""
    pl = p * math.exp(-rel * log_width)
    return pl, pl * math.exp(log_width)


def bins_for(log_width: float, bin_step: int) -> int:
    return max(1, int(round(log_width / math.log(1 + max(bin_step, 1) / 10_000))) + 1)


@dataclass
class Policy:
    oor_exit_h: float | None = None
    stop_loss: float | None = None          # fraction, e.g. 0.08 = -8%
    take_profit: float | None = None        # fraction
    rebalance_after_h: float | None = None  # re-center after this many hours out of range
    rebalance_cost: float = 0.004           # fraction of capital lost per rebalance

    def key(self) -> str:
        f = lambda x: "inf" if x is None else f"{x:g}"
        return f"oor={f(self.oor_exit_h)}|sl={f(self.stop_loss)}|tp={f(self.take_profit)}|rb={f(self.rebalance_after_h)}"


@dataclass
class SimResult:
    ret: float
    exit_reason: str
    hours: float
    inrange_h: float
    rebalances: int
    max_dd: float
    exit_t: int
    fee_units: float
    fees: float

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class VolumeFees:
    """Fees earned candle by candle from the volume actually traded while in range.

    fee_i = coef * volume_i * share(L) / share(L0)
    share(L) = L / (L + b): your part of the active bin, where L is your liquidity in the active bin
    (USD) and b the other providers' liquidity in it (fitted per pool from your positions; None means
    fees simply proportional to L, 0 means you own the bin). `coef` is calibrated so the replay of the
    real position earns exactly the fees it really earned, so the volume unit does not matter.
    """
    vol: list[float]
    coef: float
    dep: float
    L0: float
    b: float | None

    def ratio_for(self, L: float) -> float:
        if self.L0 <= 0:
            return 1.0
        if self.b is None:
            return L / self.L0
        if self.b <= 0:
            return 1.0
        return (L / (L + self.b)) / (self.L0 / (self.L0 + self.b))

    def fee(self, i: int, val: float, m: "RangeModel", p: float) -> float:
        return self.coef * self.vol[i] * self.ratio_for(val * self.dep * m.active_share(p))


def simulate(cs: list[Candle], start: int, end: int, model: RangeModel, fee_rate: float,
             policy: Policy, tf_h: float, fees_model: VolumeFees | None = None,
             usd: list[float] | None = None) -> SimResult:
    """Walk the price path from candle `start` (entry) to `end` (inclusive) and apply the policy.

    `model` must already be normalised so that model.value(cs[start].c) == 1.
    Fees: `fees_model` (volume-based) when given, else `fee_rate` = fraction of position value per
    in-range hour. `usd`: quote-token USD price per candle (e.g. SOL/USD) to measure in USD; stops
    then trigger on USD value, and after an early exit the proceeds stay in the quote token.
    """
    m = model
    fees = fee_units = inrange_h = oor = 0.0
    peak, max_dd, reb = 1.0, 0.0, 0
    eq = 1.0
    reason = "end"
    t_exit = cs[start].t
    hours = 0.0
    q0 = usd[start] if usd and usd[start] > 0 else None
    for i in range(start + 1, end + 1):
        p = cs[i].c
        if p <= 0:
            continue
        hours += tf_h
        t_exit = cs[i].t
        val = m.value(p)
        if m.in_range(p):
            if fees_model is not None:
                fees += fees_model.fee(i, val, m, p)
                fee_units += fees_model.vol[i]
            else:
                fees += fee_rate * val * tf_h
                fee_units += val * tf_h
            inrange_h += tf_h
            oor = 0.0
        else:
            oor += tf_h
        eq = val + fees
        q = usd[i] / q0 if q0 and usd[i] > 0 else 1.0
        eq_m = eq * q                      # equity in the unit we measure (USD or quote)
        peak = max(peak, eq_m)
        max_dd = max(max_dd, 1 - eq_m / peak)
        if policy.stop_loss is not None and eq_m - 1 <= -policy.stop_loss:
            reason = "stop_loss"
            break
        if policy.take_profit is not None and eq_m - 1 >= policy.take_profit:
            reason = "take_profit"
            break
        if not m.in_range(p):
            if policy.rebalance_after_h is not None and oor >= policy.rebalance_after_h:
                m = m.recentered(p, val * (1 - policy.rebalance_cost))
                reb += 1
                oor = 0.0
                continue
            if policy.oor_exit_h is not None and oor >= policy.oor_exit_h:
                reason = "out_of_range"
                break
    q_end = usd[end] / q0 if q0 and usd[end] > 0 else 1.0
    return SimResult(eq * q_end - 1, reason, hours, inrange_h, reb, max_dd, t_exit, fee_units, fees)


def fit_saturation(points: list[tuple[float, float]]) -> tuple[float | None, bool]:
    """Fit share = L/(L+b) from (L, g) pairs of one pool: L = your USD per bin, g = fees per unit of
    in-range volume. Returns (b, fitted). b=None means fees proportional to L (no saturation).
    Needs >= 4 positions whose liquidity per bin differs at least 2x."""
    pts = [(L, g) for L, g in points if L > 0 and g > 0]
    if len(pts) < 4:
        return None, False
    lo, hi = min(L for L, _ in pts), max(L for L, _ in pts)
    if hi / lo < 2:
        return None, False
    cands: list[float | None] = [None, 0.0] + [lo / 20 * (hi * 20 / (lo / 20)) ** (k / 40) for k in range(41)]
    best, best_sse = None, float("inf")
    for b in cands:
        if b is None:
            shares = [math.log(L) for L, _ in pts]
        elif b == 0:
            shares = [0.0 for _ in pts]
        else:
            shares = [math.log(L / (L + b)) for L, _ in pts]
        r = [math.log(g) - sh for (L, g), sh in zip(pts, shares)]
        mu = sum(r) / len(r)
        sse = sum((x - mu) ** 2 for x in r)
        if sse < best_sse - 1e-12:
            best, best_sse = b, sse
    return best, True


def hodl_return(model: RangeModel, p0: float, p1: float) -> float:
    x, y = model.composition(p0)
    return x * p1 + y - 1
