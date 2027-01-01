"""Unit tests for SupabaseFeatureStore with a fake psycopg connection.

A real-database round trip lives in tests/integration/test_supabase_feature_store_pg.py.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

import pytest

from src.agent.adapters.repositories import supabase_feature_store as module
from src.agent.adapters.repositories.supabase_feature_store import SupabaseFeatureStore
from src.domain.macro.enums import MacroIndicatorType, MacroSourceType
from src.domain.macro.models import MacroFeature
from src.pipelines.ingestion.models import FeatureSnapshot


class _FakeCursor:
    def __init__(self, conn: _FakeConnection) -> None:
        self._conn = conn

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...]) -> None:
        self._conn.executed.append((sql, params))

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._conn.rows


class _FakeConnection:
    def __init__(self) -> None:
        self.closed = False
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.rows: list[tuple[Any, ...]] = []
        self.connect_kwargs: dict[str, object] = {}

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_conn(monkeypatch: pytest.MonkeyPatch) -> _FakeConnection:
    conn = _FakeConnection()

    def _connect(url: str, **kwargs: object) -> _FakeConnection:
        conn.connect_kwargs = kwargs
        return conn

    monkeypatch.setattr(module.psycopg, "connect", _connect)
    return conn


def _snapshot() -> FeatureSnapshot:
    return FeatureSnapshot(
        snapshot_id="snap-1",
        country="US",
        source_id="multi_source",
        ingested_at=datetime(2027, 1, 2, 6, 0, tzinfo=UTC),
        features=[
            MacroFeature(
                indicator_type=MacroIndicatorType.INFLATION,
                source=MacroSourceType.FRED,
                value=3.1,
                timestamp=datetime(2026, 12, 1, tzinfo=UTC),
                country="US",
                metadata={"series_id": "CPIAUCSL"},
            )
        ],
    )


def test_requires_db_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUPABASE_DB_URL", raising=False)
    with pytest.raises(RuntimeError, match="SUPABASE_DB_URL"):
        SupabaseFeatureStore()


async def test_save_snapshot_writes_one_row(fake_conn: _FakeConnection) -> None:
    store = SupabaseFeatureStore("postgresql://example")

    await store.save_snapshot(_snapshot())

    assert len(fake_conn.executed) == 1
    sql, params = fake_conn.executed[0]
    assert "INSERT INTO feature_snapshots" in sql
    assert params[:2] == ("snap-1", "US")
    assert params[4] == 1
    stored = json.loads(params[5])
    assert stored[0]["indicator_type"] == "inflation"
    assert stored[0]["metadata"] == {"series_id": "CPIAUCSL"}


async def test_connection_disables_prepared_statements(fake_conn: _FakeConnection) -> None:
    store = SupabaseFeatureStore("postgresql://example")

    await store.save_snapshot(_snapshot())

    assert fake_conn.connect_kwargs == {"autocommit": True, "prepare_threshold": None}


async def test_save_rejects_other_types(fake_conn: _FakeConnection) -> None:
    store = SupabaseFeatureStore("postgresql://example")
    with pytest.raises(TypeError):
        await store.save_snapshot({"not": "a snapshot"})


async def test_rows_round_trip_to_snapshots(fake_conn: _FakeConnection) -> None:
    snapshot = _snapshot()
    features_json = SupabaseFeatureStore._features_to_json(snapshot.features)
    fake_conn.rows = [
        ("snap-1", "US", "multi_source", snapshot.ingested_at, 1, features_json),
    ]
    store = SupabaseFeatureStore("postgresql://example")

    latest = await store.get_latest_snapshot("US")

    assert latest is not None
    assert latest.snapshot_id == "snap-1"
    assert latest.features[0].value == 3.1
    assert latest.features[0].metadata == {"series_id": "CPIAUCSL"}


async def test_no_rows_means_no_latest(fake_conn: _FakeConnection) -> None:
    store = SupabaseFeatureStore("postgresql://example")
    assert await store.get_latest_snapshot("US") is None


def test_close_closes_connection(fake_conn: _FakeConnection) -> None:
    store = SupabaseFeatureStore("postgresql://example")
    store._get_connection()
    store.close()
    assert fake_conn.closed is True
