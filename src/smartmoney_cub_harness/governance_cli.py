"""CLI adapters for the offline RSI and local promotion workflow."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from pathlib import Path

from smartmoney_cub_harness.holdout_ledger import HoldoutLedger
from smartmoney_cub_harness.promotion_authority import PromotionAuthority
from smartmoney_cub_harness.rsi_engine import (
    RsiCandidateNode,
    RsiCostModel,
    RsiDataSlice,
    RsiRunPlan,
    RsiThresholds,
    resume_rsi_run,
    start_rsi_run,
)
from smartmoney_cub_harness.shadow_promotion import (
    ShadowObservation,
    ShadowPromotionStore,
    ShadowSpec,
    ShadowWindow,
    TrustedKeyEntry,
    TrustPolicy,
)

COMMANDS = {"rsi", "holdout", "promotion-authority", "shadow"}


def register_governance_commands(sub: argparse._SubParsersAction) -> None:
    rsi = sub.add_parser("rsi", help="Run or resume offline Dev evolution")
    actions = rsi.add_subparsers(dest="action", required=True)
    for action in ("run", "resume"):
        command = actions.add_parser(action)
        command.add_argument("journal", type=Path)
        command.add_argument("input", type=Path)
        command.add_argument("--max-steps", type=int)

    holdout = sub.add_parser("holdout", help="Manage sealed verifier reservations")
    holdout.add_argument("--root", type=Path, required=True)
    actions = holdout.add_subparsers(dest="action", required=True)
    for action in ("reserve", "lock-forward"):
        actions.add_parser(action).add_argument("input", type=Path)
    for action in ("query", "begin-read", "verdict"):
        command = actions.add_parser(action)
        command.add_argument("reservation_id")
        if action == "verdict":
            command.add_argument("input", type=Path)

    authority = sub.add_parser("promotion-authority", help="Review and govern local champion pointers")
    authority.add_argument("--root", type=Path, required=True)
    actions = authority.add_subparsers(dest="action", required=True)
    status = actions.add_parser("status")
    status.add_argument("scope")
    status.add_argument("family")
    for action in ("register", "evaluate", "bootstrap"):
        command = actions.add_parser(action)
        command.add_argument("input", type=Path)
        if action == "bootstrap":
            command.add_argument("--confirm", action="store_true")
    for action in ("approve", "rollback"):
        _signed_transition(actions.add_parser(action), include_policy=True)

    shadow = sub.add_parser("shadow", help="Run silent paired observations before promotion")
    shadow.add_argument("--root", type=Path, required=True)
    shadow.add_argument("--trust-policy", type=Path, required=True)
    actions = shadow.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start")
    start.add_argument("input", type=Path)
    status = actions.add_parser("status")
    status.add_argument("session_id")
    observe = actions.add_parser("observe")
    observe.add_argument("session_id")
    observe.add_argument("input", type=Path)
    for action in ("approve", "cutover", "rollback"):
        _signed_transition(actions.add_parser(action))


def _signed_transition(command: argparse.ArgumentParser, *, include_policy: bool = False) -> None:
    command.add_argument("session_id")
    command.add_argument("input", type=Path, help="An Ed25519-signed approval artifact")
    command.add_argument("--confirm", action="store_true")
    if include_policy:
        command.add_argument("--trust-policy", type=Path, required=True)


def _run_rsi(args: argparse.Namespace, payload: dict) -> dict:
    seed = RsiCandidateNode.from_strategy(payload["seed"])
    baseline = RsiCandidateNode.from_strategy(payload["baseline"])
    partition = payload["data"]
    data = RsiDataSlice.from_rows(partition["split_id"], partition["partition"], partition["rows"])
    fields = dict(payload["plan"])
    fields["thresholds"] = RsiThresholds(**fields.get("thresholds", {}))
    fields["costs"] = RsiCostModel(**fields.get("costs", {}))
    plan = RsiRunPlan(split_id=data.split_id, seed_candidate_hash=seed.candidate_hash,
                      parent_hash=seed.parent_hash, **fields)
    if args.max_steps is not None and args.max_steps < 0:
        raise ValueError("max_steps must be a nonnegative integer")
    if args.action == "run":
        start_rsi_run(args.journal, plan, seed, baseline, data)
    return asdict(resume_rsi_run(args.journal, plan, seed, baseline, data, max_steps=args.max_steps))


def _run_holdout(args: argparse.Namespace, payload: dict) -> dict:
    ledger = HoldoutLedger(args.root, initialize=args.action != "query")
    if args.action == "reserve":
        return ledger.reserve_holdout(**payload)
    if args.action == "lock-forward":
        return ledger.lock_forward_window(**payload)
    if args.action == "begin-read":
        return ledger.mark_reading_started(args.reservation_id)
    if args.action == "verdict":
        return ledger.record_verdict(args.reservation_id, payload)
    return ledger.get_reservation(args.reservation_id)


def _run_authority(args: argparse.Namespace, payload: dict) -> dict:
    if args.action == "bootstrap":
        if type(payload["expected_version"]) is not int or payload["expected_version"] != 0 or (
            payload["incumbent_hash"] is not None
        ):
            raise ValueError("bootstrap_requires_vacant_champion")
    authority = PromotionAuthority(args.root, enable_writes=args.action != "status", initialize=False)
    if args.action == "status":
        return authority.get_champion(scope=args.scope, family=args.family)
    if args.action == "register":
        return authority.register_immutable_candidate(**payload)
    if args.action == "evaluate":
        return authority.record_evaluation(**payload)
    return authority.approve_promotion(**payload)


def _run_shadow(args: argparse.Namespace, payload: dict, policy_json: dict) -> dict:
    policy = TrustPolicy(tuple(TrustedKeyEntry(**entry) for entry in policy_json["keys"]))
    mutates_champion = args.action in {"cutover", "rollback"}
    authority = PromotionAuthority(args.root, enable_writes=mutates_champion, initialize=False)
    writer = authority.write_shadow_champion if mutates_champion else None
    store = ShadowPromotionStore(authority.path, policy, writer, initialize=args.action != "status")
    if args.action == "start":
        fields = dict(payload["spec"])
        fields["window"] = ShadowWindow(**fields["window"])
        return asdict(store.create_session(ShadowSpec(**fields), payload["artifact"]))
    if args.action == "status":
        return asdict(store.get_session(args.session_id))
    if args.action == "observe":
        return asdict(store.record_observation(args.session_id, ShadowObservation(**payload)))
    transition = {
        "approve": store.approve_shadow, "cutover": store.cutover, "rollback": store.rollback,
    }[args.action]
    return asdict(transition(args.session_id, payload, confirm=args.confirm))


def run_governance_command(args: argparse.Namespace, read_json) -> dict:
    if hasattr(args, "confirm") and not args.confirm:
        raise ValueError("explicit_confirmation_required")
    payload = read_json(args.input) if hasattr(args, "input") else {}
    if not isinstance(payload, dict):
        raise ValueError("expected a JSON input object")
    if args.command == "rsi":
        return _run_rsi(args, payload)
    if args.command == "holdout":
        return _run_holdout(args, payload)
    if hasattr(args, "trust_policy"):
        return _run_shadow(args, payload, read_json(args.trust_policy))
    return _run_authority(args, payload)
