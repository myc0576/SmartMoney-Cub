"""Opt-in SQLite authority for immutable evidence and human-approved promotion."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from collections.abc import Mapping
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.task_ledger import TaskLedger

if TYPE_CHECKING:
    from smartmoney_cub_harness.shadow_promotion import ChampionChange

WRITE_DISABLED = "authority_write_not_enabled_in_phase1"
AUTHORITY_DB = Path("state/promotion_authority.sqlite3")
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


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: str | datetime) -> str:
    if isinstance(value, str):
        value = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("timezone_aware_timestamp_required")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _require_text(**fields: str) -> None:
    for name, value in fields.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"required_nonempty_text:{name}")


@contextmanager
def _transaction(
    path: Path, *, authority_write: bool = False, read_only: bool = False,
) -> Iterator[sqlite3.Connection]:
    database = path.resolve().as_uri() + "?mode=ro" if read_only else path
    with closing(sqlite3.connect(database, uri=read_only, timeout=15)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        if authority_write:
            db.create_function("promotion_authority_writer", 0, lambda: 1)
        db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
        yield db


def _create_tables(db: sqlite3.Connection, sql: str) -> None:
    for statement in sql.split(";"):
        if statement.strip():
            db.execute(statement)


def _guard_records(db: sqlite3.Connection, *, phase3: bool) -> None:
    for table, key in _IMMUTABLE_KEYS.items():
        for action in ("UPDATE", "DELETE"):
            db.execute(
                f"CREATE TRIGGER IF NOT EXISTS {table}_{action.lower()}_guard BEFORE {action} ON {table} "
                "BEGIN SELECT RAISE(ABORT, 'immutable_promotion_record'); END"
            )
        db.execute(
            f"CREATE TRIGGER IF NOT EXISTS {table}_replace_guard BEFORE INSERT ON {table} "
            f"WHEN EXISTS (SELECT 1 FROM {table} WHERE {key} = NEW.{key}) "
            "BEGIN SELECT RAISE(ABORT, 'immutable_promotion_record'); END"
        )
    if phase3:
        for table in _IMMUTABLE_KEYS:
            _guard_writes(db, table, ("INSERT",))
        _guard_writes(db, "champions", ("INSERT", "UPDATE", "DELETE"))
    else:
        for action in ("INSERT", "UPDATE", "DELETE"):
            db.execute(
                f"CREATE TRIGGER champions_{action.lower()}_guard BEFORE {action} ON champions "
                f"BEGIN SELECT RAISE(ABORT, '{WRITE_DISABLED}'); END"
            )


def _guard_writes(db: sqlite3.Connection, table: str, actions: tuple[str, ...]) -> None:
    for action in actions:
        db.execute(
            f"CREATE TRIGGER {table}_authority_{action.lower()} BEFORE {action} ON {table} "
            "WHEN promotion_authority_writer() <> 1 "
            "BEGIN SELECT RAISE(ABORT, 'authority_writer_required'); END"
        )


_PHASE3_SCHEMA = """
ALTER TABLE candidates ADD COLUMN parent_hash TEXT REFERENCES candidates;
ALTER TABLE candidates ADD COLUMN registered_at TEXT;
ALTER TABLE evaluations ADD COLUMN gate_version TEXT;
ALTER TABLE evaluations ADD COLUMN trust_policy TEXT;
ALTER TABLE evaluations ADD COLUMN incumbent_hash TEXT REFERENCES candidates;
ALTER TABLE evaluations ADD COLUMN reservation_id TEXT;
ALTER TABLE evaluations ADD COLUMN status TEXT;
ALTER TABLE approvals ADD COLUMN binding TEXT;
CREATE TABLE champions (
    scope TEXT NOT NULL,
    family TEXT NOT NULL,
    candidate_hash TEXT NOT NULL REFERENCES candidates,
    previous_candidate_hash TEXT REFERENCES candidates,
    version INTEGER NOT NULL CHECK (version > 0),
    PRIMARY KEY (scope, family)
);
CREATE TABLE promotion_events (
    operation_id TEXT PRIMARY KEY NOT NULL,
    approval_id TEXT REFERENCES approvals,
    payload TEXT NOT NULL,
    request_hash TEXT,
    scope TEXT,
    family TEXT,
    kind TEXT,
    candidate_hash TEXT REFERENCES candidates
);
CREATE INDEX promotion_history ON promotion_events(scope, family, candidate_hash, kind);
CREATE INDEX latest_candidate_evaluation ON evaluations(candidate_hash);
CREATE TABLE outbox (
    operation_id TEXT PRIMARY KEY NOT NULL REFERENCES promotion_events,
    payload TEXT NOT NULL
);
"""


def _upgrade_authority(db: sqlite3.Connection) -> None:
    # Phase 1 never granted write authority. An unexpected legacy pointer has
    # no family or trusted history from which to establish a Phase 3 champion.
    if db.execute("SELECT 1 FROM champions LIMIT 1").fetchone() is not None:
        raise ValueError("unexpected_phase1_champion")
    db.execute("DROP TABLE champions")
    db.execute("ALTER TABLE promotion_events RENAME TO legacy_promotion_events")
    db.execute("ALTER TABLE outbox RENAME TO legacy_outbox")
    _create_tables(db, _PHASE3_SCHEMA)
    db.execute(
        "INSERT INTO promotion_events(operation_id, approval_id, payload) "
        "SELECT operation_id, approval_id, payload FROM legacy_promotion_events ORDER BY rowid"
    )
    db.execute("INSERT INTO outbox SELECT * FROM legacy_outbox")
    db.execute("DROP TABLE legacy_outbox")
    db.execute("DROP TABLE legacy_promotion_events")
    _guard_records(db, phase3=True)
    db.execute("PRAGMA user_version = 2")


def initialize_promotion_authority(root: str | Path, *, enable_writes: bool = False) -> Path:
    path = Path(root) / AUTHORITY_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    with _transaction(path, authority_write=enable_writes is True) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, 2):
            raise ValueError("unsupported_promotion_authority_schema")
        if version == 0:
            _create_tables(db, _SCHEMA)
            _guard_records(db, phase3=False)
            db.execute("PRAGMA user_version = 1")
        if enable_writes is True and version < 2:
            _upgrade_authority(db)
    return path


def request_promotion(root: str | Path) -> dict[str, Any]:
    initialize_promotion_authority(root)
    return {"status": "blocked", "reason": WRITE_DISABLED, "safety": SAFETY_DECLARATION}


def _gate_blockers(metrics: dict[str, Any]) -> list[str]:
    validate_promotion_metrics(metrics)
    checks = {
        "sample_count": metrics["sample_count"] >= 20,
        "false_alert_rate": metrics["false_alert_rate"] <= 0.2,
        "missed_opportunity_rate": metrics["missed_opportunity_rate"] <= 0.25,
        "future_leakage_count": metrics["future_leakage_count"] == 0,
        "risk_contract_violation_rate": metrics["risk_contract_violation_rate"] == 0,
        "failure_count": metrics["failure_count"] == 0,
    }
    if {"paired_ci_lower", "min_effect"} & metrics.keys():
        if not {"paired_ci_lower", "min_effect"} <= metrics.keys():
            raise ValueError("incomplete_paired_gate_metrics")
        if metrics["min_effect"] < 0:
            raise ValueError("negative_min_effect")
        checks["paired_ci_lower"] = metrics["paired_ci_lower"] > metrics["min_effect"]
    return [metric for metric, passed in checks.items() if not passed]


def _known_candidate(db: sqlite3.Connection, candidate_hash: str) -> None:
    if db.execute(
        "SELECT 1 FROM candidates WHERE candidate_hash = ? AND registered_at IS NOT NULL", (candidate_hash,)
    ).fetchone() is None:
        raise ValueError("unknown_candidate")


def _evaluation_record(row: sqlite3.Row) -> dict[str, Any]:
    metrics = json.loads(row["metrics"])
    return {**dict(row), "metrics": metrics, "blocker_codes": _gate_blockers(metrics), "safety": SAFETY_DECLARATION}


def _champion(db: sqlite3.Connection, scope: str, family: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM champions WHERE scope = ? AND family = ?", (scope, family)).fetchone()


def _check_version(champion: sqlite3.Row | None, expected_version: int) -> None:
    if type(expected_version) is not int or expected_version != (champion["version"] if champion else 0):
        raise ValueError("champion_version_conflict")


def _history_has(db: sqlite3.Connection, scope: str, family: str, candidate_hash: str, kind: str) -> bool:
    return db.execute(
        "SELECT 1 FROM promotion_events WHERE scope = ? AND family = ? AND candidate_hash = ? AND kind = ? LIMIT 1",
        (scope, family, candidate_hash, kind),
    ).fetchone() is not None


def _replay(db: sqlite3.Connection, kind: str, request: dict[str, Any]) -> dict[str, Any] | None:
    _require_text(scope=request["scope"], family=request["family"], operation_id=request["operation_id"])
    row = db.execute(
        "SELECT request_hash, payload FROM promotion_events WHERE operation_id = ?", (request["operation_id"],)
    ).fetchone()
    if row is None:
        return None
    if row["request_hash"] != _digest({"kind": kind, "request": request}):
        raise ValueError("operation_id_conflict")
    return json.loads(row["payload"])


def _emit(
    db: sqlite3.Connection, kind: str, request: dict[str, Any], *, approval_id: str | None = None, **result: Any,
) -> dict[str, Any]:
    event = {**request, **result, "kind": kind, "created_at": _timestamp(_now()), "safety": SAFETY_DECLARATION}
    payload = _canonical(event)
    operation_id = request["operation_id"]
    db.execute(
        "INSERT INTO promotion_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (operation_id, approval_id, payload, _digest({"kind": kind, "request": request}),
         request["scope"], request["family"], kind, event.get("candidate_hash")),
    )
    db.execute("INSERT INTO outbox VALUES (?, ?)", (operation_id, payload))
    return event


def _set_champion(db: sqlite3.Connection, request: dict[str, Any], previous: str | None) -> dict[str, Any]:
    version = request["expected_version"] + 1
    db.execute(
        """INSERT INTO champions(scope, family, candidate_hash, previous_candidate_hash, version)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (scope, family) DO UPDATE SET candidate_hash = excluded.candidate_hash,
               previous_candidate_hash = excluded.previous_candidate_hash, version = excluded.version""",
        (request["scope"], request["family"], request["candidate_hash"], previous, version),
    )
    return {"version": version, "previous_candidate_hash": previous}


def _record_approval(
    db: sqlite3.Connection, request: dict[str, Any], evaluation_hash: str,
) -> str:
    operation_id = request["operation_id"]
    db.execute(
        """INSERT INTO approvals(approval_id, evaluation_hash, actor, note, expires_at, binding)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (operation_id, evaluation_hash, request["actor"], request["note"], request["expires_at"], _canonical(request)),
    )
    return operation_id


