"""Point-in-time observations against a real PostgreSQL with the migrations applied.

Runs only when SUPABASE_TEST_DB_URL is set (the "Supabase migration" CI job).
Never point this at the production Supabase project: it writes test rows.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from datetime import date
from typing import Any

import psycopg
import pytest

from src.pipelines.ingestion import point_in_time as pit

DB_URL = os.environ.get("SUPABASE_TEST_DB_URL", "")

pytestmark = pytest.mark.skipif(not DB_URL, reason="SUPABASE_TEST_DB_URL not set")


@pytest.fixture
def conn() -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(DB_URL, autocommit=True) as c:
        yield c


@pytest.fixture
def series_id(conn: psycopg.Connection[Any]) -> Iterator[str]:
    sid = f"TEST{uuid.uuid4().hex[:8].upper()}"
    yield sid
    conn.execute("DELETE FROM macro_observations WHERE series_id = %s", (sid,))


def _row(sid: str, period: str, published: str, value: float) -> pit.VintageObservation:
    return pit.VintageObservation(
        sid, "unemployment", date.fromisoformat(period), date.fromisoformat(published), value
    )


def _unemployment_history(sid: str) -> list[pit.VintageObservation]:
    return [
        _row(sid, "2020-02-01", "2020-03-06", 3.5),
        _row(sid, "2020-03-01", "2020-04-03", 4.4),
        _row(sid, "2020-04-01", "2020-05-08", 14.7),
        _row(sid, "2020-04-01", "2021-01-08", 14.8),  # revised later
    ]


def test_as_of_returns_only_what_was_published(
    conn: psycopg.Connection[Any], series_id: str
) -> None:
    pit.save_observations(conn, _unemployment_history(series_id))

    march_15 = pit.observations_as_of(conn, series_id, date(2020, 3, 15))
    mid_2020 = pit.observations_as_of(conn, series_id, date(2020, 6, 1))
    today = pit.observations_as_of(conn, series_id, date(2027, 1, 4))

    assert march_15 == [(date(2020, 2, 1), 3.5, date(2020, 3, 6))]
    assert mid_2020[-1] == (date(2020, 4, 1), 14.7, date(2020, 5, 8))
    assert today[-1] == (date(2020, 4, 1), 14.8, date(2021, 1, 8))


def test_saving_twice_does_not_duplicate(conn: psycopg.Connection[Any], series_id: str) -> None:
    rows = _unemployment_history(series_id)
    pit.save_observations(conn, rows)
    pit.save_observations(conn, rows + rows[:1])  # duplicate inside one batch too

    count = conn.execute(
        "SELECT count(*) FROM macro_observations WHERE series_id = %s", (series_id,)
    ).fetchone()
    assert count == (4,)


def test_coverage_reports_first_and_last_publication(
    conn: psycopg.Connection[Any], series_id: str
) -> None:
    pit.save_observations(conn, _unemployment_history(series_id))

    (cov,) = pit.load_coverage(conn, [series_id])

    assert cov.first_published == date(2020, 3, 6)
    assert cov.last_published == date(2021, 1, 8)
    assert cov.vintage_count == 4
    assert cov.row_count == 4


def test_table_and_function_are_locked_down(conn: psycopg.Connection[Any]) -> None:
    rls = conn.execute(
        "SELECT relrowsecurity FROM pg_class WHERE relname = 'macro_observations'"
    ).fetchone()
    public_exec = conn.execute(
        "SELECT has_function_privilege('public', "
        "'macro_observations_as_of(text, date, text)', 'EXECUTE')"
    ).fetchone()
    assert rls == (True,)
    assert public_exec == (False,)
