"""Signed approval and silent paired observation for rule promotion."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Protocol

from smartmoney_cub_harness.evidence_signing import PackSigner, _fingerprint, canonical_bytes
from smartmoney_cub_harness.safety import SHA256_RE
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION

_DOMAIN = b"Smartmoney-Cub promotion approval v1\0"
_ROLES = {
    "verify": "verifier",
    "approve_shadow": "approver",
    "cutover": "approver",
    "rollback": "approver",
}
_HASH_FIELDS = ("candidate_hash", "incumbent_hash", "pack_digest", "trust_policy_hash")
_TEXT_FIELDS = (
    "session_id", "scope", "family", "gate_version", "dataset_lineage",
    "approval_stage", "actor", "note", "operation_id", "issued_at", "expires_at",
)
_CONTEXT_FIELDS = set(_HASH_FIELDS + _TEXT_FIELDS) | {
    "expected_version", "incumbent_version", "min_trading_days",
    "min_aligned_events", "min_net_delta", "safety",
}


def _require_text(**values: str) -> None:
    for name, value in values.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"invalid_{name}")


def _require_hash(**values: str) -> None:
    for name, value in values.items():
        if not isinstance(value, str) or not SHA256_RE.fullmatch(value):
            raise ValueError(f"invalid_{name}")


def _require_count(value: int, name: str, *, minimum: int = 0) -> None:
    if type(value) is not int or not minimum <= value < 2**63 - 1:
        raise ValueError(f"invalid_{name}")


def _require_metric(value: float, name: str) -> None:
    if type(value) not in (int, float) or not -math.inf < value < math.inf:
        raise ValueError(f"invalid_{name}")
    if type(value) is int and abs(value) > 2**53:
        raise ValueError(f"invalid_{name}")


def _instant(value: str) -> datetime:
    _require_text(timestamp=value)
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if parsed.utcoffset() is not None:
            return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        pass
    raise ValueError("invalid_timestamp")


@dataclass(frozen=True)
class TrustedKeyEntry:
    """A scoped Ed25519 SPKI pin. Rotated keys are accepted until their expiry."""

    key_id: str
    public_key_pem: str
    role: str
    status: str
    not_before: str
    not_after: str
    scope: str

    def __post_init__(self) -> None:
        _require_hash(key_id=self.key_id)
        _require_text(public_key_pem=self.public_key_pem, scope=self.scope)
        if self.role not in ("verifier", "approver"):
            raise ValueError("invalid_key_role")
        if self.status not in ("active", "rotated", "revoked"):
            raise ValueError("invalid_key_status")
        if _instant(self.not_before) >= _instant(self.not_after):
            raise ValueError("invalid_key_validity")


@dataclass(frozen=True)
class TrustPolicy:
    """Local trust configuration provisioned independently of submitted artifacts."""

    keys: tuple[TrustedKeyEntry, ...]
    safety: str = field(default=SAFETY_DECLARATION, init=False)

    def __post_init__(self) -> None:
        entries = tuple(self.keys)
        if any(type(entry) is not TrustedKeyEntry for entry in entries):
            raise ValueError("invalid_trusted_key")
        if len({entry.key_id for entry in entries}) != len(entries):
            raise ValueError("duplicate_trusted_key")
        object.__setattr__(self, "keys", tuple(sorted(entries, key=lambda entry: entry.key_id)))

    @property
    def policy_hash(self) -> str:
        return hashlib.sha256(canonical_bytes(asdict(self))).hexdigest()


def _validate_context(context: dict) -> tuple[datetime, datetime]:
    if context.keys() != _CONTEXT_FIELDS or context["safety"] != SAFETY_DECLARATION:
        raise ValueError("invalid_promotion_context")
    _require_hash(**{name: context[name] for name in _HASH_FIELDS})
    _require_text(**{name: context[name] for name in _TEXT_FIELDS})
    if context["approval_stage"] not in _ROLES:
        raise ValueError("invalid_approval_stage")
    _require_count(context["expected_version"], "expected_version")
    _require_count(context["incumbent_version"], "incumbent_version")
    ShadowWindow(context["min_trading_days"], context["min_aligned_events"], context["min_net_delta"])
    issued, expires = _instant(context["issued_at"]), _instant(context["expires_at"])
    if issued >= expires:
        raise ValueError("invalid_approval_validity")
    return issued, expires


def sign_promotion_artifact(
    context: Mapping[str, object], private_key_path: str | Path,
) -> dict:
    """Sign the complete context under a domain distinct from evidence packs."""
    context = dict(context)
    _validate_context(context)
    try:
        signer = PackSigner.load(private_key_path, "promotion")
    except ImportError:
        raise ValueError("signing_extra_required") from None
    except ValueError as error:
        if str(error) == "Ed25519 signing requires the signing extra":
            raise ValueError("signing_extra_required") from None
        raise
    envelope = {**context, "algorithm": "Ed25519", "key_id": signer.metadata["key_id"]}
    signature = signer.key.sign(_DOMAIN + canonical_bytes(envelope))
    return {**envelope, "signature": base64.b64encode(signature).decode("ascii")}


def verify_promotion_signature(
    artifact: Mapping[str, object], trust_policy: TrustPolicy, *, now: datetime | None = None,
) -> None:
    """Raise a ValueError blocker unless the signature and current trust policy agree."""
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
    except ImportError:
        raise ValueError("signing_extra_required") from None

    envelope = dict(artifact)
    if envelope.keys() != _CONTEXT_FIELDS | {"algorithm", "key_id", "signature"}:
        raise ValueError("invalid_promotion_artifact")
    signature = envelope.pop("signature")
    key_id = envelope["key_id"]
    _require_hash(key_id=key_id)
    if envelope["algorithm"] != "Ed25519":
        raise ValueError("invalid_promotion_algorithm")
    context = {name: envelope[name] for name in _CONTEXT_FIELDS}
    issued, expires = _validate_context(context)
    entry = next((key for key in trust_policy.keys if key.key_id == key_id), None)
    if entry is None:
        raise ValueError("untrusted_key")
    if entry.status == "revoked":
        raise ValueError("revoked_key")
    if entry.role != _ROLES[context["approval_stage"]]:
        raise ValueError("key_role_mismatch")
    if entry.scope != context["scope"]:
        raise ValueError("key_scope_mismatch")
    if context["trust_policy_hash"] != trust_policy.policy_hash:
        raise ValueError("trust_policy_mismatch")

    check_time = datetime.now(timezone.utc) if now is None else now
    if check_time.utcoffset() is None:
        raise ValueError("invalid_verification_time")
    not_before, not_after = _instant(entry.not_before), _instant(entry.not_after)
    if not (not_before <= issued < not_after and not_before <= check_time < not_after):
        raise ValueError("key_outside_validity")
    if not issued <= check_time < expires:
        raise ValueError("approval_outside_validity")

    try:
        public_key = load_pem_public_key(entry.public_key_pem.encode("utf-8"))
    except (ValueError, UnsupportedAlgorithm):
        raise ValueError("invalid_pinned_key") from None
    if not isinstance(public_key, Ed25519PublicKey) or _fingerprint(public_key) != key_id:
        raise ValueError("invalid_pinned_key")
    try:
        if not isinstance(signature, str) or len(signature) != 88:
            raise ValueError
        raw_signature = base64.b64decode(signature, validate=True)
        if len(raw_signature) != 64 or base64.b64encode(raw_signature).decode("ascii") != signature:
            raise ValueError
        public_key.verify(raw_signature, _DOMAIN + canonical_bytes(envelope))
    except (InvalidSignature, ValueError):
        raise ValueError("invalid_promotion_signature") from None


@dataclass(frozen=True)
class ShadowWindow:
    """Minimum distinct trading days, paired events and cumulative net delta."""

    min_trading_days: int
    min_aligned_events: int
    min_net_delta: float

    def __post_init__(self) -> None:
        _require_count(self.min_trading_days, "min_trading_days", minimum=1)
        _require_count(self.min_aligned_events, "min_aligned_events", minimum=1)
        _require_metric(self.min_net_delta, "min_net_delta")


@dataclass(frozen=True)
class ShadowSpec:
    session_id: str
    candidate_hash: str
    incumbent_hash: str
    scope: str
    family: str
    gate_version: str
    dataset_lineage: str
    pack_digest: str
    incumbent_version: int
    window: ShadowWindow
    safety: str = field(default=SAFETY_DECLARATION, init=False)

    def __post_init__(self) -> None:
        _require_text(
            session_id=self.session_id, scope=self.scope, family=self.family,
            gate_version=self.gate_version, dataset_lineage=self.dataset_lineage,
        )
        _require_hash(
            candidate_hash=self.candidate_hash, incumbent_hash=self.incumbent_hash,
            pack_digest=self.pack_digest,
        )
        if self.candidate_hash == self.incumbent_hash:
            raise ValueError("candidate_equals_incumbent")
        _require_count(self.incumbent_version, "incumbent_version")
        if type(self.window) is not ShadowWindow:
            raise ValueError("invalid_shadow_window")

    def approval_context(
        self, *, trust_policy: TrustPolicy, approval_stage: str, expected_version: int,
        actor: str, note: str, operation_id: str, issued_at: str, expires_at: str,
    ) -> dict:
        context = asdict(self)
        context.update(context.pop("window"))
        return {
            **context, "trust_policy_hash": trust_policy.policy_hash,
            "approval_stage": approval_stage, "expected_version": expected_version,
            "actor": actor, "note": note, "operation_id": operation_id,
            "issued_at": issued_at, "expires_at": expires_at,
        }


@dataclass(frozen=True)
class ShadowObservation:
    """One common opportunity evaluated by both rules, including silent results.

    The producer supplies the trading day and canonical event ID from the common
    opportunity set. Report input/alignment drift through drift_detected.
    """

    trading_day: str
    event_id: str
    candidate_action: str
    champion_action: str
    candidate_net_metric: float
    champion_net_metric: float
    hard_violation: bool
    drift_detected: bool = False
    safety: str = field(default=SAFETY_DECLARATION, init=False)

    def __post_init__(self) -> None:
        _require_text(
            trading_day=self.trading_day, event_id=self.event_id,
            candidate_action=self.candidate_action, champion_action=self.champion_action,
        )
        if date.fromisoformat(self.trading_day).isoformat() != self.trading_day:
            raise ValueError("invalid_trading_day")
        _require_metric(self.candidate_net_metric, "candidate_net_metric")
        _require_metric(self.champion_net_metric, "champion_net_metric")
        _require_metric(self.candidate_net_metric - self.champion_net_metric, "net_delta")
        if type(self.hard_violation) is not bool or type(self.drift_detected) is not bool:
            raise ValueError("invalid_shadow_violation_flag")


@dataclass(frozen=True)
class ShadowSession:
    spec: ShadowSpec
    trust_policy_hash: str
    status: str
    version: int
    trading_days: int = 0
    aligned_events: int = 0
    net_delta: float | None = 0.0
    hard_violations: int = 0
    drift_count: int = 0
    safety: str = field(default=SAFETY_DECLARATION, init=False)


@dataclass(frozen=True)
class ChampionChange:
    scope: str
    family: str
    from_hash: str
    to_hash: str
    expected_version: int
    operation_id: str
    actor: str
    note: str
    safety: str = field(default=SAFETY_DECLARATION, init=False)


class ChampionWriter(Protocol):
    """CAS the champion hash/version using the supplied transaction, then return True.

    The adapter owns the authority schema and increments champion version by one.
    Return False for a stale incumbent. All writes, including outbox entries, use
    this connection. The adapter must have no external side effects.
    """

    def __call__(
        self, connection: sqlite3.Connection, change: ChampionChange,
        approval: Mapping[str, object], /,
    ) -> bool: ...


_SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_sessions (
    session_id TEXT NOT NULL PRIMARY KEY,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shadow_observations (
    session_id TEXT NOT NULL REFERENCES shadow_sessions,
    event_id TEXT NOT NULL,
    trading_day TEXT NOT NULL,
    candidate_action TEXT NOT NULL,
    champion_action TEXT NOT NULL,
    candidate_net_metric REAL NOT NULL,
    champion_net_metric REAL NOT NULL,
    hard_violation INTEGER NOT NULL CHECK (hard_violation IN (0, 1)),
    drift_detected INTEGER NOT NULL CHECK (drift_detected IN (0, 1)),
    safety TEXT NOT NULL,
    PRIMARY KEY (session_id, event_id)
);
CREATE INDEX IF NOT EXISTS shadow_observation_days ON shadow_observations (session_id, trading_day);
CREATE TABLE IF NOT EXISTS shadow_transitions (
    session_id TEXT NOT NULL REFERENCES shadow_sessions,
    version INTEGER NOT NULL,
    operation_id TEXT UNIQUE,
    artifact TEXT,
    payload TEXT NOT NULL,
    PRIMARY KEY (session_id, version)
);
"""


