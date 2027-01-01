"""Data freshness check for the Supabase ``feature_snapshots`` table.

Answers one question: did the daily ingestion write a snapshot recently enough?
It is used by ``.github/workflows/data-freshness.yml``, which opens a GitHub
issue when the data is stale and closes it once fresh data arrives.

Usage:
    python src/pipelines/ingestion/freshness_check.py

Environment:
    SUPABASE_DB_URL        PostgreSQL connection string (required)
    FRESHNESS_MAX_AGE_HOURS  Allowed age of the newest snapshot (default 26:
                           one daily run plus a 2-hour grace period)
    FRESHNESS_COUNTRY      Country code to check (default US)

Exit code: 0 when fresh, 1 when stale or when the check itself failed.
Only depends on psycopg so the workflow can run it without the full project.
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import UTC, datetime, timedelta

_log = logging.getLogger("freshness_check")

DEFAULT_MAX_AGE_HOURS = 26.0


def is_stale(latest: datetime | None, now: datetime, max_age: timedelta) -> bool:
    """Return True when there is no snapshot or the newest one is older than ``max_age``."""
    if latest is None:
        return True
    return now - latest > max_age


def describe(latest: datetime | None, now: datetime, max_age: timedelta) -> str:
    """One-line human-readable status for logs and the alert issue."""
    if latest is None:
        return "No snapshot has been ingested yet."
    age_hours = (now - latest).total_seconds() / 3600
    limit_hours = max_age.total_seconds() / 3600
    state = "STALE" if is_stale(latest, now, max_age) else "fresh"
    return (
        f"{state}: newest snapshot ingested at {latest.isoformat()} "
        f"({age_hours:.1f}h ago, limit {limit_hours:.0f}h)."
    )


def fetch_latest_ingested_at(db_url: str, country: str) -> datetime | None:
    """Read ``max(ingested_at)`` for ``country`` from ``feature_snapshots``."""
    import psycopg

    with (
        psycopg.connect(db_url, prepare_threshold=None) as conn,
        conn.cursor() as cur,
    ):
        cur.execute(
            "SELECT max(ingested_at) FROM feature_snapshots WHERE country = %s",
            (country,),
        )
        row = cur.fetchone()
    if row is None or row[0] is None:
        return None
    latest: datetime = row[0]
    return latest


def main() -> int:
    """Run the check, print the status line, return the exit code."""
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    db_url = os.environ.get("SUPABASE_DB_URL", "")
    if not db_url:
        _log.error("Check failed: SUPABASE_DB_URL is not set.")
        return 1
    max_age = timedelta(
        hours=float(os.environ.get("FRESHNESS_MAX_AGE_HOURS", DEFAULT_MAX_AGE_HOURS))
    )
    country = os.environ.get("FRESHNESS_COUNTRY", "US")

    try:
        latest = fetch_latest_ingested_at(db_url, country)
    except Exception as exc:
        _log.error("Check failed: could not query Supabase (%s).", type(exc).__name__)
        return 1

    now = datetime.now(UTC)
    _log.info(describe(latest, now, max_age))
    return 1 if is_stale(latest, now, max_age) else 0


if __name__ == "__main__":
    sys.exit(main())
