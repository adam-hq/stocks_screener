"""High-speed Iron Condor & Cash Secured Put screener engine for Screener v4."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Optional, Sequence

from app.cache import ScreenerStore
from app.market_data import (
    ChainIndex,
    MarketDataService,
    TechnicalIndicators,
    bs_put_delta,
    monthly_expirations,
)
from app.universe import MARKETCAP_CACHE_KEY, UniverseItem

logger = logging.getLogger(__name__)

IC_COLUMNS: list[str] = [
    "Stock",
    "Expiration",
    "DTE",
    "Wing Width",
    "% Distance",
    "LP Strike",
    "SP Strike",
    "SC Strike",
    "LC Strike",
    "Premium",
    "Max Risk",
    "Max Risk/Premium",
    "Premium/Wing Ratio",
    "LP Mid",
    "SP Mid",
    "SC Mid",
    "LC Mid",
    "% SP Dist to Supp",
    "% SC Dist to Res",
    "ATR",
    "Support",
    "Resistance",
]

CSP_COLUMNS: list[str] = [
    "Stock",
    "Expiration",
    "DTE",
    "% Distance",
    "Strike",
    "Premium",
    "Delta",
    "Stock Price",
    "SMA 200",
    "% Stock Dist SMA",
    "% Strike Dist SMA",
    "RSI 14",
    "Lower BB",
    "% Strike Dist Lower BB",
]

DIP_COLUMNS: list[str] = [
    "Symbol",
    "Name",
    "Type",
    "Sector",
    "Market Cap ($B)",
    "Current Price",
    "Ref Price",
    "Ref Date",
    "% Change",
    "Lookback Days",
]

ProgressCallback = Callable[[int, int, str], None]


@dataclass(frozen=True)
class ScanOutput:
    strategy: str
    columns: list[str]
    rows: list[dict[str, Any]]
    meta: dict[str, Any]


def _r4(val: Optional[float]) -> Optional[float]:
    return round(float(val), 4) if val is not None else None


def _filter_expirations(
    all_exps: Sequence[str],
    min_dte: int,
    max_dte: int,
    monthly_only: bool,
    today: date,
) -> list[tuple[str, int]]:
    monthly_set = set(monthly_expirations(all_exps, as_of=today)) if monthly_only else None
    out: list[tuple[str, int]] = []
    for exp_str in all_exps:
        if monthly_set is not None and exp_str not in monthly_set:
            continue
        try:
            dte = (date.fromisoformat(exp_str) - today).days
        except ValueError:
            continue
        if min_dte <= dte <= max_dte:
            out.append((exp_str, dte))
    return out


def _build_ic_rows(
    sym: str,
    spot: float,
    ind: TechnicalIndicators,
    exp_str: str,
    dte: int,
    chain: ChainIndex,
    distances: Sequence[float],
    wing_widths: Sequence[float],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for dist in distances:
        target_sp = spot * (1.0 - dist)
        target_sc = spot * (1.0 + dist)
        short_put_k = chain.nearest_strike(target_sp)
        short_call_k = chain.nearest_strike(target_sc)

        for ww in wing_widths:
            long_put_k = chain.nearest_strike(short_put_k - ww)
            long_call_k = chain.nearest_strike(short_call_k + ww)
            if not (long_put_k < short_put_k < short_call_k < long_call_k):
                continue

            mid_lp = chain.leg_mid(long_put_k, "P")
            mid_sp = chain.leg_mid(short_put_k, "P")
            mid_sc = chain.leg_mid(short_call_k, "C")
            mid_lc = chain.leg_mid(long_call_k, "C")
            if mid_lp is None or mid_sp is None or mid_sc is None or mid_lc is None:
                continue

            net_credit = mid_sp + mid_sc - mid_lp - mid_lc
            max_risk = ww - net_credit
            prem_wing_ratio = (net_credit / ww) if ww > 0 else 0.0
            max_risk_premium = round(max_risk / net_credit, 4) if net_credit > 0 else None

            sp_dist_supp = (
                round(-(short_put_k - ind.support) / ind.support * 100.0, 4)
                if ind.support is not None and ind.support != 0
                else None
            )
            sc_dist_res = (
                round((short_call_k - ind.resistance) / ind.resistance * 100.0, 4)
                if ind.resistance is not None and ind.resistance != 0
                else None
            )

            rows.append(
                {
                    "Stock": sym,
                    "Expiration": exp_str,
                    "DTE": dte,
                    "Wing Width": ww,
                    "% Distance": round(dist * 100.0, 4),
                    "LP Strike": float(long_put_k),
                    "SP Strike": float(short_put_k),
                    "SC Strike": float(short_call_k),
                    "LC Strike": float(long_call_k),
                    "Premium": round(net_credit, 4),
                    "Max Risk": round(max_risk, 4),
                    "Max Risk/Premium": max_risk_premium,
                    "Premium/Wing Ratio": round(prem_wing_ratio, 4),
                    "LP Mid": round(mid_lp, 4),
                    "SP Mid": round(mid_sp, 4),
                    "SC Mid": round(mid_sc, 4),
                    "LC Mid": round(mid_lc, 4),
                    "% SP Dist to Supp": sp_dist_supp,
                    "% SC Dist to Res": sc_dist_res,
                    "ATR": _r4(ind.atr),
                    "Support": _r4(ind.support),
                    "Resistance": _r4(ind.resistance),
                }
            )
    return rows


def _build_csp_rows(
    sym: str,
    spot: float,
    ind: TechnicalIndicators,
    exp_str: str,
    dte: int,
    chain: ChainIndex,
    distances: Sequence[float],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    T = dte / 365.25

    stock_dist_sma = (
        round((spot - ind.sma_200) / ind.sma_200 * 100.0, 4)
        if ind.sma_200 is not None and ind.sma_200 != 0
        else None
    )

    for dist in distances:
        target_sp = spot * (1.0 - dist)
        short_put_k = chain.nearest_strike(target_sp)
        mid_sp = chain.leg_mid(short_put_k, "P")
        if mid_sp is None:
            continue

        iv = chain.leg_iv(short_put_k, "P")
        delta = bs_put_delta(spot, short_put_k, T, 0.05, iv)

        strike_dist_sma = (
            round((short_put_k - ind.sma_200) / ind.sma_200 * 100.0, 4)
            if ind.sma_200 is not None and ind.sma_200 != 0
            else None
        )
        strike_dist_lbb = (
            round((short_put_k - ind.lower_bollinger) / ind.lower_bollinger * 100.0, 4)
            if ind.lower_bollinger is not None and ind.lower_bollinger != 0
            else None
        )

        rows.append(
            {
                "Stock": sym,
                "Expiration": exp_str,
                "DTE": dte,
                "% Distance": round(dist * 100.0, 4),
                "Strike": float(short_put_k),
                "Premium": round(mid_sp, 4),
                "Delta": round(delta, 4),
                "Stock Price": round(spot, 4),
                "SMA 200": _r4(ind.sma_200),
                "% Stock Dist SMA": stock_dist_sma,
                "% Strike Dist SMA": strike_dist_sma,
                "RSI 14": _r4(ind.rsi_14),
                "Lower BB": _r4(ind.lower_bollinger),
                "% Strike Dist Lower BB": strike_dist_lbb,
            }
        )
    return rows


def run_screen(
    market_data: MarketDataService,
    strategy: str,
    symbols: Sequence[str],
    distances: Sequence[float],
    min_dte: int = 15,
    max_dte: int = 45,
    monthly_only: bool = False,
    wing_widths: Sequence[float] = (2.5, 5.0),
    max_workers: int = 4,
    on_progress: Optional[ProgressCallback] = None,
) -> ScanOutput:
    """
    Execute IC or CSP screening across `symbols` using batched technicals,
    bounded concurrency for chains, and indexed O(1) lookups.
    """
    t0 = time.perf_counter()
    clean_symbols = list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))
    sorted_wings = sorted(float(w) for w in wing_widths)
    dist_list = [float(d) for d in distances]
    today = date.today()

    total_steps = max(1, len(clean_symbols))
    if on_progress:
        on_progress(0, total_steps, f"Prefetching 1y history for {len(clean_symbols)} ticker(s)...")

    tech_map, tech_hits, tech_misses = market_data.prefetch_technicals(clean_symbols)

    stats_lock = threading.Lock()
    cache_hits = tech_hits
    cache_misses = tech_misses
    errors: list[str] = []
    all_rows: list[dict[str, Any]] = []
    completed = 0

    def process_symbol(sym: str) -> list[dict[str, Any]]:
        nonlocal cache_hits, cache_misses
        sym_rows: list[dict[str, Any]] = []
        spot, all_exps, h, m = market_data.get_spot_and_expirations(sym)
        with stats_lock:
            cache_hits += h
            cache_misses += m

        target_exps = _filter_expirations(all_exps, min_dte, max_dte, monthly_only, today)
        if not target_exps:
            return sym_rows

        ind = tech_map.get(sym, TechnicalIndicators(atr=None, support=None, resistance=None))

        for exp_str, dte in target_exps:
            try:
                chain, was_hit = market_data.get_chain_index(sym, exp_str)
                with stats_lock:
                    if was_hit:
                        cache_hits += 1
                    else:
                        cache_misses += 1

                if not chain.strikes:
                    continue

                if strategy == "ic":
                    sym_rows.extend(
                        _build_ic_rows(sym, spot, ind, exp_str, dte, chain, dist_list, sorted_wings)
                    )
                else:
                    sym_rows.extend(
                        _build_csp_rows(sym, spot, ind, exp_str, dte, chain, dist_list)
                    )
            except Exception as exc:
                logger.warning("Failed %s %s: %s", sym, exp_str, exc)
                with stats_lock:
                    errors.append(f"{sym} {exp_str}: {exc}")

        return sym_rows

    workers = min(max_workers, max(1, len(clean_symbols)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {pool.submit(process_symbol, sym): sym for sym in clean_symbols}
        for fut in as_completed(future_map):
            sym = future_map[fut]
            try:
                all_rows.extend(fut.result())
            except Exception as exc:
                logger.error("Failed screening %s: %s", sym, exc)
                errors.append(f"{sym}: {exc}")
            completed += 1
            if on_progress:
                on_progress(completed, total_steps, f"Completed {sym} ({completed}/{total_steps})")

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    columns = IC_COLUMNS if strategy == "ic" else CSP_COLUMNS
    meta = {
        "elapsed_ms": elapsed_ms,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "row_count": len(all_rows),
        "errors": errors,
    }
    return ScanOutput(strategy=strategy, columns=columns, rows=all_rows, meta=meta)


def run_dip_screen(
    store: ScreenerStore,
    universe_items: Sequence[UniverseItem],
    drop_pct: float,
    lookback_days: int,
) -> ScanOutput:
    """
    Screen `universe_items` for symbols that fell by at least `drop_pct`%
    (close-to-close) over the last `lookback_days` trading days.
    Reads strictly from SQLite `daily_closes` (0 Yahoo Finance calls).
    """
    t0 = time.perf_counter()
    stored = store.get_all_daily_closes()
    market_caps: dict[str, Optional[float]] = store.get_cached(MARKETCAP_CACHE_KEY) or {}
    threshold = -abs(float(drop_pct))
    rows: list[dict[str, Any]] = []

    for item in universe_items:
        series = stored.get(item.symbol)
        if series is None:
            continue
        dates, closes = series
        if len(closes) <= lookback_days:
            continue
        current_price = closes[-1]
        ref_idx = -(lookback_days + 1)
        ref_price = closes[ref_idx]
        ref_date = dates[ref_idx]
        if ref_price <= 0:
            continue

        pct_change = (current_price - ref_price) / ref_price * 100.0
        if pct_change <= threshold:
            rows.append(
                {
                    "Symbol": item.symbol,
                    "Name": item.name,
                    "Type": item.item_type,
                    "Sector": item.sector,
                    "Market Cap ($B)": market_caps.get(item.symbol),
                    "Current Price": round(current_price, 4),
                    "Ref Price": round(ref_price, 4),
                    "Ref Date": ref_date,
                    "% Change": round(pct_change, 4),
                    "Lookback Days": lookback_days,
                }
            )

    rows.sort(key=lambda r: r["% Change"])
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    summary = store.daily_close_summary()
    meta = {
        "elapsed_ms": elapsed_ms,
        "row_count": len(rows),
        "universe_size": len(universe_items),
        "stored_symbols": summary["symbol_count"],
        "latest_date": summary["latest_date"],
        "drop_pct": float(drop_pct),
        "lookback_days": lookback_days,
    }
    return ScanOutput(strategy="dip", columns=DIP_COLUMNS, rows=rows, meta=meta)
