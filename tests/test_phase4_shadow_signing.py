from __future__ import annotations

import builtins
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest

from smartmoney_cub_harness.evidence_signing import generate_keypair
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.shadow_promotion import (
    ChampionChange,
    ShadowObservation,
    ShadowPromotionStore,
    ShadowSpec,
    ShadowWindow,
    TrustedKeyEntry,
    TrustPolicy,
    sign_promotion_artifact,
    verify_promotion_signature,
)


@pytest.fixture
def clock() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def keys(tmp_path: Path, clock: datetime) -> dict[str, tuple[Path, TrustedKeyEntry]]:
    result = {}
    for role in ("verifier", "approver"):
        private, public = tmp_path / f"{role}.key", tmp_path / f"{role}.pub"
        key = generate_keypair(private, public)
        result[role] = private, TrustedKeyEntry(
            key_id=key["key_id"], public_key_pem=public.read_text(), role=role, status="active",
            not_before=(clock - timedelta(days=2)).isoformat(),
            not_after=(clock + timedelta(days=2)).isoformat(), scope="toy-scope",
        )
    return result


@pytest.fixture
def policy(keys) -> TrustPolicy:
    return TrustPolicy(tuple(entry for _, entry in keys.values()))


@pytest.fixture
def spec() -> ShadowSpec:
    return ShadowSpec(
        "toy-session", "1" * 64, "2" * 64, "toy-scope", "toy-family", "toy-gate",
        "toy-lineage", "3" * 64, 4, ShadowWindow(2, 3, 0.0),
    )


@pytest.fixture
def seal(keys, spec, policy, clock):
    def sign(stage, version, *, role=None, trust_policy=policy, shadow_spec=spec, **overrides):
        context = shadow_spec.approval_context(
            trust_policy=trust_policy, approval_stage=stage, expected_version=version,
            actor="toy-reviewer", note="Toy approval after review", operation_id=f"toy-{stage}",
            issued_at=(clock - timedelta(seconds=2)).isoformat(),
            expires_at=(clock + timedelta(minutes=10)).isoformat(),
        )
        context.update(overrides)
        private, _ = keys[role or ("verifier" if stage == "verify" else "approver")]
        return sign_promotion_artifact(context, private)

    return sign


def _cas(connection: sqlite3.Connection, change: ChampionChange, approval: dict) -> bool:
    assert connection.in_transaction
    assert change.safety == approval["safety"] == SAFETY_DECLARATION
    changed = connection.execute(
        "UPDATE toy_champions SET rule = ?, version = version + 1 "
        "WHERE scope = ? AND rule = ? AND version = ?",
        (change.to_hash, change.scope, change.from_hash, change.expected_version),
    ).rowcount
    if changed:
        connection.execute("INSERT INTO toy_outbox VALUES (?)", (change.operation_id,))
    return changed == 1


@pytest.fixture
def store(tmp_path, policy, spec) -> ShadowPromotionStore:
    store = ShadowPromotionStore(tmp_path / "toy.sqlite3", policy, _cas)
    with closing(sqlite3.connect(store.db_path)) as connection, connection:
        connection.execute("CREATE TABLE toy_champions (scope TEXT PRIMARY KEY, rule TEXT, version INTEGER)")
        connection.execute("CREATE TABLE toy_outbox (operation_id TEXT PRIMARY KEY)")
        connection.execute(
            "INSERT INTO toy_champions VALUES (?, ?, ?)",
            (spec.scope, spec.incumbent_hash, spec.incumbent_version),
        )
    return store


def _champion(store):
    with closing(sqlite3.connect(store.db_path)) as connection:
        return connection.execute("SELECT rule, version FROM toy_champions").fetchone()


def _observation(day, event, *, net=2.0, hard=False, drift=False):
    return ShadowObservation(f"2025-01-{day:02}", event, "WATCH", "SILENT", net, 1.0, hard, drift)


def _activate(store, spec, seal):
    registered = store.create_session(spec, seal("verify", 0))
    return store.approve_shadow(spec.session_id, seal("approve_shadow", registered.version), confirm=True)


