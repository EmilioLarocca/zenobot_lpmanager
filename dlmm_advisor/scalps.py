"""Scalps: positions held for minutes or seconds (e.g. a 17-bin Spot opened on a volume spike).

They are recognised automatically by holding time, analysed AFTER they close, and kept apart
from the regular (swing) rules. No price replay is needed: Meteora's own records give fees,
P&L, holding time and range; the pool's 5-minute candles around the entry give the context
(volume, pump before entry, how new the pool was).
"""
from __future__ import annotations

from collections import defaultdict

from .sources import Candle, PoolInfo, Position
from .util import esc, fmt_hours, mask, mean, median

CONTEXT_BEFORE = 2 * 3600  # 5m candles fetched before the entry (one Meteora request)


def is_scalp(pos: Position, max_minutes: float) -> bool:
    return bool(pos.created and pos.closed and (pos.closed - pos.created) <= max_minutes * 60)


def context_window(pos: Position) -> tuple[str, int, int]:
    return ("5m", pos.created - CONTEXT_BEFORE, pos.created + 300)


def _bins(pos: Position, bin_step: int) -> int | None:
    raw = pos.raw or {}
    if raw.get("lowerBinId") is not None and raw.get("upperBinId") is not None:
        return int(pos.upper_bin) - int(pos.lower_bin) + 1
    if pos.min_price > 0 and pos.max_price >= pos.min_price and bin_step:
        import math
        return int(round(math.log(pos.max_price / pos.min_price) / math.log(1 + bin_step / 10_000))) + 1
    return None


def build_scalp_sample(base: dict, pool: PoolInfo, pos: Position, candles: list[Candle]) -> dict:
    """`base` holds the common fields; `candles` are the pool's 5m candles around the entry."""
    secs = pos.closed - pos.created
    dep = pos.deposits_usd
    fee_pct = pos.fees_total_usd / dep * 100 if dep > 0 else 0.0
    s = dict(base)
    s.update({
        "kind": "scalp", "seconds": secs, "hours": secs / 3600, "bins": _bins(pos, pool.bin_step),
        "fee_pct": fee_pct, "price_pct": pos.pnl_pct - fee_pct,
        "fee_per_min_pct": fee_pct / max(secs / 60, 0.25),
    })
    before = [c for c in candles if c.t + 300 <= pos.created]   # complete 5m candles before entry
    entry = [c for c in candles if c.t <= pos.created < c.t + 300]
    if before:
        s["vol_5m"] = before[-1].v                               # the last full 5 minutes before you opened
        s["vol_30m"] = sum(c.v for c in before[-6:])
        if len(before) >= 7 and before[-7].c > 0:
            s["pump_30m_pct"] = (before[-1].c / before[-7].c - 1) * 100
        first = before[0].t
        s["pool_age_min"] = (pos.created - first) / 60 if first > pos.created - CONTEXT_BEFORE + 600 else None
        s["new_pool"] = s["pool_age_min"] is not None and s["pool_age_min"] < 60
    elif entry:
        s["new_pool"], s["pool_age_min"] = True, 0.0             # no candle before entry: brand-new pool
    if entry:
        c = entry[0]
        s["vol_entry_5m"] = c.v
        s["entry_candle_range_pct"] = (c.h / c.l - 1) * 100 if c.l > 0 else None
    s["has_context"] = bool(before or entry)
    return s


# ------------------------------------------------------------------------------ learning
def _bucket(v, edges, labels):
    if v is None:
        return None
    for e, lab in zip(edges, labels):
        if v < e:
            return lab
    return labels[-1]


DIMENSIONS = {
    "hold": ("hold time", lambda s: _bucket(s.get("seconds"), [60, 180, 600, 1800],
                                            ["<1 min", "1–3 min", "3–10 min", "10–30 min", "30+ min"])),
    "bins": ("bins", lambda s: _bucket(s.get("bins"), [11, 21, 41], ["≤10 bins", "11–20 bins", "21–40 bins", "41+ bins"])),
    "volume": ("5m volume at entry", lambda s: _bucket(s.get("vol_5m"), [50_000, 100_000, 300_000, 1_000_000],
                                                       ["<$50k", "$50–100k", "$100–300k", "$300k–1M", "$1M+"])),
    "pump": ("price move in the 30 min before entry",
             lambda s: _bucket(s.get("pump_30m_pct"), [-10, 10, 30, 100], ["fell >10%", "±10%", "+10–30%", "+30–100%", "+100%+"])),
    "age": ("pool age", lambda s: None if s.get("new_pool") is None else ("pool <1h old" if s["new_pool"] else "pool 1h+ old")),
    "size": ("position size", lambda s: _bucket(s.get("deposits_usd"), [250, 1000, 5000],
                                               ["<$250", "$250–1k", "$1–5k", "$5k+"])),
}
ORDER = {
    "hold": ["<1 min", "1–3 min", "3–10 min", "10–30 min", "30+ min"],
    "bins": ["≤10 bins", "11–20 bins", "21–40 bins", "41+ bins"],
    "volume": ["<$50k", "$50–100k", "$100–300k", "$300k–1M", "$1M+"],
    "pump": ["fell >10%", "±10%", "+10–30%", "+30–100%", "+100%+"],
    "age": ["pool <1h old", "pool 1h+ old"],
    "size": ["<$250", "$250–1k", "$1–5k", "$5k+"],
}
MIN_N = 3


