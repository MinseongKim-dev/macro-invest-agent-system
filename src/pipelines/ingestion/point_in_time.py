"""Point-in-time (vintage) macro observations from FRED / ALFRED.

FRED revises many series after first publication (GDP, payrolls, retail
sales, seasonally adjusted CPI). A backtest that reads today's revised values
sees numbers nobody had at the time, which inflates its results. ALFRED keeps
every published version. This module stores each version as its own row in
``macro_observations`` (see ``supabase/migrations/``) with the date it was
first published (``realtime_start``), so any past day can be replayed with
only the data known on that day.

Usage:
    python -m src.pipelines.ingestion.point_in_time --mode daily
    python -m src.pipelines.ingestion.point_in_time --mode backfill

``daily`` re-reads the last two years of observations (recent values are the
ones that get revised); ``backfill`` reads each series' whole history once.
Both upsert, so re-running is safe.

Environment:
    FRED_API_KEY      FRED API key (ALFRED uses the same API and key)
    SUPABASE_DB_URL   PostgreSQL connection string

Exit code is 1 when any series failed, so a scheduled run shows as failed.
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg

from src.agent.adapters.sources.fred.series_map import FRED_SERIES_MAP
from src.core.logging.logger import get_logger
from src.domain.macro.enums import MacroIndicatorType
from src.pipelines.ingestion.multi_source_ingest import FRED_INDICATORS

_log = get_logger(__name__)

FRED_OBSERVATIONS_URL = "https://api.stlouisfed.org/fred/series/observations"
SOURCE = "fred"
# The widest real-time period FRED accepts: every published version.
ALL_REALTIME_START = "1776-07-04"
ALL_REALTIME_END = "9999-12-31"
PAGE_SIZE = 100_000  # FRED's maximum ``limit``
DAILY_LOOKBACK_DAYS = 730

JsonFetcher = Callable[[str, dict[str, str]], dict[str, Any]]


@dataclass(frozen=True)
class VintageObservation:
    """One published value of one reference period."""

    series_id: str
    indicator_type: str
    observation_date: date
    realtime_start: date
    value: float


@dataclass(frozen=True)
class SeriesCoverage:
    """How far back the stored publication history of a series goes."""

    series_id: str
    first_published: date
    last_published: date
    vintage_count: int
    row_count: int


def tracked_series() -> list[tuple[str, str]]:
    """(indicator_type, FRED series id) for every indicator the daily ingest reads from FRED."""
    return [
        (indicator, FRED_SERIES_MAP[MacroIndicatorType(indicator)]) for indicator in FRED_INDICATORS
    ]


def parse_observations(
    payload: dict[str, Any], series_id: str, indicator_type: str
) -> list[VintageObservation]:
    """Turn a FRED ``series/observations`` JSON page into rows.

    FRED marks a missing value as ``"."``; those rows are skipped.
    """
    rows: list[VintageObservation] = []
    for obs in payload.get("observations", []):
        try:
            value = float(str(obs.get("value", "")).strip())
        except ValueError:
            continue
        rows.append(
            VintageObservation(
                series_id=series_id,
                indicator_type=indicator_type,
                observation_date=date.fromisoformat(obs["date"]),
                realtime_start=date.fromisoformat(obs["realtime_start"]),
                value=value,
            )
        )
    return rows


def _http_get_json(url: str, params: dict[str, str]) -> dict[str, Any]:
    """GET ``url`` with ``params`` and decode JSON. The URL holds the API key: never log it."""
    request_url = f"{url}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(request_url, timeout=60) as resp:
        body: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
    return body


def fetch_vintages(
    api_key: str,
    series_id: str,
    indicator_type: str,
    observation_start: date | None = None,
    fetch: JsonFetcher = _http_get_json,
) -> list[VintageObservation]:
    """Fetch every published version of ``series_id``'s observations.

    ``output_type=1`` with the widest real-time period returns one row per
    value per real-time period, which is exactly the revision history.
    """
    rows: list[VintageObservation] = []
    offset = 0
    while True:
        params = {
            "series_id": series_id,
            "api_key": api_key,
            "file_type": "json",
            "realtime_start": ALL_REALTIME_START,
            "realtime_end": ALL_REALTIME_END,
            "output_type": "1",
            "limit": str(PAGE_SIZE),
            "offset": str(offset),
        }
        if observation_start is not None:
            params["observation_start"] = observation_start.isoformat()
        payload = fetch(FRED_OBSERVATIONS_URL, params)
        page = payload.get("observations", [])
        rows.extend(parse_observations(payload, series_id, indicator_type))
        offset += len(page)
        total = int(payload.get("count", offset))
        if not page or offset >= total:
            return rows


def save_observations(conn: psycopg.Connection[Any], rows: Sequence[VintageObservation]) -> int:
    """Upsert rows into ``macro_observations`` in one transaction; returns rows sent.

    Rows go through COPY into a temporary table, then one INSERT ... ON CONFLICT,
    which stays fast for the tens of thousands of rows a backfill produces.
    """
    if not rows:
        return 0
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            "CREATE TEMP TABLE _incoming_observations "
            "(series_id TEXT, indicator_type TEXT, observation_date DATE, "
            "realtime_start DATE, value DOUBLE PRECISION) ON COMMIT DROP"
        )
        with cur.copy(
            "COPY _incoming_observations "
            "(series_id, indicator_type, observation_date, realtime_start, value) FROM STDIN"
        ) as copy:
            for r in rows:
                copy.write_row(
                    (r.series_id, r.indicator_type, r.observation_date, r.realtime_start, r.value)
                )
        cur.execute(
            """
            INSERT INTO macro_observations
                (series_id, source, observation_date, realtime_start, value, indicator_type)
            SELECT DISTINCT ON (series_id, observation_date, realtime_start)
                   series_id, %s, observation_date, realtime_start, value, indicator_type
            FROM _incoming_observations
            ORDER BY series_id, observation_date, realtime_start
            ON CONFLICT (series_id, source, observation_date, realtime_start) DO UPDATE
                SET value = EXCLUDED.value
                WHERE macro_observations.value IS DISTINCT FROM EXCLUDED.value
            """,
            (SOURCE,),
        )
    return len(rows)


def observations_as_of(
    conn: psycopg.Connection[Any], series_id: str, as_of: date
) -> list[tuple[date, float, date]]:
    """(observation_date, value, realtime_start) of ``series_id`` as known on ``as_of``."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT observation_date, value, realtime_start FROM macro_observations_as_of(%s, %s)",
            (series_id, as_of),
        )
        return [(r[0], float(r[1]), r[2]) for r in cur.fetchall()]


