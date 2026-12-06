"""Automated unit and API tests for Screener v4 (mocked yfinance, no network)."""

from __future__ import annotations

import asyncio
import time
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pandas as pd
import pytest

from app.cache import ScreenerStore
from app.engine import CSP_COLUMNS, DIP_COLUMNS, IC_COLUMNS, run_dip_screen, run_screen
from app.main import create_app
from app.market_data import (
    ChainIndex,
    MarketDataService,
    bs_put_delta,
    compute_technicals_from_df,
    monthly_expirations,
)
from app.universe import (
    MARKETCAP_CACHE_KEY,
    UniverseItem,
    fetch_market_caps,
    parse_nasdaq_marketcaps,
    parse_sp500_html,
)


def _mock_history(days: int = 250, base: float = 100.0) -> pd.DataFrame:
    dates = pd.date_range(end=date.today(), periods=days, freq="B")
    closes = [base + (i * 0.1) for i in range(days)]
    return pd.DataFrame(
        {
            "Open": [c - 0.5 for c in closes],
            "High": [c + 1.5 for c in closes],
            "Low": [c - 1.5 for c in closes],
            "Close": closes,
            "Volume": [1_000_000] * days,
        },
        index=dates,
    )


def _mock_chain():
    strikes = [80.0, 85.0, 90.0, 95.0, 100.0, 105.0, 110.0, 115.0, 120.0]
    calls = pd.DataFrame(
        {
            "strike": strikes,
            "bid": [20.0, 15.5, 11.0, 7.0, 3.8, 1.8, 0.8, 0.35, 0.15],
            "ask": [20.4, 15.9, 11.4, 7.4, 4.2, 2.0, 1.0, 0.45, 0.25],
            "lastPrice": [20.2, 15.7, 11.2, 7.2, 4.0, 1.9, 0.9, 0.4, 0.2],
            "impliedVolatility": [0.25] * len(strikes),
        }
    )
    puts = pd.DataFrame(
        {
            "strike": strikes,
            "bid": [0.15, 0.35, 0.8, 1.8, 3.8, 7.0, 11.0, 15.5, 20.0],
            "ask": [0.25, 0.45, 1.0, 2.0, 4.2, 7.4, 11.4, 15.9, 20.4],
            "lastPrice": [0.2, 0.4, 0.9, 1.9, 4.0, 7.2, 11.2, 15.7, 20.2],
            "impliedVolatility": [0.28] * len(strikes),
        }
    )
    return SimpleNamespace(calls=calls, puts=puts)


def test_chain_index_nearest_strike_and_ties():
    idx = ChainIndex.from_option_chain(_mock_chain())
    # Exact match
    assert idx.nearest_strike(95.0) == 95.0
    # Tie between 90 and 95 -> lower strike 90.0 (matching v3)
    assert idx.nearest_strike(92.5) == 90.0
    # Out of bounds
    assert idx.nearest_strike(50.0) == 80.0
    assert idx.nearest_strike(150.0) == 120.0
    # O(1) mid & iv
    assert idx.leg_mid(95.0, "P") == pytest.approx(1.9)
    assert idx.leg_mid(105.0, "C") == pytest.approx(1.9)
    assert idx.leg_iv(95.0, "P") == pytest.approx(0.28)


def test_bs_put_delta_and_monthly_expirations():
    d = bs_put_delta(100.0, 95.0, 30 / 365.25, 0.05, 0.28)
    assert -0.5 < d < 0.0
    exps = ["2026-12-11", "2026-12-18", "2026-12-24", "2027-01-15"]
    # 2026-12-18 is 3rd Friday; 2027-01-15 is 3rd Friday
    assert monthly_expirations(exps, as_of=date(2026, 12, 7)) == ["2026-12-18", "2027-01-15"]


def test_technicals_computation():
    ind = compute_technicals_from_df(_mock_history(days=250, base=100.0))
    assert ind.atr is not None and ind.atr > 0
    assert ind.support is not None
    assert ind.resistance is not None
    assert ind.sma_200 is not None
    assert ind.rsi_14 is not None
    assert ind.lower_bollinger is not None


def test_sqlite_cache_ttl_and_results(tmp_path):
    store = ScreenerStore(tmp_path / "test.db")
    try:
        store.set_cached("k1", {"a": 1}, ttl_seconds=60)
        assert store.get_cached("k1") == {"a": 1}

        store.set_cached("k_exp", {"b": 2}, ttl_seconds=1)
        time.sleep(1.1)
        assert store.get_cached("k_exp") is None

        store.save_results("ic", [{"Stock": "AAPL", "Premium": 1.25}], {"elapsed_ms": 12.3})
        loaded = store.load_results("ic")
        assert loaded is not None
        assert loaded["rows"] == [{"Stock": "AAPL", "Premium": 1.25}]
        assert loaded["meta"]["elapsed_ms"] == 12.3
    finally:
        store.close()