def _stats(xs: list[dict]) -> dict:
    p = [x["pnl_pct"] for x in xs]
    return {"n": len(xs), "avg_pnl_pct": mean(p), "win_rate": sum(v > 0 for v in p) / len(p),
            "total_pnl_usd": sum(x["pnl_usd"] for x in xs), "avg_fee_pct": mean([x["fee_pct"] for x in xs]),
            "avg_price_pct": mean([x["price_pct"] for x in xs])}


def aggregate_scalps(scalps: list[dict]) -> dict:
    if not scalps:
        return {"n": 0, "insights": []}
    out = {"n": len(scalps), **_stats(scalps),
           "median_seconds": median([s["seconds"] for s in scalps]),
           "fees_covered_price_loss": sum(s["fee_pct"] >= -s["price_pct"] for s in scalps) / len(scalps),
           "dims": {}}
    for key, (_, fn) in DIMENSIONS.items():
        groups = defaultdict(list)
        for s in scalps:
            b = fn(s)
            if b:
                groups[b].append(s)
        out["dims"][key] = {b: _stats(v) for b, v in groups.items()}
    # best combination of the three things you control at entry (volume) and in the trade (bins, hold)
    combos = defaultdict(list)
    for s in scalps:
        k = (DIMENSIONS["volume"][1](s), DIMENSIONS["bins"][1](s), DIMENSIONS["hold"][1](s))
        if all(k):
            combos[" · ".join(k)].append(s)
    ranked = sorted(((k, _stats(v)) for k, v in combos.items() if len(v) >= MIN_N),
                    key=lambda kv: kv[1]["avg_pnl_pct"], reverse=True)
    out["best_setups"] = ranked[:3]
    out["worst_setups"] = ranked[::-1][:2] if len(ranked) > 3 else []
    out["insights"] = scalp_insights(out)
    return out


def _best_worst(dim: dict, key: str):
    rows = [(b, st) for b, st in dim.items() if st["n"] >= MIN_N]
    if len(rows) < 2:
        return None, None
    rows.sort(key=lambda r: r[1]["avg_pnl_pct"])
    return rows[-1], rows[0]


def scalp_insights(p: dict) -> list[str]:
    msgs = []
    if p["n"] < MIN_N:
        return [f"Only {p['n']} scalps so far: suggestions start from {MIN_N}."]
    msgs.append(f"{p['n']} scalps: win rate {p['win_rate'] * 100:.0f}%, avg {p['avg_pnl_pct']:+.2f}% "
                f"(fees {p['avg_fee_pct']:+.2f}%, price {p['avg_price_pct']:+.2f}%), total ${p['total_pnl_usd']:,.0f}. "
                f"Fees covered the price loss in {p['fees_covered_price_loss'] * 100:.0f}% of them.")
    phrasing = {
        "hold": "Held {best}: avg {b:+.2f}% ({bn}); held {worst}: {w:+.2f}% ({wn}).",
        "bins": "With {best}: avg {b:+.2f}% ({bn}); with {worst}: {w:+.2f}% ({wn}).",
        "volume": "Entered at {best} 5m volume: avg {b:+.2f}% ({bn}); at {worst}: {w:+.2f}% ({wn}).",
        "pump": "When price had {best} in the 30 min before: avg {b:+.2f}% ({bn}); when it had {worst}: {w:+.2f}% ({wn}).",
        "age": "In a {best}: avg {b:+.2f}% ({bn}); in a {worst}: {w:+.2f}% ({wn}).",
        "size": "Size {best}: avg {b:+.2f}% ({bn}); size {worst}: {w:+.2f}% ({wn}).",
    }
    for key in ("volume", "hold", "bins", "pump", "age", "size"):
        best, worst = _best_worst(p["dims"].get(key, {}), key)
        if not best or best[1]["avg_pnl_pct"] - worst[1]["avg_pnl_pct"] < 0.3:
            continue
        msgs.append(phrasing[key].format(best=best[0], worst=worst[0], b=best[1]["avg_pnl_pct"], bn=best[1]["n"],
                                         w=worst[1]["avg_pnl_pct"], wn=worst[1]["n"]))
    vol = p["dims"].get("volume", {})
    losing = [b for b in ORDER["volume"] if vol.get(b, {}).get("n", 0) >= MIN_N and vol[b]["avg_pnl_pct"] < 0]
    winning = [b for b in ORDER["volume"] if vol.get(b, {}).get("n", 0) >= MIN_N and vol[b]["avg_pnl_pct"] > 0]
    if losing and winning and ORDER["volume"].index(losing[0]) < ORDER["volume"].index(winning[0]):
        msgs.append(f"Volume below {winning[0].split('–')[0].lstrip('<')} per 5 min has not paid for you: skip those spikes.")
    if p.get("best_setups"):
        k, st = p["best_setups"][0]
        msgs.append(f"Best setup so far: {k} → avg {st['avg_pnl_pct']:+.2f}%, win rate {st['win_rate'] * 100:.0f}% "
                    f"({st['n']} scalps).")
    return msgs