def _approve(db: sqlite3.Connection, request: dict[str, Any]) -> dict[str, Any]:
    scope, family = request["scope"], request["family"]
    candidate_hash, incumbent_hash = request["candidate_hash"], request["incumbent_hash"]
    signed = "shadow_approval" in request
    replay = _replay(db, "promoted", request)
    if replay is not None:
        return replay
    if request["expires_at"] <= _timestamp(_now()):
        raise ValueError("approval_expired")
    champion = _champion(db, scope, family)
    _check_version(champion, request["expected_version"])
    if incumbent_hash != (champion["candidate_hash"] if champion else None):
        raise ValueError("incumbent_hash_conflict")
    if candidate_hash == incumbent_hash:
        raise ValueError("candidate_already_champion")
    if _history_has(db, scope, family, candidate_hash, "revoked"):
        raise ValueError("candidate_revoked")
    latest = db.execute(
        """SELECT * FROM evaluations WHERE candidate_hash = ? AND status IS NOT NULL
           ORDER BY rowid DESC LIMIT 1""",
        (candidate_hash,),
    ).fetchone()
    if latest is None or any(latest[field] != request[field] for field in (
        "gate_version", "dataset_lineage", "pack_digest", "trust_policy",
    )):
        raise ValueError("latest_evaluation_binding_conflict")
    metrics = json.loads(latest["metrics"])
    if (signed or latest["incumbent_hash"] is not None or "paired_ci_lower" in metrics) and (
        latest["incumbent_hash"] != incumbent_hash
    ):
        raise ValueError("evaluation_incumbent_conflict")
    if _gate_blockers(metrics) or latest["status"] != "passed":
        raise ValueError("latest_evaluation_blocked")
    if signed and (latest["reservation_id"] is None or "paired_ci_lower" not in metrics):
        raise ValueError("signed_cutover_requires_paired_holdout")
    if latest["reservation_id"] is not None:
        PromotionAuthority._check_holdout(db, dict(latest), metrics, scope=scope)
    evaluation_hash = latest["evaluation_hash"]
    approval_id = _record_approval(db, request, evaluation_hash)
    return _emit(db, "promoted", request, approval_id=approval_id, status="active",
                 evaluation_hash=evaluation_hash, **_set_champion(db, request, incumbent_hash))


