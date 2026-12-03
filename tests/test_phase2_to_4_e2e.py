"""Exercise the offline Phase 2–4 workflow through the public CLI."""

from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
import time

import pytest

from smartmoney_cub_harness.cli import main
from smartmoney_cub_harness.episodes import rebuild_position_episodes
from smartmoney_cub_harness.evidence_pack import PACK_SEAL_NAME, build_evidence_pack
from smartmoney_cub_harness.evidence_signing import generate_keypair
from smartmoney_cub_harness.rsi_engine import Opportunity, OpportunityOutcome, OpportunitySetLedger
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.shadow_promotion import (
    ShadowSpec, ShadowWindow, TrustedKeyEntry, TrustPolicy, sign_promotion_artifact,
)
from smartmoney_cub_harness.trader.backtest.dsl_v2 import DecisionStump, compile_stump_to_dsl_v2
from smartmoney_cub_harness.trader.backtest.engine import run_backtest
from test_phase2_dsl_v2 import constant, day, strategy
from test_phase2_episodes import T0, fill, mark
from test_phase3_authority_holdout import METRICS
from test_scientific_v2 import outcome, toy


@pytest.fixture
def cli(tmp_path, capsys):
    def call(*args, payload=None, status=0):
        argv = [str(arg) for arg in args]
        if payload is not None:
            path = tmp_path / "input.json"
            path.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
            argv.append(str(path))
        code = main(argv)
        result = json.loads(capsys.readouterr().out)
        assert code == status, result
        assert result["safety"] == SAFETY_DECLARATION
        return result
    return call


def _journal():
    fills = []
    for index in range(100):
        minute = (-2700 + 23 * index) * 1440
        exit_price = 104 if index % 2 == 0 else 96
        fills.extend(fill(f"toy-fill-{index}-{leg}", side, minute + leg, price, 1)
                     for leg, (side, price) in enumerate((
                         ("BUY", 100), ("BUY", 100), ("SELL", exit_price), ("SELL", exit_price),
                     )))
    episodes = rebuild_position_episodes(fills)
    evidence = {}
    for index, episode in enumerate(episodes):
        start = -2700 + 23 * index
        trend = -1 if index % 2 == 0 else 1
        history = [day(start - 21 + j, 100 + trend * (j - 20)) for j in range(21)]
        evidence[episode.episode_id] = {
            "history": history, "label_window": {"label_available_at": episode.exit_at.isoformat()},
            "block_id": f"toy-block-{index // 10}",
        }
    first = episodes[0]
    minute = -2700 * 1440
    entry_time = first.entry_at
    exit_time = first.exit_at
    evidence[first.episode_id].update(
        benchmark={"currency": "USD", "adjustment_basis": "unadjusted", "instrument_id": "INDEX",
                   "entry": mark(minute - 1, minute, instrument_id="INDEX", price=100),
                   "exit": mark(minute + 2, minute + 3, instrument_id="INDEX", price=101)},
        entry_references={
            item.fill_id: {"method": "session_open", "session_open_at": entry_time.isoformat(),
                           "session_close_at": (entry_time + timedelta(hours=5)).isoformat(),
                           "session_id": entry_time.date().isoformat(), "mark": mark(minute - 1, minute, price=100)}
            for item in first.entry_fills
        },
        nav={"account_id": "toy", "currency": "USD", "nav": 1000, "complete_holdings": True,
             "holdings_volatility_pct": {}, "entry_volatility_pct": 2,
             "at": (entry_time - timedelta(minutes=2)).isoformat(),
             "available_at": (entry_time - timedelta(minutes=1)).isoformat()},
        holding_path=[mark(minute + i, minute + i + 1, open=100, low=99, close=100, high=105)
                      for i in range(3)],
        post_exit_mark=mark(minute + 1442, minute + 1443, price=105),
    )
    assert exit_time == entry_time + timedelta(minutes=3)
    return {"fills": fills, "evidence": evidence, "observation_asof": T0.isoformat()}, first.episode_id


def _market(start, count):
    return [day(start + index, 100 - index / 100, high=102) for index in range(count)]


def _shadow_market():
    rows = []
    for index in range(22):
        day_offset, minute = divmod(index, 20)
        start = (-100 + day_offset) * 1440 + minute
        price = 100 - index / 100
        rows.append(mark(start, start + 1, open=price, close=price, high=102, low=price - 1, volume=10))
    return rows


