"""Multi-source ingestion orchestrator.

Coordinates data collection from all available sources (FRED, Alpha Vantage,
Yahoo Finance) into a single unified snapshot.  Handles partial failures
gracefully: if one source fails, data from other sources is still persisted.

When ``SUPABASE_DB_URL`` is set, the snapshot is saved to the Supabase
``feature_snapshots`` table (see ``supabase/migrations/``).  That table is the
single store for ingested macro data.

Usage:
    python -m src.pipelines.ingestion.multi_source_ingest [summary.json]

Exit code is 1 when no features were collected or when saving to Supabase
failed, so a scheduled run shows up as failed instead of silently succeeding.

Or import and call programmatically:
    from src.pipelines.ingestion.multi_source_ingest import run_multi_source_ingest
    summary = await run_multi_source_ingest()
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime

from src.core.contracts.feature_store_repository import FeatureStoreRepositoryContract
from src.core.contracts.macro_data_source import MacroDataSourceContract
from src.core.logging.logger import get_logger
from src.domain.macro.enums import MacroIndicatorType
from src.domain.macro.models import MacroFeature
from src.pipelines.ingestion.models import FeatureSnapshot

_log = get_logger(__name__)

SNAPSHOT_SOURCE_ID = "multi_source"

# Indicator assignments per source.
# Each indicator is assigned to exactly one primary source to avoid conflicts.

# GDP comes from FRED (GDPC1) rather than Alpha Vantage so that its revision
# history is available through ALFRED (see point_in_time.py).
FRED_INDICATORS: list[str] = [
    MacroIndicatorType.GDP.value,
    MacroIndicatorType.INFLATION.value,
    MacroIndicatorType.UNEMPLOYMENT.value,
    MacroIndicatorType.PMI.value,
    MacroIndicatorType.RETAIL_SALES.value,
]

ALPHA_VANTAGE_INDICATORS: list[str] = [
    MacroIndicatorType.INTEREST_RATE.value,
]

YAHOO_INDICATORS: list[str] = [
    MacroIndicatorType.YIELD_10Y.value,
    MacroIndicatorType.STOCK_INDEX.value,
    MacroIndicatorType.VOLATILITY_PROXY.value,
    MacroIndicatorType.DOLLAR_STRENGTH.value,
    MacroIndicatorType.EXCHANGE_RATE.value,
    MacroIndicatorType.COMMODITY_PRICE.value,
]


async def _fetch_from_source(
    source_name: str,
    source: MacroDataSourceContract,
    country: str,
    indicators: list[str],
) -> list[MacroFeature]:
    """Fetch from a single source with error isolation."""
    try:
        _log.info(
            "source_fetch_start",
            source=source_name,
            indicator_count=len(indicators),
        )
        features = await source.fetch_raw(country, indicators)
        _log.info(
            "source_fetch_complete",
            source=source_name,
            features_returned=len(features),
            indicators_requested=len(indicators),
        )
        return features
    except Exception as exc:
        _log.error("source_fetch_failed", source=source_name, error=str(exc))
        return []


async def run_multi_source_ingest(
    country: str = "US",
    store: FeatureStoreRepositoryContract | None = None,
) -> dict[str, object]:
    """Run ingestion from all configured sources.

    Args:
        country: Country code to ingest.
        store: Where to save the resulting snapshot.  ``None`` skips saving.

    Returns a summary dict with counts and status per source, plus
    ``persisted`` (and ``snapshot_id`` when saved).
    Sources without API keys are skipped gracefully.
    """
    all_features: list[MacroFeature] = []
    source_status: dict[str, dict[str, object]] = {}

    # --- FRED ---
    fred_api_key = os.environ.get("FRED_API_KEY", "")
    if fred_api_key:
        from src.agent.adapters.sources.fred import FredMacroDataSource

        fred = FredMacroDataSource(api_key=fred_api_key)
        features = await _fetch_from_source("fred", fred, country, FRED_INDICATORS)
        all_features.extend(features)
        source_status["fred"] = {
            "requested": len(FRED_INDICATORS),
            "received": len(features),
            "status": "ok" if features else "empty",
        }
    else:
        _log.warning("fred_skipped", reason="FRED_API_KEY not set")
        source_status["fred"] = {"status": "skipped", "reason": "no_api_key"}

    # --- Alpha Vantage ---
    av_api_key = os.environ.get("ALPHA_VANTAGE_API_KEY", "")
    if av_api_key:
        from src.agent.adapters.sources.alpha_vantage import AlphaVantageDataSource

        av = AlphaVantageDataSource(api_key=av_api_key)
        features = await _fetch_from_source(
            "alpha_vantage", av, country, ALPHA_VANTAGE_INDICATORS
        )
        all_features.extend(features)
        source_status["alpha_vantage"] = {
            "requested": len(ALPHA_VANTAGE_INDICATORS),
            "received": len(features),
            "status": "ok" if features else "empty",
        }
    else:
        _log.warning("av_skipped", reason="ALPHA_VANTAGE_API_KEY not set")
        source_status["alpha_vantage"] = {"status": "skipped", "reason": "no_api_key"}

    # --- Yahoo Finance (no API key needed) ---
    from src.agent.adapters.sources.yahoo import YahooFinanceDataSource

    yahoo = YahooFinanceDataSource()
    features = await _fetch_from_source(
        "yahoo_finance", yahoo, country, YAHOO_INDICATORS
    )
    all_features.extend(features)
    source_status["yahoo_finance"] = {
        "requested": len(YAHOO_INDICATORS),
        "received": len(features),
        "status": "ok" if features else "empty",
    }

    summary = {
        "country": country,
        "timestamp": datetime.now(UTC).isoformat(),
        "total_features": len(all_features),
        "sources": source_status,
        "indicators": [f.indicator_type.value for f in all_features],
        "persisted": False,
    }

    if store is not None and all_features:
        snapshot = FeatureSnapshot(
            country=country, source_id=SNAPSHOT_SOURCE_ID, features=all_features
        )
        try:
            await store.save_snapshot(snapshot)
            summary["persisted"] = True
            summary["snapshot_id"] = snapshot.snapshot_id
        except Exception as exc:
            _log.error("snapshot_save_failed", error=str(exc))
            summary["persist_error"] = str(exc)

    _log.info(
        "multi_source_ingest_complete",
        total_features=len(all_features),
        sources_ok=sum(1 for s in source_status.values() if s.get("status") == "ok"),
        sources_skipped=sum(
            1 for s in source_status.values() if s.get("status") == "skipped"
        ),
    )

    return summary


def _store_from_env() -> FeatureStoreRepositoryContract | None:
    """Build the Supabase store when SUPABASE_DB_URL is set."""
    if not os.environ.get("SUPABASE_DB_URL"):
        _log.warning("supabase_skipped", reason="SUPABASE_DB_URL not set")
        return None
    from src.agent.adapters.repositories.supabase_feature_store import SupabaseFeatureStore

    return SupabaseFeatureStore()


def exit_code_for(summary: dict[str, object], store_configured: bool) -> int:
    """Return 1 when the run collected nothing or failed to save, else 0."""
    if summary.get("total_features") == 0:
        return 1
    if store_configured and not summary.get("persisted"):
        return 1
    return 0


def main(argv: list[str]) -> int:
    """CLI entry point: ingest, save, write the summary file, return an exit code."""
    import json

    out_path = argv[1] if len(argv) > 1 else "ingest_result.json"
    store = _store_from_env()
    result = asyncio.run(run_multi_source_ingest(store=store))
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    _log.info(
        "ingest_result_written",
        path=out_path,
        total_features=result.get("total_features", 0),
        persisted=result.get("persisted", False),
    )
    return exit_code_for(result, store_configured=store is not None)


if __name__ == "__main__":
    import sys

    sys.exit(main(sys.argv))
