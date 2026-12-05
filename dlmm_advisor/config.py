from __future__ import annotations

import os
import stat
import logging
from dataclasses import dataclass, field
from urllib.parse import urlparse

try:  # Python 3.11+
    import tomllib  # type: ignore
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore

from .util import REDACTOR, SecretError, validate_public_address

log = logging.getLogger(__name__)

TIMEFRAMES = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")


@dataclass
class Config:
    # general
    wallets: list[str] = field(default_factory=list)
    db_path: str = "./advisor.db"
    poll_minutes: int = 5
    log_level: str = "INFO"
    # market
    timeframe: str = "15m"
    candles: int = 300
    price_source: str = "meteora"      # live candles: meteora (default, never touches Jupiter) | jup
    history_price_source: str = "meteora"  # learning: meteora keeps Jupiter calls minimal
    jup_base: str = "https://api.jup.ag/_datapi/v2/charts"
    jup_api_key: str = ""
    meteora_base: str = "https://dlmm.datapi.meteora.ag"
    jup_rpm: float = 6.0       # Jupiter calls/minute (shared server IP with the alert bot: keep low)
    meteora_rpm: float = 120.0  # Meteora calls/minute for LEARNING (zenobot budgets 300/min; Meteora ~1800/min)
    meteora_live_rpm: float = 60.0  # separate Meteora budget for live checks and Telegram commands
    jup_penalty_minutes: float = 15.0  # pause Jupiter this long after any 429
    jup_ipv6: bool = True      # call Jupiter over IPv6 = a different IP than zenobot (falls back to IPv4)
    jup_ipv6_source: str = "::"  # "::" = server's default IPv6; or a specific address of your /64
    # strategy
    bankroll_usd: float = 0.0
    max_position_pct: float = 25.0
    min_position_pct: float = 2.0
    kelly_fraction: float = 0.25
    default_width_mult: float = 2.0
    default_oor_exit_hours: float = 4.0
    default_stop_loss_pct: float = 10.0
    default_hold_hours: float = 24.0
    rebalance_cost_pct: float = 0.4
    edge_warning_pct: float = 15.0
    max_bins_per_position: int = 69
    min_pool_fee_tvl_24h_pct: float = 0.5
    crash_1h_pct: float = 20.0
    risk_aversion: float = 0.25
    learn_days_back: int = 180
    scalp_max_minutes: float = 30.0   # positions held up to this long are analysed as scalps
    chain_gap_minutes: float = 10.0
    read_shapes: bool = True            # read each position's real liquidity shape from its transaction
    rpc_url: str = "https://api.mainnet-beta.solana.com"   # public Solana RPC (no key); or SOLANA_RPC_URL in env
    rpc_rpm: float = 40.0               # RPC calls per minute (public limit: 40 per 10 s per method)
    measure_in: str = "usd"             # "usd" or "quote": unit for P&L, stops and replays of SOL pairs
    fee_share_prior: float = 0.3        # your share of the active bin when a pool has too little data to fit it   # reopened within this time with one edge kept = same trade extended
    min_samples: int = 8
    shrinkage_k: float = 5.0
    # telegram
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_commands: bool = True   # /status /plan /learn /params on the advisor's own bot
    telegram_tag: str = ""
    digest_hour: int = 9
    timezone: str = "Europe/Rome"
    repeat_urgent_hours: float = 2.0

    @property
    def uses_jupiter(self) -> bool:
        return "jup" in (self.price_source, self.history_price_source)

    @property
    def allowed_hosts(self) -> set[str]:
        hosts = {urlparse(self.meteora_base).hostname}
        if self.read_shapes:
            hosts.add(urlparse(self.rpc_url).hostname)
        if self.uses_jupiter:   # with Meteora-only settings Jupiter is not even reachable from the code
            hosts.add(urlparse(self.jup_base).hostname)
        if self.telegram_enabled:
            hosts.add("api.telegram.org")
        return {h for h in hosts if h}


def _check_permissions(path: str) -> None:
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return
    if mode & (stat.S_IRWXO):
        log.warning("%s is readable by other users: run `chmod 640 %s`", path, path)


