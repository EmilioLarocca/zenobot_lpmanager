from __future__ import annotations

import json
import os
import sqlite3
import threading
from typing import Any

from .util import now

SCHEMA = """
CREATE TABLE IF NOT EXISTS closed_samples (
    address TEXT PRIMARY KEY,
    pool TEXT NOT NULL,
    closed_at INTEGER,
    processed_at INTEGER NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS params (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at INTEGER NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (
    ts INTEGER NOT NULL,
    position TEXT NOT NULL,
    pool TEXT NOT NULL,
    in_range INTEGER,
    price REAL,
    pnl_pct REAL,
    balance_usd REAL,
    action TEXT
);
CREATE INDEX IF NOT EXISTS snapshots_pos ON snapshots(position, ts);
CREATE TABLE IF NOT EXISTS alerts (
    key TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    sent_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS candles (
    pool TEXT NOT NULL, sec INTEGER NOT NULL, t INTEGER NOT NULL,
    o REAL, h REAL, l REAL, c REAL, v REAL,
    PRIMARY KEY (pool, sec, t)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS candle_ranges (
    pool TEXT NOT NULL, sec INTEGER NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS candle_ranges_idx ON candle_ranges(pool, sec);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


class Store:
    def __init__(self, path: str):
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        new = not os.path.exists(path)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        if new:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        with self.lock:
            self.db.executescript(SCHEMA)
            self.db.commit()

    # --- closed samples -------------------------------------------------
    def has_sample(self, address: str) -> bool:
        with self.lock:
            return self.db.execute("SELECT 1 FROM closed_samples WHERE address=?", (address,)).fetchone() is not None

    def put_sample(self, address: str, pool: str, closed_at: int | None, data: dict) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO closed_samples VALUES (?,?,?,?,?)",
                            (address, pool, closed_at, now(), json.dumps(data)))
            self.db.commit()

    def samples_for_pool(self, pool: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT data FROM closed_samples WHERE pool=?", (pool,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def samples(self, since: int = 0) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT data FROM closed_samples WHERE COALESCE(closed_at,0) >= ? "
                                   "ORDER BY closed_at", (since,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def delete_samples(self, addresses: list[str]) -> None:
        with self.lock:
            self.db.executemany("DELETE FROM closed_samples WHERE address=?", [(a,) for a in addresses])
            self.db.commit()

    def sample_version(self, address: str) -> int:
        """0 = not analysed yet; otherwise the model version that analysed it (1 for older results)."""
        with self.lock:
            r = self.db.execute("SELECT data FROM closed_samples WHERE address=?", (address,)).fetchone()
        if not r:
            return 0
        d = json.loads(r[0])
        if d.get("kind") == "scalp" or d.get("skip") in ("missing time or range",):
            return 10**6        # scalps and unusable records do not depend on the replay model
        return int(d.get("v", 1))

    def delete_pool_signatures_all(self) -> None:
        with self.lock:
            self.db.execute("DELETE FROM kv WHERE key LIKE 'poolsig:%'")
            self.db.commit()

    def delete_pool_signatures(self, pools: set[str]) -> None:
        with self.lock:
            for p in pools:
                self.db.execute("DELETE FROM kv WHERE key LIKE 'poolsig:%' AND key LIKE ?", (f"%:{p}",))
            self.db.commit()

    def reset_learning(self) -> None:
        with self.lock:
            self.db.execute("DELETE FROM closed_samples")
            self.db.execute("DELETE FROM kv WHERE key LIKE 'poolsig:%'")
            self.db.commit()

    # --- params ---------------------------------------------------------
    def save_params(self, data: dict) -> None:
        with self.lock:
            self.db.execute("INSERT INTO params(created_at, data) VALUES (?,?)", (now(), json.dumps(data)))
            self.db.execute("DELETE FROM params WHERE id NOT IN (SELECT id FROM params ORDER BY id DESC LIMIT 60)")
            self.db.commit()

    def latest_params(self) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT data FROM params ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(r[0]) if r else None

    # --- snapshots ------------------------------------------------------
    def snapshot(self, position: str, pool: str, in_range: bool, price: float, pnl_pct: float,
                 balance: float, action: str) -> None:
        with self.lock:
            self.db.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?,?,?)",
                            (now(), position, pool, int(in_range), price, pnl_pct, balance, action))
            self.db.execute("DELETE FROM snapshots WHERE ts < ?", (now() - 90 * 86400,))
            self.db.commit()

    def pnl_peak(self, position: str) -> float | None:
        with self.lock:
            r = self.db.execute("SELECT MAX(pnl_pct) FROM snapshots WHERE position=?", (position,)).fetchone()
        return r[0] if r and r[0] is not None else None

    # --- alerts ---------------------------------------------------------
    def last_alert(self, key: str) -> tuple[str, int] | None:
        with self.lock:
            r = self.db.execute("SELECT action, sent_at FROM alerts WHERE key=?", (key,)).fetchone()
        return (r[0], r[1]) if r else None

    def set_alert(self, key: str, action: str) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO alerts VALUES (?,?,?)", (key, action, now()))
            self.db.commit()

    # --- candle cache (finished candles never change: download once) ------
    def cached_ranges(self, pool: str, sec: int) -> list[tuple[int, int]]:
        with self.lock:
            return [(a, b) for a, b in self.db.execute(
                "SELECT start, end FROM candle_ranges WHERE pool=? AND sec=? ORDER BY start", (pool, sec))]

    def put_candles(self, pool: str, sec: int, rows: list[tuple], covered: tuple[int, int] | None) -> None:
        with self.lock:
            self.db.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?)",
                                [(pool, sec, *r) for r in rows])
            if covered and covered[1] > covered[0]:
                s0, e0 = covered
                for a, b in self.db.execute("SELECT start, end FROM candle_ranges WHERE pool=? AND sec=? "
                                            "AND end >= ? AND start <= ?", (pool, sec, s0 - sec, e0 + sec)).fetchall():
                    s0, e0 = min(s0, a), max(e0, b)
                self.db.execute("DELETE FROM candle_ranges WHERE pool=? AND sec=? AND end >= ? AND start <= ?",
                                (pool, sec, s0, e0))
                self.db.execute("INSERT INTO candle_ranges VALUES (?,?,?,?)", (pool, sec, s0, e0))
            self.db.commit()

    def get_candles(self, pool: str, sec: int, start: int, end: int) -> list[tuple]:
        with self.lock:
            return self.db.execute("SELECT t, o, h, l, c, v FROM candles WHERE pool=? AND sec=? AND t BETWEEN ? AND ? "
                                   "ORDER BY t", (pool, sec, start, end)).fetchall()

    def clear_candles(self) -> None:
        with self.lock:
            self.db.execute("DELETE FROM candles")
            self.db.execute("DELETE FROM candle_ranges")
            self.db.commit()

    # --- kv -------------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        with self.lock:
            r = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, key: str, value: Any) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, json.dumps(value)))
            self.db.commit()
