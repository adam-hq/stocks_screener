"""Unified, cache-backed Yahoo Finance market data layer for Screener v4."""

from __future__ import annotations

import bisect
import logging
import math
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable, Literal, Optional, Sequence

import pandas as pd
import yfinance as yf

from app.cache import ScreenerStore

logger = logging.getLogger(__name__)

Right = Literal["C", "P"]

SPOT_TTL_SECONDS = 300        # 5 minutes
EXPIRATIONS_TTL_SECONDS = 1800  # 30 minutes
TECHNICALS_TTL_SECONDS = 14400  # 4 hours (daily OHLCV)
CHAIN_TTL_SECONDS = 600       # 10 minutes


def _clean_float(val: Any) -> Optional[float]:
    if val is None or pd.isna(val):
        return None
    f = float(val)
    return None if (math.isnan(f) or math.isinf(f)) else f


def norm_cdf(x: float) -> float:
    return (1.0 + math.erf(x / math.sqrt(2.0))) / 2.0


def bs_put_delta(S: float, K: float, T: float, r: float, sigma: Optional[float]) -> float:
    if T <= 0 or sigma is None or sigma <= 0 or math.isnan(sigma):
        return 0.0 if S >= K else -1.0
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    return norm_cdf(d1) - 1.0


def _third_friday(year: int, month: int) -> date:
    d = date(year, month, 15)
    while d.weekday() != 4:
        d += timedelta(days=1)
    return d


def _standard_monthly_expiration(year: int, month: int, expirations: set[str]) -> Optional[str]:
    third = _third_friday(year, month)
    third_iso = third.isoformat()
    if third_iso in expirations:
        return third_iso

    candidates = [
        exp for exp in expirations
        if (date.fromisoformat(exp) < third and date.fromisoformat(exp) >= third - timedelta(days=7))
    ]
    return max(candidates) if candidates else None


def monthly_expirations(
    expirations: Sequence[str],
    as_of: Optional[date] = None,
) -> list[str]:
    """Return all future standard monthly expirations from the provided list."""
    as_of = as_of or date.today()
    expirations_set = {str(exp).strip() for exp in expirations if str(exp).strip()}
    if not expirations_set:
        return []

    future_exps = sorted(
        exp for exp in expirations_set
        if date.fromisoformat(exp) > as_of
    )
    if not future_exps:
        return []

    months = sorted({
        (date.fromisoformat(exp).year, date.fromisoformat(exp).month)
        for exp in future_exps
    })

    results: list[str] = []
    for year, month in months:
        monthly_exp = _standard_monthly_expiration(year, month, expirations_set)
        if monthly_exp and monthly_exp not in results and date.fromisoformat(monthly_exp) > as_of:
            results.append(monthly_exp)
    return results


