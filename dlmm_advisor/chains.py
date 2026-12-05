"""Range extensions: the same trade, closed and reopened with one edge kept and the other moved.

Typical case: price runs above your range, you close and reopen in the same pool with the SAME
lower edge and a higher upper edge to follow the price. The closed position is not a real trade
(and not a scalp): it is a step ("link") of one longer trade. Links are left out of every
statistic; the last position of the chain carries the combined P&L, fees and holding time.
The mirror case (same upper edge, lower bottom: chasing the price down) is handled the same way.
"""
from __future__ import annotations

import math

LATE_OPEN_S = 120  # the new position may land a little before the old one's close is recorded


def _same_edge(a_bin, b_bin, a_price: float, b_price: float, bin_step: int) -> bool:
    if a_bin is not None and b_bin is not None:
        return abs(int(a_bin) - int(b_bin)) <= 1
    if a_price > 0 and b_price > 0:
        tol = max(1.5 * math.log(1 + max(bin_step or 1, 1) / 10_000), 0.003)
        return abs(math.log(b_price / a_price)) <= tol
    return False


def extends(a: dict, b: dict) -> str | None:
    """'up' or 'down' if position b continues position a with one edge kept and the other moved."""
    bs = a.get("bin_step") or b.get("bin_step") or 1
    same_low = _same_edge(a.get("lower_bin"), b.get("lower_bin"), a.get("min_price", 0), b.get("min_price", 0), bs)
    same_high = _same_edge(a.get("upper_bin"), b.get("upper_bin"), a.get("max_price", 0), b.get("max_price", 0), bs)
    higher_top = (b.get("max_price", 0) > a.get("max_price", 0) and not same_high)
    lower_bottom = (0 < b.get("min_price", 0) < a.get("min_price", 0) and not same_low)
    if same_low and higher_top:
        return "up"
    if same_high and lower_bottom:
        return "down"
    return None


def find_links(closed: list[dict], open_meta: list[dict], gap_minutes: float) -> dict[str, tuple[str, str]]:
    """{link address: (next position address, 'up'|'down')} for closed positions that were extended."""
    gap = gap_minutes * 60
    everything = [x for x in closed if x.get("created")] + [x for x in (open_meta or []) if x.get("created")]
    by_pool: dict[str, list[dict]] = {}
    for x in everything:
        by_pool.setdefault(x["pool"], []).append(x)
    links = {}
    for a in closed:
        if not a.get("closed") or a.get("skip") == "error":
            continue
        cands = [b for b in by_pool.get(a["pool"], []) if b["address"] != a["address"]
                 and a["closed"] - LATE_OPEN_S <= b["created"] <= a["closed"] + gap]
        cands.sort(key=lambda b: abs(b["created"] - a["closed"]))
        for b in cands:
            d = extends(a, b)
            if d:
                links[a["address"]] = (b["address"], d)
                break
    return links


def combine(samples: list[dict], open_meta: list[dict], gap_minutes: float) -> tuple[set[str], dict[str, dict]]:
    """Returns (addresses of links, {address of each closed chain end: combined numbers})."""
    links = find_links(samples, open_meta, gap_minutes)
    nxt = {a: b for a, (b, _) in links.items()}
    prev = {b: a for a, b in nxt.items()}
    by_addr = {s["address"]: s for s in samples}
    combined: dict[str, dict] = {}
    for end in by_addr:
        if end in nxt or end not in prev:
            continue                                   # not the last step of a chain
        chain = [end]
        while chain[-1] in prev and len(chain) < 200:
            chain.append(prev[chain[-1]])
        chain.reverse()
        steps = [by_addr[a] for a in chain if a in by_addr]
        first, last = steps[0], steps[-1]
        dep = max((s.get("deposits_usd") or 0) for s in steps)
        pnl = sum(s.get("pnl_usd") or 0 for s in steps)
        combined[end] = {
            "chain_len": len(steps), "chain_direction": links[chain[0]][1],
            "created": first.get("created"), "closed": last.get("closed"),
            "hours": ((last.get("closed") or 0) - (first.get("created") or 0)) / 3600,
            "pnl_usd": pnl, "pnl_pct": pnl / dep * 100 if dep > 0 else last.get("pnl_pct", 0),
            "fees_usd": sum(s.get("fees_usd") or 0 for s in steps), "deposits_usd": dep,
        }
    return set(links), combined


def apply(usable: list[dict], open_meta: list[dict], gap_minutes: float, scalp_max_minutes: float) -> tuple[list[dict], dict]:
    """Drop links, replace chain ends by their combined numbers. Returns (samples, summary)."""
    links, combined = combine(usable, open_meta, gap_minutes)
    out = []
    for s in usable:
        if s["address"] in links:
            continue
        c = combined.get(s["address"])
        if c:
            s = {**s, **c, "chained": True}
            if s.get("kind") == "scalp" and c["hours"] * 60 > scalp_max_minutes:
                s["kind"] = "swing"                     # a long trade whose last step happened to be short
            elif s.get("kind") == "scalp":
                s["seconds"] = c["hours"] * 3600
                s["fee_pct"] = c["fees_usd"] / c["deposits_usd"] * 100 if c["deposits_usd"] > 0 else s["fee_pct"]
                s["price_pct"] = s["pnl_pct"] - s["fee_pct"]
        out.append(s)
    return out, {"links": len(links), "chains": len(combined)}
