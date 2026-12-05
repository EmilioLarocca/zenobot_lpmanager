from __future__ import annotations

import html
import logging
import math
import re
import time
from typing import Any, Iterable

BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]+$")


def now() -> int:
    return int(time.time())


def to_float(x: Any, default: float = 0.0) -> float:
    if x is None or x == "":
        return default
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    if math.isnan(v) or math.isinf(v):
        return default
    return v


def norm_ts(ts: Any) -> int | None:
    """Accept unix seconds or milliseconds, return seconds."""
    if ts is None or ts == "":
        return None
    try:
        t = int(float(ts))
    except (TypeError, ValueError):
        return None
    if t > 10**12:
        t //= 1000
    return t


def mask(addr: str) -> str:
    if not addr or len(addr) < 10:
        return "****"
    return f"{addr[:4]}…{addr[-4:]}"


class SecretError(ValueError):
    pass


def validate_public_address(addr: str) -> str:
    """Make sure what we were given is a PUBLIC Solana address and not a secret.

    A Solana public key is 32 bytes -> 32-44 base58 chars.
    A secret key is 64 bytes -> ~87-88 base58 chars, or a JSON byte array,
    or a 12/24-word seed phrase. We refuse all of those loudly.
    """
    a = (addr or "").strip()
    if not a:
        raise SecretError("empty wallet address")
    if a.startswith("[") or "," in a:
        raise SecretError("this looks like a secret key byte array. Use your PUBLIC address only")
    if len(a.split()) >= 12:
        raise SecretError("this looks like a seed phrase. NEVER put it here. Use your PUBLIC address only")
    if not BASE58_RE.match(a):
        raise SecretError(f"not a base58 Solana address: {mask(a)}")
    if len(a) > 44:
        raise SecretError("this looks like a PRIVATE key (too long for a public address). Use your PUBLIC address only")
    if len(a) < 32:
        raise SecretError(f"too short for a Solana address: {mask(a)}")
    return a


class Redactor(logging.Filter):
    """Masks wallet addresses and tokens in every log line."""

    def __init__(self, secrets: Iterable[str] = ()):
        super().__init__()
        self.secrets: set[str] = {s for s in secrets if s}

    def add(self, *secrets: str) -> None:
        self.secrets.update(s for s in secrets if s)

    def redact(self, text: str) -> str:
        for s in self.secrets:
            if s in text:
                text = text.replace(s, mask(s))
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        record.msg = self.redact(msg)
        record.args = ()
        return True


REDACTOR = Redactor()


def setup_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.handlers.clear()
    h = logging.StreamHandler()
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    h.addFilter(REDACTOR)
    root.addHandler(h)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def esc(s: Any) -> str:
    return html.escape(str(s), quote=False)


def fmt_pct(x: float | None, digits: int = 1, sign: bool = True) -> str:
    if x is None:
        return "n/a"
    return f"{x:+.{digits}f}%" if sign else f"{x:.{digits}f}%"


def fmt_usd(x: float | None) -> str:
    if x is None:
        return "n/a"
    if abs(x) >= 1000:
        return f"${x:,.0f}"
    return f"${x:,.2f}"


def fmt_price(p: float | None) -> str:
    if p is None or p == 0:
        return "n/a"
    if p >= 1000:
        return f"{p:,.2f}"
    if p >= 1:
        return f"{p:.4f}"
    digits = max(4, -int(math.floor(math.log10(abs(p)))) + 3)
    return f"{p:.{min(digits, 12)}f}"


def fmt_hours(h: float | None) -> str:
    if h is None:
        return "n/a"
    if h < 1:
        return f"{h * 60:.0f}m"
    if h < 48:
        return f"{h:.1f}h"
    return f"{h / 24:.1f}d"


def median(xs: list[float]) -> float | None:
    s = sorted(x for x in xs if x is not None)
    if not s:
        return None
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def mean(xs: list[float]) -> float | None:
    s = [x for x in xs if x is not None]
    return sum(s) / len(s) if s else None


def stdev(xs: list[float]) -> float | None:
    s = [x for x in xs if x is not None]
    if len(s) < 2:
        return 0.0 if s else None
    m = sum(s) / len(s)
    return math.sqrt(sum((x - m) ** 2 for x in s) / (len(s) - 1))


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))
