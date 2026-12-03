"""Atomic reservation and irreversible read consumption for sealed holdouts."""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any

from smartmoney_cub_harness.promotion_authority import (
    AUTHORITY_DB,
    _canonical,
    _create_tables,
    _digest,
    _guard_writes,
    _now,
    _require_text,
    _timestamp,
    _transaction,
    initialize_promotion_authority,
)
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION

VERDICT_BLOCKER_CODES = frozenset({
    "insufficient_evidence", "data_quality", "gate_failed", "effect_below_minimum",
    "verification_failed", "verification_interrupted",
})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS holdout_reservations (
    reservation_id TEXT PRIMARY KEY NOT NULL,
    scope TEXT NOT NULL,
    data_lineage TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL CHECK (window_end >= window_start),
    canonical_event_ids_hash TEXT NOT NULL,
    candidate_hashes_json TEXT NOT NULL,
    gate_version TEXT NOT NULL,
    baseline_ref TEXT NOT NULL,
    primary_metric TEXT NOT NULL,
    min_effect REAL NOT NULL CHECK (min_effect >= 0),
    status TEXT NOT NULL CHECK (status IN ('reserved', 'consumed')),
    verdict_json TEXT,
    isolation_mode TEXT NOT NULL CHECK (isolation_mode IN ('isolated_verifier', 'exploration_only')),
    is_forward INTEGER NOT NULL CHECK (is_forward IN (0, 1)),
    created_at TEXT NOT NULL,
    consumed_at TEXT,
    CHECK ((status = 'consumed') = (consumed_at IS NOT NULL)),
    CHECK (verdict_json IS NULL OR status = 'consumed'),
    UNIQUE (scope, data_lineage, reservation_id)
);
CREATE INDEX IF NOT EXISTS holdout_window ON holdout_reservations(scope, data_lineage, window_start, window_end);
CREATE TABLE IF NOT EXISTS holdout_event_members (
    scope TEXT NOT NULL,
    data_lineage TEXT NOT NULL,
    event_id TEXT NOT NULL,
    reservation_id TEXT NOT NULL,
    PRIMARY KEY (scope, data_lineage, event_id),
    FOREIGN KEY (scope, data_lineage, reservation_id)
        REFERENCES holdout_reservations(scope, data_lineage, reservation_id)
);
"""


def assert_isolation_or_explore(has_independent_read_isolation: bool) -> str:
    """Require explicit independent verifier isolation to issue a credential."""
    return "isolated_verifier" if has_independent_read_isolation is True else "exploration_only"


def _window_timestamp(value: str | date, *, end: bool = False) -> str:
    if isinstance(value, str) and len(value) == 10:
        value = date.fromisoformat(value)
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, time.max if end else time.min, tzinfo=timezone.utc)
    return _timestamp(value)


def _canonical_ids(values: Iterable[str], field: str) -> list[str]:
    if isinstance(values, (str, bytes, Mapping)):
        raise ValueError(f"expected_id_collection:{field}")
    ids = list(values)
    if not ids or any(not isinstance(item, str) or not item.strip() for item in ids):
        raise ValueError(f"invalid_ids:{field}")
    return sorted(set(ids))


def _lookup(db: sqlite3.Connection, reservation_id: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM holdout_reservations WHERE reservation_id = ?", (reservation_id,)
    ).fetchone()


def _required_reservation(db: sqlite3.Connection, reservation_id: str) -> sqlite3.Row:
    _require_text(reservation_id=reservation_id)
    row = _lookup(db, reservation_id)
    if row is None:
        raise ValueError("unknown_holdout_reservation")
    return row


def _passing_reservation(db: sqlite3.Connection, reservation_id: str) -> sqlite3.Row:
    # The authority may be configured before the ledger is provisioned.
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'holdout_reservations'"
    ).fetchone() is None:
        raise ValueError("unknown_holdout_reservation")
    row = _required_reservation(db, reservation_id)
    if (
        row["isolation_mode"] != "isolated_verifier" or row["status"] != "consumed"
        or row["verdict_json"] is None or json.loads(row["verdict_json"])["verdict"] != "pass"
    ):
        raise ValueError("holdout_promotion_credential_unavailable")
    return row


def _reservation_record(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(row)
    record["candidate_hashes"] = json.loads(record.pop("candidate_hashes_json"))
    verdict = record.pop("verdict_json")
    record["verdict"] = json.loads(verdict) if verdict else None
    record["is_forward"] = bool(record["is_forward"])
    return {**record, "safety": SAFETY_DECLARATION}


def _coarse_verdict(value: Mapping[str, Any] | str) -> dict[str, Any]:
    if isinstance(value, str):
        value = {"verdict": value}
    if not isinstance(value, Mapping) or value.keys() - {"verdict", "blocker_codes"}:
        raise ValueError("invalid_holdout_verdict")
    verdict = value.get("verdict")
    codes = value.get("blocker_codes", [])
    if verdict not in ("pass", "fail", "inconclusive"):
        raise ValueError("invalid_holdout_verdict")
    if not isinstance(codes, (tuple, list)) or any(
        not isinstance(code, str) or code not in VERDICT_BLOCKER_CODES for code in codes
    ) or (verdict == "pass" and codes):
        raise ValueError("invalid_holdout_blocker_codes")
    return {"verdict": verdict, "blocker_codes": sorted(set(codes)), "safety": SAFETY_DECLARATION}


class HoldoutLedger:
    """The trusted verifier owns reads and writes. Proposers receive coarse verdicts."""

    def __init__(self, root: str | Path, *, initialize: bool = True):
        if not initialize:
            self.path = Path(root) / AUTHORITY_DB
            return
        self.path = initialize_promotion_authority(root)
        with _transaction(self.path, authority_write=True) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'holdout_reservations'"
            ).fetchone() is None:
                _create_tables(db, _SCHEMA)
                _guard_writes(db, "holdout_reservations", ("INSERT", "UPDATE", "DELETE"))
                _guard_writes(db, "holdout_event_members", ("INSERT", "UPDATE", "DELETE"))

    def reserve_holdout(
        self, *, reservation_id: str, scope: str, data_lineage: str, window_start: str | date,
        window_end: str | date, canonical_event_ids: Iterable[str], candidate_hashes: Iterable[str],
        gate_version: str, baseline_ref: str, primary_metric: str, min_effect: float,
        has_independent_read_isolation: bool = False,
    ) -> dict[str, Any]:
        return self._reserve(
            reservation_id=reservation_id, scope=scope, data_lineage=data_lineage, window_start=window_start,
            window_end=window_end, canonical_event_ids=canonical_event_ids, candidate_hashes=candidate_hashes,
            gate_version=gate_version, baseline_ref=baseline_ref, primary_metric=primary_metric,
            min_effect=min_effect, has_independent_read_isolation=has_independent_read_isolation, is_forward=False,
        )

    def lock_forward_window(
        self, *, reservation_id: str, scope: str, data_lineage: str, window_start: str | date,
        window_end: str | date, canonical_event_ids: Iterable[str], candidate_hashes: Iterable[str],
        gate_version: str, baseline_ref: str, primary_metric: str, min_effect: float,
        has_independent_read_isolation: bool = False,
    ) -> dict[str, Any]:
        return self._reserve(
            reservation_id=reservation_id, scope=scope, data_lineage=data_lineage, window_start=window_start,
            window_end=window_end, canonical_event_ids=canonical_event_ids, candidate_hashes=candidate_hashes,
            gate_version=gate_version, baseline_ref=baseline_ref, primary_metric=primary_metric,
            min_effect=min_effect, has_independent_read_isolation=has_independent_read_isolation, is_forward=True,
        )

    def _reserve(
        self, *, reservation_id: str, scope: str, data_lineage: str, window_start: str | date,
        window_end: str | date, canonical_event_ids: Iterable[str], candidate_hashes: Iterable[str],
        gate_version: str, baseline_ref: str, primary_metric: str, min_effect: float,
        has_independent_read_isolation: bool, is_forward: bool,
    ) -> dict[str, Any]:
        _require_text(reservation_id=reservation_id, scope=scope, data_lineage=data_lineage,
                      gate_version=gate_version, baseline_ref=baseline_ref, primary_metric=primary_metric)
        if type(min_effect) not in (int, float) or not 0 <= min_effect <= sys.float_info.max:
            raise ValueError("invalid_holdout_min_effect")
        start, end = _window_timestamp(window_start), _window_timestamp(window_end, end=True)
        if end < start:
            raise ValueError("invalid_holdout_window")
        event_ids = _canonical_ids(canonical_event_ids, "canonical_event_ids")
        binding = {
            "reservation_id": reservation_id, "scope": scope, "data_lineage": data_lineage,
            "window_start": start, "window_end": end, "canonical_event_ids_hash": _digest(event_ids),
            "candidate_hashes_json": _canonical(_canonical_ids(candidate_hashes, "candidate_hashes")),
            "gate_version": gate_version, "baseline_ref": baseline_ref, "primary_metric": primary_metric,
            "min_effect": float(min_effect), "isolation_mode": assert_isolation_or_explore(has_independent_read_isolation),
            "is_forward": is_forward,
        }
        with _transaction(self.path, authority_write=True) as db:
            row = _lookup(db, reservation_id)
            if row is not None:
                if any(row[key] != value for key, value in binding.items()):
                    raise ValueError("holdout_reservation_id_conflict")
                return _reservation_record(row)
            created_at = _timestamp(_now())
            if is_forward and start <= created_at:
                raise ValueError("forward_holdout_window_already_started")
            if db.execute(
                """SELECT 1 FROM holdout_reservations WHERE scope = ? AND data_lineage = ?
                   AND window_start <= ? AND window_end >= ? LIMIT 1""",
                (scope, data_lineage, end, start),
            ).fetchone() is not None:
                raise ValueError("holdout_window_overlap")
            db.execute(
                """INSERT INTO holdout_reservations(
                       reservation_id, scope, data_lineage, window_start, window_end, canonical_event_ids_hash,
                       candidate_hashes_json, gate_version, baseline_ref, primary_metric, min_effect,
                       isolation_mode, is_forward, status, created_at)
                   VALUES (:reservation_id, :scope, :data_lineage, :window_start, :window_end, :canonical_event_ids_hash,
                       :candidate_hashes_json, :gate_version, :baseline_ref, :primary_metric, :min_effect,
                       :isolation_mode, :is_forward, 'reserved', :created_at)""",
                {**binding, "created_at": created_at},
            )
            # The unique membership key detects any intersection during insertion.
            # Raising here rolls back the reservation and all of its new members.
            inserted = db.executemany(
                """INSERT INTO holdout_event_members VALUES (?, ?, ?, ?)
                   ON CONFLICT(scope, data_lineage, event_id) DO NOTHING""",
                ((scope, data_lineage, event_id, reservation_id) for event_id in event_ids),
            )
            if inserted.rowcount != len(event_ids):
                raise ValueError("holdout_event_overlap")
            return _reservation_record(_required_reservation(db, reservation_id))

    def get_reservation(self, reservation_id: str) -> dict[str, Any]:
        with _transaction(self.path, read_only=True) as db:
            return _reservation_record(_required_reservation(db, reservation_id))

    def mark_reading_started(self, reservation_id: str) -> dict[str, Any]:
        """Commit the only read attempt before the verifier opens holdout data."""
        with _transaction(self.path, authority_write=True) as db:
            row = _required_reservation(db, reservation_id)
            if row["status"] == "consumed":
                raise ValueError("holdout_already_consumed")
            consumed_at = _timestamp(_now())
            if consumed_at <= row["window_end"]:
                raise ValueError("holdout_window_open")
            db.execute(
                "UPDATE holdout_reservations SET status = 'consumed', consumed_at = ? WHERE reservation_id = ?",
                (consumed_at, reservation_id),
            )
            return _reservation_record(_required_reservation(db, reservation_id))

    def record_verdict(self, reservation_id: str, coarse_verdict: Mapping[str, Any] | str) -> dict[str, Any]:
        """A pass attests to the complete preregistered candidate set."""
        verdict = _coarse_verdict(coarse_verdict)
        serialized = _canonical(verdict)
        with _transaction(self.path, authority_write=True) as db:
            row = _required_reservation(db, reservation_id)
            if row["status"] != "consumed":
                raise ValueError("holdout_read_not_started")
            if row["verdict_json"] is not None:
                if row["verdict_json"] != serialized:
                    raise ValueError("holdout_verdict_already_final")
                return json.loads(row["verdict_json"])
            db.execute(
                "UPDATE holdout_reservations SET verdict_json = ? WHERE reservation_id = ?",
                (serialized, reservation_id),
            )
            return verdict

    def get_verdict(self, reservation_id: str) -> dict[str, Any] | None:
        """Read the fixed coarse output without exporting reservation metadata."""
        with _transaction(self.path) as db:
            saved = _required_reservation(db, reservation_id)["verdict_json"]
            return json.loads(saved) if saved else None

    def promotion_credential(self, reservation_id: str) -> dict[str, Any]:
        """Provide an authority reference for a consumed, isolated passing holdout."""
        with _transaction(self.path) as db:
            _passing_reservation(db, reservation_id)
            return {"reservation_id": reservation_id, "safety": SAFETY_DECLARATION}
