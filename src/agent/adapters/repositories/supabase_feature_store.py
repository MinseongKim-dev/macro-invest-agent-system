"""PostgreSQL-backed feature store repository for Supabase.

Implements FeatureStoreRepositoryContract using psycopg (v3) for PostgreSQL
access. Compatible with Supabase hosted PostgreSQL and any standard
PostgreSQL 14+ instance.

Setup:
    1. Apply ``supabase/migrations/*.sql`` to the database (creates
       ``feature_snapshots``).
    2. Set the SUPABASE_DB_URL environment variable.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import psycopg

from src.core.contracts.feature_store_repository import FeatureStoreRepositoryContract
from src.core.logging.logger import get_logger
from src.domain.macro.enums import DataFrequency, MacroIndicatorType, MacroSourceType
from src.domain.macro.models import MacroFeature
from src.pipelines.ingestion.models import FeatureSnapshot

_log = get_logger(__name__)


class SupabaseFeatureStore(FeatureStoreRepositoryContract):
    """PostgreSQL-backed feature store for Supabase.

    Args:
        db_url: PostgreSQL connection string.
            Format: postgresql://user:password@host:port/dbname
            If None, reads from SUPABASE_DB_URL environment variable.
    """

    def __init__(self, db_url: str | None = None) -> None:
        self._db_url = db_url or os.environ.get("SUPABASE_DB_URL", "")
        if not self._db_url:
            raise RuntimeError(
                "SupabaseFeatureStore requires a database URL. "
                "Set the SUPABASE_DB_URL environment variable or pass db_url directly."
            )
        self._conn: psycopg.Connection[Any] | None = None

    def _get_connection(self) -> psycopg.Connection[Any]:
        """Get or create a database connection.

        ``prepare_threshold=None`` turns off server-side prepared statements,
        which Supabase's transaction pooler (port 6543) does not support.
        """
        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(self._db_url, autocommit=True, prepare_threshold=None)
        return self._conn

    @staticmethod
    def _features_to_json(features: list[MacroFeature]) -> list[dict[str, Any]]:
        return [
            {
                "indicator_type": f.indicator_type.value,
                "source": f.source.value,
                "value": f.value,
                "timestamp": f.timestamp.isoformat(),
                "frequency": f.frequency.value,
                "country": f.country,
                "metadata": f.metadata,
            }
            for f in features
        ]

    @staticmethod
    def _json_to_features(features_json: list[dict[str, Any]]) -> list[MacroFeature]:
        features = []
        for d in features_json:
            try:
                features.append(
                    MacroFeature(
                        indicator_type=MacroIndicatorType(d["indicator_type"]),
                        source=MacroSourceType(d["source"]),
                        value=d["value"],
                        timestamp=datetime.fromisoformat(d["timestamp"]),
                        frequency=DataFrequency(d["frequency"]),
                        country=d.get("country", "US"),
                        metadata=d.get("metadata", {}),
                    )
                )
            except (KeyError, ValueError) as exc:
                _log.warning("feature_deserialize_error", error=str(exc))
                continue
        return features

    @classmethod
    def _row_to_snapshot(cls, row: Sequence[Any]) -> FeatureSnapshot:
        sid, ctry, src_id, ingested_at, _count, feat_json = row
        features = cls._json_to_features(
            feat_json if isinstance(feat_json, list) else json.loads(feat_json)
        )
        return FeatureSnapshot(
            snapshot_id=sid,
            country=ctry,
            source_id=src_id,
            ingested_at=ingested_at,
            features=features,
        )

    async def save_snapshot(self, snapshot: object) -> None:
        """Persist a FeatureSnapshot to Supabase PostgreSQL."""
        if not isinstance(snapshot, FeatureSnapshot):
            raise TypeError(f"Expected FeatureSnapshot, got {type(snapshot).__name__}")
        conn = self._get_connection()
        features_json = self._features_to_json(snapshot.features)

        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO feature_snapshots
                    (snapshot_id, country, source_id, ingested_at, features_count, features_json)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (snapshot_id) DO UPDATE SET
                    features_json = EXCLUDED.features_json,
                    features_count = EXCLUDED.features_count,
                    ingested_at = EXCLUDED.ingested_at
                """,
                (
                    snapshot.snapshot_id,
                    snapshot.country,
                    snapshot.source_id,
                    snapshot.ingested_at,
                    snapshot.features_count,
                    json.dumps(features_json),
                ),
            )
        _log.info(
            "snapshot_saved",
            snapshot_id=snapshot.snapshot_id,
            country=snapshot.country,
            features_count=snapshot.features_count,
        )

    async def get_latest_snapshot(self, country: str) -> FeatureSnapshot | None:
        """Retrieve the most recent snapshot for a country."""
        snapshots = await self.list_snapshots(country, limit=1)
        return snapshots[0] if snapshots else None

    async def list_snapshots(self, country: str, limit: int = 10) -> Sequence[FeatureSnapshot]:
        """List the most recent snapshots for a country."""
        conn = self._get_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT snapshot_id, country, source_id, ingested_at,
                       features_count, features_json
                FROM feature_snapshots
                WHERE country = %s
                ORDER BY ingested_at DESC
                LIMIT %s
                """,
                (country, limit),
            )
            rows = cur.fetchall()
        return [self._row_to_snapshot(row) for row in rows]

    def close(self) -> None:
        """Close the database connection."""
        if self._conn and not self._conn.closed:
            self._conn.close()
            _log.info("supabase_connection_closed")