def _rollback(db: sqlite3.Connection, request: dict[str, Any]) -> dict[str, Any]:
    scope, family, candidate_hash = request["scope"], request["family"], request["candidate_hash"]
    replay = _replay(db, "rolled_back", request)
    if replay is not None:
        return replay
    champion = _champion(db, scope, family)
    _check_version(champion, request["expected_version"])
    if not _history_has(db, scope, family, candidate_hash, "promoted"):
        raise ValueError("candidate_never_promoted_in_scope")
    if _history_has(db, scope, family, candidate_hash, "revoked"):
        raise ValueError("candidate_revoked")
    previous = champion["candidate_hash"]
    if candidate_hash == previous:
        raise ValueError("candidate_already_champion")
    approval_id = None
    if "shadow_approval" in request:
        # Link the signed rollback to the evaluation used for the exact cutover.
        row = db.execute(
            """SELECT e.payload, a.evaluation_hash FROM promotion_events e
               JOIN approvals a USING (approval_id) WHERE e.scope = ? AND e.family = ?
               AND e.kind = 'promoted' AND e.candidate_hash = ? ORDER BY e.rowid DESC LIMIT 1""",
            (scope, family, previous),
        ).fetchone()
        event = json.loads(row["payload"]) if row is not None else {}
        if (event.get("version") != request["expected_version"]
                or event.get("shadow_approval", {}).get("session_id") != request["shadow_approval"]["session_id"]
                or champion["previous_candidate_hash"] != candidate_hash):
            raise ValueError("shadow_rollback_binding_conflict")
        approval_id = _record_approval(db, request, row["evaluation_hash"])
    return _emit(db, "rolled_back", request, approval_id=approval_id, status="active",
                 **_set_champion(db, request, previous))

