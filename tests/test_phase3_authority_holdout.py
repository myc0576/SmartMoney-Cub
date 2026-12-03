"""Phase 3 authority and sealed holdout tests using toy offline records."""

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest

from smartmoney_cub_harness import holdout_ledger, promotion_authority
from smartmoney_cub_harness.holdout_ledger import HoldoutLedger, assert_isolation_or_explore
from smartmoney_cub_harness.promotion_authority import (
    WRITE_DISABLED,
    PromotionAuthority,
    initialize_promotion_authority,
    request_promotion,
)
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.task_ledger import TaskLedger

METRICS = {
    "sample_count": 20, "future_leakage_count": 0, "failure_count": 0,
    "false_alert_rate": 0.2, "missed_opportunity_rate": 0.25, "risk_contract_violation_rate": 0,
    "false_alert_denominator": 10, "missed_opportunity_denominator": 12, "risk_contract_denominator": 20,
}
EVIDENCE = {"gate_version": "toy-v1", "dataset_lineage": "toy-data", "pack_digest": "toy-pack",
            "trust_policy": "toy-offline"}
LIFECYCLE = {"scope": "toy-scope", "family": "toy-family"}


def _candidate(authority, name="toy-a", **kwargs):
    return authority.register_immutable_candidate({"schema": "toy.v2", "name": name}, **kwargs)["candidate_hash"]


def _approval(candidate, operation_id, **changes):
    return {
        **EVIDENCE, **LIFECYCLE, "candidate_hash": candidate, "incumbent_hash": None, "expected_version": 0,
        "actor": "toy-reviewer", "note": "Reviewed toy evidence", "operation_id": operation_id,
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=1), **changes,
    }


def _evaluated(authority, name="toy-a"):
    candidate = _candidate(authority, name)
    authority.record_evaluation(candidate_hash=candidate, metrics=METRICS, **EVIDENCE)
    return candidate


def _reservation(**changes):
    return {
        "reservation_id": "toy-r1", "scope": LIFECYCLE["scope"], "data_lineage": EVIDENCE["dataset_lineage"],
        "window_start": "2020-01-01", "window_end": "2020-01-31", "canonical_event_ids": ["toy-e2", "toy-e1"],
        "candidate_hashes": ["toy-c2", "toy-c1"], "gate_version": EVIDENCE["gate_version"],
        "baseline_ref": "toy-baseline", "primary_metric": "toy-effect", "min_effect": 0.05,
        "has_independent_read_isolation": True, **changes,
    }


def _race(left, right):
    barrier = Barrier(2)

    def run(operation):
        barrier.wait(timeout=10)
        try:
            return operation()
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as executor:
        return list(executor.map(run, [left, right]))


@pytest.fixture
def authority(tmp_path):
    return PromotionAuthority(tmp_path, enable_writes=True)


