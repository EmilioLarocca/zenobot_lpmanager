"""Formatting for console and Telegram (HTML)."""
from __future__ import annotations

from .advisor import URGENCY, Advice, describe
from .scalps import scalp_card, scalps_text
from .util import esc, fmt_hours, fmt_pct, fmt_price, mask

ICON = {"EXIT": "🔴", "REBALANCE": "🟠", "RESHAPE": "🟡", "WATCH": "🟡", "TAKE_PROFIT": "🟢", "HOLD": "⚪",
        "CHECK": "⚪", "ENTER": "🟢", "ENTER_SMALL": "🟡", "WAIT": "🔴"}


def _b(s: str, html: bool) -> str:
    return f"<b>{esc(s)}</b>" if html else s


def group_label(g: str | None) -> str:
    """' (high-volatility pools, ranging market)' for a rules group key like 'vol:high|range'."""
    if not g or g == "all":
        return ""
    vol, _, reg = g.partition("|") if g.startswith("vol:") else ("", "", g)
    parts = []
    if vol:
        parts.append({"low": "calm pools", "mid": "medium-volatility pools", "high": "high-volatility pools"}[vol[4:]])
    if reg:
        parts.append({"range": "ranging market", "trend_up": "uptrend", "trend_down": "downtrend"}.get(reg, reg))
    return " in " + ", ".join(parts) if parts else ""


def advice_text(a: Advice, html: bool = False) -> str:
    e = esc if html else str
    head = f"{ICON.get(a.action, '')} {a.action} · {a.pool_name}"
    if a.position != "(new)":
        head += f" · pos {mask(a.position)}"
    lines = [_b(head, html) + (f"  [{URGENCY[a.urgency]}]" if a.urgency else "")]
    lines += [e(x) for x in describe(a)]
    for r in a.reasons:
        lines.append("→ " + e(r))
    for n in a.notes:
        lines.append("• " + e(n))
    if a.rec and a.action not in ("EXIT", "WAIT"):
        r = a.rec
        lines.append(_b("Suggested range", html) + e(
            f": {fmt_price(r['lower'])} – {fmt_price(r['upper'])} (width {r['width_pct']:.1f}%, {r['bins']} bins, "
            f"{r['width_mult']:.2f}× vol over ~{fmt_hours(r['hold_hours'])})"))
        lines.append(e(f"Shape: {r['shape']}"))
        if r.get("bins_note"):
            lines.append("• " + e(r["bins_note"]))
    m = a.metrics
    if m.get("learned") is not None:
        src = (f"learned from {m.get('samples', 0)} closed positions{group_label(m.get('group'))}"
               if m.get("learned") else "defaults (still learning)")
        lines.append(e(f"Rules: {src}; prices via {m.get('price_src', '?')}"))
        if m.get("not_used"):
            lines.append(e("Not applied (failed the out-of-sample check): " + ", ".join(m["not_used"])))
    return "\n".join(lines)


def digest_text(advices: list[Advice], params: dict | None, html: bool = False) -> str:
    e = esc if html else str
    lines = [_b("DLMM daily digest", html)]
    if not advices:
        lines.append("No open positions.")
    tot_val = sum(a.metrics.get("balance_usd", 0) for a in advices)
    tot_pnl = sum(a.metrics.get("pnl_usd", 0) for a in advices)
    tot_fee = sum(a.metrics.get("unclaimed_fee_usd", 0) for a in advices)
    if advices:
        lines.append(e(f"{len(advices)} positions · value ${tot_val:,.2f} · PnL ${tot_pnl:,.2f} · unclaimed ${tot_fee:,.2f}"))
        for a in sorted(advices, key=lambda x: -x.urgency):
            m = a.metrics
            lines.append(e(f"{ICON.get(a.action, '')} {a.action:<11} {a.pool_name} {fmt_pct(m.get('pnl_pct'))} "
                           f"{'in' if m.get('in_range') else 'OUT'} range"))
    if params:
        lines.append("")
        lines.append(_b("What your history says", html))
        for s in params.get("insights", [])[:6]:
            lines.append("• " + e(s))
        sp = params.get("scalps") or {}
        for s in sp.get("insights", [])[:3]:
            lines.append("⚡ " + e(s))
    return "\n".join(lines)