class PromotionAuthority:
    """The Phase 3 writer. A caller must opt in before any mutation is accepted."""

    def __init__(self, root: str | Path, *, enable_writes: bool = False, initialize: bool = True):
        self.root = Path(root)
        self._enable_writes = enable_writes is True
        self.path = self.root / AUTHORITY_DB
        if initialize or self._enable_writes:
            initialize_promotion_authority(root, enable_writes=enable_writes)

    def _write(self):
        if not self._enable_writes:
            raise ValueError(WRITE_DISABLED)
        return _transaction(self.path, authority_write=True)

    def register_immutable_candidate(
        self, payload: dict[str, Any], *, parent_hash: str | None = None, candidate_hash: str | None = None,
    ) -> dict[str, Any]:
        """Address the complete declarative payload and its parent with one hash."""
        with self._write() as db:
            if not isinstance(payload, dict) or not payload:
                raise ValueError("candidate_payload_required")
            serialized = _canonical(payload)
            if json.loads(serialized) != payload:
                raise ValueError("candidate_payload_must_be_json")
            digest = _digest({"payload": payload, "parent_hash": parent_hash})
            if candidate_hash is not None and candidate_hash != digest:
                raise ValueError("candidate_hash_conflict")
            if parent_hash is not None:
                _require_text(parent_hash=parent_hash)
                _known_candidate(db, parent_hash)
            row = db.execute("SELECT * FROM candidates WHERE candidate_hash = ?", (digest,)).fetchone()
            if row is None:
                registered_at = _timestamp(_now())
                db.execute(
                    "INSERT INTO candidates(candidate_hash, payload, parent_hash, registered_at) VALUES (?, ?, ?, ?)",
                    (digest, serialized, parent_hash, registered_at),
                )
            else:
                if row["payload"] != serialized or row["parent_hash"] != parent_hash or row["registered_at"] is None:
                    raise ValueError("candidate_hash_conflict")
                registered_at = row["registered_at"]
            return {"candidate_hash": digest, "payload": json.loads(serialized), "parent_hash": parent_hash,
                    "registered_at": registered_at, "safety": SAFETY_DECLARATION}

    def record_evaluation(
        self, *, candidate_hash: str, gate_version: str, dataset_lineage: str, pack_digest: str,
        trust_policy: str, metrics: dict[str, Any], incumbent_hash: str | None = None,
        reservation_id: str | None = None,
    ) -> dict[str, Any]:
        """Keep valid failing evaluations so they supersede stale passing evidence."""
        with self._write() as db:
            _require_text(candidate_hash=candidate_hash, gate_version=gate_version, dataset_lineage=dataset_lineage,
                          pack_digest=pack_digest, trust_policy=trust_policy)
            _known_candidate(db, candidate_hash)
            if incumbent_hash is not None:
                _require_text(incumbent_hash=incumbent_hash)
                _known_candidate(db, incumbent_hash)
            blockers = _gate_blockers(metrics)
            binding = {
                "candidate_hash": candidate_hash, "gate_version": gate_version, "dataset_lineage": dataset_lineage,
                "pack_digest": pack_digest, "trust_policy": trust_policy, "incumbent_hash": incumbent_hash,
                "reservation_id": reservation_id,
            }
            if reservation_id is not None:
                self._check_holdout(db, binding, metrics)
            digest = _digest({**binding, "metrics": metrics})
            row = db.execute("SELECT * FROM evaluations WHERE evaluation_hash = ?", (digest,)).fetchone()
            if row is not None:
                return _evaluation_record(row)
            status = "blocked" if blockers else "passed"
            db.execute(
                """INSERT INTO evaluations(evaluation_hash, candidate_hash, dataset_lineage, pack_digest,
                       metrics, gate_version, trust_policy, incumbent_hash, reservation_id, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (digest, candidate_hash, dataset_lineage, pack_digest, _canonical(metrics), gate_version,
                 trust_policy, incumbent_hash, reservation_id, status),
            )
            return {**binding, "evaluation_hash": digest, "metrics": dict(metrics), "status": status,
                    "blocker_codes": blockers, "safety": SAFETY_DECLARATION}

    @staticmethod
    def _check_holdout(
        db: sqlite3.Connection, binding: dict[str, Any], metrics: dict[str, Any], *, scope: str | None = None,
    ) -> None:
        from smartmoney_cub_harness.holdout_ledger import _passing_reservation

        reservation = _passing_reservation(db, binding["reservation_id"])
        if (
            (scope is not None and reservation["scope"] != scope)
            or reservation["data_lineage"] != binding["dataset_lineage"]
            or reservation["gate_version"] != binding["gate_version"]
            or binding["candidate_hash"] not in json.loads(reservation["candidate_hashes_json"])
            or (binding["incumbent_hash"] is not None and reservation["baseline_ref"] != binding["incumbent_hash"])
            or reservation["min_effect"] != metrics.get("min_effect")
        ):
            raise ValueError("holdout_binding_conflict")

    def approve_promotion(
        self, *, scope: str, family: str, candidate_hash: str, incumbent_hash: str | None, expected_version: int,
        gate_version: str, dataset_lineage: str, pack_digest: str, trust_policy: str,
        actor: str, note: str, operation_id: str, expires_at: str | datetime,
    ) -> dict[str, Any]:
        with self._write() as db:
            _require_text(candidate_hash=candidate_hash, actor=actor, note=note, gate_version=gate_version,
                          dataset_lineage=dataset_lineage, pack_digest=pack_digest, trust_policy=trust_policy)
            request = {
                "scope": scope, "family": family, "candidate_hash": candidate_hash, "incumbent_hash": incumbent_hash,
                "expected_version": expected_version, "gate_version": gate_version, "dataset_lineage": dataset_lineage,
                "pack_digest": pack_digest, "trust_policy": trust_policy, "actor": actor, "note": note,
                "operation_id": operation_id, "expires_at": _timestamp(expires_at),
            }
            return _approve(db, request)

    def rollback_champion(
        self, *, scope: str, family: str, candidate_hash: str, expected_version: int,
        actor: str, note: str, operation_id: str,
    ) -> dict[str, Any]:
        request = {"scope": scope, "family": family, "candidate_hash": candidate_hash,
                   "expected_version": expected_version, "actor": actor, "note": note, "operation_id": operation_id}
        with self._write() as db:
            _require_text(candidate_hash=candidate_hash, actor=actor, note=note)
            return _rollback(db, request)

    def write_shadow_champion(
        self, connection: sqlite3.Connection, change: ChampionChange, approval: Mapping[str, object], /,
    ) -> bool:
        """Apply a verified Shadow transition using its caller-owned transaction."""
        if not self._enable_writes:
            raise ValueError(WRITE_DISABLED)
        database = next(path for _, name, path in connection.execute("PRAGMA database_list") if name == "main")
        if not connection.in_transaction or Path(database).resolve() != self.path.resolve():
            raise ValueError("shadow_authority_transaction_required")
        row_factory = connection.row_factory
        connection.row_factory = sqlite3.Row
        connection.create_function("promotion_authority_writer", 0, lambda: 1)
        try:
            champion = _champion(connection, change.scope, change.family)
            if (champion is None or champion["version"] != change.expected_version
                    or champion["candidate_hash"] != change.from_hash):
                return False
            request = {
                "scope": change.scope, "family": change.family, "candidate_hash": change.to_hash,
                "expected_version": change.expected_version, "actor": change.actor,
                "note": change.note, "operation_id": change.operation_id,
                "expires_at": _timestamp(approval["expires_at"]), "shadow_approval": dict(approval),
            }
            if approval["approval_stage"] == "rollback":
                _rollback(connection, request)
            elif approval["approval_stage"] == "cutover":
                request.update(
                    incumbent_hash=change.from_hash, gate_version=approval["gate_version"],
                    dataset_lineage=approval["dataset_lineage"], pack_digest=approval["pack_digest"],
                    trust_policy=approval["trust_policy_hash"],
                )
                _approve(connection, request)
            else:
                raise ValueError("invalid_champion_transition")
            return True
        finally:
            connection.create_function("promotion_authority_writer", 0, None)
            connection.row_factory = row_factory

    def revoke_candidate(
        self, *, scope: str, family: str, candidate_hash: str, actor: str, note: str, operation_id: str,
    ) -> dict[str, Any]:
        """Record a scoped manual revocation in the immutable history."""
        request = {"scope": scope, "family": family, "candidate_hash": candidate_hash,
                   "actor": actor, "note": note, "operation_id": operation_id}
        with self._write() as db:
            _require_text(candidate_hash=candidate_hash, actor=actor, note=note)
            replay = _replay(db, "revoked", request)
            if replay is not None:
                return replay
            _known_candidate(db, candidate_hash)
            return _emit(db, "revoked", request)

    def trigger_circuit_breaker(
        self, *, scope: str, family: str, operation_id: str, status: str = "review_required",
        actor: str = "circuit_breaker", note: str,
    ) -> dict[str, Any]:
        request = {"scope": scope, "family": family, "operation_id": operation_id,
                   "status": status, "actor": actor, "note": note}
        with self._write() as db:
            _require_text(actor=actor, note=note)
            if status not in ("paused", "review_required"):
                raise ValueError("invalid_circuit_breaker_status")
            replay = _replay(db, "circuit_breaker", request)
            if replay is not None:
                return replay
            champion = _champion(db, scope, family)
            return _emit(db, "circuit_breaker", request, candidate_hash=champion["candidate_hash"] if champion else None,
                         version=champion["version"] if champion else 0)

    def get_champion(self, *, scope: str, family: str) -> dict[str, Any]:
        """Read the pointer and the latest operational status in one snapshot."""
        _require_text(scope=scope, family=family)
        unassigned = {"scope": scope, "family": family, "candidate_hash": None,
                      "previous_candidate_hash": None, "version": 0,
                      "status": "unassigned", "safety": SAFETY_DECLARATION}
        if not self.path.exists():
            return unassigned
        with _transaction(self.path, read_only=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version in (0, 1):
                return unassigned
            if version != 2:
                raise ValueError("unsupported_promotion_authority_schema")
            champion = _champion(db, scope, family)
            state = db.execute(
                """SELECT payload FROM promotion_events WHERE scope = ? AND family = ?
                   AND kind IN ('promoted', 'rolled_back', 'circuit_breaker') ORDER BY rowid DESC LIMIT 1""",
                (scope, family),
            ).fetchone()
            pointer = dict(champion) if champion else unassigned
            return {**pointer, "status": json.loads(state["payload"])["status"] if state else "unassigned",
                    "safety": SAFETY_DECLARATION}

    def reproject_outbox(self, *, jsonl_path: str | Path | None = None) -> dict[str, Any]:
        """Replay derived outputs from the committed log, including after partial projection."""
        with self._write() as db:
            events = []
            for row in db.execute(
                """SELECT e.payload, o.payload AS outbox_payload FROM promotion_events e
                   LEFT JOIN outbox o USING (operation_id) WHERE e.request_hash IS NOT NULL ORDER BY e.rowid"""
            ):
                if row["payload"] != row["outbox_payload"]:
                    raise ValueError("promotion_outbox_inconsistent")
                events.append(json.loads(row["outbox_payload"]))
            destination = Path(jsonl_path) if jsonl_path is not None else self.path.parent / "promotion_events.jsonl"
            ledger = TaskLedger(self.root)
            if destination.resolve() in {self.path.resolve(), ledger.path.resolve()}:
                raise ValueError("projection_path_conflicts_with_database")
            _project_tasks(ledger, events)
            _write_jsonl(destination, events)
            return {"projected_count": len(events), "safety": SAFETY_DECLARATION}


def _project_tasks(ledger: TaskLedger, events: list[dict[str, Any]]) -> None:
    # Stable task IDs make recovery safe even if the JSONL replace failed
    # after this independent SQLite transaction committed.
    with _transaction(ledger.path) as db:
        for event in events:
            task_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "smartmoney-cub:promotion:" + event["operation_id"]))
            status = "pending_review" if event["kind"] == "circuit_breaker" else "completed"
            db.execute(
                """INSERT INTO task_entries(task_id, is_step, name, execution_id, status,
                       owner_pid, created_at, checkpoint)
                   VALUES (?, 0, ?, ?, ?, ?, ?, ?) ON CONFLICT(task_id) DO NOTHING""",
                (task_id, "promotion_" + event["kind"], task_id, status, os.getpid(), event["created_at"],
                 _canonical({"stage": "promotion_outbox", "operation_id": event["operation_id"],
                             "safety": SAFETY_DECLARATION})),
            )


def _write_jsonl(destination: Path, events: list[dict[str, Any]]) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=destination.parent, prefix=".promotion-events-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
            for event in events:
                output.write(_canonical(event))
            output.flush()
            os.fsync(output.fileno())
        os.replace(tmp_name, destination)
    finally:
        Path(tmp_name).unlink(missing_ok=True)