def _ready(store, spec, seal):
    _activate(store, spec, seal)
    for day, event in ((2, "a"), (2, "b"), (3, "c")):
        session = store.record_observation(spec.session_id, _observation(day, event))
    assert session.status == "shadow_ready_for_cutover"
    return session


@pytest.mark.parametrize(
    "events",
    [
        ((2, "a"), (2, "b"), (2, "c"), (3, "d")),  # N met before T.
        ((2, "a"), (3, "b"), (3, "c")),  # T met before N.
    ],
)
def test_end_to_end_with_two_independent_window_requirements(store, spec, policy, seal, events):
    session_id = spec.session_id
    verifier = seal("verify", 0)
    verify_promotion_signature(verifier, policy)
    registered = store.create_session(spec, verifier)
    assert registered.status == "ready_for_review"
    assert registered.safety == verifier["safety"] == SAFETY_DECLARATION
    preapproval = seal("approve_shadow", registered.version)
    with pytest.raises(ValueError, match="explicit_confirmation_required"):
        store.approve_shadow(session_id, preapproval, confirm=False)
    active = store.approve_shadow(session_id, preapproval, confirm=True)
    assert active.status == "shadow_active"
    for day, event in events[:-1]:
        observed = store.record_observation(session_id, _observation(day, event))
    assert observed.status == "shadow_active"
    assert (observed.trading_days >= 2) != (observed.aligned_events >= 3)
    with pytest.raises(ValueError, match="shadow_window_not_met"):
        store.cutover(session_id, seal("cutover", observed.version), confirm=True)

    ready = store.record_observation(session_id, _observation(*events[-1]))
    assert ready.status == "shadow_ready_for_cutover"
    assert _champion(store) == (spec.incumbent_hash, spec.incumbent_version)
    store = ShadowPromotionStore(store.db_path, policy, _cas)
    assert store.get_session(session_id) == ready
    cutover = seal("cutover", ready.version)
    with pytest.raises(ValueError, match="explicit_confirmation_required"):
        store.cutover(session_id, cutover, confirm=False)
    promoted = store.cutover(session_id, cutover, confirm=True)
    assert promoted.status == "promoted_champion"
    assert _champion(store) == (spec.candidate_hash, spec.incumbent_version + 1)
    assert store.cutover(session_id, cutover, confirm=True) == promoted

    rollback = seal("rollback", promoted.version)
    with pytest.raises(ValueError, match="explicit_confirmation_required"):
        store.rollback(session_id, rollback, confirm=False)
    rolled_back = store.rollback(session_id, rollback, confirm=True)
    assert rolled_back.status == "rolled_back"
    assert store.rollback(session_id, rollback, confirm=True) == rolled_back
    assert _champion(store) == (spec.incumbent_hash, spec.incumbent_version + 2)
    assert store.cutover(session_id, cutover, confirm=True) == promoted
    assert store.get_session(session_id) == rolled_back
    with closing(sqlite3.connect(store.db_path)) as connection:
        assert connection.execute("SELECT operation_id FROM toy_outbox ORDER BY rowid").fetchall() == [
            ("toy-cutover",), ("toy-rollback",),
        ]
        assert connection.execute("SELECT COUNT(*) FROM shadow_transitions").fetchone() == (5,)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("candidate_hash", "4" * 64, "invalid_promotion_signature"),
        ("incumbent_hash", "4" * 64, "invalid_promotion_signature"),
        ("scope", "another-scope", "key_scope_mismatch"),
        ("family", "another-family", "invalid_promotion_signature"),
        ("gate_version", "another-gate", "invalid_promotion_signature"),
        ("dataset_lineage", "another-lineage", "invalid_promotion_signature"),
        ("pack_digest", "4" * 64, "invalid_promotion_signature"),
        ("trust_policy_hash", "4" * 64, "trust_policy_mismatch"),
        ("approval_stage", "rollback", "invalid_promotion_signature"),
        ("actor", "another-actor", "invalid_promotion_signature"),
        ("note", "another-note", "invalid_promotion_signature"),
        ("operation_id", "another-op", "invalid_promotion_signature"),
        ("session_id", "another-session", "invalid_promotion_signature"),
        ("expected_version", 3, "invalid_promotion_signature"),
        ("incumbent_version", 9, "invalid_promotion_signature"),
        ("min_trading_days", 1, "invalid_promotion_signature"),
        ("min_aligned_events", 1, "invalid_promotion_signature"),
        ("min_net_delta", -1.0, "invalid_promotion_signature"),
        ("signature", "A" * 86 + "==", "invalid_promotion_signature"),
        ("safety", "", "invalid_promotion_context"),
    ],
)
def test_tampered_context_is_rejected(seal, policy, field, value, reason):
    artifact = seal("cutover", 2)
    with pytest.raises(ValueError, match=f"^{reason}$"):
        verify_promotion_signature({**artifact, field: value}, policy)