def test_phase1_stays_disabled_and_upgrades_existing_database(tmp_path):
    path = initialize_promotion_authority(tmp_path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO candidates VALUES ('legacy-candidate', '{}')")
        db.execute("INSERT INTO evaluations VALUES ('legacy-evaluation', 'legacy-candidate', 'l', 'p', '{}')")
        db.execute("INSERT INTO approvals VALUES ('legacy-approval', 'legacy-evaluation', 'a', 'n', 't')")
        db.execute("INSERT INTO promotion_events VALUES ('legacy-operation', 'legacy-approval', '{}')")
        db.execute("INSERT INTO outbox VALUES ('legacy-operation', '{}')")
    with pytest.raises(ValueError, match=WRITE_DISABLED):
        _candidate(PromotionAuthority(tmp_path))
    authority = PromotionAuthority(tmp_path, enable_writes=True)
    assert authority.path == path
    assert request_promotion(tmp_path)["reason"] == WRITE_DISABLED
    with pytest.raises(ValueError, match="unknown_candidate"):
        authority.record_evaluation(candidate_hash="legacy-candidate", metrics=METRICS, **EVIDENCE)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (2,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT operation_id FROM outbox").fetchall() == [("legacy-operation",)]
        with pytest.raises(sqlite3.OperationalError, match="promotion_authority_writer"):
            db.execute("INSERT INTO champions VALUES ('toy', 'family', 'legacy-candidate', NULL, 1)")
    assert _candidate(authority)
    assert authority.reproject_outbox()["projected_count"] == 0


def test_candidate_is_canonical_content_addressed_and_immutable(authority):
    parent = _candidate(authority)
    payload = {"schema": "toy.v2", "enabled": True, "rules": [{"threshold": 4}]}
    record = authority.register_immutable_candidate(payload, parent_hash=parent)
    reordered = dict(reversed(list(payload.items())))
    assert authority.register_immutable_candidate(reordered, parent_hash=parent) == record
    assert authority.register_immutable_candidate(payload)["candidate_hash"] != record["candidate_hash"]
    with pytest.raises(ValueError, match="candidate_hash_conflict"):
        authority.register_immutable_candidate({"different": True}, candidate_hash=record["candidate_hash"])
    with pytest.raises(ValueError, match="unknown_candidate"):
        authority.register_immutable_candidate(payload, parent_hash="unregistered")
    with pytest.raises(ValueError):
        authority.register_immutable_candidate({"threshold": float("nan")})
    with closing(sqlite3.connect(authority.path)) as db:
        with pytest.raises(sqlite3.IntegrityError, match="immutable_promotion_record"):
            db.execute("UPDATE candidates SET payload = '{}'")
    assert record["parent_hash"] == parent
    assert record["safety"] == SAFETY_DECLARATION


@pytest.mark.parametrize("field,bad", [
    ("sample_count", None), ("false_alert_rate", float("nan")), ("failure_count", float("inf")),
    ("false_alert_denominator", 0), ("missed_opportunity_rate", "unavailable"),
    ("risk_contract_violation_rate", True), ("paired_ci_lower", 0.2),
])
def test_malformed_metrics_are_rejected_without_writing(authority, field, bad):
    candidate = _candidate(authority)
    metrics = {**METRICS, field: bad}
    if bad is None:
        del metrics[field]
    with pytest.raises(ValueError):
        authority.record_evaluation(candidate_hash=candidate, metrics=metrics, **EVIDENCE)
    with closing(sqlite3.connect(authority.path)) as db:
        assert db.execute("SELECT count(*) FROM evaluations").fetchone() == (0,)


@pytest.mark.parametrize("changes,blocker", [
    ({"sample_count": 19}, "sample_count"), ({"false_alert_rate": 0.201}, "false_alert_rate"),
    ({"missed_opportunity_rate": 0.251}, "missed_opportunity_rate"), ({"future_leakage_count": 1}, "future_leakage_count"),
    ({"risk_contract_violation_rate": 0.01}, "risk_contract_violation_rate"), ({"failure_count": 1}, "failure_count"),
    ({"paired_ci_lower": 0.05, "min_effect": 0.05}, "paired_ci_lower"),
])
def test_latest_failed_evaluation_displaces_passing_evidence(authority, changes, blocker):
    candidate = _evaluated(authority)
    record = authority.record_evaluation(candidate_hash=candidate, metrics={**METRICS, **changes}, **EVIDENCE)
    assert record["blocker_codes"] == [blocker]
    # A replay of the older passing evaluation cannot refresh its position.
    authority.record_evaluation(candidate_hash=candidate, metrics=METRICS, **EVIDENCE)
    with pytest.raises(ValueError, match="latest_evaluation_blocked"):
        authority.approve_promotion(**_approval(candidate, "toy-fail"))
    assert authority.get_champion(**LIFECYCLE)["version"] == 0


def test_paired_improvement_must_match_incumbent(authority):
    a = _evaluated(authority)
    authority.approve_promotion(**_approval(a, "toy-promote-a"))
    b = _candidate(authority, "toy-b")
    paired = {**METRICS, "paired_ci_lower": 0.06, "min_effect": 0.05}
    args = _approval(b, "toy-promote-b", incumbent_hash=a, expected_version=1)
    authority.record_evaluation(candidate_hash=b, metrics=paired, **EVIDENCE)
    with pytest.raises(ValueError, match="evaluation_incumbent_conflict"):
        authority.approve_promotion(**args)
    authority.record_evaluation(candidate_hash=b, incumbent_hash=a, metrics=paired, **EVIDENCE)
    assert authority.approve_promotion(**args)["version"] == 2


def test_approval_is_bound_to_latest_evidence_incumbent_and_expiry(authority):
    a = _evaluated(authority)
    with pytest.raises(ValueError, match="approval_expired"):
        authority.approve_promotion(**_approval(a, "toy-expired", expires_at=datetime(2020, 1, 1, tzinfo=timezone.utc)))
    with pytest.raises(ValueError, match="incumbent_hash_conflict"):
        authority.approve_promotion(**_approval(a, "toy-incumbent", incumbent_hash="wrong"))
    for field in EVIDENCE:
        with pytest.raises(ValueError, match="latest_evaluation_binding_conflict"):
            authority.approve_promotion(**_approval(a, "toy-binding", **{field: "changed"}))
    with pytest.raises(ValueError, match="note"):
        authority.approve_promotion(**_approval(a, "toy-note", note="  "))
    args = _approval(a, "toy-current")
    first = authority.approve_promotion(**args)
    assert authority.approve_promotion(**args) == first
    with pytest.raises(ValueError, match="operation_id_conflict"):
        authority.approve_promotion(**{**args, "note": "Changed"})
    with pytest.raises(ValueError, match="champion_version_conflict"):
        authority.approve_promotion(**_approval(a, "toy-stale"))
    with closing(sqlite3.connect(authority.path)) as db:
        for table in ("approvals", "promotion_events", "outbox"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (1,)


def test_concurrent_approvals_only_one_can_change_the_pointer(authority):
    a, b = _evaluated(authority), _evaluated(authority, "toy-b")
    other = PromotionAuthority(authority.root, enable_writes=True)
    args_a, args_b = _approval(a, "toy-approve-a"), _approval(b, "toy-approve-b")
    results = _race(lambda: authority.approve_promotion(**args_a), lambda: other.approve_promotion(**args_b))
    assert "champion_version_conflict" in results
    winner, = [result for result in results if isinstance(result, dict)]
    assert winner["version"] == 1
    assert authority.get_champion(**LIFECYCLE)["candidate_hash"] == winner["candidate_hash"]
    with closing(sqlite3.connect(authority.path)) as db:
        for table in ("approvals", "promotion_events", "outbox"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (1,)


def test_failed_outbox_insert_rolls_back_the_entire_approval(authority):
    a = _evaluated(authority)
    args = _approval(a, "toy-transaction")
    with closing(sqlite3.connect(authority.path)) as db, db:
        db.execute(
            "CREATE TRIGGER toy_projection_failure BEFORE INSERT ON outbox "
            "BEGIN SELECT RAISE(ABORT, 'toy outbox unavailable'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="toy outbox unavailable"):
            authority.approve_promotion(**args)
        for table in ("champions", "approvals", "promotion_events", "outbox"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        db.execute("DROP TRIGGER toy_projection_failure")
    assert authority.approve_promotion(**args)["version"] == 1


def test_historical_rollback_is_scoped_and_revocation_is_respected(authority):
    a, b, c = [_evaluated(authority, name) for name in ("toy-a", "toy-b", "toy-c")]
    authority.approve_promotion(**_approval(a, "toy-promote-a"))
    authority.approve_promotion(**_approval(b, "toy-promote-b", incumbent_hash=a, expected_version=1))
    authority.approve_promotion(**_approval(c, "toy-other-family", family="other"))
    rollback = {**LIFECYCLE, "expected_version": 2, "actor": "toy-reviewer", "note": "Rolled back toy rule",
                "operation_id": "toy-rollback"}
    with pytest.raises(ValueError, match="candidate_never_promoted_in_scope"):
        authority.rollback_champion(candidate_hash=c, **rollback)
    with pytest.raises(ValueError, match="required_nonempty_text:note"):
        authority.rollback_champion(candidate_hash=a, **{**rollback, "note": ""})
    event = authority.rollback_champion(candidate_hash=a, **rollback)
    assert event["candidate_hash"] == a
    assert event["previous_candidate_hash"] == b
    assert event["version"] == 3
    assert authority.rollback_champion(candidate_hash=a, **rollback) == event
    authority.revoke_candidate(**LIFECYCLE, candidate_hash=b, actor="toy-reviewer", note="Revoked toy evidence",
                               operation_id="toy-revoke")
    with pytest.raises(ValueError, match="candidate_revoked"):
        authority.rollback_champion(candidate_hash=b, **{**rollback, "expected_version": 3, "operation_id": "toy-revoked"})
    assert authority.get_champion(**LIFECYCLE)["candidate_hash"] == a


def test_circuit_breaker_holds_the_pointer_and_reprojects_after_partial_failure(authority, monkeypatch):
    a = _evaluated(authority)
    promoted = authority.approve_promotion(**_approval(a, "toy-promotion"))
    before = authority.get_champion(**LIFECYCLE)
    paused = authority.trigger_circuit_breaker(**LIFECYCLE, operation_id="toy-pause", note="Toy pause", status="paused")
    review = authority.trigger_circuit_breaker(**LIFECYCLE, operation_id="toy-review", note="Toy review")
    for field in ("candidate_hash", "previous_candidate_hash", "version"):
        assert authority.get_champion(**LIFECYCLE)[field] == before[field]
    assert paused["candidate_hash"] == review["candidate_hash"] == before["candidate_hash"]
    assert paused["version"] == review["version"] == before["version"]
    assert paused["status"] == "paused"
    assert authority.get_champion(**LIFECYCLE)["status"] == "review_required"
    ledger = TaskLedger(authority.root)
    assert ledger.list_tasks() == []
    export = authority.path.with_name("promotion_events.jsonl")
    with monkeypatch.context() as patch:
        def interrupted(*args):
            raise OSError("simulated before JSONL replace")

        patch.setattr(promotion_authority.os, "replace", interrupted)
        with pytest.raises(OSError, match="simulated"):
            authority.reproject_outbox()
    assert not export.exists()
    assert len(ledger.list_tasks()) == 3
    reopened = PromotionAuthority(authority.root, enable_writes=True)
    assert reopened.reproject_outbox()["projected_count"] == 3
    first_export = export.read_bytes()
    assert [json.loads(line) for line in first_export.splitlines()] == [promoted, paused, review]
    assert reopened.reproject_outbox()["projected_count"] == 3
    assert export.read_bytes() == first_export
    assert len(ledger.list_tasks()) == 3


@pytest.mark.parametrize("changes,message", [
    ({"canonical_event_ids": ["toy-e1", "toy-e2"]}, "holdout_event_overlap"),
    ({"canonical_event_ids": ["toy-e1", "toy-e2", "toy-e1"]}, "holdout_event_overlap"),
    ({"canonical_event_ids": ["toy-e1"]}, "holdout_event_overlap"),
    ({"canonical_event_ids": ["toy-else"], "window_start": "2020-01-31"}, "holdout_window_overlap"),
    ({"canonical_event_ids": ["toy-else"], "window_start": "2020-01-31T12:00:00Z"}, "holdout_window_overlap"),
    ({"canonical_event_ids": ["toy-else"], "window_start": "2020-01-30"}, "holdout_window_overlap"),
])
def test_renamed_reordered_subset_and_overlapping_holdouts_fail_atomically(tmp_path, changes, message):
    ledger = HoldoutLedger(tmp_path)
    ledger.reserve_holdout(**_reservation())
    alternate = {"reservation_id": "toy-renamed", "window_start": "2020-02-01", "window_end": "2020-02-29", **changes}
    with pytest.raises(ValueError, match=message):
        ledger.reserve_holdout(**_reservation(**alternate))
    with closing(sqlite3.connect(ledger.path)) as db:
        assert db.execute("SELECT count(*) FROM holdout_reservations").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM holdout_event_members").fetchone() == (2,)
    assert ledger.reserve_holdout(**_reservation(**{**alternate, "data_lineage": "other"}))["status"] == "reserved"


def test_holdout_event_conflict_rolls_back_members_added_before_conflict(tmp_path):
    ledger = HoldoutLedger(tmp_path)
    ledger.reserve_holdout(**_reservation())
    alternate = {"reservation_id": "toy-new", "window_start": "2020-02-01", "window_end": "2020-02-29"}
    with pytest.raises(ValueError, match="holdout_event_overlap"):
        ledger.reserve_holdout(**_reservation(**alternate, canonical_event_ids=["toy-a-new", "toy-e1"]))
    assert ledger.reserve_holdout(**_reservation(**alternate, canonical_event_ids=["toy-a-new"]))["status"] == "reserved"


def test_two_connections_cannot_claim_one_holdout(tmp_path):
    ledger, other = HoldoutLedger(tmp_path), HoldoutLedger(tmp_path)
    results = _race(
        lambda: ledger.reserve_holdout(**_reservation()),
        lambda: other.reserve_holdout(**_reservation(reservation_id="toy-r2")),
    )
    assert "holdout_window_overlap" in results
    assert len([record for record in results if isinstance(record, dict)]) == 1


def test_holdout_consume_survives_process_exit_and_verdict_is_fixed(tmp_path):
    ledger = HoldoutLedger(tmp_path)
    params = _reservation()
    ledger.reserve_holdout(**params)
    with pytest.raises(ValueError, match="holdout_read_not_started"):
        ledger.record_verdict("toy-r1", "pass")
    script = (
        "import os, sys; from smartmoney_cub_harness.holdout_ledger import HoldoutLedger; "
        "HoldoutLedger(sys.argv[1]).mark_reading_started('toy-r1'); os._exit(17)"
    )
    assert subprocess.run([sys.executable, "-c", script, str(tmp_path)], check=False, timeout=15,
                          env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}).returncode == 17
    reopened = HoldoutLedger(tmp_path)
    assert reopened.get_reservation("toy-r1")["status"] == "consumed"
    with pytest.raises(ValueError, match="holdout_already_consumed"):
        reopened.mark_reading_started("toy-r1")
    with pytest.raises(ValueError, match="holdout_reservation_id_conflict"):
        reopened.reserve_holdout(**{**params, "candidate_hashes": ["toy-new"]})
    assert reopened.get_verdict("toy-r1") is None
    with pytest.raises(ValueError, match="invalid_holdout_verdict"):
        reopened.record_verdict("toy-r1", {"verdict": "fail", "sample_count": 3})
    with pytest.raises(ValueError, match="invalid_holdout_blocker_codes"):
        reopened.record_verdict("toy-r1", {"verdict": "fail", "blocker_codes": ["toy-e1"]})
    verdict = {"verdict": "inconclusive", "blocker_codes": ["verification_interrupted"]}
    saved = reopened.record_verdict("toy-r1", verdict)
    assert reopened.record_verdict("toy-r1", verdict) == saved == reopened.get_verdict("toy-r1")
    assert reopened.reserve_holdout(**{**params, "canonical_event_ids": ["toy-e1", "toy-e2"]})["verdict"] == saved
    with pytest.raises(ValueError, match="holdout_verdict_already_final"):
        reopened.record_verdict("toy-r1", "pass")
    assert reopened.get_verdict("toy-r1") == {**verdict, "safety": SAFETY_DECLARATION}


@pytest.mark.parametrize("isolated", [False, True])
def test_only_passing_isolated_holdout_can_back_an_evaluation(authority, isolated):
    ledger = HoldoutLedger(authority.root)
    a = _candidate(authority)
    reservation = ledger.reserve_holdout(
        **_reservation(candidate_hashes=[a], has_independent_read_isolation=isolated)
    )
    assert reservation["isolation_mode"] == assert_isolation_or_explore(isolated)
    ledger.mark_reading_started("toy-r1")
    ledger.record_verdict("toy-r1", "pass")
    metrics = {**METRICS, "min_effect": 0.05, "paired_ci_lower": 0.06}
    if not isolated:
        assert reservation["isolation_mode"] == "exploration_only"
        with pytest.raises(ValueError, match="holdout_promotion_credential_unavailable"):
            ledger.promotion_credential("toy-r1")
        with pytest.raises(ValueError, match="holdout_promotion_credential_unavailable"):
            authority.record_evaluation(candidate_hash=a, reservation_id="toy-r1", metrics=metrics, **EVIDENCE)
        return
    credential = ledger.promotion_credential("toy-r1")
    assert credential == {"reservation_id": "toy-r1", "safety": SAFETY_DECLARATION}
    with pytest.raises(ValueError, match="holdout_binding_conflict"):
        authority.record_evaluation(candidate_hash=a, reservation_id="toy-r1",
                                    metrics={**metrics, "min_effect": 0.01}, **EVIDENCE)
    authority.record_evaluation(candidate_hash=a, reservation_id="toy-r1", metrics=metrics, **EVIDENCE)
    with pytest.raises(ValueError, match="holdout_binding_conflict"):
        authority.approve_promotion(**_approval(a, "toy-wrong-scope", scope="other"))
    assert authority.approve_promotion(**_approval(a, "toy-promotion"))["status"] == "active"


def test_forward_window_is_locked_before_start_and_closed_before_read(tmp_path, monkeypatch):
    ledger = HoldoutLedger(tmp_path)
    clock = datetime(2020, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(holdout_ledger, "_now", lambda: clock)
    with pytest.raises(ValueError, match="forward_holdout_window_already_started"):
        ledger.lock_forward_window(**_reservation())
    params = _reservation(window_start="2020-02-01", window_end="2020-02-29")
    locked = ledger.lock_forward_window(**params)
    assert locked["is_forward"]
    with pytest.raises(ValueError, match="holdout_window_open"):
        ledger.mark_reading_started("toy-r1")
    clock = datetime(2020, 3, 1, tzinfo=timezone.utc)
    assert ledger.lock_forward_window(**params) == locked
    assert ledger.mark_reading_started("toy-r1")["status"] == "consumed"
