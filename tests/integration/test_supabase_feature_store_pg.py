"""Round trip against a real PostgreSQL with the Supabase migration applied.

Runs only when SUPABASE_TEST_DB_URL is set (the "Supabase migration" CI job
starts a Postgres service, applies supabase/migrations/*.sql and sets it).
Never point this at the production Supabase project: it writes test rows.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import psycopg
import pytest

from src.agent.adapters.repositories.supabase_feature_store import SupabaseFeatureStore
from src.domain.macro.enums import MacroIndicatorType, MacroSourceType
from src.domain.macro.models import MacroFeature
from src.pipelines.ingestion import freshness_check
from src.pipelines.ingestion.models import FeatureSnapshot

DB_URL = os.environ.get("SUPABASE_TEST_DB_URL", "")

pytestmark = pytest.mark.skipif(not DB_URL, reason="SUPABASE_TEST_DB_URL not set")


@pytest.fixture
def country() -> Iterator[str]:
    """A unique country code so the test only sees its own rows."""
    code = f"T{uuid.uuid4().hex[:6]}"
    yield code
    with psycopg.connect(DB_URL, autocommit=True) as conn:
        conn.execute("DELETE FROM feature_snapshots WHERE country = %s", (code,))


def _snapshot(country: str, ingested_at: datetime, value: float) -> FeatureSnapshot:
    return FeatureSnapshot(
        country=country,
        source_id="multi_source",
        ingested_at=ingested_at,
        features=[
            MacroFeature(
                indicator_type=MacroIndicatorType.UNEMPLOYMENT,
                source=MacroSourceType.FRED,
                value=value,
                timestamp=ingested_at,
                country=country,
            )
        ],
    )


async def test_save_then_read_latest(country: str) -> None:
    store = SupabaseFeatureStore(DB_URL)
    older = _snapshot(country, datetime(2027, 1, 1, 6, tzinfo=UTC), 4.0)
    newer = _snapshot(country, datetime(2027, 1, 2, 6, tzinfo=UTC), 4.1)
    try:
        await store.save_snapshot(older)
        await store.save_snapshot(newer)
        latest = await store.get_latest_snapshot(country)
        listed = await store.list_snapshots(country)
    finally:
        store.close()

    assert latest is not None
    assert latest.snapshot_id == newer.snapshot_id
    assert latest.features[0].value == 4.1
    assert [s.snapshot_id for s in listed] == [newer.snapshot_id, older.snapshot_id]
    assert freshness_check.fetch_latest_ingested_at(DB_URL, country) == newer.ingested_at


async def test_saving_same_snapshot_twice_keeps_one_row(country: str) -> None:
    store = SupabaseFeatureStore(DB_URL)
    snapshot = _snapshot(country, datetime(2027, 1, 2, 6, tzinfo=UTC), 4.1)
    try:
        await store.save_snapshot(snapshot)
        await store.save_snapshot(snapshot)
        listed = await store.list_snapshots(country)
    finally:
        store.close()

    assert len(listed) == 1


def test_row_level_security_is_on() -> None:
    with psycopg.connect(DB_URL) as conn:
        row = conn.execute(
            "SELECT relrowsecurity FROM pg_class WHERE relname = 'feature_snapshots'"
        ).fetchone()
    assert row == (True,)


def test_freshness_is_none_for_unknown_country() -> None:
    assert freshness_check.fetch_latest_ingested_at(DB_URL, "ZZ-none") is None
