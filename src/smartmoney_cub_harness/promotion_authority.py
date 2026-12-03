"""Phase 1 SQLite authority schema and fail-closed promotion boundary."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from smartmoney_cub_harness.schemas import SAFETY_DECLARATION

WRITE_DISABLED = "authority_write_not_enabled_in_phase1"
_REQUIRED_COUNTS = {
    "sample_count", "future_leakage_count", "failure_count",
    "false_alert_denominator", "missed_opportunity_denominator", "risk_contract_denominator",
}
_REQUIRED_RATES = {"false_alert_rate", "missed_opportunity_rate", "risk_contract_violation_rate"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates (
    candidate_hash TEXT PRIMARY KEY NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evaluations (
    evaluation_hash TEXT PRIMARY KEY NOT NULL,
    candidate_hash TEXT NOT NULL REFERENCES candidates,
    dataset_lineage TEXT NOT NULL,
    pack_digest TEXT NOT NULL,
    metrics TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY NOT NULL,
    evaluation_hash TEXT NOT NULL REFERENCES evaluations,
    actor TEXT NOT NULL,
    note TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS champions (
    scope TEXT PRIMARY KEY NOT NULL,
    candidate_hash TEXT NOT NULL REFERENCES candidates,
    version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS promotion_events (
    operation_id TEXT PRIMARY KEY NOT NULL,
    approval_id TEXT NOT NULL REFERENCES approvals,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    operation_id TEXT PRIMARY KEY NOT NULL REFERENCES promotion_events,
    payload TEXT NOT NULL
);
PRAGMA user_version = 1;
"""
_IMMUTABLE_KEYS = {
    "candidates": "candidate_hash",
    "evaluations": "evaluation_hash",
    "approvals": "approval_id",
    "promotion_events": "operation_id",
    "outbox": "operation_id",
}


def validate_promotion_metrics(metrics: dict[str, Any]) -> None:
    """Validate required evidence and its denominators before any future gate."""
    if not isinstance(metrics, dict) or not (_REQUIRED_COUNTS | _REQUIRED_RATES) <= metrics.keys():
        raise ValueError("missing_promotion_metrics")
    for field, value in metrics.items():
        # Both infinities and NaN fail this comparison. Reject status strings and
        # nested objects as well, so no unavailable metrics can reach a gate.
        if type(value) not in (int, float) or not float("-inf") < value < float("inf"):
            raise ValueError(f"invalid_promotion_metric:{field}")
        if field in _REQUIRED_RATES and not 0 <= value <= 1:
            raise ValueError(f"invalid_promotion_rate:{field}")
        if field in _REQUIRED_COUNTS and (type(value) is not int or value < 0):
            raise ValueError(f"invalid_promotion_count:{field}")
        if (field == "sample_count" or field.endswith("_denominator")) and value <= 0:
            raise ValueError(f"zero_promotion_denominator:{field}")


def initialize_promotion_authority(root: str | Path) -> Path:
    path = Path(root) / "state" / "promotion_authority.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        if connection.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
            raise ValueError("unsupported_promotion_authority_schema")
        # Store the guard alongside the schema, including for raw SQL callers.
        guards = [
            (table, op, "immutable_promotion_record")
            for table in _IMMUTABLE_KEYS for op in ("UPDATE", "DELETE")
        ] + [("champions", op, WRITE_DISABLED) for op in ("INSERT", "UPDATE", "DELETE")]
        triggers = "".join(
            f"CREATE TRIGGER IF NOT EXISTS {table}_{op.lower()}_guard "
            f"BEFORE {op} ON {table} BEGIN SELECT RAISE(ABORT, '{reason}'); END;\n"
            for table, op, reason in guards
        )
        # SQLite REPLACE may skip delete triggers when recursive triggers are
        # disabled. Guard duplicate inserts before conflict resolution too.
        immutable_inserts = "".join(
            f"CREATE TRIGGER IF NOT EXISTS {table}_replace_guard BEFORE INSERT ON {table} "
            f"WHEN EXISTS (SELECT 1 FROM {table} WHERE {key} = NEW.{key}) "
            "BEGIN SELECT RAISE(ABORT, 'immutable_promotion_record'); END;\n"
            for table, key in _IMMUTABLE_KEYS.items()
        )
        connection.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + triggers + immutable_inserts + "COMMIT;")
    return path


def request_promotion(root: str | Path) -> dict[str, Any]:
    initialize_promotion_authority(root)
    return {"status": "blocked", "reason": WRITE_DISABLED, "safety": SAFETY_DECLARATION}
