from __future__ import annotations

import json
import re
import shlex
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from smartmoney_cub_harness.decision import derive_decision
from smartmoney_cub_harness.manifest import validate_run_manifest
from smartmoney_cub_harness.process_isolation import ProcessIsolation, prepare_isolation
from smartmoney_cub_harness.run_envelope import build_run_envelope, validate_run_envelope
from smartmoney_cub_harness.safety import redact
from smartmoney_cub_harness.schemas import MANIFEST_SCHEMA, SAFETY_DECLARATION
from smartmoney_cub_harness.task_ledger import Task, TaskLedger

SELECTION_SYSTEM_VERSION = "toy_offline_v0.1"
SELECTION_SYSTEM_REFS = ["examples/toy_strategy/README.md"]


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip())
    return cleaned.strip("._") or "command"


def safe_command_name(value: object) -> str:
    return safe_name(str(redact(str(value))))


def parse_command(value: str) -> dict[str, Any]:
    if "=" in value and not value.split("=", 1)[0].strip().count(" "):
        name, raw_argv = value.split("=", 1)
        argv = [part for part in raw_argv.split("|") if part]
        if not name or not argv:
            raise ValueError("command must include name and at least one argv part")
        return {"name": safe_command_name(name), "argv": argv}
    argv = shlex.split(value)
    if not argv:
        raise ValueError("command cannot be empty")
    name = Path(argv[1]).stem if len(argv) > 1 else Path(argv[0]).stem
    return {"name": safe_command_name(name), "argv": argv}


def get_command_preset(name: str) -> list[dict[str, Any]]:
    if name in {"toy", "after-close"}:
        return [
            {
                "name": "toy_strategy",
                "argv": [sys.executable, "-m", "smartmoney_cub_harness.toy_strategy"],
            }
        ]
    raise ValueError(f"unknown command preset: {name}")


def normalize_argv(argv: list[str]) -> list[str]:
    if argv and argv[0].lower() in {"python", "python3"}:
        return [sys.executable, *argv[1:]]
    return argv


def run_command(isolation: ProcessIsolation, command: dict[str, Any], timeout_seconds: int) -> dict[str, Any]:
    name = safe_command_name(command["name"])
    argv = normalize_argv([str(part) for part in command["argv"]])
    started_at = now_iso()
    started = time.monotonic_ns()
    result = isolation.execute(argv, timeout_seconds)
    finished = time.monotonic_ns()
    return {
        "name": name,
        "argv": argv,
        "started_at": started_at,
        "finished_at": now_iso(),
        "started_monotonic_ns": started,
        "finished_monotonic_ns": finished,
        "duration_ms": (finished - started) / 1_000_000,
        **result,
    }


def unique_run_dir(root: Path, decision_time: str, mode: str, sandbox: bool = False) -> Path:
    dt = parse_iso(decision_time)
    day = dt.strftime("%Y%m%d")
    stem = f"{dt.strftime('%Y%m%d_%H%M%S')}-{safe_name(mode)}"
    parent = root / "tmp" / "sandbox" / day if sandbox else root / "runs" / day
    base = parent / stem
    try:
        base.mkdir(parents=True, exist_ok=False)
        return base
    except FileExistsError:
        pass
    for index in range(2, 1000):
        candidate = parent / f"{stem}-{index}"
        try:
            candidate.mkdir(parents=True, exist_ok=False)
            return candidate
        except FileExistsError:
            continue
    raise RuntimeError(f"too many run directories for {stem}")


def capture_run(
    root: str | Path,
    mode: str,
    commands: list[dict[str, Any]],
    decision_time: str | None = None,
    timeout_seconds: int = 300,
    sandbox: bool = False,
    agent_name: str = "external-agent",
    agent_version: str | None = None,
    agent_interface: str = "command",
    *,
    task_root: str | Path | None = None,
    parent_task: Task | None = None,
) -> dict[str, Any]:
    root_path = Path(root).expanduser().resolve()
    ledger = parent_task.ledger if parent_task else TaskLedger(task_root or root_path)
    with ledger.start(
        "capture-run",
        execution_id=parent_task.execution_id if parent_task else None,
        parent_task_id=parent_task.task_id if parent_task else None,
    ) as task:
        return _capture_run(
            task, root_path, mode, commands, decision_time, timeout_seconds,
            sandbox, agent_name, agent_version, agent_interface,
        )


