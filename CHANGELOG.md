# Changelog

All notable changes to **Screener v4** are documented in this file.

## [4.0.0] - 2026-12-07

### Added
- **Lightweight FastAPI + Static HTML/JS Architecture**: Replaced Streamlit with a single-worker FastAPI + Uvicorn backend and a zero-build static frontend (`static/index.html`, `static/styles.css`, `static/app.js`) designed for low-RAM (512MB–1GB) VPS hosting.
- **SQLite WAL TTL Cache & Persistence (`app/cache.py`)**:
  - Added `market_cache` table with zlib-compressed JSON payloads for `spot` (5m), `expirations` (30m), `technicals` (4h), and `option_chain` (10m).
  - Added `scan_results` table to persist the latest Iron Condor (`ic`), Cash Secured Put (`csp`), and Market Dip (`dip`) results across restarts.
  - Added `daily_closes` table for permanent, incremental daily close history storage (deduplicated, trimmed to 260 trading days per symbol).
- **Unified Market Data & Indexed Engine (`app/market_data.py`, `app/engine.py`)**:
  - Batched 1-year OHLCV downloads via `yf.download(..., group_by="ticker")` and bounded `ThreadPoolExecutor(max_workers=4)` option chain fetching.
  - Added `ChainIndex` using `bisect_left` (`O(log S)` strike selection) and `dict` lookups (`O(1)` leg mid/IV).
  - Added background job runner (`app/jobs.py`) with live progress polling (`/api/jobs/{job_id}`).
- **Market Dip Screener Tab (`app/universe.py`, `app/data/sp500_fallback.json`)**:
  - Automatic discovery of Major Indices & ETFs (`^GSPC`, `^NDX`, `^DJI`, `^RUT`, `SPY`, `QQQ`, `IWM`, `DIA`) and S&P 500 constituents (Wikipedia + 7-day SQLite cache + bundled JSON fallback).
  - Explicit **Refresh Market Data** incremental updater (`POST /api/dip/refresh`) that only fetches days newer than each symbol's `last_date` in chunks of 60.
  - Instant zero-network close-to-close dip screening (`POST /api/screen/dip`) for drops >= `x%` over the last `y` trading days.
  - **Market Cap ($B)** field and filters (**Cap tier** pills + Min/Max `$B` range), fetched in a single bulk request from the Nasdaq Stock Screener API with `yfinance` `fast_info["market_cap"]` fallback and 7-day SQLite caching.
- **Financial Desk UI Redesign**:
  - Clean light-mode financial desk layout with sticky masthead navigation, `tabular-nums` alignment, semantic color-coding for `Premium` and `% Change`, client-side sorting/filtering, and CSV export (`/api/export/{strategy}.csv`).
- **Automated Tests (`tests/test_v4.py`)**:
  - Unit tests for `ChainIndex`, Black-Scholes put delta, monthly expirations, technical indicators, SQLite TTL cache, IC/CSP engine cache hits, S&P 500 HTML parsing, incremental dip screening, and Nasdaq/yfinance market cap parsing.
