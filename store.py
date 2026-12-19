"""SQLite storage (WAL mode) for orders, fills, auto cycles, settings and access control."""
from __future__ import annotations

import sqlite3
import threading
import time
from decimal import Decimal
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
  id TEXT PRIMARY KEY,
  mode TEXT NOT NULL,              -- dry | live
  symbol TEXT NOT NULL,
  side TEXT NOT NULL,              -- buy | sell
  type TEXT NOT NULL,              -- limit | market
  price TEXT,
  qty TEXT NOT NULL,
  filled_qty TEXT NOT NULL DEFAULT '0',
  avg_price TEXT,
  fee TEXT NOT NULL DEFAULT '0',
  status TEXT NOT NULL,            -- active | complete | canceled | failed
  liquidity TEXT,                  -- maker | taker
  source TEXT NOT NULL DEFAULT 'manual',  -- manual | auto
  realized_pnl TEXT,
  points TEXT,
  note TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cycles (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mode TEXT NOT NULL,
  symbol TEXT NOT NULL,
  buy_order_id TEXT,
  sell_order_id TEXT,
  qty TEXT,
  buy_price TEXT,
  sell_price TEXT,
  pnl TEXT,
  points TEXT,
  status TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # settings
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                              (key, str(value)))
            self.conn.commit()

    # orders
    def insert_order(self, **o) -> None:
        now = time.time()
        o.setdefault("created_at", now)
        o["updated_at"] = now
        cols = ",".join(o)
        with self._lock:
            self.conn.execute(f"INSERT INTO orders({cols}) VALUES({','.join('?' * len(o))})", tuple(o.values()))
            self.conn.commit()

    def update_order(self, order_id: str, **fields) -> None:
        fields["updated_at"] = time.time()
        sets = ",".join(f"{k}=?" for k in fields)
        with self._lock:
            self.conn.execute(f"UPDATE orders SET {sets} WHERE id=?", (*fields.values(), order_id))
            self.conn.commit()

    def set_updated_at(self, order_id: str, ts: float) -> None:
        with self._lock:
            self.conn.execute("UPDATE orders SET updated_at=? WHERE id=?", (ts, order_id))
            self.conn.commit()

    def get_order(self, order_id: str) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM orders WHERE id=? OR id LIKE ?", (order_id, order_id + "%")).fetchall()
        if len(row) == 1:
            return dict(row[0])
        for r in row:
            if r["id"] == order_id:
                return dict(r)
        return None

    def list_orders(self, mode: str | None = None, status: str | None = None, symbol: str | None = None,
                    limit: int = 500) -> list[dict]:
        q = "SELECT * FROM orders WHERE 1=1"
        args: list = []
        if mode:
            q += " AND mode=?"
            args.append(mode)
        if status:
            q += " AND status=?"
            args.append(status)
        if symbol:
            q += " AND symbol=?"
            args.append(symbol)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            return [dict(r) for r in self.conn.execute(q, args).fetchall()]

    def filled_orders_chrono(self, mode: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM orders WHERE mode=? AND CAST(filled_qty AS REAL) > 0 ORDER BY updated_at ASC, created_at ASC",
                (mode,)).fetchall()
        return [dict(r) for r in rows]

    # cycles
    def insert_cycle(self, **c) -> int:
        c.setdefault("created_at", time.time())
        cols = ",".join(c)
        with self._lock:
            cur = self.conn.execute(f"INSERT INTO cycles({cols}) VALUES({','.join('?' * len(c))})", tuple(c.values()))
            self.conn.commit()
            return int(cur.lastrowid)

    def list_cycles(self, mode: str, limit: int = 10) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM cycles WHERE mode=? ORDER BY id DESC LIMIT ?", (mode, limit)).fetchall()]