def _restore_session(payload: dict) -> ShadowSession:
    fields = dict(payload)
    fields.pop("safety")
    spec = dict(fields.pop("spec"))
    spec.pop("safety")
    spec["window"] = ShadowWindow(**spec["window"])
    return ShadowSession(spec=ShadowSpec(**spec), **fields)


def _encode(payload: dict) -> str:
    return canonical_bytes(payload).decode("utf-8")


def _callback_authorizer(action: int, *_: object) -> int:
    if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


class ShadowPromotionStore:
    """SQLite lifecycle store in the same database as the champion CAS adapter.

    The policy is local configuration. Reopen with the current policy when keys
    change. A change invalidates pending promotions under the previous policy.
    Rollback uses the current policy so revocation cannot strand a champion.
    """

    def __init__(
        self, db_path: str | Path, trust_policy: TrustPolicy,
        champion_writer: ChampionWriter | None = None, *, initialize: bool = True,
    ) -> None:
        self.db_path = Path(db_path)
        self.trust_policy = trust_policy
        self._champion_writer = champion_writer
        if initialize:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.db_path)) as connection:
                connection.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, cached_statements=0)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    @staticmethod
    def _load(connection: sqlite3.Connection, session_id: str) -> ShadowSession:
        row = connection.execute(
            "SELECT payload FROM shadow_sessions WHERE session_id = ?", (session_id,),
        ).fetchone()
        if row is None:
            raise ValueError("shadow_session_not_found")
        return _restore_session(json.loads(row[0]))

    def get_session(self, session_id: str) -> ShadowSession:
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            return self._load(connection, session_id)

    def _check_approval(self, spec: ShadowSpec, stage: str, artifact: dict) -> None:
        verify_promotion_signature(artifact, self.trust_policy)
        expected = spec.approval_context(
            trust_policy=self.trust_policy, approval_stage=stage,
            **{name: artifact[name] for name in (
                "expected_version", "actor", "note", "operation_id", "issued_at", "expires_at",
            )},
        )
        if _encode(expected) != _encode({name: artifact[name] for name in _CONTEXT_FIELDS}):
            raise ValueError("promotion_context_mismatch")

    @staticmethod
    def _replay(connection: sqlite3.Connection, artifact: dict) -> ShadowSession | None:
        row = connection.execute(
            "SELECT artifact, payload FROM shadow_transitions WHERE operation_id = ?",
            (artifact["operation_id"],),
        ).fetchone()
        if row is None:
            return None
        if row[0] != _encode(artifact):
            raise ValueError("operation_id_conflict")
        return _restore_session(json.loads(row[1])["session"])

    @staticmethod
    def _record_transition(
        connection: sqlite3.Connection, previous: str | None, session: ShadowSession,
        *, artifact: dict | None = None, actor: str, note: str,
    ) -> None:
        record = {
            "previous_status": previous, "session": asdict(session),
            "actor": actor, "note": note, "safety": SAFETY_DECLARATION,
        }
        connection.execute(
            "INSERT INTO shadow_transitions VALUES (?, ?, ?, ?, ?)",
            (session.spec.session_id, session.version, artifact["operation_id"] if artifact else None,
             _encode(artifact) if artifact else None, _encode(record)),
        )

    @staticmethod
    def _save(connection: sqlite3.Connection, session: ShadowSession) -> None:
        connection.execute(
            "UPDATE shadow_sessions SET payload = ? WHERE session_id = ?",
            (_encode(asdict(session)), session.spec.session_id),
        )

    def create_session(self, spec: ShadowSpec, artifact: Mapping[str, object]) -> ShadowSession:
        """Register a reviewable challenger using a signed verifier decision."""
        artifact = dict(artifact)
        with self._write() as connection:
            self._check_approval(spec, "verify", artifact)
            replay = self._replay(connection, artifact)
            if replay is not None:
                return replay
            if artifact["expected_version"] != 0:
                raise ValueError("shadow_version_conflict")
            if connection.execute(
                "SELECT 1 FROM shadow_sessions WHERE session_id = ?", (spec.session_id,),
            ).fetchone():
                raise ValueError("shadow_session_exists")
            session = ShadowSession(spec, self.trust_policy.policy_hash, "ready_for_review", 0)
            connection.execute(
                "INSERT INTO shadow_sessions VALUES (?, ?)", (spec.session_id, _encode(asdict(session))),
            )
            self._record_transition(
                connection, None, session, artifact=artifact,
                actor=artifact["actor"], note=artifact["note"],
            )
            return session

    def approve_shadow(
        self, session_id: str, artifact: Mapping[str, object], *, confirm: bool,
    ) -> ShadowSession:
        return self._advance(session_id, artifact, "approve_shadow", confirm)

    def cutover(
        self, session_id: str, artifact: Mapping[str, object], *, confirm: bool,
    ) -> ShadowSession:
        return self._advance(session_id, artifact, "cutover", confirm)

    def rollback(
        self, session_id: str, artifact: Mapping[str, object], *, confirm: bool,
    ) -> ShadowSession:
        return self._advance(session_id, artifact, "rollback", confirm)

    def _advance(
        self, session_id: str, artifact: Mapping[str, object], stage: str, confirm: bool,
    ) -> ShadowSession:
        if confirm is not True:
            raise ValueError("explicit_confirmation_required")
        artifact = dict(artifact)
        with self._write() as connection:
            session = self._load(connection, session_id)
            self._check_approval(session.spec, stage, artifact)
            if stage != "rollback" and session.trust_policy_hash != self.trust_policy.policy_hash:
                raise ValueError("shadow_trust_policy_changed")
            replay = self._replay(connection, artifact)
            if replay is not None:
                return replay
            if artifact["expected_version"] != session.version:
                raise ValueError("shadow_version_conflict")
            source, target = {
                "approve_shadow": ("ready_for_review", "shadow_active"),
                "cutover": ("shadow_ready_for_cutover", "promoted_champion"),
                "rollback": ("promoted_champion", "rolled_back"),
            }[stage]
            if stage == "cutover" and not self._eligible(session):
                raise ValueError("shadow_window_not_met")
            if session.status != source:
                raise ValueError("invalid_shadow_transition")
            if stage in ("cutover", "rollback"):
                self._change_champion(connection, session.spec, stage, artifact)
            updated = replace(session, status=target, version=session.version + 1)
            self._save(connection, updated)
            self._record_transition(
                connection, session.status, updated, artifact=artifact,
                actor=artifact["actor"], note=artifact["note"],
            )
            return updated

    def _change_champion(
        self, connection: sqlite3.Connection, spec: ShadowSpec, stage: str, artifact: dict,
    ) -> None:
        if self._champion_writer is None:
            raise ValueError("champion_writer_required")
        old, new, version = spec.incumbent_hash, spec.candidate_hash, spec.incumbent_version
        if stage == "rollback":
            old, new, version = new, old, version + 1
        change = ChampionChange(
            spec.scope, spec.family, old, new, version,
            artifact["operation_id"], artifact["actor"], artifact["note"],
        )
        # Disallow commit/rollback in the callback, including implicit commits
        # from executescript. The outer transaction owns both writes.
        connection.set_authorizer(_callback_authorizer)
        try:
            changed = self._champion_writer(connection, change, dict(artifact))
        finally:
            # Python 3.10 does not support clearing the authorizer with None.
            # Restore authorization for the outer transaction's remaining work.
            connection.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        if not connection.in_transaction:
            raise ValueError("champion_transaction_lost")
        if changed is not True:
            raise ValueError("champion_version_conflict")

    @staticmethod
    def _eligible(session: ShadowSession) -> bool:
        window = session.spec.window
        return (
            session.trading_days >= window.min_trading_days
            and session.aligned_events >= window.min_aligned_events
            and session.hard_violations == 0 and session.drift_count == 0
            and session.net_delta is not None and session.net_delta >= window.min_net_delta
        )

    def record_observation(self, session_id: str, observation: ShadowObservation) -> ShadowSession:
        """Persist a paired event once, and evaluate readiness without a champion write."""
        with self._write() as connection:
            session = self._load(connection, session_id)
            values = (
                observation.trading_day, observation.candidate_action, observation.champion_action,
                observation.candidate_net_metric, observation.champion_net_metric,
                observation.hard_violation, observation.drift_detected, observation.safety,
            )
            existing = connection.execute(
                "SELECT trading_day, candidate_action, champion_action, candidate_net_metric, "
                "champion_net_metric, hard_violation, drift_detected, safety "
                "FROM shadow_observations WHERE session_id = ? AND event_id = ?",
                (session_id, observation.event_id),
            ).fetchone()
            if existing is not None:
                if existing != values:
                    raise ValueError("shadow_event_conflict")
                return session
            if session.status not in ("shadow_active", "shadow_ready_for_cutover"):
                raise ValueError("shadow_not_observing")
            seen_day = connection.execute(
                "SELECT 1 FROM shadow_observations WHERE session_id = ? AND trading_day = ? LIMIT 1",
                (session_id, observation.trading_day),
            ).fetchone()
            connection.execute(
                "INSERT INTO shadow_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, observation.event_id, *values),
            )
            net_delta = None
            if session.net_delta is not None:
                total = session.net_delta + (
                    observation.candidate_net_metric - observation.champion_net_metric
                )
                if math.isfinite(total):
                    net_delta = total
            updated = replace(
                session, version=session.version + 1, aligned_events=session.aligned_events + 1,
                trading_days=session.trading_days + int(seen_day is None), net_delta=net_delta,
                hard_violations=session.hard_violations + observation.hard_violation,
                drift_count=session.drift_count + observation.drift_detected,
            )
            note = "shadow_window_evaluated"
            if observation.hard_violation or observation.drift_detected:
                status = "shadow_aborted"
                note = "hard_violation" if observation.hard_violation else "observation_drift"
            elif net_delta is None:
                status = "shadow_aborted"
                note = "invalid_shadow_net_delta"
            else:
                status = "shadow_ready_for_cutover" if self._eligible(updated) else "shadow_active"
            updated = replace(updated, status=status)
            self._save(connection, updated)
            if status != session.status:
                self._record_transition(connection, session.status, updated, actor="shadow", note=note)
            return updated

    def abort_shadow(self, session_id: str, actor: str, note: str) -> ShadowSession:
        """Abort a pending promotion or a running/ready observation window."""
        _require_text(actor=actor, note=note)
        with self._write() as connection:
            session = self._load(connection, session_id)
            if session.status == "shadow_aborted":
                return session
            if session.status not in ("ready_for_review", "shadow_active", "shadow_ready_for_cutover"):
                raise ValueError("invalid_shadow_transition")
            updated = replace(session, status="shadow_aborted", version=session.version + 1)
            self._save(connection, updated)
            self._record_transition(connection, session.status, updated, actor=actor, note=note)
            return updated