def test_engine_ic_and_csp_with_cache_hits(tmp_path):
    store = ScreenerStore(tmp_path / "engine.db")
    mds = MarketDataService(store)
    exp = (date.today() + timedelta(days=30)).isoformat()

    class FakeTicker:
        def __init__(self, _sym):
            self.fast_info = {"last_price": 100.0}
            self.options = [exp]

        def option_chain(self, _exp):
            return _mock_chain()

    try:
        with patch("app.market_data.yf.download", return_value=_mock_history()), \
             patch("app.market_data.yf.Ticker", side_effect=FakeTicker):
            ic_out = run_screen(
                mds,
                strategy="ic",
                symbols=["AAPL"],
                distances=[0.05],
                min_dte=15,
                max_dte=45,
                wing_widths=[5.0],
            )
            assert ic_out.columns == IC_COLUMNS
            assert len(ic_out.rows) == 1
            row = ic_out.rows[0]
            assert row["Stock"] == "AAPL"
            assert row["SP Strike"] == 95.0
            assert row["SC Strike"] == 105.0
            assert row["LP Strike"] == 90.0
            assert row["LC Strike"] == 110.0
            # SP(1.9) + SC(1.9) - LP(0.9) - LC(0.9) = 2.0
            assert row["Premium"] == pytest.approx(2.0)
            assert row["Max Risk"] == pytest.approx(3.0)

            # Second run for CSP on same ticker should hit cache for all 4 keys (tech, spot, exp, chain)
            csp_out = run_screen(
                mds,
                strategy="csp",
                symbols=["AAPL"],
                distances=[0.05],
                min_dte=15,
                max_dte=45,
            )
            assert csp_out.columns == CSP_COLUMNS
            assert len(csp_out.rows) == 1
            assert csp_out.meta["cache_hits"] == 4
            assert csp_out.meta["cache_misses"] == 0
    finally:
        store.close()


def test_fastapi_endpoints(tmp_path):
    exp = (date.today() + timedelta(days=25)).isoformat()

    class FakeTicker:
        def __init__(self, _sym):
            self.fast_info = {"last_price": 100.0}
            self.options = [exp]

        def option_chain(self, _exp):
            return _mock_chain()

    app = create_app(db_path=tmp_path / "api.db")

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/api/health")).status_code == 200
            assert (await client.get("/")).status_code == 200

            resp = await client.post(
                "/api/screen",
                json={
                    "strategy": "ic",
                    "symbols": "AAPL",
                    "distances": "5",
                    "wing_widths": "5",
                    "min_dte": 15,
                    "max_dte": 45,
                },
            )
            assert resp.status_code == 202
            job_id = resp.json()["job_id"]

            job = {}
            for _ in range(40):
                job = (await client.get(f"/api/jobs/{job_id}")).json()
                if job["status"] == "done":
                    break
                await asyncio.sleep(0.05)

            assert job["status"] == "done"
            assert len(job["result"]["rows"]) == 1

            saved = (await client.get("/api/results/ic")).json()
            assert len(saved["rows"]) == 1

            csv_resp = await client.get("/api/export/ic.csv")
            assert csv_resp.status_code == 200
            assert "AAPL" in csv_resp.text

    try:
        with patch("app.market_data.yf.download", return_value=_mock_history()), \
             patch("app.market_data.yf.Ticker", side_effect=FakeTicker):
            asyncio.run(_run())
    finally:
        app.state.jobs.shutdown()
        app.state.store.close()


