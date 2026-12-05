"""Technical indicators on pool-price candles (pure Python, no numpy needed)."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

from .sources import Candle

ADX_TREND = 25.0


def ema(values: list[float], n: int) -> list[float]:
    if not values:
        return []
    k = 2 / (n + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(closes: list[float], n: int = 14) -> float | None:
    if len(closes) <= n:
        return None
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    if al == 0:
        return 100.0 if ag > 0 else 50.0
    return 100 - 100 / (1 + ag / al)


def true_ranges(cs: list[Candle]) -> list[float]:
    out = []
    for i, c in enumerate(cs):
        if i == 0:
            out.append(c.h - c.l)
        else:
            pc = cs[i - 1].c
            out.append(max(c.h - c.l, abs(c.h - pc), abs(c.l - pc)))
    return out


def atr_pct(cs: list[Candle], n: int = 14) -> float | None:
    """Wilder ATR as % of price (per candle)."""
    if len(cs) <= n:
        return None
    trs = [tr / c.c * 100 if c.c > 0 else 0 for tr, c in zip(true_ranges(cs), cs)]
    a = sum(trs[1:n + 1]) / n
    for tr in trs[n + 1:]:
        a = (a * (n - 1) + tr) / n
    return a


def adx(cs: list[Candle], n: int = 14) -> tuple[float | None, float | None, float | None]:
    """Returns (ADX, +DI, -DI)."""
    if len(cs) < 2 * n + 1:
        return None, None, None
    trs = true_ranges(cs)
    pdm, mdm = [0.0], [0.0]
    for i in range(1, len(cs)):
        up = cs[i].h - cs[i - 1].h
        dn = cs[i - 1].l - cs[i].l
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
    tr_s = sum(trs[1:n + 1])
    p_s = sum(pdm[1:n + 1])
    m_s = sum(mdm[1:n + 1])
    dxs = []
    pdi = mdi = 0.0
    for i in range(n + 1, len(cs)):
        tr_s = tr_s - tr_s / n + trs[i]
        p_s = p_s - p_s / n + pdm[i]
        m_s = m_s - m_s / n + mdm[i]
        if tr_s <= 0:
            continue
        pdi = 100 * p_s / tr_s
        mdi = 100 * m_s / tr_s
        s = pdi + mdi
        dxs.append(100 * abs(pdi - mdi) / s if s > 0 else 0.0)
    if len(dxs) < n:
        return None, pdi, mdi
    a = sum(dxs[:n]) / n
    for dx in dxs[n:]:
        a = (a * (n - 1) + dx) / n
    return a, pdi, mdi


def bollinger(closes: list[float], n: int = 20, k: float = 2.0) -> tuple[float, float, float] | None:
    if len(closes) < n:
        return None
    w = closes[-n:]
    m = sum(w) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in w) / n)
    return m - k * sd, m, m + k * sd


def log_return_vol(closes: list[float], n: int = 50) -> float | None:
    """Std-dev of log returns (% per candle)."""
    w = [c for c in closes[-(n + 1):] if c > 0]
    if len(w) < 10:
        return None
    rs = [math.log(w[i] / w[i - 1]) for i in range(1, len(w))]
    m = sum(rs) / len(rs)
    return math.sqrt(sum((r - m) ** 2 for r in rs) / (len(rs) - 1)) * 100


@dataclass
class Snapshot:
    price: float
    n: int
    atr_pct: float | None = None
    vol_pct: float | None = None
    rsi: float | None = None
    adx: float | None = None
    plus_di: float | None = None
    minus_di: float | None = None
    bb_lower: float | None = None
    bb_upper: float | None = None
    bb_width_pct: float | None = None
    bb_pos: float | None = None
    ema_fast: float | None = None
    ema_slow: float | None = None
    ema_slope_pct: float | None = None
    change_1h_pct: float | None = None
    change_24h_pct: float | None = None
    vol_ratio: float | None = None
    regime: str = "unknown"

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def sigma_pct(self) -> float | None:
        """Per-candle volatility estimate used for range sizing (ATR%, else log-return vol)."""
        return self.atr_pct or self.vol_pct


def snapshot(cs: list[Candle], tf_sec: int) -> Snapshot:
    if not cs:
        return Snapshot(price=0.0, n=0)
    closes = [c.c for c in cs]
    s = Snapshot(price=closes[-1], n=len(cs))
    s.atr_pct = atr_pct(cs)
    s.vol_pct = log_return_vol(closes)
    s.rsi = rsi(closes)
    s.adx, s.plus_di, s.minus_di = adx(cs)
    bb = bollinger(closes)
    if bb:
        s.bb_lower, mid, s.bb_upper = bb
        s.bb_width_pct = (s.bb_upper - s.bb_lower) / mid * 100 if mid else None
        rng = s.bb_upper - s.bb_lower
        s.bb_pos = (closes[-1] - s.bb_lower) / rng if rng > 0 else 0.5
    if len(closes) >= 50:
        ef, es = ema(closes, 20), ema(closes, 50)
        s.ema_fast, s.ema_slow = ef[-1], es[-1]
        k = min(10, len(ef) - 1)
        s.ema_slope_pct = (ef[-1] / ef[-1 - k] - 1) * 100 if ef[-1 - k] else 0.0
    for hours, attr in ((1, "change_1h_pct"), (24, "change_24h_pct")):
        k = max(1, int(hours * 3600 / tf_sec))
        if len(closes) > k and closes[-1 - k] > 0:
            setattr(s, attr, (closes[-1] / closes[-1 - k] - 1) * 100)
    vols = [c.v for c in cs]
    if len(vols) >= 48 and sum(vols[-48:-6]) > 0:
        recent = sum(vols[-6:]) / 6
        base = sum(vols[-48:-6]) / 42
        s.vol_ratio = recent / base if base > 0 else None
    s.regime = classify(s)
    return s


def classify(s: Snapshot) -> str:
    if s.adx is None or s.ema_fast is None:
        return "unknown"
    if s.adx >= ADX_TREND:
        if s.ema_fast > s.ema_slow and (s.ema_slope_pct or 0) > 0 and (s.plus_di or 0) > (s.minus_di or 0):
            return "trend_up"
        if s.ema_fast < s.ema_slow and (s.ema_slope_pct or 0) < 0 and (s.minus_di or 0) > (s.plus_di or 0):
            return "trend_down"
    return "range"