# ------------------------------------------------------------------------------ messages
def scalp_card(s: dict, sp: dict | None) -> str:
    """Telegram card sent shortly after a scalp closes."""
    secs = s.get("seconds", 0)
    held = f"{secs:.0f}s" if secs < 120 else fmt_hours(secs / 3600)
    chained = f" ({s['chain_len'] - 1} range extensions, combined)" if s.get("chained") else ""
    lines = [f"⚡ <b>Scalp closed</b>{esc(chained)} · {esc(s.get('pool_name', ''))} · {mask(s['address'])}",
             esc(f"Held {held} · {s.get('bins') or '?'} bins · size ${s.get('deposits_usd', 0):,.0f}"),
             esc(f"Fees {s['fee_pct']:+.2f}% · price {s['price_pct']:+.2f}% · net {s['pnl_pct']:+.2f}% "
                 f"(${s.get('pnl_usd', 0):,.2f})")]
    ctx = []
    if s.get("vol_5m") is not None:
        ctx.append(f"5m volume before entry ${s['vol_5m']:,.0f}")
    if s.get("pump_30m_pct") is not None:
        ctx.append(f"price {s['pump_30m_pct']:+.0f}% in the 30 min before")
    if s.get("new_pool"):
        ctx.append("pool under 1h old")
    if ctx:
        lines.append(esc("Entry: " + ", ".join(ctx)))
    tips = compare_to_history(s, sp)
    lines += ["• " + esc(t) for t in tips]
    return "\n".join(lines)


def compare_to_history(s: dict, sp: dict | None) -> list[str]:
    if not sp or sp.get("n", 0) < MIN_N:
        return ["Not enough scalps yet to compare. Suggestions start after a few more."]
    tips = []
    names = {"hold": "held", "bins": "with", "volume": "entered at 5m volume", "pump": "after price had", "age": "in a"}
    for key in ("hold", "bins", "volume", "pump", "age"):
        dim = sp["dims"].get(key, {})
        mine = DIMENSIONS[key][1](s)
        best, _ = _best_worst(dim, key)
        if not mine or not best or mine == best[0] or mine not in dim or dim[mine]["n"] < MIN_N:
            continue
        gap = best[1]["avg_pnl_pct"] - dim[mine]["avg_pnl_pct"]
        if gap >= 0.3:
            tips.append(f"Your scalps {names[key]} {mine} average {dim[mine]['avg_pnl_pct']:+.2f}%, "
                        f"vs {best[1]['avg_pnl_pct']:+.2f}% {names[key]} {best[0]}.")
    if not tips:
        tips.append("This one matches your better-performing scalp conditions.")
    return tips[:3]


def scalps_text(sp: dict | None, html: bool = False) -> str:
    e = esc if html else str
    if not sp or not sp.get("n"):
        return "No scalps analysed yet (positions held up to the scalp limit, 30 min by default)."
    lines = ["<b>⚡ Scalps</b>" if html else "⚡ Scalps"]
    lines += ["• " + e(x) for x in sp.get("insights", [])]
    for key in ("volume", "hold", "bins"):
        dim = sp["dims"].get(key, {})
        rows = [f"{b}: {dim[b]['avg_pnl_pct']:+.2f}% ({dim[b]['n']}, win {dim[b]['win_rate'] * 100:.0f}%)"
                for b in ORDER[key] if b in dim]
        if rows:
            lines.append(e(f"{DIMENSIONS[key][0].capitalize()}: " + " · ".join(rows)))
    return "\n".join(lines)
