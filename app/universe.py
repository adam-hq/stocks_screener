"""Universe discovery for Major Indices/ETFs and S&P 500 constituents."""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Literal, Optional, Sequence

import pandas as pd
import requests
import yfinance as yf

from app.cache import ScreenerStore

logger = logging.getLogger(__name__)

WIKIPEDIA_SP500_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
NASDAQ_SCREENER_URL = "https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=10000&download=true"
SP500_CACHE_KEY = "universe:sp500:v1"
MARKETCAP_CACHE_KEY = "universe:marketcaps:v1"
SP500_TTL_SECONDS = 7 * 24 * 3600  # 7 days
MARKETCAP_TTL_SECONDS = 7 * 24 * 3600  # 7 days
FALLBACK_PATH = Path(__file__).resolve().parent / "data" / "sp500_fallback.json"

UniverseScope = Literal["all", "indices", "sp500"]


@dataclass(frozen=True)
class UniverseItem:
    symbol: str
    name: str
    item_type: str  # "Index / ETF" | "S&P 500"
    sector: str


MAJOR_INDICES: list[UniverseItem] = [
    UniverseItem("^GSPC", "S&P 500 Index", "Index / ETF", "Broad Market"),
    UniverseItem("^NDX", "Nasdaq 100 Index", "Index / ETF", "Broad Market"),
    UniverseItem("^DJI", "Dow Jones Industrial Average", "Index / ETF", "Broad Market"),
    UniverseItem("^RUT", "Russell 2000 Index", "Index / ETF", "Broad Market"),
    UniverseItem("SPY", "SPDR S&P 500 ETF Trust", "Index / ETF", "Broad Market"),
    UniverseItem("QQQ", "Invesco QQQ Trust", "Index / ETF", "Broad Market"),
    UniverseItem("IWM", "iShares Russell 2000 ETF", "Index / ETF", "Broad Market"),
    UniverseItem("DIA", "SPDR Dow Jones Industrial Average ETF", "Index / ETF", "Broad Market"),
]


def _normalize_yf_symbol(raw: str) -> str:
    # Yahoo Finance uses '-' instead of '.' for share classes (e.g. BRK.B -> BRK-B)
    return raw.strip().upper().replace(".", "-")


def parse_sp500_html(html: str) -> list[dict[str, str]]:
    tables = pd.read_html(StringIO(html))
    if not tables:
        raise ValueError("No tables found in Wikipedia S&P 500 HTML")
    df = tables[0]
    if "Symbol" not in df.columns:
        raise ValueError("Expected 'Symbol' column in S&P 500 table")

    name_col = "Security" if "Security" in df.columns else None
    sector_col = "GICS Sector" if "GICS Sector" in df.columns else None

    items: list[dict[str, str]] = []
    seen: set[str] = set()
    for _, row in df.iterrows():
        sym = _normalize_yf_symbol(str(row["Symbol"]))
        if not sym or sym in seen:
            continue
        seen.add(sym)
        items.append(
            {
                "symbol": sym,
                "name": str(row[name_col]).strip() if name_col else sym,
                "sector": str(row[sector_col]).strip() if sector_col else "Unknown",
            }
        )
    return items


def _load_fallback_sp500() -> list[dict[str, str]]:
    if not FALLBACK_PATH.exists():
        return []
    return json.loads(FALLBACK_PATH.read_text(encoding="utf-8"))


def get_sp500_universe(store: ScreenerStore) -> list[UniverseItem]:
    cached = store.get_cached(SP500_CACHE_KEY)
    if cached is not None:
        return [
            UniverseItem(
                symbol=item["symbol"],
                name=item["name"],
                item_type="S&P 500",
                sector=item["sector"],
            )
            for item in cached
        ]

    records: list[dict[str, str]] = []
    try:
        resp = requests.get(
            WIKIPEDIA_SP500_URL,
            headers={"User-Agent": "Mozilla/5.0 (compatible; OptionsScreener/4.0)"},
            timeout=10,
        )
        resp.raise_for_status()
        records = parse_sp500_html(resp.text)
        if records:
            store.set_cached(SP500_CACHE_KEY, records, SP500_TTL_SECONDS)
    except Exception as exc:
        logger.warning("Failed to fetch S&P 500 list from Wikipedia (%s); using fallback.", exc)
        records = _load_fallback_sp500()

    return [
        UniverseItem(
            symbol=item["symbol"],
            name=item["name"],
            item_type="S&P 500",
            sector=item["sector"],
        )
        for item in records
    ]