@pytest.mark.parametrize("field", ["issued_at", "expires_at"])
def test_tampered_time_is_rejected(seal, policy, clock, field):
    artifact = seal("cutover", 2)
    changed = clock + timedelta(seconds=-4 if field == "issued_at" else 45)
    with pytest.raises(ValueError, match="invalid_promotion_signature"):
        verify_promotion_signature({**artifact, field: changed.isoformat()}, policy)


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("revoked", "revoked_key"),
        ("expired", "key_outside_validity"),
        ("future", "key_outside_validity"),
        ("role", "key_role_mismatch"),
        ("untrusted", "untrusted_key"),
        ("wrong_pem", "invalid_pinned_key"),
    ],
)
def test_key_policy_rejections(seal, keys, clock, case, reason):
    approver = keys["approver"][1]
    verifier = keys["verifier"][1]
    policy_keys = {
        "revoked": (replace(approver, status="revoked"),),
        "expired": (replace(approver, not_after=(clock - timedelta(seconds=1)).isoformat()),),
        "future": (replace(approver, not_before=(clock + timedelta(seconds=1)).isoformat()),),
        "role": (verifier, approver),
        "untrusted": (verifier,),
        "wrong_pem": (replace(approver, public_key_pem=verifier.public_key_pem),),
    }
    policy = TrustPolicy(policy_keys[case])
    artifact = seal("approve_shadow", 0, trust_policy=policy, role="verifier" if case == "role" else "approver")
    with pytest.raises(ValueError, match=f"^{reason}$"):
        verify_promotion_signature(artifact, policy)


def test_policy_order_and_rotation(seal, policy, keys, clock):
    assert TrustPolicy(tuple(reversed(policy.keys))).policy_hash == policy.policy_hash
    rotated_policy = TrustPolicy((replace(keys["approver"][1], status="rotated"),))
    artifact = seal("approve_shadow", 0, trust_policy=rotated_policy)
    verify_promotion_signature(artifact, rotated_policy, now=clock)