def _capture_run(
    task: Task,
    root_path: Path,
    mode: str,
    commands: list[dict[str, Any]],
    decision_time: str | None,
    timeout_seconds: int,
    sandbox: bool,
    agent_name: str,
    agent_version: str | None,
    agent_interface: str,
) -> dict[str, Any]:
    with task.step("prepare_run"):
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        run_dir = unique_run_dir(root_path, decision_time or now_iso(), mode, sandbox=sandbox)
        artifact_dir = run_dir / "artifacts"
        artifact_dir.mkdir()
    task.checkpoint("run_reserved", run_id=run_dir.name, run_dir=task.ledger.display_path(run_dir))

    with task.step("probe_isolation"):
        isolation = prepare_isolation(root_path, run_dir, timeout_seconds)
    command_results = []
    used_artifact_names: set[str] = set()
    for attempt, command in enumerate(commands, start=1):
        base_name = safe_command_name(command["name"])
        artifact_name = base_name
        suffix = attempt
        while artifact_name in used_artifact_names:
            artifact_name = f"{base_name}-{suffix}"
            suffix += 1
        used_artifact_names.add(artifact_name)
        stderr_path = artifact_dir / f"{artifact_name}.stderr.txt"
        with task.step(f"command:{artifact_name}") as step:
            result = run_command(isolation, command, timeout_seconds)
            result["artifact_name"] = artifact_name
            if result["returncode"]:
                failure = result["failure"]
                failure.update(returncode=result["returncode"], stderr_path=f"artifacts/{stderr_path.name}")
                step.mark("failed", {**failure, "stderr_path": task.ledger.display_path(stderr_path)})
            for stream in ("stdout", "stderr"):
                (artifact_dir / f"{artifact_name}.{stream}.txt").write_text(
                    str(redact(result[stream])), encoding="utf-8"
                )
            meta = {key: value for key, value in result.items() if key not in {"stdout", "stderr"}}
            (artifact_dir / f"{artifact_name}.meta.json").write_text(
                json.dumps(redact(meta), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        command_results.append(result)
        task.checkpoint(
            "command_recorded", run_id=run_dir.name, run_dir=task.ledger.display_path(run_dir), attempt=attempt
        )

    effective_decision_time = decision_time or now_iso()
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "run_id": run_dir.name,
        "execution_id": task.execution_id,
        "decision_time": effective_decision_time,
        "mode": mode,
        "safety": SAFETY_DECLARATION,
        "selection_system_version": SELECTION_SYSTEM_VERSION,
        "selection_system_refs": SELECTION_SYSTEM_REFS,
        "data_sources": [
            {
                "name": item["name"],
                "fetch_time": effective_decision_time,
                "available_at": effective_decision_time,
                "data_quality_flag": "ok" if item["returncode"] == 0 else "error",
                "artifact_stdout": f"artifacts/{item['artifact_name']}.stdout.txt",
                "artifact_stderr": f"artifacts/{item['artifact_name']}.stderr.txt",
                "artifact_meta": f"artifacts/{item['artifact_name']}.meta.json",
            }
            for item in command_results
        ],
    }
    with task.step("validate_manifest") as step:
        manifest_validation = validate_run_manifest(manifest)
        if not manifest_validation["ok"]:
            reason = {"code": "validation_failed", "errors": manifest_validation["errors"]}
            step.mark("failed", reason)
            task.mark("blocked", reason)
    with task.step("derive_decision"):
        decision = derive_decision(mode, command_results, effective_decision_time)
    decision["run_id"] = manifest["run_id"]
    decision["execution_id"] = task.execution_id
    decision["decision_time"] = effective_decision_time
    run_envelope = build_run_envelope(
        run_id=manifest["run_id"],
        execution_id=task.execution_id,
        decision_time=effective_decision_time,
        mode=mode,
        commands=commands,
        command_results=command_results,
        agent_name=agent_name,
        agent_version=agent_version,
        agent_interface=agent_interface,
        isolation_verification=isolation.verification,
    )
    with task.step("validate_envelope") as step:
        check = validate_run_envelope(run_envelope)
        if not check["valid"]:
            reason = {"code": "validation_failed", "errors": check["errors"]}
            step.mark("failed", reason)
            task.mark("blocked", reason)

    with task.step("write_artifacts"):
        _write_run_artifacts(run_dir, manifest, manifest_validation, run_envelope, decision)
    task.checkpoint("artifacts_written", run_id=run_dir.name, run_dir=task.ledger.display_path(run_dir))
    if task.status != "blocked" and run_envelope["failure_count"]:
        failures = [
            {**result["failure"], "stderr_path": task.ledger.display_path(run_dir / result["failure"]["stderr_path"])}
            for result in command_results if result.get("failure")
        ]
        task.mark(run_envelope["status"], {"code": "command_failures", "commands": failures})

    return {
        "task_id": task.task_id,
        "execution_id": task.execution_id,
        "run_dir": str(run_dir),
        "manifest": redact(manifest),
        "manifest_validation": redact(manifest_validation),
        "run_envelope": run_envelope,
        "decision": redact(decision),
        "commands": [redact({k: v for k, v in item.items() if k not in {"stdout", "stderr"}}) for item in command_results],
    }


def _write_run_artifacts(
    run_dir: Path,
    manifest: dict[str, Any],
    manifest_validation: dict[str, Any],
    run_envelope: dict[str, Any],
    decision: dict[str, Any],
) -> None:
    (run_dir / "run_manifest.json").write_text(
        json.dumps(redact(manifest), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (run_dir / "manifest_validation.json").write_text(
        json.dumps(redact(manifest_validation), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (run_dir / "run_envelope.json").write_text(
        json.dumps(run_envelope, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (run_dir / "decision.json").write_text(
        json.dumps(redact(decision), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
