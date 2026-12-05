from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__
from .config import load
from .util import mask, setup_logging


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dlmm-advisor", description="Read-only Meteora DLMM position advisor")
    ap.add_argument("--config", default=os.environ.get("DLMM_CONFIG", "config.toml"))
    js = argparse.ArgumentParser(add_help=False)
    js.add_argument("--json", action="store_true", help="machine-readable output")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="check config, API connectivity and response formats")
    lp = sub.add_parser("learn", parents=[js], help="analyse closed positions and update learned rules")
    lp.add_argument("--reset", action="store_true", help="forget all analysed closed positions and start over")
    sub.add_parser("params", parents=[js], help="show learned rules")
    sub.add_parser("report", parents=[js], help="analyse open positions now")
    pp = sub.add_parser("plan", help="plan a new position in a pool")
    pp.add_argument("pool")
    pp.add_argument("--capital", type=float, default=None)
    sub.add_parser("digest", help="print the daily digest")
    sub.add_parser("run", help="run 24/7")
    sub.add_parser("test-telegram", help="send a test message")
    args = ap.parse_args(argv)

    cfg = load(args.config if os.path.exists(args.config) else None)
    setup_logging(cfg.log_level)
    if args.cmd in ("learn", "report", "digest", "run") and not cfg.wallets:
        print("No wallet configured. Set DLMM_WALLET (public address) in the env file.", file=sys.stderr)
        return 2

    from .app import App
    from .report import advice_text, digest_text, params_text

    app = App(cfg)
    if args.cmd == "doctor":
        from .doctor import doctor
        return doctor(app)
    if args.cmd == "learn":
        if args.reset:
            app.store.reset_learning()
            print("Learning data cleared; analysing closed positions from scratch (progress is logged).")
        p = app.learn()
        print(json.dumps(p, indent=2, default=str) if getattr(args, "json", False) else params_text(p))
    elif args.cmd == "params":
        p = app.store.latest_params()
        print(json.dumps(p, indent=2, default=str) if getattr(args, "json", False) else params_text(p))
    elif args.cmd == "report":
        adv = app.analyze()
        if getattr(args, "json", False):
            print(json.dumps([a.__dict__ for a in adv], indent=2, default=str))
        else:
            print("\n\n".join(advice_text(a) for a in adv) or "No open positions.")
    elif args.cmd == "plan":
        a = app.advisor.plan(args.pool, args.capital, app.store.latest_params())
        print(advice_text(a))
    elif args.cmd == "digest":
        print(digest_text(app.analyze(), app.store.latest_params()))
    elif args.cmd == "test-telegram":
        if not app.tg:
            print("telegram is disabled in config")
            return 2
        ok = app.tg.send(f"✅ DLMM advisor v{__version__} can reach you. Wallets: "
                         + ", ".join(mask(w) for w in cfg.wallets))
        print("sent" if ok else "failed")
    elif args.cmd == "run":
        app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
