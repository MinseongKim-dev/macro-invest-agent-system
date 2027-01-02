"""Unit tests for point-in-time (vintage) FRED observations.

The database round trip (COPY, upsert, as-of query) is covered in
tests/integration/test_point_in_time_pg.py.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

import pytest

from src.pipelines.ingestion import point_in_time as pit


def _obs(d: str, rt: str, value: str) -> dict[str, str]:
    return {"date": d, "realtime_start": rt, "realtime_end": "9999-12-31", "value": value}


def test_parse_keeps_each_published_version_and_skips_missing() -> None:
    payload = {
        "observations": [
            _obs("2020-04-01", "2020-05-08", "14.7"),
            _obs("2020-04-01", "2021-01-08", "14.8"),
            _obs("2020-05-01", "2020-06-05", "."),
        ]
    }

    rows = pit.parse_observations(payload, "UNRATE", "unemployment")

    assert [(r.realtime_start, r.value) for r in rows] == [
        (date(2020, 5, 8), 14.7),
        (date(2021, 1, 8), 14.8),
    ]
    assert rows[0].observation_date == date(2020, 4, 1)


def test_fetch_asks_for_full_revision_history_and_pages() -> None:
    calls: list[dict[str, str]] = []
    pages = [
        {"count": 3, "observations": [_obs("2020-01-01", "2020-02-07", "3.6")] * 2},
        {"count": 3, "observations": [_obs("2020-02-01", "2020-03-06", "3.5")]},
    ]

    def fake_fetch(url: str, params: dict[str, str]) -> dict[str, Any]:
        calls.append(params)
        return pages[len(calls) - 1]

    rows = pit.fetch_vintages("k", "UNRATE", "unemployment", date(2019, 1, 1), fake_fetch)

    assert len(rows) == 3
    assert [c["offset"] for c in calls] == ["0", "2"]
    first = calls[0]
    assert first["realtime_start"] == pit.ALL_REALTIME_START
    assert first["realtime_end"] == pit.ALL_REALTIME_END
    assert first["output_type"] == "1"
    assert first["observation_start"] == "2019-01-01"


def test_fetch_backfill_has_no_observation_start() -> None:
    seen: list[dict[str, str]] = []

    def fake_fetch(url: str, params: dict[str, str]) -> dict[str, Any]:
        seen.append(params)
        return {"count": 0, "observations": []}

    assert pit.fetch_vintages("k", "GDPC1", "gdp", None, fake_fetch) == []
    assert "observation_start" not in seen[0]


def test_tracked_series_include_gdp_from_fred() -> None:
    series = dict(pit.tracked_series())
    assert series["gdp"] == "GDPC1"
    assert series["unemployment"] == "UNRATE"


def test_coverage_markdown_lists_series_and_failures() -> None:
    coverage = [pit.SeriesCoverage("UNRATE", date(1960, 1, 1), date(2027, 1, 2), 800, 50000)]
    text = pit.coverage_markdown(coverage, ["GDPC1"])
    assert "| UNRATE | 1960-01-01 | 2027-01-02 | 800 | 50000 |" in text
    assert "Failed: GDPC1" in text


def test_run_keeps_going_when_one_series_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    saved: list[str] = []

    def fake_fetch_vintages(
        api_key: str, series_id: str, indicator: str, start: date | None, fetch: object
    ) -> list[pit.VintageObservation]:
        if series_id == "RSAFS":
            raise OSError("timeout")
        return [
            pit.VintageObservation(series_id, indicator, date(2020, 1, 1), date(2020, 2, 1), 1.0)
        ]

    def fake_save(conn: object, rows: Sequence[pit.VintageObservation]) -> int:
        saved.extend(r.series_id for r in rows)
        return len(rows)

    monkeypatch.setattr(pit, "fetch_vintages", fake_fetch_vintages)
    monkeypatch.setattr(pit, "save_observations", fake_save)
    monkeypatch.setattr(pit, "load_coverage", lambda conn, ids: [])

    _, failed = pit.run("k", object(), "daily", date(2027, 1, 4))  # type: ignore[arg-type]

    assert failed == ["RSAFS"]
    assert "UNRATE" in saved and "GDPC1" in saved


def test_main_needs_key_and_db(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://example")
    assert pit.main(["--mode", "daily"]) == 1