def _paired(rows, challenger, baseline):
    opportunities = tuple(Opportunity(row["market"], row["instrument_id"], row["available_at"],
                                      row["bar_start_at"], index // 20, row["source"], row["quality"])
                          for index, row in enumerate(rows))

    def outcomes(rule):
        result = run_backtest(rule, rows, initial_cash=100_000)
        trades = {item["signal_index"]: item["net_pnl"] / 1000 for item in result.trades}
        open_indices = {item["signal_index"] for item in result.open_positions}
        return tuple(OpportunityOutcome("completed", trades[index]) if index in trades else
                     OpportunityOutcome("right_censored" if index in open_indices else "no_signal")
                     for index in range(len(rows)))

    return OpportunitySetLedger(opportunities, outcomes(challenger), outcomes(baseline))


def _pack(tmp_path, candidate, parent, compiled, private):
    decision, manifest, market = toy()
    run = tmp_path / "toy-run"
    run.mkdir()
    for name, value in {
        "decision": decision, "run_manifest": manifest, "market_slice": market,
        "outcome_v2": outcome(decision, market),
    }.items():
        (run / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
    pack = tmp_path / "evidence"
    build_evidence_pack(
        pack, [run], {"rule_id": "toy-private-rule", "candidate_hash": candidate, "parent_hash": parent,
                      "strategy": compiled, "raw_trades": [{"account_id": "toy-private-account"}],
                      "holdout_details": {"event_id": "toy-private-event"}},
        horizon="d3", pack_version="v2", signing_key=private,
    )
    return pack, (pack / PACK_SEAL_NAME).read_text().strip()


def test_phase2_to_4_offline_governance(tmp_path, cli):
    journal, first_id = _journal()
    report = cli("analyze-episodes", payload=journal)
    assert len(report["position_episodes"]) == 100
    attribution = report["episodes"][first_id]
    assert len(attribution) == 7
    assert all(value["status"] == "ok" for value in attribution.values())
    style = cli("analyze-style", payload=journal)
    assert style["status"] == "candidate"
    stump = DecisionStump(**style["candidate"])
    assert stump.feature == "rsi_14"
    template = strategy()
    template["target"] = {"kind": "percent", "value": 1}
    compiled = compile_stump_to_dsl_v2(stump, template)
    baseline = compile_stump_to_dsl_v2(DecisionStump("rsi_14", 100, "gt", 10, 10), template)
    assert baseline["entry"] == {"all": [{"gt": ["rsi_14", constant(100)]}]}

    run = tmp_path / "rsi.sqlite3"
    run_input = {
        "seed": compiled, "baseline": baseline,
        "data": {"split_id": "toy-dev", "partition": "dev", "rows": _market(-400, 120)},
        "plan": {"rng_seed": 12, "max_evaluations": 1, "deadline_monotonic_s": time.monotonic() + 120,
                 "thresholds": {"n_resamples": 32, "max_holding_bars": 3}},
    }
    assert cli("rsi", "run", run, "--max-steps", 0, payload=run_input)["remaining_budget"] == 1
    evolved = cli("rsi", "resume", run, payload=run_input)
    trial, = evolved["trials"]
    assert evolved["stop_reason"] == "budget_exhausted"
    assert evolved["best_candidate_hash"] == trial["candidate"]["candidate_hash"]
    evaluated = trial["result"]
    assert evaluated["status"] == "ok" and evaluated["score"] > 0
    paired = evaluated["opportunity_set"]
    assert len(paired["opportunities"]) == len(paired["challenger"]) == len(paired["baseline"]) == 100

    scope, family = "toy-scope", "toy-family"
    root = tmp_path / "local"
    authority = ("promotion-authority", "--root", root)
    incumbent = cli(*authority, "register", payload={"payload": baseline})["candidate_hash"]
    candidate = cli(*authority, "register", payload={
        "payload": json.loads(trial["candidate"]["canonical_dsl"]), "parent_hash": incumbent,
    })["candidate_hash"]
    now = datetime.now(timezone.utc)
    signing = {}
    for role in ("verifier", "approver"):
        private, public = tmp_path / f"{role}.key", tmp_path / f"{role}.pub"
        key = generate_keypair(private, public)
        signing[role] = (private, public, TrustedKeyEntry(
            key["key_id"], public.read_text(), role, "active", (now - timedelta(days=1)).isoformat(),
            (now + timedelta(days=1)).isoformat(), scope,
        ))
    policy = TrustPolicy(tuple(key for _, _, key in signing.values()))
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps(asdict(policy)), encoding="utf-8")
    private, public, _ = signing["verifier"]
    pack, digest = _pack(tmp_path, candidate, incumbent, compiled, private)
    binding = {"gate_version": "promotion_gate.v1", "dataset_lineage": "toy-data",
               "trust_policy": policy.policy_hash, "pack_digest": digest}
    expires = (now + timedelta(hours=1)).isoformat()
    cli(*authority, "evaluate", payload={**binding, "candidate_hash": incumbent, "metrics": METRICS})
    cli(*authority, "bootstrap", "--confirm", payload={
        **binding, "scope": scope, "family": family, "candidate_hash": incumbent,
        "incumbent_hash": None, "expected_version": 0, "actor": "toy-reviewer",
        "note": "Seed the offline baseline", "operation_id": "toy-bootstrap", "expires_at": expires,
    })

    holdout = ("holdout", "--root", root)
    dates = [(T0 + timedelta(days=i)).date().isoformat() for i in range(-240, -120)]
    reservation = {
        "reservation_id": "toy-holdout", "scope": scope, "data_lineage": binding["dataset_lineage"],
        "window_start": dates[0], "window_end": dates[-1], "canonical_event_ids": dates,
        "candidate_hashes": [candidate], "gate_version": binding["gate_version"],
        "baseline_ref": incumbent, "primary_metric": "paired_ci_lower", "min_effect": 0.00001,
        "has_independent_read_isolation": True,
    }
    assert cli(*holdout, "reserve", payload=reservation)["status"] == "reserved"
    assert cli(*holdout, "reserve", payload={**reservation, "reservation_id": "toy-overlap"},
               status=2)["reason"] == "holdout_window_overlap"
    cli(*holdout, "begin-read", "toy-holdout")
    sealed = _paired(_market(-240, 120), compiled, baseline)
    comparison = sealed.compare(seed=12, n_resamples=32)
    assert comparison["ci_lower"] > reservation["min_effect"]
    cli(*holdout, "verdict", "toy-holdout", payload={"verdict": "pass"})
    assert cli(*holdout, "query", "toy-holdout")["verdict"]["verdict"] == "pass"
    assert cli(*holdout, "begin-read", "toy-holdout", status=2)["reason"] == "holdout_already_consumed"
    metrics = {**METRICS, "sample_count": len(sealed.opportunities),
               "paired_ci_lower": comparison["ci_lower"], "min_effect": reservation["min_effect"]}
    cli(*authority, "evaluate", payload={**binding, "candidate_hash": candidate, "incumbent_hash": incumbent,
                                         "metrics": metrics, "reservation_id": "toy-holdout"})

    shadow = ("shadow", "--root", root, "--trust-policy", policy_file)
    session_id = "toy-shadow"
    spec = ShadowSpec(session_id, candidate, incumbent, scope, family, binding["gate_version"],
                      binding["dataset_lineage"], digest, 1, ShadowWindow(2, 20, 0.00001))

    def artifact(stage, version):
        context = spec.approval_context(
            trust_policy=policy, approval_stage=stage, expected_version=version,
            actor="toy-reviewer", note=f"Reviewed {stage}", operation_id=f"toy-{stage}",
            issued_at=(now - timedelta(seconds=1)).isoformat(), expires_at=expires,
        )
        return sign_promotion_artifact(context, signing["verifier" if stage == "verify" else "approver"][0])

    spec_payload = asdict(spec)
    spec_payload.pop("safety")
    verify = artifact("verify", 0)
    assert cli(*shadow, "start", payload={"spec": spec_payload, "artifact": {**verify, "note": "tampered"}},
               status=2)["status"] == "blocked"
    assert cli(*shadow, "start", payload={"spec": spec_payload, "artifact": verify})["status"] == "ready_for_review"
    assert cli(*authority, "approve", session_id, "--trust-policy", policy_file, "--confirm",
               payload=artifact("approve_shadow", 0))["status"] == "shadow_active"

    # Multiple aligned events at a common trading day pass N before T.
    observed = _paired(_shadow_market(), compiled, baseline)
    for index, (event, left, right) in enumerate(zip(observed.opportunities, observed.challenger, observed.baseline)):
        observation = {
            "trading_day": datetime.fromisoformat(event.bar_start_at).date().isoformat(),
            "event_id": event.bar_start_at,
            "candidate_action": "SILENT", "champion_action": "SILENT", "hard_violation": False,
            "candidate_net_metric": left.net_contribution_pct or 0,
            "champion_net_metric": right.net_contribution_pct or 0,
        }
        if index == 20:
            assert current["aligned_events"] == 20 and current["trading_days"] == 1
            assert current["status"] == "shadow_active"
        current = cli(*shadow, "observe", session_id, payload=observation)
    assert current["status"] == "shadow_ready_for_cutover"
    cutover = artifact("cutover", current["version"])
    assert cli(*shadow, "cutover", session_id, payload=cutover, status=2)["reason"] == "explicit_confirmation_required"

    # Fail after the Authority writes while the Shadow transaction is still open.
    db_path = root / "state/promotion_authority.sqlite3"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("CREATE TRIGGER toy_fail BEFORE INSERT ON shadow_transitions WHEN NEW.operation_id = 'toy-cutover' "
                   "BEGIN SELECT RAISE(ABORT, 'toy rollback injection'); END")
    assert cli(*shadow, "cutover", session_id, "--confirm", payload=cutover, status=2)["reason"] == (
        "toy rollback injection"
    )
    assert cli(*authority, "status", scope, family)["candidate_hash"] == incumbent
    assert cli(*shadow, "status", session_id) == current
    with closing(sqlite3.connect(db_path)) as db, db:
        for table, key in (("approvals", "approval_id"), ("promotion_events", "operation_id"),
                           ("outbox", "operation_id")):
            assert db.execute(f"SELECT 1 FROM {table} WHERE {key} = 'toy-cutover'").fetchone() is None
        db.execute("DROP TRIGGER toy_fail")

    promoted = cli(*shadow, "cutover", session_id, "--confirm", payload=cutover)
    assert promoted["status"] == "promoted_champion"
    assert cli(*shadow, "cutover", session_id, "--confirm", payload=cutover) == promoted
    pointer = cli(*authority, "status", scope, family)
    assert (pointer["candidate_hash"], pointer["version"]) == (candidate, 2)
    rollback = artifact("rollback", promoted["version"])
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("CREATE TRIGGER toy_fail BEFORE INSERT ON shadow_transitions WHEN NEW.operation_id = 'toy-rollback' "
                   "BEGIN SELECT RAISE(ABORT, 'toy rollback injection'); END")
    assert cli(*authority, "rollback", session_id, "--trust-policy", policy_file, "--confirm",
               payload=rollback, status=2)["reason"] == "toy rollback injection"
    assert cli(*authority, "status", scope, family) == pointer
    assert cli(*shadow, "status", session_id) == promoted
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("DROP TRIGGER toy_fail")
    assert cli(*authority, "rollback", session_id, "--trust-policy", policy_file, "--confirm",
               payload=rollback)["status"] == "rolled_back"
    pointer = cli(*authority, "status", scope, family)
    assert (pointer["candidate_hash"], pointer["version"]) == (incumbent, 3)
    with closing(sqlite3.connect(db_path)) as db:
        for operation, signed, kind in (("toy-cutover", cutover, "promoted"), ("toy-rollback", rollback, "rolled_back")):
            event, projected, approval = db.execute(
                "SELECT e.payload, o.payload, a.binding FROM promotion_events e "
                "JOIN outbox o USING (operation_id) JOIN approvals a USING (approval_id) WHERE e.operation_id = ?",
                (operation,),
            ).fetchone()
            assert event == projected
            assert json.loads(event)["kind"] == kind
            assert json.loads(approval)["shadow_approval"] == signed

    destination = tmp_path / "authorized" / "candidate"
    source_before = {p.relative_to(pack): hashlib.sha256(p.read_bytes()).digest()
                     for p in pack.rglob("*") if p.is_file()}
    export = ("export-mycevo-candidate", pack, "--redacted-v2", "--output-dir", destination,
              "--trusted-key", public)
    assert cli(*export, "--allow-dest", tmp_path / "other", status=2)["promotion_performed"] is False
    assert not destination.exists()
    result = cli(*export, "--allow-dest", tmp_path / "other", "--allow-dest", destination.parent)
    assert result["promotion_performed"] is False
    assert result["signature_status"] == "verified"
    assert result["pack_digest"] == digest
    assert (result["candidate_hash"], result["parent_hash"]) == (candidate, incumbent)
    assert [path.name for path in destination.iterdir()] == ["candidate.json"]
    exported = (destination / "candidate.json").read_text()
    for secret in ("toy-private", "TOY", "raw_trades", "holdout_details", "strategy", "window_start",
                   "toy-reviewer", str(tmp_path), "min_trading_days"):
        assert secret not in exported
    assert source_before == {p.relative_to(pack): hashlib.sha256(p.read_bytes()).digest()
                             for p in pack.rglob("*") if p.is_file()}
    assert cli(*authority, "status", scope, family) == pointer
