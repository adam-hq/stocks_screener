"""FastAPI entrypoint for Screener v4."""

from __future__ import annotations

import csv
import io
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.cache import ScreenerStore
from app.engine import CSP_COLUMNS, DIP_COLUMNS, IC_COLUMNS, run_dip_screen
from app.jobs import JobManager
from app.market_data import MarketDataService
from app.universe import MARKETCAP_CACHE_KEY, UniverseScope, fetch_market_caps, get_dip_universe

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
DEFAULT_DB_PATH = Path(os.environ.get("SCREENER_DB_PATH", str(BASE_DIR / "data" / "screener.db")))


def _parse_csv_tokens(raw: str) -> list[str]:
    return [tok.strip() for tok in raw.split(",") if tok.strip()]


def _parse_distances(raw: str) -> list[float]:
    out: list[float] = []
    for tok in _parse_csv_tokens(raw):
        val = float(tok.replace("%", "").strip())
        out.append(val / 100.0 if val > 1.0 else val)
    return out


def _parse_wing_widths(raw: str) -> list[float]:
    out: list[float] = []
    for tok in _parse_csv_tokens(raw):
        out.append(float(tok))
    return out


class ScreenRequest(BaseModel):
    strategy: Literal["ic", "csp"]
    symbols: str = Field(default="TSLA,AMZN,GOOGL,AAPL,MSFT,WMT", min_length=1)
    distances: str = Field(default="3,5,8,10,15,20", min_length=1)
    wing_widths: str = Field(default="2.5,5.0,10.0")
    min_dte: int = Field(default=15, ge=0, le=365)
    max_dte: int = Field(default=45, ge=0, le=365)
    monthly_only: bool = False


class DipRefreshRequest(BaseModel):
    scope: UniverseScope = "all"


class DipScreenRequest(BaseModel):
    drop_pct: float = Field(default=5.0, gt=0.0, le=100.0)
    lookback_days: int = Field(default=5, ge=1, le=250)
    scope: UniverseScope = "all"


def create_app(db_path: Path | str = DEFAULT_DB_PATH) -> FastAPI:
    store = ScreenerStore(db_path=db_path)
    market_data = MarketDataService(store=store)
    jobs = JobManager(store=store, market_data=market_data)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            jobs.shutdown()
            store.close()

    app = FastAPI(title="Options Screener v4", version="4.0.0", lifespan=lifespan)
    app.state.store = store
    app.state.market_data = market_data
    app.state.jobs = jobs

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        index_file = STATIC_DIR / "index.html"
        if not index_file.exists():
            raise HTTPException(status_code=404, detail="Frontend not found")
        return FileResponse(str(index_file))

    @app.get("/api/health")
    def health():
        stats = store.cache_stats()
        return {
            "status": "ok",
            "cache": {
                "entries": stats.entries,
                "active_entries": stats.active_entries,
                "db_size_bytes": stats.db_size_bytes,
            },
        }

    @app.post("/api/screen", status_code=202)
    def start_screen(req: ScreenRequest):
        symbols = _parse_csv_tokens(req.symbols)
        if not symbols:
            raise HTTPException(status_code=400, detail="At least one symbol is required.")
        try:
            distances = _parse_distances(req.distances)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid distances: {exc}") from exc
        if not distances:
            raise HTTPException(status_code=400, detail="At least one distance is required.")

        wing_widths = [2.5, 5.0]
        if req.strategy == "ic":
            try:
                wing_widths = _parse_wing_widths(req.wing_widths)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Invalid wing widths: {exc}") from exc
            if not wing_widths:
                raise HTTPException(status_code=400, detail="At least one wing width is required.")

        if req.min_dte > req.max_dte:
            raise HTTPException(status_code=400, detail="min_dte cannot exceed max_dte.")

        job_id = jobs.submit(
            strategy=req.strategy,
            symbols=symbols,
            distances=distances,
            min_dte=req.min_dte,
            max_dte=req.max_dte,
            monthly_only=req.monthly_only,
            wing_widths=wing_widths,
        )
        return {"job_id": job_id}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found")
        return job

    def _enrich_dip_marketcaps(rows: list[dict]) -> list[dict]:
        if not rows:
            return rows
        needs_cap = any(
            "Market Cap ($B)" not in r or r.get("Market Cap ($B)") is None
            for r in rows
        )
        if not needs_cap:
            return rows
        market_caps = store.get_cached(MARKETCAP_CACHE_KEY)
        if market_caps is None:
            syms = [r["Symbol"] for r in rows if r.get("Symbol")]
            market_caps = fetch_market_caps(store, syms)
        enriched = []
        for r in rows:
            if "Market Cap ($B)" not in r or (
                r.get("Market Cap ($B)") is None and market_caps.get(r.get("Symbol")) is not None
            ):
                r = {**r, "Market Cap ($B)": market_caps.get(r.get("Symbol"))}
            enriched.append(r)
        return enriched

    @app.get("/api/results/{strategy}")
    def get_results(strategy: Literal["ic", "csp", "dip"]):
        col_map = {"ic": IC_COLUMNS, "csp": CSP_COLUMNS, "dip": DIP_COLUMNS}
        columns = col_map[strategy]
        saved = store.load_results(strategy)
        stats = store.cache_stats()
        dip_summary = store.daily_close_summary() if strategy == "dip" else None
        if saved is None:
            return {
                "strategy": strategy,
                "columns": columns,
                "rows": [],
                "meta": None,
                "updated_at": None,
                "dip_summary": dip_summary,
                "cache": {
                    "active_entries": stats.active_entries,
                    "db_size_bytes": stats.db_size_bytes,
                },
            }
        rows = _enrich_dip_marketcaps(saved["rows"]) if strategy == "dip" else saved["rows"]
        return {
            **saved,
            "rows": rows,
            "columns": columns,
            "dip_summary": dip_summary,
            "cache": {
                "active_entries": stats.active_entries,
                "db_size_bytes": stats.db_size_bytes,
            },
        }

    @app.get("/api/export/{strategy}.csv")
    def export_csv(strategy: Literal["ic", "csp", "dip"]):
        col_map = {"ic": IC_COLUMNS, "csp": CSP_COLUMNS, "dip": DIP_COLUMNS}
        columns = col_map[strategy]
        saved = store.load_results(strategy)
        rows = saved["rows"] if saved else []
        if strategy == "dip":
            rows = _enrich_dip_marketcaps(rows)

        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in columns})
        buf.seek(0)

        filename = f"{strategy}_opportunities.csv"
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/api/dip/refresh", status_code=202)
    def refresh_dip_data(req: DipRefreshRequest):
        job_id = jobs.submit_dip_refresh(scope=req.scope)
        return {"job_id": job_id}

    @app.get("/api/dip/status")
    def dip_status():
        return store.daily_close_summary()

    @app.post("/api/screen/dip")
    def screen_dip(req: DipScreenRequest):
        universe = get_dip_universe(store, scope=req.scope)
        fetch_market_caps(store, [u.symbol for u in universe])
        output = run_dip_screen(
            store=store,
            universe_items=universe,
            drop_pct=req.drop_pct,
            lookback_days=req.lookback_days,
        )
        updated_at = store.save_results("dip", output.rows, output.meta)
        return {
            "strategy": "dip",
            "columns": output.columns,
            "rows": output.rows,
            "meta": output.meta,
            "updated_at": updated_at,
            "dip_summary": store.daily_close_summary(),
        }

    @app.post("/api/cache/clear")
    def clear_cache(expired_only: bool = False):
        removed = store.clear_cache(expired_only=expired_only)
        return {"removed": removed}

    return app


app = create_app()
