"""`doctor`: verify config, connectivity and that API responses have the fields we rely on."""
from __future__ import annotations

import os

from .net import ApiError
from .sources import TF_SEC
from .util import mask, now

SOL = "So11111111111111111111111111111111111111112"


def _ok(msg):
    print(f"  OK    {msg}")


def _bad(msg):
    print(f"  FAIL  {msg}")


def _warn(msg):
    print(f"  WARN  {msg}")


def doctor(app) -> int:
    cfg = app.cfg
    fails = 0
    print("Config")
    _ok(f"wallets: {', '.join(mask(w) for w in cfg.wallets) or 'none'} (public addresses only)")
    _ok(f"outbound hosts allowlist: {', '.join(sorted(cfg.allowed_hosts))}")
    _ok(f"db: {cfg.db_path}")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        _warn("running as root: use the dedicated service user (see deploy/install.sh)")

    if cfg.uses_jupiter:
        print("Jupiter charts")
        try:
            cs = app.jup.candles(SOL, cfg.timeframe, 20)
            if cs and cs[-1].c > 0:
                age = now() - cs[-1].t
                _ok(f"SOL {cfg.timeframe} candles: {len(cs)}, last close ${cs[-1].c:.2f}, {age // 60} min old")
                if age > 3 * TF_SEC[cfg.timeframe]:
                    _warn("last candle is old: check the `to` parameter / timeframe")
            else:
                fails += 1
                _bad("no candles returned (check jup_base)")
        except ApiError as e:
            fails += 1
            _bad(f"{e}")

    print("Meteora DLMM API")
    try:
        d = app.http.get(f"{cfg.meteora_base}/pools", {"page": 1, "page_size": 1})
        pool = (d.get("data") or [{}])[0]
        _ok(f"pools endpoint: sample {pool.get('name')} bin_step={(pool.get('pool_config') or {}).get('bin_step')}")
        if pool.get("address"):
            p = app.met.pool(pool["address"])
            cs, src = app.feed.candles(p, cfg.timeframe, 60)
            if cs:
                _ok(f"{p.label}: price {p.current_price:.6g}, candles via {src}, last {cs[-1].c:.6g}")
            else:
                _warn(f"{p.label}: no candles from either source")
    except ApiError as e:
        fails += 1
        _bad(f"{e}")

    for w in cfg.wallets:
        print(f"Wallet {mask(w)}")
        try:
            items = app.met.open_portfolio(w)
            n = sum(len(i.get("listPositions") or []) for i in items)
            _ok(f"open: {len(items)} pools, {n} positions")
            if items:
                pos = app.met.positions(items[0]["poolAddress"], w, "open")
                if pos:
                    p = pos[0]
                    missing = [k for k in ("positionAddress", "minPrice", "maxPrice", "createdAt", "pnlPctChange",
                                           "allTimeDeposits", "unrealizedPnl") if k not in p.raw]
                    (_warn if missing else _ok)(f"position fields {'missing: ' + ', '.join(missing) if missing else 'complete'}")
            closed = app.met.closed_portfolio(w, cfg.learn_days_back)
            _ok(f"closed history ({cfg.learn_days_back}d): {len(closed)} pools")
        except ApiError as e:
            fails += 1
            _bad(f"{e}")

    if cfg.read_shapes and app.learner.shapes is not None:
        print("Solana RPC (liquidity shapes)")
        try:
            d = app.learner.shapes.http.post(cfg.rpc_url, {"jsonrpc": "2.0", "id": 1, "method": "getSlot"})
            _ok(f"reachable, slot {d.get('result')}")
            checked = False
            for w in cfg.wallets:
                for item in app.met.closed_portfolio(w, 7)[:3]:
                    for pos in app.met.positions(item["poolAddress"], w, "closed")[:2]:
                        dec = app.learner._read_shape(pos, app.met)
                        if dec:
                            _ok(f"shape read from a recent position: {dec['shape']} ({dec['ix']}), bins "
                                f"{dec['lower_bin']}..{dec['upper_bin']} = position {pos.lower_bin}..{pos.upper_bin}")
                            checked = True
                            break
                    if checked:
                        break
                if checked:
                    break
            if not checked:
                _warn("no recent closed position's shape could be read (no positions in 7 days, or the "
                      "instruction format differs: replays will assume Spot)")
        except ApiError as e:
            fails += 1
            _bad(f"{e}")

    if app.tg:
        print("Telegram")
        try:
            me = app.tg.me()
            _ok(f"advisor bot @{(me.get('result') or {}).get('username')} reachable; commands "
                f"{'ON' if cfg.telegram_commands else 'OFF'}")
        except ApiError as e:
            fails += 1
            _bad(f"{e}")

    print("Coexistence")
    if os.path.isdir("/opt/zenobot_alerts"):
        _ok("zenobot_alerts detected in /opt/zenobot_alerts: not touched by this tool "
            "(the service refuses to start if its Telegram token equals zenobot's)")
    jh = [h for h in app.http.ipv6] if hasattr(app.http, "ipv6") else []
    for h in jh:
        st = app.http.ipv6[h]
        if st:
            _ok(f"{h} reached over IPv6: it sees a different IP than zenobot (IPv4)")
        elif st is False:
            _ok(f"{h} has no IPv6: using IPv4 (same IP as zenobot), kept far below its limits by the budget")
    if cfg.uses_jupiter:
        _ok(f"Jupiter budget {cfg.jup_rpm:g}/min (pauses {cfg.jup_penalty_minutes:g} min after any 429)")
    else:
        _ok("Jupiter is never contacted (Meteora-only prices): zero impact on zenobot's Jupiter limits")
    _ok(f"Meteora: learning {cfg.meteora_rpm:g}/min + live checks {cfg.meteora_live_rpm:g}/min "
        f"(Meteora allows ~1800/min), no inbound ports")
    _ok(f"calls made by this check: {dict(app.http.stats)}")
    print("\nAll good." if not fails else f"\n{fails} problem(s).")
    return 1 if fails else 0
