"""Unit tests for multi-source ingestion saving to a feature store.

Network sources are replaced with in-memory fakes: FRED and Alpha Vantage are
skipped by clearing their API keys, and Yahoo Finance is patched.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

import src.agent.adapters.sources.yahoo as yahoo_pkg
from src.agent.adapters.repositories.in_memory_feature_store import InMemoryFeatureStore
from src.core.contracts.feature_store_repository import FeatureStoreRepositoryContract
from src.domain.macro.enums import MacroIndicatorType, MacroSourceType
from src.domain.macro.models import MacroFeature
from src.pipelines.ingestion import multi_source_ingest
from src.pipelines.ingestion.models import FeatureSnapshot


class _FakeYahoo:
    def __init__(self, features: list[MacroFeature]) -> None:
        self._features = features

    async def fetch_raw(self, country: str, indicators: list[str]) -> list[MacroFeature]:
        return self._features


class _FailingStore(FeatureStoreRepositoryContract):
    async def save_snapshot(self, snapshot: object) -> None:
        raise RuntimeError("connection refused")

    async def get_latest_snapshot(self, country: str) -> object | None:
        return None

    async def list_snapshots(self, country: str, limit: int = 10) -> Sequence[object]:
        return []


def _feature() -> MacroFeature:
    return MacroFeature(
        indicator_type=MacroIndicatorType.YIELD_10Y,
        source=MacroSourceType.YAHOO_FINANCE,
        value=4.2,
        timestamp=datetime(2027, 1, 2, tzinfo=UTC),
        country="US",
    )


@pytest.fixture
def only_yahoo(monkeypatch: pytest.MonkeyPatch) -> list[MacroFeature]:
    """Skip keyed sources and make Yahoo return the returned list."""
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    monkeypatch.delenv("ALPHA_VANTAGE_API_KEY", raising=False)
    features: list[MacroFeature] = []
    monkeypatch.setattr(yahoo_pkg, "YahooFinanceDataSource", lambda: _FakeYahoo(features))
    return features


async def test_saves_snapshot_when_store_given(only_yahoo: list[MacroFeature]) -> None:
    only_yahoo.append(_feature())
    store = InMemoryFeatureStore()

    summary = await multi_source_ingest.run_multi_source_ingest(store=store)

    saved = await store.get_latest_snapshot("US")
    assert isinstance(saved, FeatureSnapshot)
    assert saved.source_id == multi_source_ingest.SNAPSHOT_SOURCE_ID
    assert saved.features_count == 1
    assert summary["persisted"] is True
    assert summary["snapshot_id"] == saved.snapshot_id


async def test_no_store_means_not_persisted(only_yahoo: list[MacroFeature]) -> None:
    only_yahoo.append(_feature())

    summary = await multi_source_ingest.run_multi_source_ingest()

    assert summary["total_features"] == 1
    assert summary["persisted"] is False


async def test_empty_run_saves_nothing(only_yahoo: list[MacroFeature]) -> None:
    store = InMemoryFeatureStore()

    summary = await multi_source_ingest.run_multi_source_ingest(store=store)

    assert summary["total_features"] == 0
    assert summary["persisted"] is False
    assert await store.get_latest_snapshot("US") is None


async def test_store_failure_is_reported(only_yahoo: list[MacroFeature]) -> None:
    only_yahoo.append(_feature())

    summary = await multi_source_ingest.run_multi_source_ingest(store=_FailingStore())

    assert summary["persisted"] is False
    assert "connection refused" in str(summary["persist_error"])


@pytest.mark.parametrize(
    ("summary", "store_configured", "expected"),
    [
        ({"total_features": 0, "persisted": False}, False, 1),
        ({"total_features": 5, "persisted": False}, False, 0),
        ({"total_features": 5, "persisted": False}, True, 1),
        ({"total_features": 5, "persisted": True}, True, 0),
    ],
)
def test_exit_code_for(summary: dict[str, object], store_configured: bool, expected: int) -> None:
    assert multi_source_ingest.exit_code_for(summary, store_configured) == expected


def test_no_db_url_means_no_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUPABASE_DB_URL", raising=False)
    assert multi_source_ingest._store_from_env() is None