def test_signing_extra_is_required(monkeypatch, seal, policy):
    artifact = seal("cutover", 2)
    original = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name.startswith("cryptography"):
            raise ModuleNotFoundError(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(ValueError, match="^signing_extra_required$"):
        verify_promotion_signature(artifact, policy)
    with pytest.raises(ValueError, match="^signing_extra_required$"):
        seal("cutover", 2)


@pytest.mark.parametrize("stage", ["cutover", "rollback"])
def test_expired_confirmation_cannot_change_champion(store, spec, seal, clock, stage):
    session = _ready(store, spec, seal)
    if stage == "rollback":
        session = store.cutover(spec.session_id, seal("cutover", session.version), confirm=True)
    original = _champion(store)
    artifact = seal(stage, session.version, expires_at=(clock - timedelta(seconds=1)).isoformat())
    action = getattr(store, stage)
    with pytest.raises(ValueError, match="approval_outside_validity"):
        action(spec.session_id, artifact, confirm=True)
    assert store.get_session(spec.session_id) == session
    assert _champion(store) == original


def test_policy_change_invalidates_pending_shadow(store, spec, keys, seal):
    ready = _ready(store, spec, seal)
    revoked = TrustPolicy((replace(keys["verifier"][1], status="revoked"), keys["approver"][1]))
    current_store = ShadowPromotionStore(store.db_path, revoked, _cas)
    with pytest.raises(ValueError, match="shadow_trust_policy_changed"):
        current_store.cutover(
            spec.session_id, seal("cutover", ready.version, trust_policy=revoked), confirm=True,
        )
    assert _champion(store)[0] == spec.incumbent_hash


def test_signed_rollback_can_use_current_trust_policy(store, spec, keys, seal):
    ready = _ready(store, spec, seal)
    promoted = store.cutover(spec.session_id, seal("cutover", ready.version), confirm=True)
    revoked = TrustPolicy((replace(keys["verifier"][1], status="revoked"), keys["approver"][1]))
    current_store = ShadowPromotionStore(store.db_path, revoked, _cas)
    rollback = seal("rollback", promoted.version, trust_policy=revoked)
    assert current_store.rollback(spec.session_id, rollback, confirm=True).status == "rolled_back"


def test_bound_context_and_operation_identity_cannot_be_changed(store, spec, seal):
    _activate(store, spec, seal)
    with pytest.raises(ValueError, match="promotion_context_mismatch"):
        store.approve_shadow(
            spec.session_id, seal("approve_shadow", 0, gate_version="other"), confirm=True,
        )
    with pytest.raises(ValueError, match="operation_id_conflict"):
        store.approve_shadow(spec.session_id, seal("approve_shadow", 0, note="Different"), confirm=True)
    with pytest.raises(ValueError, match="invalid_note"):
        seal("approve_shadow", 0, note=" ")


def test_duplicate_event_preserves_counts_and_rejects_conflicting_data(store, spec, seal):
    active = _activate(store, spec, seal)
    observation = _observation(2, "a")
    first = store.record_observation(spec.session_id, observation)
    assert first.version == active.version + 1
    assert store.record_observation(spec.session_id, observation) == first
    with pytest.raises(ValueError, match="shadow_event_conflict"):
        store.record_observation(spec.session_id, replace(observation, trading_day="2025-01-03"))
    assert (first.trading_days, first.aligned_events, first.net_delta) == (1, 1, 1.0)
    with closing(sqlite3.connect(store.db_path)) as connection:
        assert connection.execute(
            "SELECT trading_day, event_id, candidate_action, champion_action, candidate_net_metric, "
            "champion_net_metric, hard_violation, safety FROM shadow_observations",
        ).fetchall() == [("2025-01-02", "a", "WATCH", "SILENT", 2.0, 1.0, 0, SAFETY_DECLARATION)]


@pytest.mark.parametrize("abort", ["hard", "drift", "manual"])
def test_ready_window_can_abort_without_champion_mutation(store, spec, seal, abort):
    ready = _ready(store, spec, seal)
    if abort == "manual":
        stopped = store.abort_shadow(spec.session_id, "toy-reviewer", "Toy manual stop")
    else:
        stopped = store.record_observation(
            spec.session_id, _observation(3, "d", hard=abort == "hard", drift=abort == "drift"),
        )
    assert stopped.status == "shadow_aborted"
    assert stopped.hard_violations == int(abort == "hard")
    assert stopped.drift_count == int(abort == "drift")
    with pytest.raises(ValueError, match="shadow_version_conflict"):
        store.cutover(spec.session_id, seal("cutover", ready.version), confirm=True)
    with pytest.raises(ValueError, match="shadow_window_not_met|invalid_shadow_transition"):
        store.cutover(spec.session_id, seal("cutover", stopped.version), confirm=True)
    assert _champion(store)[0] == spec.incumbent_hash


def test_net_regression_returns_ready_window_to_observation(store, spec, seal):
    ready = _ready(store, spec, seal)
    observed = store.record_observation(spec.session_id, _observation(3, "d", net=-5))
    assert observed.status == "shadow_active"
    assert observed.net_delta < spec.window.min_net_delta
    assert observed.version == ready.version + 1
    with pytest.raises(ValueError, match="shadow_window_not_met"):
        store.cutover(spec.session_id, seal("cutover", observed.version), confirm=True)


def test_nonfinite_aggregate_cannot_hide_hard_violation(store, spec, seal):
    _activate(store, spec, seal)
    store.record_observation(spec.session_id, _observation(2, "a", net=1e308))
    stopped = store.record_observation(spec.session_id, _observation(3, "b", net=1e308, hard=True))
    assert stopped.status == "shadow_aborted"
    assert (stopped.aligned_events, stopped.hard_violations, stopped.net_delta) == (2, 1, None)
    assert _champion(store) == (spec.incumbent_hash, spec.incumbent_version)


@pytest.mark.parametrize("stage", ["cutover", "rollback"])
def test_concurrent_confirmation_has_one_winner(store, spec, seal, stage):
    session = _ready(store, spec, seal)
    if stage == "rollback":
        session = store.cutover(spec.session_id, seal("cutover", session.version), confirm=True)
    approvals = [
        seal(stage, session.version, operation_id=f"toy-{stage}-{index}") for index in range(2)
    ]
    run = getattr(store, stage)
    start = Barrier(2, timeout=5)

    def race(artifact):
        start.wait()
        try:
            return run(spec.session_id, artifact, confirm=True).status
        except ValueError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(race, approvals))
    expected = "promoted_champion" if stage == "cutover" else "rolled_back"
    assert sorted(outcomes) == sorted([expected, "shadow_version_conflict"])
    expected_champion = (
        (spec.candidate_hash, spec.incumbent_version + 1) if stage == "cutover"
        else (spec.incumbent_hash, spec.incumbent_version + 2)
    )
    assert _champion(store) == expected_champion
    with closing(sqlite3.connect(store.db_path)) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM toy_outbox WHERE operation_id LIKE ?", (f"toy-{stage}-%",),
        ).fetchone() == (1,)


