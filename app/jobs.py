"""Lightweight in-process background job runner for Screener v4."""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from app.cache import ScreenerStore
from app.engine import run_screen
from app.market_data import MarketDataService
from app.universe import UniverseScope, fetch_market_caps, get_dip_universe

MAX_JOB_HISTORY = 20


@dataclass
class JobState:
    job_id: str
    strategy: str
    status: str = "queued"  # queued | running | done | error
    done_steps: int = 0
    total_steps: int = 1
    message: str = "Queued"
    created_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    updated_at: Optional[float] = None
    result: Optional[dict[str, Any]] = None
    error: Optional[str] = None


class JobManager:
    """Manages async scan jobs on a bounded worker pool."""

    def __init__(self, store: ScreenerStore, market_data: MarketDataService) -> None:
        self._store = store
        self._market_data = market_data
        self._pool = ThreadPoolExecutor(max_workers=2)
        self._lock = threading.Lock()
        self._jobs: dict[str, JobState] = {}

    def submit(
        self,
        strategy: str,
        symbols: Sequence[str],
        distances: Sequence[float],
        min_dte: int,
        max_dte: int,
        monthly_only: bool,
        wing_widths: Sequence[float] = (2.5, 5.0),
    ) -> str:
        job_id = uuid.uuid4().hex[:12]
        state = JobState(
            job_id=job_id,
            strategy=strategy,
            total_steps=max(1, len(symbols)),
        )
        with self._lock:
            self._jobs[job_id] = state
            self._prune_old_jobs()

        self._pool.submit(
            self._run_job,
            job_id,
            strategy,
            list(symbols),
            list(distances),
            min_dte,
            max_dte,
            monthly_only,
            list(wing_widths),
        )
        return job_id

    def _prune_old_jobs(self) -> None:
        if len(self._jobs) <= MAX_JOB_HISTORY:
            return
        completed = sorted(
            (j.created_at, jid)
            for jid, j in self._jobs.items()
            if j.status in ("done", "error")
        )
        for _, jid in completed[: max(0, len(self._jobs) - MAX_JOB_HISTORY)]:
            self._jobs.pop(jid, None)

    def _run_job(
        self,
        job_id: str,
        strategy: str,
        symbols: list[str],
        distances: list[float],
        min_dte: int,
        max_dte: int,
        monthly_only: bool,
        wing_widths: list[float],
    ) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.status = "running"
            job.message = "Starting scan..."

        def on_progress(done: int, total: int, msg: str) -> None:
            with self._lock:
                j = self._jobs.get(job_id)
                if j is not None:
                    j.done_steps = done
                    j.total_steps = total
                    j.message = msg

        try:
            output = run_screen(
                market_data=self._market_data,
                strategy=strategy,
                symbols=symbols,
                distances=distances,
                min_dte=min_dte,
                max_dte=max_dte,
                monthly_only=monthly_only,
                wing_widths=wing_widths,
                on_progress=on_progress,
            )
            updated_at = self._store.save_results(strategy, output.rows, output.meta)
            payload = {
                "strategy": output.strategy,
                "columns": output.columns,
                "rows": output.rows,
                "meta": output.meta,
                "updated_at": updated_at,
            }
            with self._lock:
                j = self._jobs.get(job_id)
                if j is not None:
                    j.status = "done"
                    j.done_steps = j.total_steps
                    j.message = f"Done ({len(output.rows)} rows)"
                    j.finished_at = time.time()
                    j.updated_at = updated_at
                    j.result = payload
        except Exception as exc:
            with self._lock:
                j = self._jobs.get(job_id)
                if j is not None:
                    j.status = "error"
                    j.finished_at = time.time()
                    j.error = str(exc)
                    j.message = f"Error: {exc}"

    def submit_dip_refresh(self, scope: UniverseScope = "all") -> str:
        job_id = uuid.uuid4().hex[:12]
        state = JobState(job_id=job_id, strategy="dip_refresh", total_steps=1)
        with self._lock:
            self._jobs[job_id] = state
            self._prune_old_jobs()

        self._pool.submit(self._run_dip_refresh_job, job_id, scope)
        return job_id

    def _run_dip_refresh_job(self, job_id: str, scope: UniverseScope) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.status = "running"
            job.message = "Loading S&P 500 + Major Indices universe..."

        def on_progress(done: int, total: int, msg: str) -> None:
            with self._lock:
                j = self._jobs.get(job_id)
                if j is not None:
                    j.done_steps = done
                    j.total_steps = total
                    j.message = msg

        try:
            universe = get_dip_universe(self._store, scope=scope)
            symbols = [u.symbol for u in universe]
            meta = self._market_data.refresh_daily_closes(symbols, on_progress=on_progress)
            on_progress(max(1, meta.get("batches", 1)), max(1, meta.get("batches", 1)), "Refreshing market cap data...")
            fetch_market_caps(self._store, symbols, force_refresh=True)
            summary = self._store.daily_close_summary()
            with self._lock:
                j = self._jobs.get(job_id)
                if j is not None:
                    j.status = "done"
                    j.done_steps = j.total_steps
                    j.finished_at = time.time()
                    j.message = (
                        f"Updated {meta['updated_symbols']} symbols "
                        f"(skipped {meta['skipped_symbols']})"
                    )
                    j.result = {**meta, "summary": summary}
        except Exception as exc:
            with self._lock:
                j = self._jobs.get(job_id)
                if j is not None:
                    j.status = "error"
                    j.finished_at = time.time()
                    j.error = str(exc)
                    j.message = f"Error: {exc}"

    def get(self, job_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            j = self._jobs.get(job_id)
            if j is None:
                return None
            return {
                "job_id": j.job_id,
                "strategy": j.strategy,
                "status": j.status,
                "done_steps": j.done_steps,
                "total_steps": j.total_steps,
                "message": j.message,
                "updated_at": j.updated_at,
                "result": j.result,
                "error": j.error,
            }

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False)
