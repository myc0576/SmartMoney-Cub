from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from smartmoney_cub_harness.cli import evaluate_run, main
from smartmoney_cub_harness.evidence_pack import build_evidence_pack, replay_evidence_pack
from smartmoney_cub_harness.loop import run_agent_loop
from smartmoney_cub_harness.outcome import build_outcome, resolve_price_source
from smartmoney_cub_harness.run_capture import capture_run, get_command_preset
from smartmoney_cub_harness.self_evolve import run_self_evolve
from smartmoney_cub_harness.task_ledger import TaskLedger
from test_self_evolve import write_private_csv

DECISION_TIME = "2026-06-01T15:31:00+08:00"


def _assert_timing(record: dict) -> None:
    assert record["started_monotonic_ns"] <= record["finished_monotonic_ns"]
    assert record["duration_ms"] == (record["finished_monotonic_ns"] - record["started_monotonic_ns"]) / 1_000_000


def test_cross_root_identity_and_shared_task_ledger(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    def capture(root: Path) -> dict:
        return capture_run(
            root, "after-close", get_command_preset("toy"), DECISION_TIME, sandbox=True, task_root=tmp_path,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = list(pool.map(capture, [tmp_path / "first", tmp_path / "second"]))
    assert runs[0]["manifest"]["run_id"] == runs[1]["manifest"]["run_id"]
    execution_ids = {run["execution_id"] for run in runs}
    assert len(execution_ids) == 2
    prices = resolve_price_source("smartmoney_cub_harness:data/sample_prices.json")
    for run in runs:
        assert run["execution_id"] == run["manifest"]["execution_id"] == run["run_envelope"]["execution_id"]
        build_outcome(run["run_dir"], horizon="d1", price_source=prices)
        evaluation = evaluate_run(run["run_dir"], task_root=tmp_path)
        assert evaluation["execution_id"] == run["execution_id"]
    output = tmp_path / "pack"
    pack = build_evidence_pack(output, [run["run_dir"] for run in runs], {"rule_id": "toy"})
    replay = replay_evidence_pack(output)
    assert replay["evidence_status"] == "verified"
    assert replay["execution_id"] == pack["execution_id"]
    assert {sample["execution_id"] for sample in pack["samples"]} == execution_ids
    assert {sample["execution_id"] for sample in replay["samples"]} == execution_ids
    assert len({sample["sample_id"] for sample in pack["samples"]}) == 2

    assert main(["list-tasks", "--root", str(tmp_path), "--status", "completed"]) == 0
    tasks = json.loads(capsys.readouterr().out)["tasks"]
    assert [task["name"] for task in tasks].count("capture-run") == 2
    assert {task["name"] for task in tasks} == {"capture-run", "evaluate-run", "build-evidence-pack", "replay-evidence-pack"}
    assert main(["show-task", runs[0]["task_id"], "--root", str(tmp_path)]) == 0
    detail = json.loads(capsys.readouterr().out)
    assert detail["checkpoint"]["stage"] == "artifacts_written"
    _assert_timing(detail)
    for step in detail["steps"]:
        _assert_timing(step)
        assert step["execution_id"] == runs[0]["execution_id"]


def test_external_failures_keep_errno_timeout_and_stderr(tmp_path: Path) -> None:
    run = capture_run(
        tmp_path, "after-close",
        [
            {"name": "missing", "argv": [str(tmp_path / "unavailable-toy-executable")]},
            {"name": "slow", "argv": [sys.executable, "-c", "import time; time.sleep(5)"]},
            {"name": "nonzero", "argv": [sys.executable, "-c", "raise SystemExit(7)"]},
        ],
        DECISION_TIME, timeout_seconds=1,
    )
    task = TaskLedger(tmp_path).show_task(run["task_id"])
    assert task["status"] == "blocked"
    assert task["recoverable"]
    failures = [step["failure"] for step in task["steps"] if step["name"].startswith("command:")]
    assert [failure["code"] for failure in failures] == ["launch_failed", "timeout", "nonzero_exit"]
    assert failures[0]["exception_type"] == "FileNotFoundError"
    assert failures[0]["errno"] == errno.ENOENT
    assert failures[0]["errno_name"] == "ENOENT"
    assert failures[1]["exception_type"] == "TimeoutExpired"
    assert [failure["returncode"] for failure in failures] == [127, 124, 7]
    assert all((tmp_path / failure["stderr_path"]).is_file() for failure in failures)
    assert run["run_envelope"]["champion_mutated"] is False


@pytest.mark.skipif(os.name != "posix", reason="kernel-backed task recovery requires POSIX")
def test_restart_recovers_interrupted_task_and_step(tmp_path: Path) -> None:
    code = """
import os
import sys
from smartmoney_cub_harness.task_ledger import TaskLedger
with TaskLedger(sys.argv[1]).start("self-evolve") as task:
    task.checkpoint("case_started", recovery_mode="resume_self_evolve", loop_id="toy-loop", case_index=3)
    with task.step("review_case:3"):
        os._exit(9)
"""
    child = subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=False)
    assert child.returncode == 9
    ledger = TaskLedger(tmp_path)
    task = ledger.show_task(ledger.list_tasks()[0]["task_id"])
    assert task["status"] == "failed"
    assert task["failure"] == {"code": "process_interrupted"}
    assert task["recoverable"] is True
    assert task["checkpoint"]["case_index"] == 3
    assert task["checkpoint"]["loop_id"] == "toy-loop"
    assert task["finished_monotonic_ns"] is None
    assert task["steps"][0]["status"] == "failed"
    assert task["steps"][0]["started_monotonic_ns"] is not None


def test_cancelled_and_validation_failed_tasks(tmp_path: Path) -> None:
    ledger = TaskLedger(tmp_path)
    with pytest.raises(KeyboardInterrupt), ledger.start("loop"):
        raise KeyboardInterrupt
    assert ledger.list_tasks(status="cancelled")[0]["failure"]["code"] == "interrupted_by_user"

    run = tmp_path / "bad-run"
    run.mkdir()
    (run / "decision.json").write_text("{", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        evaluate_run(run)
    failure = ledger.list_tasks(status="failed")[0]["failure"]
    assert failure == {"code": "validation_failed", "exception_type": "JSONDecodeError"}


def test_loop_and_resumed_evolution_share_execution_identity(tmp_path: Path) -> None:
    loop = run_agent_loop(root=tmp_path)
    ledger = TaskLedger(tmp_path)
    active_loop = ledger.show_task(loop["task_id"])
    assert active_loop["status"] == "completed"
    assert active_loop["child_tasks"][0]["execution_id"] == loop["execution_id"]
    assert active_loop["child_tasks"][0]["name"] == "capture-run"

    csv = tmp_path / "toy.csv"
    write_private_csv(csv, 2)
    evolution_root = tmp_path / "evolve"
    options = {
        "input_csv": csv, "max_iterations": 1, "time_budget_min": 1, "horizon": "d1",
        "state_root": evolution_root, "task_root": tmp_path,
    }
    previous = run_self_evolve(**options)
    unfinished = ledger.show_task(previous["task_id"])
    assert unfinished["status"] == "pending_review"
    assert unfinished["checkpoint"]["remaining_cases"] == 1
    assert unfinished["recoverable"] is True
    resumed = run_self_evolve(**options, resume=previous["loop_id"])
    assert resumed["task_id"] != previous["task_id"]
    assert resumed["execution_id"] == previous["execution_id"]
    assert resumed["completed_cases"] == 2
    assert resumed["champion_mutated"] is False
    manifests = sorted((evolution_root / resumed["loop_id"]).glob("cases/*/run_manifest.json"))
    lineage = [json.loads(path.read_bytes()) for path in manifests]
    assert {case["parent_execution_id"] for case in lineage} == {resumed["execution_id"]}
    assert len({case["execution_id"] for case in lineage}) == 2