@pytest.mark.parametrize("stage", ["cutover", "rollback"])
@pytest.mark.parametrize("failure", ["exception", "commit", "stale", "implicit_rollback"])
def test_failed_authority_write_rolls_back_both_tables(store, spec, policy, seal, failure, stage):
    ready = _ready(store, spec, seal)
    session = ready
    if stage == "rollback":
        session = store.cutover(spec.session_id, seal("cutover", ready.version), confirm=True)
    original = _champion(store)

    def faulty(connection, change, approval):
        assert _cas(connection, change, approval)
        if failure == "commit":
            connection.commit()
        if failure == "exception":
            raise RuntimeError("toy callback failed")
        if failure == "implicit_rollback":
            try:
                connection.execute("INSERT OR ROLLBACK INTO toy_outbox VALUES (?)", (change.operation_id,))
            except sqlite3.IntegrityError:
                return True
        return False

    broken = ShadowPromotionStore(store.db_path, policy, faulty)
    artifact = seal(stage, session.version)
    expected = {
        "exception": RuntimeError, "commit": sqlite3.DatabaseError,
        "stale": ValueError, "implicit_rollback": ValueError,
    }
    with pytest.raises(expected[failure]):
        getattr(broken, stage)(spec.session_id, artifact, confirm=True)
    assert _champion(store) == original
    assert store.get_session(spec.session_id) == session
    with closing(sqlite3.connect(store.db_path)) as connection:
        assert connection.execute(
            "SELECT 1 FROM toy_outbox WHERE operation_id = ?", (artifact["operation_id"],),
        ).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM shadow_transitions WHERE operation_id = ?", (artifact["operation_id"],),
        ).fetchone() is None
    result = getattr(store, stage)(spec.session_id, artifact, confirm=True)
    assert result.status == ("promoted_champion" if stage == "cutover" else "rolled_back")