def load(path: str | None) -> Config:
    data: dict = {}
    if path:
        _check_permissions(path)
        with open(path, "rb") as f:
            data = tomllib.load(f)
    g = data.get("general", {})
    m = data.get("market", {})
    s = data.get("strategy", {})
    t = data.get("telegram", {})

    cfg = Config()
    for section in (g, m, s):
        for k, v in section.items():
            if hasattr(cfg, k):
                setattr(cfg, k, v)
            else:
                log.warning("unknown config key %s ignored", k)
    for k, v in t.items():
        key = k if k.startswith("telegram_") or k in ("digest_hour", "timezone", "repeat_urgent_hours") else f"telegram_{k}"
        if hasattr(cfg, key):
            setattr(cfg, key, v)
        else:
            log.warning("unknown telegram key %s ignored", k)

    # Secrets & wallet from environment (preferred: kept out of the config file)
    env_w = os.environ.get("DLMM_WALLETS") or os.environ.get("DLMM_WALLET")
    if env_w:
        cfg.wallets = [w.strip() for w in env_w.split(",") if w.strip()]
    cfg.telegram_bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", cfg.telegram_bot_token)
    cfg.telegram_chat_id = str(os.environ.get("TELEGRAM_CHAT_ID", cfg.telegram_chat_id))
    cfg.jup_api_key = os.environ.get("JUP_API_KEY", cfg.jup_api_key)
    cfg.rpc_url = os.environ.get("SOLANA_RPC_URL") or cfg.rpc_url
    if os.environ.get("DLMM_DB_PATH"):
        cfg.db_path = os.environ["DLMM_DB_PATH"]

    validate(cfg)
    REDACTOR.add(*cfg.wallets, cfg.telegram_bot_token, cfg.jup_api_key)
    if "?" in cfg.rpc_url or "api-key" in cfg.rpc_url or "api_key" in cfg.rpc_url:
        REDACTOR.add(cfg.rpc_url, cfg.rpc_url.split("?", 1)[-1])   # keys in RPC URLs never reach the logs
    return cfg


def validate(cfg: Config) -> None:
    clean = []
    for w in cfg.wallets:
        try:
            clean.append(validate_public_address(w))
        except SecretError as e:
            raise SystemExit(f"[config] wallet rejected: {e}")
    cfg.wallets = clean
    if cfg.timeframe not in TIMEFRAMES:
        raise SystemExit(f"[config] timeframe must be one of {TIMEFRAMES}")
    if cfg.price_source not in ("jup", "meteora"):
        raise SystemExit("[config] price_source must be 'jup' or 'meteora'")
    for base in (cfg.jup_base, cfg.meteora_base, cfg.rpc_url):
        if urlparse(base).scheme != "https":
            raise SystemExit(f"[config] only https endpoints are allowed: {base}")
    if cfg.telegram_enabled and not (cfg.telegram_bot_token and cfg.telegram_chat_id):
        raise SystemExit("[config] telegram enabled but TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing")
    if cfg.measure_in not in ("usd", "quote"):
        raise SystemExit("[config] measure_in must be 'usd' or 'quote'")
    cfg.fee_share_prior = max(0.02, min(float(cfg.fee_share_prior), 0.95))
    if cfg.history_price_source not in ("jup", "meteora"):
        raise SystemExit("[config] history_price_source must be 'jup' or 'meteora'")
    cfg.candles = max(60, min(int(cfg.candles), 1000))
    cfg.jup_rpm = max(0.5, min(float(cfg.jup_rpm), 12.0))       # hard ceiling to protect the shared IP
    cfg.meteora_rpm = max(1.0, min(float(cfg.meteora_rpm), 120.0))
    cfg.meteora_live_rpm = max(1.0, min(float(cfg.meteora_live_rpm), 120.0))
    cfg.rpc_rpm = max(1.0, min(float(cfg.rpc_rpm), 200.0))
    cfg.poll_minutes = max(1, int(cfg.poll_minutes))