def test_parse_sp500_html_and_dip_screen(tmp_path):
    html = """
    <table>
      <tr><th>Symbol</th><th>Security</th><th>GICS Sector</th></tr>
      <tr><td>BRK.B</td><td>Berkshire Hathaway</td><td>Financials</td></tr>
      <tr><td>AAPL</td><td>Apple Inc.</td><td>Information Technology</td></tr>
    </table>
    """
    parsed = parse_sp500_html(html)
    assert parsed[0]["symbol"] == "BRK-B"
    assert parsed[1]["symbol"] == "AAPL"

    store = ScreenerStore(tmp_path / "dip.db")
    try:
        # Initial load
        store.upsert_daily_closes(
            {
                "AAPL": (["2026-12-01", "2026-12-02", "2026-12-03"], [100.0, 98.0, 92.0]),
                "MSFT": (["2026-12-01", "2026-12-02", "2026-12-03"], [200.0, 201.0, 199.0]),
            }
        )
        # Incremental merge + deduplication
        store.upsert_daily_closes(
            {
                "AAPL": (["2026-12-03", "2026-12-04"], [92.0, 90.0]),
            }
        )
        assert store.get_daily_close_dates(["AAPL"])["AAPL"] == "2026-12-04"

        universe = [
            UniverseItem("AAPL", "Apple Inc.", "S&P 500", "Information Technology"),
            UniverseItem("MSFT", "Microsoft", "S&P 500", "Information Technology"),
        ]
        # Lookback 2 trading days on AAPL: 98.0 -> 90.0 (-8.1633%)
        store.set_cached(MARKETCAP_CACHE_KEY, {"AAPL": 3450.25, "MSFT": 3100.0}, 3600)
        out = run_dip_screen(store, universe, drop_pct=5.0, lookback_days=2)
        assert out.columns == DIP_COLUMNS
        assert len(out.rows) == 1
        assert out.rows[0]["Symbol"] == "AAPL"
        assert out.rows[0]["Market Cap ($B)"] == pytest.approx(3450.25)
        assert out.rows[0]["% Change"] == pytest.approx(-8.1633)
    finally:
        store.close()


def test_market_cap_nasdaq_and_fallback(tmp_path):
    parsed = parse_nasdaq_marketcaps(
        [
            {"symbol": "AAPL", "marketCap": "3,450,000,000,000.00"},
            {"symbol": "BRK/B", "marketCap": "$950,000,000,000"},
            {"symbol": "BAD", "marketCap": "N/A"},
        ]
    )
    assert parsed["AAPL"] == pytest.approx(3450.0)
    assert parsed["BRK-B"] == pytest.approx(950.0)
    assert "BAD" not in parsed

    store = ScreenerStore(tmp_path / "caps.db")
    try:
        fake_resp = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"data": {"rows": [{"symbol": "AAPL", "marketCap": "3450000000000.00"}]}},
        )
        fake_ticker = SimpleNamespace(fast_info={"market_cap": 200_000_000_000.0})
        with patch("app.universe.requests.get", return_value=fake_resp), \
             patch("app.universe.yf.Ticker", return_value=fake_ticker):
            caps = fetch_market_caps(store, ["AAPL", "NVDA", "^GSPC"])
        assert caps["AAPL"] == pytest.approx(3450.0)
        assert caps["NVDA"] == pytest.approx(200.0)
        assert caps["^GSPC"] is None
    finally:
        store.close()


def test_dip_results_backfill_and_screen_fetches_marketcaps(tmp_path):
    app = create_app(db_path=tmp_path / "dip_cap.db")
    try:
        store = app.state.store
        store.upsert_daily_closes(
            {"AAPL": (["2026-12-01", "2026-12-02", "2026-12-03"], [100.0, 98.0, 90.0])}
        )
        # Simulate legacy saved dip rows without Market Cap ($B)
        store.save_results(
            "dip",
            [{"Symbol": "AAPL", "Name": "Apple Inc.", "Type": "S&P 500", "Sector": "IT", "% Change": -10.0}],
            {"row_count": 1},
        )
        store.set_cached(MARKETCAP_CACHE_KEY, {"AAPL": 3450.25}, 3600)

        results_ep = [r for r in app.routes if getattr(r, "path", None) == "/api/results/{strategy}"][0].endpoint
        res = results_ep("dip")
        assert res["rows"][0]["Market Cap ($B)"] == pytest.approx(3450.25)

        export_ep = [r for r in app.routes if getattr(r, "path", None) == "/api/export/{strategy}.csv"][0].endpoint
        assert callable(export_ep)

        # Clear market cap cache and verify /api/screen/dip populates it
        store.clear_cache()
        fake_resp = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"data": {"rows": [{"symbol": "AAPL", "marketCap": "3450250000000"}]}},
        )
        screen_ep = [r for r in app.routes if getattr(r, "path", None) == "/api/screen/dip"][0].endpoint
        from app.main import DipScreenRequest
        with patch("app.universe.requests.get", return_value=fake_resp), \
             patch("app.universe.yf.Ticker", return_value=SimpleNamespace(fast_info={})):
            out = screen_ep(DipScreenRequest(drop_pct=5.0, lookback_days=2, scope="sp500"))
        assert any(r["Symbol"] == "AAPL" and r["Market Cap ($B)"] == pytest.approx(3450.25) for r in out["rows"])
    finally:
        app.state.jobs.shutdown()
        app.state.store.close()