def get_dip_universe(store: ScreenerStore, scope: UniverseScope = "all") -> list[UniverseItem]:
    items: list[UniverseItem] = []
    if scope in ("all", "indices"):
        items.extend(MAJOR_INDICES)
    if scope in ("all", "sp500"):
        items.extend(get_sp500_universe(store))

    # Deduplicate while preserving order
    seen: set[str] = set()
    unique: list[UniverseItem] = []
    for item in items:
        if item.symbol not in seen:
            seen.add(item.symbol)
            unique.append(item)
    return unique


def parse_nasdaq_marketcaps(rows: list[dict]) -> dict[str, float]:
    """Parse Nasdaq screener rows into {yf_symbol: market_cap_billions}."""
    out: dict[str, float] = {}
    for row in rows:
        raw_sym = str(row.get("symbol") or "").strip()
        raw_cap = str(row.get("marketCap") or "").replace(",", "").replace("$", "").strip()
        if not raw_sym or not raw_cap:
            continue
        try:
            cap_val = float(raw_cap)
        except ValueError:
            continue
        if cap_val <= 0:
            continue
        # Nasdaq uses '/' or '.' for share classes (e.g. BRK/B -> BRK-B)
        sym = raw_sym.upper().replace("/", "-").replace(".", "-")
        out[sym] = round(cap_val / 1e9, 2)
    return out


def fetch_market_caps(
    store: ScreenerStore,
    symbols: Sequence[str],
    force_refresh: bool = False,
) -> dict[str, Optional[float]]:
    """
    Return {symbol: market_cap_billions_or_None}, cached 7 days in SQLite.
    Primary source: 1-request Nasdaq screener JSON.
    Fallback for unmatched equities: yfinance fast_info['market_cap'].
    """
    prev_cached: dict[str, Optional[float]] = store.get_cached(MARKETCAP_CACHE_KEY) or {}
    cached: dict[str, Optional[float]] = {} if force_refresh else prev_cached
    missing = [s for s in symbols if s not in cached and not s.startswith("^")]

    if not missing and cached:
        return {s: cached.get(s) for s in symbols}

    updated = dict(prev_cached if force_refresh else cached)
    nasdaq_map: dict[str, float] = {}
    try:
        resp = requests.get(
            NASDAQ_SCREENER_URL,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept": "application/json",
            },
            timeout=15,
        )
        resp.raise_for_status()
        rows = resp.json().get("data", {}).get("rows") or []
        nasdaq_map = parse_nasdaq_marketcaps(rows)
    except Exception as exc:
        logger.warning("Nasdaq market cap fetch failed (%s); falling back to yfinance.", exc)

    still_missing: list[str] = []
    for sym in missing:
        if sym in nasdaq_map:
            updated[sym] = nasdaq_map[sym]
        else:
            still_missing.append(sym)

    if still_missing:
        def _yf_cap(sym: str) -> tuple[str, Optional[float]]:
            try:
                fast = getattr(yf.Ticker(sym), "fast_info", None)
                val = fast.get("market_cap") if fast and hasattr(fast, "get") else None
                if val is not None and float(val) > 0:
                    return sym, round(float(val) / 1e9, 2)
            except Exception:
                pass
            return sym, None

        with ThreadPoolExecutor(max_workers=4) as pool:
            for sym, cap_b in pool.map(_yf_cap, still_missing):
                if cap_b is not None or sym not in updated:
                    updated[sym] = cap_b

    for sym in symbols:
        if sym.startswith("^") and sym not in updated:
            updated[sym] = None

    store.set_cached(MARKETCAP_CACHE_KEY, updated, MARKETCAP_TTL_SECONDS)
    return {s: updated.get(s) for s in symbols}