def params_text(p: dict | None, html: bool = False) -> str:
    e = esc if html else str
    if not p:
        return "No learned parameters yet. Run `learn` first."
    lines = [_b(f"Learned from {p['n_sim']} replayed / {p['n']} closed positions", html)
             + (" (provisional)" if p.get("provisional") else "")]
    for name, r in p.get("regimes", {}).items():
        if not r.get("n") or ("|" in name and r.get("n_sim", 0) < 5):
            continue
        name = name if name == "all" else group_label(name)[4:]
        sl = r.get("stop_loss_pct")
        lines.append(e(
            f"[{name}] n={r['n']} win {r['win_rate'] * 100:.0f}% avg {fmt_pct(r.get('avg_pnl_pct'))} "
            f"PnL ${r.get('total_pnl_usd', 0):,.0f} | width {r.get('width_mult', 0):.2f}× vol "
            f"(you: {r.get('width_mult_actual') or 0:.2f}×) | stop {('-%.0f%%' % sl) if sl else 'none'} | "
            f"out-of-range → {r.get('oor_action', '?')}"
            f"{(' after ' + fmt_hours(r['oor_hours'])) if r.get('oor_hours') else ' (wait for return)'}"
            f" | typical hold {fmt_hours(r.get('hold_hours'))}"))
    sp = p.get("scalps") or {}
    if sp.get("n"):
        lines.append("")
        lines.append(scalps_text(sp, html))
    pools = p.get("pools", {})
    if pools.get("best"):
        lines.append(e("Best pools: " + ", ".join(f"{n} ${v:,.0f} ({c})" for n, v, c, _ in pools["best"])))
        lines.append(e("Worst pools: " + ", ".join(f"{n} ${v:,.0f} ({c})" for n, v, c, _ in pools["worst"])))
    if p.get("manual_rebalances"):
        lines.append(e(f"Detected {p['manual_rebalances']} manual rebalances (close + reopen within 30 min)."))
    lines.append("")
    for s in p.get("insights", []):
        lines.append("• " + e(s))
    return "\n".join(lines)


def closed_card(s: dict, params: dict | None) -> str:
    """Card sent shortly after any position closes."""
    if s.get("kind") == "scalp":
        return scalp_card(s, (params or {}).get("scalps"))
    chained = f" ({s['chain_len'] - 1} range extension{'s' if s['chain_len'] > 2 else ''}, combined)" if s.get("chained") else ""
    lines = [f"✅ <b>Position closed</b>{esc(chained)} · {esc(s.get('pool_name', ''))} · {mask(s['address'])}",
             esc(f"Held {fmt_hours(s.get('hours'))} · PnL {fmt_pct(s.get('pnl_pct'), 2)} (${s.get('pnl_usd', 0):,.2f}) · "
                 f"fees ${s.get('fees_usd', 0):,.2f}")]
    if s.get("exit_side"):
        side = {"in": "in range", "above": "above the range", "below": "below the range"}[s["exit_side"]]
        lines.append(esc(f"Closed with the price {side}; in range {s.get('inrange_frac', 0) * 100:.0f}% of the time"))
    ex = s.get("exit") or {}
    if ex and s.get("hold_ret") is not None:
        best = max(ex, key=ex.get)
        gain = (ex[best] - s["hold_ret"]) * 100
        if gain >= 0.5:
            parts = dict(p.split("=") for p in best.split("|"))
            rule = []
            if parts.get("oor", "inf") != "inf":
                rule.append(f"leaving after {parts['oor']}h out of range")
            if parts.get("sl", "inf") != "inf":
                rule.append(f"a {float(parts['sl']) * 100:g}% stop")
            if rule:
                lines.append("• " + esc(f"In hindsight, {' and '.join(rule)} would have added {gain:+.1f} pts."))
    w = s.get("width") or {}
    if w and s.get("width_mult_actual"):
        best_m = max(w, key=w.get)
        gain = (w[best_m] - s["hold_ret"]) * 100 if s.get("hold_ret") is not None else 0
        if gain >= 0.5:
            kind = "wider" if float(best_m) > s["width_mult_actual"] else "tighter"
            lines.append("• " + esc(f"A {kind} range ({best_m}× volatility instead of {s['width_mult_actual']:.1f}×) "
                                    f"would have added {gain:+.1f} pts."))
    if s.get("skip"):
        lines.append(esc(f"(Not replayed: {s['skip']})"))
    return "\n".join(lines)


def extension_card(s: dict, nxt: dict, direction: str) -> str:
    """A close that was only a step of a range extension: one short line, not a trade report."""
    mins = ((s.get("closed") or 0) - (s.get("created") or 0)) / 60
    kept = "bottom" if direction == "up" else "top"
    new = (f"{fmt_price(nxt.get('min_price'))} – {fmt_price(nxt.get('max_price'))}" if nxt.get("min_price") else "the new range")
    return "\n".join([
        f"🔁 <b>Range extended {'up' if direction == 'up' else 'down'}</b> · {esc(s.get('pool_name', ''))}",
        esc(f"{fmt_price(s.get('min_price'))} – {fmt_price(s.get('max_price'))} → {new} (same {kept}), after {mins:.0f} min. "
            f"Counted as one trade with the new position, not as a scalp or a separate position."),
    ])