@dataclass(frozen=True)
class TechnicalIndicators:
    atr: Optional[float]
    support: Optional[float]
    resistance: Optional[float]
    sma_200: Optional[float] = None
    rsi_14: Optional[float] = None
    lower_bollinger: Optional[float] = None

    def to_dict(self) -> dict[str, Optional[float]]:
        return {
            "atr": self.atr,
            "support": self.support,
            "resistance": self.resistance,
            "sma_200": self.sma_200,
            "rsi_14": self.rsi_14,
            "lower_bollinger": self.lower_bollinger,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TechnicalIndicators":
        return cls(
            atr=d.get("atr"),
            support=d.get("support"),
            resistance=d.get("resistance"),
            sma_200=d.get("sma_200"),
            rsi_14=d.get("rsi_14"),
            lower_bollinger=d.get("lower_bollinger"),
        )


def compute_technicals_from_df(
    hist: Optional[pd.DataFrame],
    sr_lookback: int = 60,
    atr_period: int = 14,
) -> TechnicalIndicators:
    """Compute ATR, Support, Resistance, SMA 200, RSI 14, Lower BB from OHLCV DataFrame."""
    if hist is None or hist.empty:
        return TechnicalIndicators(atr=None, support=None, resistance=None)

    df = hist.dropna(subset=["High", "Low", "Close"])
    if len(df) < max(sr_lookback, atr_period) + 1:
        return TechnicalIndicators(atr=None, support=None, resistance=None)

    high = df["High"]
    low = df["Low"]
    close = df["Close"]
    prev_close = close.shift(1)

    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    atr = _clean_float(tr.ewm(alpha=1 / atr_period, adjust=False).mean().iloc[-1])

    support = _clean_float(low.tail(sr_lookback).min())
    resistance = _clean_float(high.tail(sr_lookback).max())

    sma_200 = _clean_float(close.rolling(window=200).mean().iloc[-1]) if len(close) >= 200 else None

    if len(close) > atr_period:
        delta = close.diff()
        gain = delta.where(delta > 0, 0.0).ewm(alpha=1 / atr_period, adjust=False).mean()
        loss = (-delta.where(delta < 0, 0.0)).ewm(alpha=1 / atr_period, adjust=False).mean()
        rs = gain / loss
        rsi_14 = _clean_float((100.0 - (100.0 / (1.0 + rs))).iloc[-1])
    else:
        rsi_14 = None

    if len(close) >= 20:
        sma_20 = close.rolling(window=20).mean()
        std_20 = close.rolling(window=20).std()
        lower_bollinger = _clean_float((sma_20 - 2.0 * std_20).iloc[-1])
    else:
        lower_bollinger = None

    return TechnicalIndicators(
        atr=atr,
        support=support,
        resistance=resistance,
        sma_200=sma_200,
        rsi_14=rsi_14,
        lower_bollinger=lower_bollinger,
    )


class ChainIndex:
    """
    Indexed option chain for O(log S) strike selection and O(1) leg quote lookup.
    """

    __slots__ = ("strikes", "quotes")

    def __init__(
        self,
        strikes: list[float],
        quotes: dict[tuple[str, float], tuple[Optional[float], Optional[float]]],
    ) -> None:
        self.strikes = strikes
        self.quotes = quotes

    @classmethod
    def from_option_chain(cls, chain: Any) -> "ChainIndex":
        quotes: dict[tuple[str, float], tuple[Optional[float], Optional[float]]] = {}
        strike_set: set[float] = set()

        for right, frame in (("C", chain.calls), ("P", chain.puts)):
            if frame is None or frame.empty:
                continue
            for row in frame.itertuples(index=False):
                strike = _clean_float(getattr(row, "strike", None))
                if strike is None:
                    continue
                strike_set.add(strike)

                bid = _clean_float(getattr(row, "bid", None))
                ask = _clean_float(getattr(row, "ask", None))
                last = _clean_float(getattr(row, "lastPrice", None))
                iv = _clean_float(getattr(row, "impliedVolatility", None))

                mid: Optional[float] = None
                if bid is not None and ask is not None and bid > 0 and ask > 0:
                    mid = (bid + ask) / 2.0
                elif last is not None and last > 0:
                    mid = last

                key = (right, strike)
                if key not in quotes:
                    quotes[key] = (mid, iv)

        return cls(strikes=sorted(strike_set), quotes=quotes)

    def to_cache_payload(self) -> dict[str, Any]:
        return {
            "strikes": self.strikes,
            "quotes": [
                [right, strike, mid, iv]
                for (right, strike), (mid, iv) in self.quotes.items()
            ],
        }

    @classmethod
    def from_cache_payload(cls, payload: dict[str, Any]) -> "ChainIndex":
        strikes = [float(s) for s in payload["strikes"]]
        quotes = {
            (str(r), float(k)): (mid, iv)
            for r, k, mid, iv in payload["quotes"]
        }
        return cls(strikes=strikes, quotes=quotes)

    def nearest_strike(self, target: float) -> float:
        if not self.strikes:
            raise ValueError("Empty strike list")
        idx = bisect.bisect_left(self.strikes, target)
        if idx == 0:
            return self.strikes[0]
        if idx == len(self.strikes):
            return self.strikes[-1]
        lo = self.strikes[idx - 1]
        hi = self.strikes[idx]
        # Ties go to lower strike (matches v3)
        return lo if (target - lo) <= (hi - target) else hi

    def leg_mid(self, strike: float, right: Right) -> Optional[float]:
        q = self.quotes.get((right, float(strike)))
        return q[0] if q is not None else None

    def leg_iv(self, strike: float, right: Right) -> Optional[float]:
        q = self.quotes.get((right, float(strike)))
        return q[1] if q is not None else None


class MarketDataService:
    """Shared yfinance + SQLite TTL cache service."""

    def __init__(self, store: ScreenerStore) -> None:
        self._store = store

    def prefetch_technicals(
        self,
        symbols: Sequence[str],
        sr_lookback: int = 60,
        atr_period: int = 14,
    ) -> tuple[dict[str, TechnicalIndicators], int, int]:
        """
        Batch-fetch 1y daily OHLCV for uncached symbols in one yf.download() call.
        Returns (indicators_by_symbol, cache_hits, cache_misses).
        """
        results: dict[str, TechnicalIndicators] = {}
        misses: list[str] = []
        hits = 0

        for sym in symbols:
            key = f"tech:{sym}:{sr_lookback}:{atr_period}"
            cached = self._store.get_cached(key)
            if cached is not None:
                results[sym] = TechnicalIndicators.from_dict(cached)
                hits += 1
            else:
                misses.append(sym)

        if misses:
            try:
                raw = yf.download(
                    tickers=misses if len(misses) > 1 else misses[0],
                    period="1y",
                    interval="1d",
                    group_by="ticker",
                    progress=False,
                    threads=True,
                )
            except Exception as exc:
                logger.warning("Batched yf.download failed (%s); falling back to empty technicals", exc)
                raw = None

            for sym in misses:
                hist: Optional[pd.DataFrame] = None
                if raw is not None and not raw.empty:
                    if isinstance(raw.columns, pd.MultiIndex):
                        if sym in raw.columns.get_level_values(0):
                            hist = raw[sym]
                    else:
                        hist = raw
                ind = compute_technicals_from_df(hist, sr_lookback=sr_lookback, atr_period=atr_period)
                results[sym] = ind
                self._store.set_cached(
                    f"tech:{sym}:{sr_lookback}:{atr_period}",
                    ind.to_dict(),
                    TECHNICALS_TTL_SECONDS,
                )

        return results, hits, len(misses)

    def get_spot_and_expirations(self, symbol: str) -> tuple[float, list[str], int, int]:
        """
        Return (spot_price, expirations_list, cache_hits, cache_misses).
        Uses a single yf.Ticker instance if either is uncached.
        """
        spot_key = f"spot:{symbol}"
        exp_key = f"exp:{symbol}"
        spot = self._store.get_cached(spot_key)
        exps = self._store.get_cached(exp_key)

        hits = (1 if spot is not None else 0) + (1 if exps is not None else 0)
        misses = 2 - hits

        if spot is None or exps is None:
            ticker = yf.Ticker(symbol)
            if spot is None:
                spot = self._extract_spot(ticker, symbol)
                self._store.set_cached(spot_key, spot, SPOT_TTL_SECONDS)
            if exps is None:
                exps = [str(e) for e in (getattr(ticker, "options", None) or [])]
                self._store.set_cached(exp_key, exps, EXPIRATIONS_TTL_SECONDS)

        return float(spot), list(exps), hits, misses

    @staticmethod
    def _extract_spot(ticker: yf.Ticker, symbol: str) -> float:
        fast = getattr(ticker, "fast_info", None)
        if fast:
            for k in ("last_price", "lastPrice", "regular_market_price", "regularMarketPrice"):
                val = fast.get(k) if hasattr(fast, "get") else None
                cleaned = _clean_float(val)
                if cleaned is not None and cleaned > 0:
                    return cleaned

        hist = ticker.history(period="5d", interval="1d")
        if hist is None or hist.empty:
            raise RuntimeError(f"No price history returned for {symbol!r}")
        price = _clean_float(hist["Close"].iloc[-1])
        if price is None or price <= 0:
            raise RuntimeError(f"Invalid price returned for {symbol!r}")
        return price

    def get_chain_index(self, symbol: str, expiry: str) -> tuple[ChainIndex, bool]:
        """Return (ChainIndex, was_cache_hit)."""
        key = f"chain:{symbol}:{expiry}"
        cached = self._store.get_cached(key)
        if cached is not None:
            return ChainIndex.from_cache_payload(cached), True

        ticker = yf.Ticker(symbol)
        chain = ticker.option_chain(expiry)
        idx = ChainIndex.from_option_chain(chain)
        self._store.set_cached(key, idx.to_cache_payload(), CHAIN_TTL_SECONDS)
        return idx, False

    @staticmethod
    def _extract_close_series(raw: Optional[pd.DataFrame], symbols: Sequence[str]) -> dict[str, tuple[list[str], list[float]]]:
        out: dict[str, tuple[list[str], list[float]]] = {}
        if raw is None or raw.empty:
            return out
        multi = isinstance(raw.columns, pd.MultiIndex)
        lvl0 = set(raw.columns.get_level_values(0)) if multi else set()
        for sym in symbols:
            sub = raw[sym] if (multi and sym in lvl0) else (None if multi else raw)
            if sub is None or sub.empty or "Close" not in sub.columns:
                continue
            s = sub["Close"].dropna()
            if s.empty:
                continue
            dates = [idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10] for idx in s.index]
            closes = [float(v) for v in s.tolist() if _clean_float(v) is not None]
            if len(dates) == len(closes) and dates:
                out[sym] = (dates, closes)
        return out

    def refresh_daily_closes(
        self,
        symbols: Sequence[str],
        chunk_size: int = 60,
        pause_seconds: float = 0.5,
        on_progress: Optional[Callable[[int, int, str], None]] = None,
    ) -> dict[str, Any]:
        """
        Incrementally fetch daily closes into permanent SQLite `daily_closes` table.
        - Symbols with no stored data fetch `period="1y"`.
        - Existing symbols fetch only `start=last_date + 1 day` (or are skipped if current).
        """
        t0 = time.perf_counter()
        last_dates = self._store.get_daily_close_dates(list(symbols))
        today_iso = date.today().isoformat()

        cold_syms: list[str] = []
        delta_groups: dict[str, list[str]] = defaultdict(list)
        skipped = 0

        for sym in symbols:
            ld = last_dates.get(sym)
            if ld is None:
                cold_syms.append(sym)
            else:
                next_d = (date.fromisoformat(ld) + timedelta(days=1)).isoformat()
                if next_d > today_iso:
                    skipped += 1
                else:
                    delta_groups[next_d].append(sym)

        batches: list[tuple[Optional[str], list[str]]] = []
        for i in range(0, len(cold_syms), chunk_size):
            batches.append((None, cold_syms[i : i + chunk_size]))
        for start_d, syms in sorted(delta_groups.items()):
            for i in range(0, len(syms), chunk_size):
                batches.append((start_d, syms[i : i + chunk_size]))

        total_batches = max(1, len(batches))
        updated_symbols = 0
        errors: list[str] = []

        if not batches:
            if on_progress:
                on_progress(1, 1, f"All {len(symbols)} symbols already up to date.")
            return {
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "batches": 0,
                "updated_symbols": 0,
                "skipped_symbols": skipped,
                "errors": errors,
            }

        for idx, (start_d, chunk) in enumerate(batches, start=1):
            label = "1y initial" if start_d is None else f"from {start_d}"
            if on_progress:
                on_progress(idx - 1, total_batches, f"Fetching batch {idx}/{total_batches} ({len(chunk)} symbols, {label})...")
            try:
                kwargs: dict[str, Any] = {
                    "tickers": chunk if len(chunk) > 1 else chunk[0],
                    "interval": "1d",
                    "group_by": "ticker",
                    "progress": False,
                    "threads": True,
                }
                if start_d is None:
                    kwargs["period"] = "1y"
                else:
                    kwargs["start"] = start_d

                raw = yf.download(**kwargs)
                extracted = self._extract_close_series(raw, chunk)
                updated_symbols += self._store.upsert_daily_closes(extracted)
                del raw
            except Exception as exc:
                logger.warning("Batch %d (%s) failed: %s", idx, label, exc)
                errors.append(f"Batch {idx} ({label}): {exc}")

            if idx < len(batches) and pause_seconds > 0:
                time.sleep(pause_seconds)

        if on_progress:
            on_progress(total_batches, total_batches, f"Refreshed {updated_symbols} symbol(s).")

        return {
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "batches": len(batches),
            "updated_symbols": updated_symbols,
            "skipped_symbols": skipped,
            "errors": errors,
        }
