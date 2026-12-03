from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from smartmoney_cub_harness.process_isolation import ISOLATION_CHECKS
from smartmoney_cub_harness.safety import SHA256_RE, is_relative_artifact_path, redact, valid_execution_id
from smartmoney_cub_harness.schemas import RUN_ENVELOPE_SCHEMA, SAFETY_DECLARATION


PERMISSION_SCOPE = {
    "network": False,
    "broker_access": False,
    "account_mutation": False,
    "order": False,
    "cancel": False,
    "trade": False,
    "embedded_llm": False,
    "writes": "run_directory_only",
    "enforcement": "declarative",
    "verified": False,
}
RUN_ENVELOPE_FIELDS = {
    "schema",
    "run_id",
    "decision_time",
    "mode",
    "safety",
    "agent",
    "input_snapshot_sha256",
    "tool_calls",
    "output_evidence",
    "failure_count",
    "trailing_consecutive_failure_count",
    "status",
    "permission_scope",
    "champion_mutated",
    "core_rules_mutated",
}
AGENT_FIELDS = {"name", "version", "interface"}
TOOL_CALL_FIELDS = {
    "name",
    "started_at",
    "finished_at",
    "returncode",
    "timed_out",
    "status",
    "attempt",
    "evidence",
}
EVIDENCE_FIELDS = {"stdout", "stderr", "metadata"}
TIMING_FIELDS = {"started_monotonic_ns", "finished_monotonic_ns", "duration_ms"}
COMMAND_ISOLATION_FIELDS = {"os_sandbox_activated", "rlimits_applied"}
PERMISSION_SCOPE_DETAILS = {"enforcement_mode", "isolation_evidence"}


