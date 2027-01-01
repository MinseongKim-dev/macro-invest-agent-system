"""Unit tests for the Supabase data freshness check."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from src.pipelines.ingestion import freshness_check

NOW = datetime(2027, 1, 2, 9, 0, tzinfo=UTC)
LIMIT = timedelta(hours=26)


def test_missing_snapshot_is_stale() -> None:
    assert freshness_check.is_stale(None, NOW, LIMIT) is True


def test_recent_snapshot_is_fresh() -> None:
    assert freshness_check.is_stale(NOW - timedelta(hours=3), NOW, LIMIT) is False


def test_old_snapshot_is_stale() -> None:
    assert freshness_check.is_stale(NOW - timedelta(hours=27), NOW, LIMIT) is True


def test_describe_mentions_state_and_age() -> None:
    text = freshness_check.describe(NOW - timedelta(hours=30), NOW, LIMIT)
    assert text.startswith("STALE")
    assert "30.0h ago" in text


def test_main_fails_without_db_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUPABASE_DB_URL", raising=False)
    assert freshness_check.main() == 1


def test_main_fails_when_query_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(db_url: str, country: str) -> datetime | None:
        raise OSError("timeout")

    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://example")
    monkeypatch.setattr(freshness_check, "fetch_latest_ingested_at", _boom)
    assert freshness_check.main() == 1


@pytest.mark.parametrize(("age_hours", "expected"), [(2, 0), (48, 1)])
def test_main_exit_code_follows_age(
    monkeypatch: pytest.MonkeyPatch, age_hours: int, expected: int
) -> None:
    latest = datetime.now(UTC) - timedelta(hours=age_hours)
    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://example")
    monkeypatch.setattr(freshness_check, "fetch_latest_ingested_at", lambda url, c: latest)
    assert freshness_check.main() == expected
