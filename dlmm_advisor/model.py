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


class RangeModel:
    def __init__(self, pl: float, pu: float, bin_step_bps: int, p_ref: float | None = None, capital: float = 1.0):
        if pl <= 0:
            raise ValueError("lower price must be > 0")
        self.pl = pl
        self.pu = max(pu, pl)
        self.bin_step = max(int(bin_step_bps), 1)
        self.r = 1 + self.bin_step / 10_000
        self.lnr = math.log(self.r)
        self.n = max(1, int(round(math.log(self.pu / self.pl) / self.lnr)) + 1)
        self.v = 1.0
        if p_ref:
            self.set_value(p_ref, capital)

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
        return (self.r ** -j - self.r ** -self.n) / (1 - 1 / self.r) / self.pl

    def raw(self, p: float) -> float:
        j = self._j(p)
        return j + p * self._inv_sum(j)

    def value(self, p: float) -> float:
        return self.v * self.raw(p)

    def set_value(self, p: float, capital: float) -> None:
        self.v = capital / self.raw(p)

    def composition(self, p: float) -> tuple[float, float]:
        """(amount X, amount Y) held at price p."""
        j = self._j(p)
        return self.v * self._inv_sum(j), self.v * j

    def in_range(self, p: float) -> bool:
        return self.pl <= p <= self.pu

    def rel_position(self, p: float) -> float:
        """0 = price at lower edge, 1 = upper edge (can be outside 0..1)."""
        w = self.log_width
        return math.log(p / self.pl) / w if w > 0 else 0.5

    def recentered(self, p: float, capital: float, rel: float = 0.5) -> "RangeModel":
        w = self.log_width
        pl = p * math.exp(-rel * w)
        return RangeModel(pl, pl * math.exp(w), self.bin_step, p_ref=p, capital=capital)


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


def simulate(cs: list[Candle], start: int, end: int, model: RangeModel, fee_rate: float,
             policy: Policy, tf_h: float) -> SimResult:
    """Walk the price path from candle `start` (entry) to `end` (inclusive) and apply the policy.

    `model` must already be normalised so that model.value(cs[start].c) == 1.
    `fee_rate` = fraction of current position value earned per in-range hour.
    """
    m = model
    fees = fee_units = inrange_h = oor = 0.0
    peak, max_dd, reb = 1.0, 0.0, 0
    eq = 1.0
    reason = "end"
    t_exit = cs[start].t
    hours = 0.0
    for i in range(start + 1, end + 1):
        p = cs[i].c
        if p <= 0:
            continue
        hours += tf_h
        t_exit = cs[i].t
        val = m.value(p)
        if m.in_range(p):
            fees += fee_rate * val * tf_h
            fee_units += val * tf_h
            inrange_h += tf_h
            oor = 0.0
        else:
            oor += tf_h
        eq = val + fees
        peak = max(peak, eq)
        max_dd = max(max_dd, 1 - eq / peak)
        if policy.stop_loss is not None and eq - 1 <= -policy.stop_loss:
            reason = "stop_loss"
            break
        if policy.take_profit is not None and eq - 1 >= policy.take_profit:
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
    return SimResult(eq - 1, reason, hours, inrange_h, reb, max_dd, t_exit, fee_units, fees)


def hodl_return(model: RangeModel, p0: float, p1: float) -> float:
    x, y = model.composition(p0)
    return x * p1 + y - 1
