"""Read the real liquidity shape of a position from the transaction that added its liquidity.

Meteora's data API only gives totals per add/remove, so we read the add-liquidity transaction from
a Solana RPC (the free public one by default) and decode the DLMM instruction:

* add_liquidity_by_strategy / _by_strategy2 / _by_strategy_one_side: strategy type (Spot, Curve,
  Bid-Ask, one-sided or balanced), the bin range and the amounts
* add_liquidity_by_weight: the exact weight of every bin
* add_liquidity / add_liquidity2: the exact share of every bin

Only public data is read. The decoded bin range must match the position's own range, or the result
is ignored (protects against instruction layout changes).
"""
from __future__ import annotations

import hashlib
import logging
import struct

from .net import ApiError, Http

log = logging.getLogger(__name__)

DLMM_PROGRAM = "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo"
SHAPES = ("spot", "curve", "bidask")
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_IDX = {c: i for i, c in enumerate(_B58)}


def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + _B58_IDX[ch]
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + raw


def b58encode(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    pad = len(b) - len(b.lstrip(b"\x00"))
    return "1" * pad + out


def _disc(name: str) -> bytes:
    return hashlib.sha256(f"global:{name}".encode()).digest()[:8]


# instruction name -> layout kind
INSTRUCTIONS = {
    "add_liquidity_by_strategy": "strategy",
    "add_liquidity_by_strategy2": "strategy",
    "add_liquidity_by_strategy_one_side": "strategy_one_side",
    "add_liquidity_by_weight": "weight",
    "add_liquidity_by_weight2": "weight",
    "add_liquidity": "dist",
    "add_liquidity2": "dist",
}
DISCRIMINATORS = {_disc(n): (n, k) for n, k in INSTRUCTIONS.items()}


def decode_instruction(data: bytes) -> dict | None:
    """Decode one DLMM add-liquidity instruction. Returns None if it is not one."""
    if len(data) < 8 or data[:8] not in DISCRIMINATORS:
        return None
    name, kind = DISCRIMINATORS[data[:8]]
    b = data[8:]
    try:
        if kind == "strategy":
            ax, ay, active, _slip, lo, hi, st = struct.unpack_from("<QQiiiiB", b, 0)
            return {"ix": name, "shape": SHAPES[st % 3], "strategy_type": st,
                    "lower_bin": lo, "upper_bin": hi, "active_bin": active,
                    "amount_x": ax, "amount_y": ay}
        if kind == "strategy_one_side":
            amt, active, _slip, lo, hi, st = struct.unpack_from("<QiiiiB", b, 0)
            return {"ix": name, "shape": SHAPES[st % 3], "strategy_type": st,
                    "lower_bin": lo, "upper_bin": hi, "active_bin": active, "amount": amt}
        if kind == "weight":
            ax, ay, active, _slip, n = struct.unpack_from("<QQiiI", b, 0)
            bins = [struct.unpack_from("<iH", b, 28 + 6 * i) for i in range(min(n, 2000))]
            if not bins:
                return None
            return {"ix": name, "shape": "custom", "weights": {bid: w for bid, w in bins},
                    "lower_bin": min(x for x, _ in bins), "upper_bin": max(x for x, _ in bins),
                    "active_bin": active, "amount_x": ax, "amount_y": ay}
        if kind == "dist":
            ax, ay, n = struct.unpack_from("<QQI", b, 0)
            bins = [struct.unpack_from("<iHH", b, 20 + 8 * i) for i in range(min(n, 2000))]
            if not bins:
                return None
            return {"ix": name, "shape": "custom", "dist": {bid: (dx, dy) for bid, dx, dy in bins},
                    "lower_bin": min(x for x, _, _ in bins), "upper_bin": max(x for x, _, _ in bins),
                    "amount_x": ax, "amount_y": ay}
    except (struct.error, IndexError):
        return None
    return None


class ShapeReader:
    def __init__(self, http: Http, url: str):
        self.http = http
        self.url = url
        self.calls = 0

    def transaction(self, signature: str) -> dict | None:
        body = {"jsonrpc": "2.0", "id": 1, "method": "getTransaction",
                "params": [signature, {"encoding": "json", "maxSupportedTransactionVersion": 0,
                                       "commitment": "finalized"}]}
        self.calls += 1
        d = self.http.post(self.url, body)
        if isinstance(d, dict) and d.get("error"):
            raise ApiError(f"rpc: {d['error'].get('message', d['error'])}")
        return (d or {}).get("result")

    def shape_of(self, signature: str, lower_bin: int | None = None, upper_bin: int | None = None) -> dict | None:
        """The DLMM add-liquidity instruction of this transaction that matches the position's bin range."""
        tx = self.transaction(signature)
        if not tx:
            return None
        msg = (tx.get("transaction") or {}).get("message") or {}
        keys = list(msg.get("accountKeys") or [])
        loaded = (tx.get("meta") or {}).get("loadedAddresses") or {}
        keys += list(loaded.get("writable") or []) + list(loaded.get("readonly") or [])
        ixs = list(msg.get("instructions") or [])
        for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
            ixs += inner.get("instructions") or []
        found = []
        for ix in ixs:
            pid = ix.get("programIdIndex")
            if pid is None or pid >= len(keys) or keys[pid] != DLMM_PROGRAM:
                continue
            try:
                dec = decode_instruction(b58decode(ix.get("data") or ""))
            except (KeyError, ValueError):
                dec = None
            if dec:
                found.append(dec)
        for dec in found:
            if lower_bin is None or upper_bin is None:
                return dec
            # the decoded range must match the position (sanity check of the decoding)
            if abs(dec["lower_bin"] - lower_bin) <= 1 and abs(dec["upper_bin"] - upper_bin) <= 1:
                return dec
            # a later add can cover part of the range only: accept if inside it
            if lower_bin - 1 <= dec["lower_bin"] <= dec["upper_bin"] <= upper_bin + 1:
                return dec
        return None