def load_coverage(conn: psycopg.Connection[Any], series_ids: Sequence[str]) -> list[SeriesCoverage]:
    """Publication history stored per series, in the order given."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT series_id, min(realtime_start), max(realtime_start),
                   count(DISTINCT realtime_start), count(*)
            FROM macro_observations
            WHERE source = %s AND series_id = ANY(%s)
            GROUP BY series_id
            """,
            (SOURCE, list(series_ids)),
        )
        found = {r[0]: SeriesCoverage(r[0], r[1], r[2], r[3], r[4]) for r in cur.fetchall()}
    return [found[s] for s in series_ids if s in found]


def coverage_markdown(coverage: Sequence[SeriesCoverage], failed: Sequence[str]) -> str:
    """Markdown table for the Actions step summary."""
    lines = [
        "| Series | First published value stored | Latest publication | Publications | Rows |",
        "| --- | --- | --- | --- | --- |",
    ]
    lines += [
        f"| {c.series_id} | {c.first_published} | {c.last_published} "
        f"| {c.vintage_count} | {c.row_count} |"
        for c in coverage
    ]
    if failed:
        lines += ["", f"Failed: {', '.join(failed)}"]
    return "\n".join(lines) + "\n"


def run(
    api_key: str,
    conn: psycopg.Connection[Any],
    mode: str,
    today: date,
    fetch: JsonFetcher = _http_get_json,
) -> tuple[list[SeriesCoverage], list[str]]:
    """Fetch and store every tracked series; returns coverage and failed series ids."""
    observation_start = None if mode == "backfill" else today - timedelta(days=DAILY_LOOKBACK_DAYS)
    failed: list[str] = []
    series = tracked_series()
    for indicator, series_id in series:
        try:
            rows = fetch_vintages(api_key, series_id, indicator, observation_start, fetch)
            saved = save_observations(conn, rows)
            _log.info("vintages_saved", series_id=series_id, rows=saved, mode=mode)
        except Exception as exc:
            # The exception text never contains the request URL (and so never the key).
            _log.error("vintages_failed", series_id=series_id, error=type(exc).__name__)
            failed.append(series_id)
    return load_coverage(conn, [s for _, s in series]), failed


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description="Store FRED/ALFRED point-in-time observations.")
    parser.add_argument("--mode", choices=["daily", "backfill"], default="daily")
    args = parser.parse_args(argv)

    api_key = os.environ.get("FRED_API_KEY", "")
    db_url = os.environ.get("SUPABASE_DB_URL", "")
    if not api_key or not db_url:
        _log.error("point_in_time_not_configured", fred_key=bool(api_key), db_url=bool(db_url))
        return 1

    with psycopg.connect(db_url, autocommit=True, prepare_threshold=None) as conn:
        coverage, failed = run(api_key, conn, args.mode, datetime.now(UTC).date())

    summary = coverage_markdown(coverage, failed)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(f"### Point-in-time observations ({args.mode})\n\n{summary}")
    _log.info("point_in_time_done", mode=args.mode, series=len(coverage), failed=failed)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
