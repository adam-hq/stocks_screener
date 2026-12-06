"""Thread-safe SQLite WAL cache and scan results store for Screener v4."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional


@dataclass(frozen=True)
class CacheStats:
    entries: int
    active_entries: int
    db_size_bytes: int


class ScreenerStore:
    """
    Lightweight SQLite-backed TTL cache + persisted scan results.

    Uses WAL mode and zlib-compressed JSON payloads to keep disk & RAM usage
    minimal on a small VPS.
    """

    def __init__(self, db_path: str | Path = "data/screener.db") -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA temp_store=MEMORY;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS market_cache (
                    cache_key TEXT PRIMARY KEY,
                    expires_at REAL NOT NULL,
                    payload BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_market_cache_expires
                    ON market_cache(expires_at);

                CREATE TABLE IF NOT EXISTS scan_results (
                    strategy TEXT PRIMARY KEY,
                    updated_at REAL NOT NULL,
                    rows_json BLOB NOT NULL,
                    meta_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_closes (
                    symbol TEXT PRIMARY KEY,
                    last_date TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    payload BLOB NOT NULL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _encode(value: Any) -> bytes:
        raw = json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")
        return zlib.compress(raw, level=6)

    @staticmethod
    def _decode(blob: bytes) -> Any:
        return json.loads(zlib.decompress(blob).decode("utf-8"))

    def get_cached(self, key: str) -> Optional[Any]:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT expires_at, payload FROM market_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            expires_at, payload = row
            if expires_at <= now:
                self._conn.execute("DELETE FROM market_cache WHERE cache_key = ?", (key,))
                self._conn.commit()
                return None
        return self._decode(payload)

    def set_cached(self, key: str, value: Any, ttl_seconds: int) -> None:
        expires_at = time.time() + max(1, int(ttl_seconds))
        blob = self._encode(value)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO market_cache (cache_key, expires_at, payload)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    expires_at = excluded.expires_at,
                    payload = excluded.payload
                """,
                (key, expires_at, blob),
            )
            self._conn.commit()

    def clear_cache(self, expired_only: bool = False) -> int:
        with self._lock:
            if expired_only:
                cur = self._conn.execute(
                    "DELETE FROM market_cache WHERE expires_at <= ?",
                    (time.time(),),
                )
            else:
                cur = self._conn.execute("DELETE FROM market_cache")
            self._conn.commit()
            return cur.rowcount

    def cache_stats(self) -> CacheStats:
        now = time.time()
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM market_cache").fetchone()[0]
            active = self._conn.execute(
                "SELECT COUNT(*) FROM market_cache WHERE expires_at > ?", (now,)
            ).fetchone()[0]
        size = self._db_path.stat().st_size if self._db_path.exists() else 0
        return CacheStats(entries=total, active_entries=active, db_size_bytes=size)

    def save_results(
        self,
        strategy: str,
        rows: list[dict[str, Any]],
        meta: dict[str, Any],
    ) -> float:
        updated_at = time.time()
        rows_blob = self._encode(rows)
        meta_str = json.dumps(meta, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO scan_results (strategy, updated_at, rows_json, meta_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(strategy) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    rows_json = excluded.rows_json,
                    meta_json = excluded.meta_json
                """,
                (strategy, updated_at, rows_blob, meta_str),
            )
            self._conn.commit()
        return updated_at

    def load_results(self, strategy: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT updated_at, rows_json, meta_json FROM scan_results WHERE strategy = ?",
                (strategy,),
            ).fetchone()
        if row is None:
            return None
        updated_at, rows_blob, meta_str = row
        return {
            "strategy": strategy,
            "updated_at": updated_at,
            "rows": self._decode(rows_blob),
            "meta": json.loads(meta_str),
        }

    def get_daily_close_dates(self, symbols: list[str]) -> dict[str, Optional[str]]:
        """Return {symbol: last_date_iso_or_None} for the requested symbols."""
        if not symbols:
            return {}
        with self._lock:
            rows = self._conn.execute("SELECT symbol, last_date FROM daily_closes").fetchall()
        existing = {sym: last_d for sym, last_d in rows}
        return {sym: existing.get(sym) for sym in symbols}

    def get_all_daily_closes(self) -> dict[str, tuple[list[str], list[float]]]:
        """Return {symbol: (dates_asc, closes_asc)} for all stored symbols."""
        with self._lock:
            rows = self._conn.execute("SELECT symbol, payload FROM daily_closes").fetchall()
        out: dict[str, tuple[list[str], list[float]]] = {}
        for sym, blob in rows:
            data = self._decode(blob)
            out[sym] = (data["dates"], data["closes"])
        return out

    def upsert_daily_closes(
        self,
        updates: dict[str, tuple[list[str], list[float]]],
        max_bars: int = 260,
    ) -> int:
        """
        Incrementally merge new (dates, closes) into daily_closes, deduplicating by
        date, sorting ascending, and keeping at most `max_bars` trading days.
        """
        if not updates:
            return 0
        now = time.time()
        syms = list(updates.keys())
        placeholders = ",".join("?" for _ in syms)

        with self._lock:
            existing_rows = self._conn.execute(
                f"SELECT symbol, payload FROM daily_closes WHERE symbol IN ({placeholders})",
                syms,
            ).fetchall()
            existing_map = {sym: self._decode(blob) for sym, blob in existing_rows}

            to_write: list[tuple[str, str, float, bytes]] = []
            for sym, (new_dates, new_closes) in updates.items():
                if not new_dates:
                    continue
                merged: dict[str, float] = {}
                if sym in existing_map:
                    old = existing_map[sym]
                    for d, c in zip(old["dates"], old["closes"]):
                        merged[d] = float(c)
                for d, c in zip(new_dates, new_closes):
                    merged[str(d)] = round(float(c), 4)

                if not merged:
                    continue
                sorted_dates = sorted(merged.keys())[-max_bars:]
                sorted_closes = [merged[d] for d in sorted_dates]
                last_date = sorted_dates[-1]
                blob = self._encode({"dates": sorted_dates, "closes": sorted_closes})
                to_write.append((sym, last_date, now, blob))

            if to_write:
                self._conn.executemany(
                    """
                    INSERT INTO daily_closes (symbol, last_date, updated_at, payload)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(symbol) DO UPDATE SET
                        last_date = excluded.last_date,
                        updated_at = excluded.updated_at,
                        payload = excluded.payload
                    """,
                    to_write,
                )
                self._conn.commit()
        return len(to_write)

    def daily_close_summary(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*), MAX(last_date), MAX(updated_at) FROM daily_closes"
            ).fetchone()
        return {
            "symbol_count": row[0] or 0,
            "latest_date": row[1],
            "updated_at": row[2],
        }