def _canonical_sha256(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _is_non_empty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_iso_datetime(value: object) -> bool:
    if not _is_non_empty_string(value):
        return False
    if "T" not in value and "t" not in value:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def _actual_tool_status(returncode: int, timed_out: bool) -> str:
    return "succeeded" if returncode == 0 and not timed_out else "failed"


def _failure_state(tool_calls: list[dict[str, Any]]) -> tuple[int, int, str]:
    failure_count = sum(call.get("status") == "failed" for call in tool_calls)
    trailing_failure_count = 0
    for call in reversed(tool_calls):
        if call.get("status") != "failed":
            break
        trailing_failure_count += 1
    status = (
        "completed"
        if failure_count == 0
        else "blocked"
        if trailing_failure_count >= 3
        else "pending_review"
    )
    return failure_count, trailing_failure_count, status


def build_run_envelope(
    *,
    run_id: str,
    execution_id: str | None = None,
    decision_time: str,
    mode: str,
    commands: list[dict[str, Any]],
    command_results: list[dict[str, Any]],
    agent_name: str = "external-agent",
    agent_version: str | None = None,
    agent_interface: str = "command",
    isolation_verification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    redacted_commands = redact(commands)
    agent = {"name": agent_name, "version": agent_version, "interface": agent_interface}
    tool_calls: list[dict[str, Any]] = []
    output_evidence: list[str] = []
    for attempt, result in enumerate(command_results, start=1):
        name = str(redact(str(result["name"])))
        artifact_name = str(redact(str(result.get("artifact_name", name))))
        returncode = result["returncode"]
        timed_out = bool(result.get("timed_out", False))
        evidence = {
            "stdout": f"artifacts/{artifact_name}.stdout.txt",
            "stderr": f"artifacts/{artifact_name}.stderr.txt",
            "metadata": f"artifacts/{artifact_name}.meta.json",
        }
        tool_calls.append(
            {
                "name": name,
                "started_at": result["started_at"],
                "finished_at": result["finished_at"],
                "returncode": returncode,
                "timed_out": timed_out,
                "status": _actual_tool_status(returncode, timed_out),
                "attempt": attempt,
                "evidence": evidence,
                **{key: result[key] for key in TIMING_FIELDS | COMMAND_ISOLATION_FIELDS if key in result},
            }
        )
        if result.get("failure"):
            tool_calls[-1]["failure"] = redact(result["failure"])
        output_evidence.extend(evidence.values())

    failure_count, trailing_failure_count, status = _failure_state(tool_calls)

    envelope = {
        "schema": RUN_ENVELOPE_SCHEMA,
        "run_id": run_id,
        "decision_time": decision_time,
        "mode": mode,
        "safety": SAFETY_DECLARATION,
        "agent": redact(agent),
        "input_snapshot_sha256": _canonical_sha256(redacted_commands),
        "tool_calls": tool_calls,
        "output_evidence": output_evidence,
        "failure_count": failure_count,
        "trailing_consecutive_failure_count": trailing_failure_count,
        "status": status,
        "permission_scope": dict(PERMISSION_SCOPE),
        "champion_mutated": False,
        "core_rules_mutated": False,
    }
    if execution_id is not None:
        envelope["execution_id"] = execution_id
    if isolation_verification is not None:
        verified = bool(tool_calls) and all(
            call.get("os_sandbox_activated") is True and call.get("rlimits_applied") is True for call in tool_calls
        ) and all(isolation_verification.get(check) is True for check in ISOLATION_CHECKS)
        enforcement = "os_sandbox" if verified else "declarative"
        evidence = isolation_verification if verified else {
            "reason": isolation_verification.get("reason", "command_isolation_unconfirmed"),
            "env_sanitized": True,
            "rlimits_applied": bool(tool_calls) and all(call.get("rlimits_applied") is True for call in tool_calls),
        }
        envelope["permission_scope"].update(
            enforcement=enforcement, enforcement_mode=enforcement, verified=verified, isolation_evidence=evidence,
        )
        envelope["permission_scope_verified"] = verified
    return envelope


def _validate_isolation(envelope: dict[str, Any], permissions: dict[str, Any], errors: list[str]) -> bool:
    expanded = bool(PERMISSION_SCOPE_DETAILS.intersection(permissions)) or "permission_scope_verified" in envelope
    expected = set(PERMISSION_SCOPE) | (PERMISSION_SCOPE_DETAILS if expanded else set())
    if set(permissions) != expected:
        errors.append("permission_scope fields do not match schema")
    mode = permissions.get("enforcement_mode", "declarative")
    if mode not in ("declarative", "os_sandbox"):
        errors.append("permission_scope.enforcement_mode is invalid")
    if permissions.get("enforcement") != mode:
        errors.append(f"permission_scope.enforcement must be {mode}")
    expected_verified = mode == "os_sandbox"
    if permissions.get("verified") is not expected_verified:
        errors.append(f"permission_scope.verified must be {str(expected_verified).lower()}")
    if expanded and envelope.get("permission_scope_verified") is not expected_verified:
        errors.append("permission_scope_verified must agree with enforcement_mode")
    evidence = permissions.get("isolation_evidence")
    if expanded and not isinstance(evidence, dict):
        errors.append("permission_scope.isolation_evidence must be an object")
    if expected_verified and isinstance(evidence, dict):
        digest = evidence.get("profile_sha256")
        if not (
            evidence.get("backend") in ("sandbox-exec", "bwrap")
            and isinstance(digest, str) and SHA256_RE.fullmatch(digest)
            and _is_non_empty_string(evidence.get("profile_summary"))
            and all(evidence.get(check) is True for check in ISOLATION_CHECKS)
        ):
            errors.append("permission_scope.isolation_evidence is incomplete")
    return expected_verified


def validate_run_envelope(envelope: object) -> dict[str, Any]:
    if not isinstance(envelope, dict):
        return {
            "valid": False,
            "errors": ["run envelope must be an object"],
            "permission_scope_verified": False,
            "safety": SAFETY_DECLARATION,
        }
    errors: list[str] = []
    if set(envelope) - {"execution_id", "permission_scope_verified"} != RUN_ENVELOPE_FIELDS:
        errors.append("run envelope fields do not match schema")
    if "execution_id" in envelope and not valid_execution_id(envelope["execution_id"]):
        errors.append("execution_id must be a UUID")
    if envelope.get("schema") != RUN_ENVELOPE_SCHEMA:
        errors.append(f"schema must be {RUN_ENVELOPE_SCHEMA}")
    if not _is_non_empty_string(envelope.get("run_id")):
        errors.append("run_id must be a non-empty string")
    if not _is_iso_datetime(envelope.get("decision_time")):
        errors.append("decision_time must be an ISO-8601 timestamp")
    if not _is_non_empty_string(envelope.get("mode")):
        errors.append("mode must be a non-empty string")
    agent = envelope.get("agent")
    if not (
        isinstance(agent, dict)
        and set(agent) == AGENT_FIELDS
        and _is_non_empty_string(agent.get("name"))
        and (agent.get("version") is None or isinstance(agent.get("version"), str))
        and _is_non_empty_string(agent.get("interface"))
    ):
        errors.append("agent must contain non-empty name and interface strings")
    input_hash = envelope.get("input_snapshot_sha256")
    if not isinstance(input_hash, str) or re.fullmatch(r"[0-9a-fA-F]{64}", input_hash) is None:
        errors.append("input_snapshot_sha256 must be 64 hexadecimal characters")
    raw_tool_calls = envelope.get("tool_calls")
    if not isinstance(raw_tool_calls, list):
        errors.append("tool_calls must be a list")
    tool_calls = raw_tool_calls if isinstance(raw_tool_calls, list) else []
    raw_output_evidence = envelope.get("output_evidence")
    if not isinstance(raw_output_evidence, list):
        errors.append("output_evidence must be a list")
    output_evidence = raw_output_evidence if isinstance(raw_output_evidence, list) else []
    if envelope.get("safety") != SAFETY_DECLARATION:
        errors.append("safety declaration is missing or invalid")
    if envelope.get("status") not in ("completed", "pending_review", "blocked"):
        errors.append(f"unsupported workflow status: {envelope.get('status')}")
    for field in ("champion_mutated", "core_rules_mutated"):
        if envelope.get(field) is not False:
            errors.append(f"{field} must be false")
    raw_permissions = envelope.get("permission_scope")
    if not isinstance(raw_permissions, dict):
        errors.append("permission_scope must be an object")
    permissions = raw_permissions if isinstance(raw_permissions, dict) else {}
    for field in (
        "network",
        "broker_access",
        "account_mutation",
        "order",
        "cancel",
        "trade",
        "embedded_llm",
    ):
        if permissions.get(field) is not False:
            errors.append(f"permission_scope.{field} must be false")
    if permissions.get("writes") != "run_directory_only":
        errors.append("permission_scope.writes must be run_directory_only")
    verified = _validate_isolation(envelope, permissions, errors)
    if verified and not tool_calls:
        errors.append("permission_scope.verified requires at least one sandboxed tool call")
    evidence_paths: list[str] = []
    reconciled_tool_calls: list[dict[str, str]] = []
    for index, call in enumerate(tool_calls):
        prefix = f"tool_calls[{index}]"
        if not isinstance(call, dict):
            errors.append(f"{prefix} must be an object")
            continue
        if set(call) - TIMING_FIELDS - COMMAND_ISOLATION_FIELDS - {"failure"} != TOOL_CALL_FIELDS:
            errors.append(f"{prefix} fields do not match schema")
        if TIMING_FIELDS.intersection(call):
            started = call.get("started_monotonic_ns")
            finished = call.get("finished_monotonic_ns")
            duration = call.get("duration_ms")
            if not (
                type(started) is int and type(finished) is int and 0 <= started <= finished
                and type(duration) in (int, float) and duration == (finished - started) / 1_000_000
            ):
                errors.append(f"{prefix} monotonic timing is invalid")
        for field in COMMAND_ISOLATION_FIELDS:
            if (field in call and not isinstance(call[field], bool)) or (verified and call.get(field) is not True):
                errors.append(f"{prefix}.{field} is invalid for the permission scope")

        for field in ("name", "started_at", "finished_at"):
            if not _is_non_empty_string(call.get(field)):
                errors.append(f"{prefix}.{field} is invalid")

        returncode = call.get("returncode")
        returncode_valid = isinstance(returncode, int) and not isinstance(returncode, bool)
        if not returncode_valid:
            errors.append(f"{prefix}.returncode is invalid")

        timed_out = call.get("timed_out")
        timed_out_valid = isinstance(timed_out, bool)
        if not timed_out_valid:
            errors.append(f"{prefix}.timed_out is invalid")

        attempt = call.get("attempt")
        if not (isinstance(attempt, int) and not isinstance(attempt, bool) and attempt > 0):
            errors.append(f"{prefix}.attempt is invalid")

        claimed_status = call.get("status")
        status_valid = isinstance(claimed_status, str) and claimed_status in {"succeeded", "failed"}
        if not status_valid:
            errors.append(f"{prefix}.status is invalid")

        evidence = call.get("evidence")
        evidence_valid = (
            isinstance(evidence, dict)
            and set(evidence) == EVIDENCE_FIELDS
            and all(is_relative_artifact_path(evidence.get(field)) for field in EVIDENCE_FIELDS)
        )
        if not evidence_valid:
            errors.append(
                f"{prefix}.evidence must contain relative string stdout, stderr, and metadata paths"
            )
            if isinstance(evidence, dict) and any(
                not is_relative_artifact_path(evidence.get(field))
                for field in ("stdout", "stderr", "metadata")
            ):
                errors.append("tool_calls evidence paths must be relative")
        else:
            evidence_paths.extend(evidence[field] for field in ("stdout", "stderr", "metadata"))

        if "failure" in call:
            failure = call["failure"]
            if not (
                isinstance(failure, dict) and _is_non_empty_string(failure.get("code"))
                and evidence_valid and failure.get("stderr_path") == evidence["stderr"]
                and failure.get("returncode") == returncode
            ):
                errors.append(f"{prefix}.failure must reference the failed command and stderr artifact")

        if returncode_valid and timed_out_valid:
            actual_status = _actual_tool_status(returncode, timed_out)
            reconciled_tool_calls.append({"status": actual_status})
            if status_valid and claimed_status != actual_status:
                errors.append(f"{prefix}.status does not match returncode/timed_out")

    if any(not is_relative_artifact_path(path) for path in evidence_paths):
        errors.append("tool_calls evidence paths must be relative")
    if any(not is_relative_artifact_path(path) for path in output_evidence):
        errors.append("output_evidence paths must be relative strings")
    if output_evidence != evidence_paths:
        errors.append("output_evidence must exactly match tool call evidence paths")
    failure_count, trailing_failure_count, status = _failure_state(reconciled_tool_calls)
    for field in ("failure_count", "trailing_consecutive_failure_count"):
        value = envelope.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            errors.append(f"{field} must be a non-negative integer")
    if (
        envelope.get("failure_count") != failure_count
        or envelope.get("trailing_consecutive_failure_count") != trailing_failure_count
        or envelope.get("status") != status
    ):
        errors.append("failure counts and status do not match tool calls")
    return {
        "valid": not errors,
        "errors": errors,
        "permission_scope_verified": verified and not errors,
        "safety": SAFETY_DECLARATION,
    }
