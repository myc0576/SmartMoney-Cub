"""Durable task and step records for the local harness."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from smartmoney_cub_harness.safety import redact, valid_execution_id
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION

if os.name == "posix":
    import fcntl
else:
    fcntl = None

TaskStatus = Literal["queued", "running", "completed", "failed", "blocked", "cancelled", "pending_review"]
SCHEMA = """
CREATE TABLE IF NOT EXISTS task_entries (
    task_id TEXT PRIMARY KEY,
    parent_task_id TEXT REFERENCES task_entries(task_id),
    is_step INTEGER NOT NULL,
    name TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('queued', 'running', 'completed', 'failed', 'blocked', 'cancelled', 'pending_review')
    ),
    owner_pid INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    started_monotonic_ns INTEGER,
    finished_monotonic_ns INTEGER,
    duration_ms REAL,
    failure TEXT,
    checkpoint TEXT,
    recovery_mode TEXT
);
CREATE INDEX IF NOT EXISTS task_parent ON task_entries(parent_task_id);
CREATE INDEX IF NOT EXISTS task_status ON task_entries(status, is_step);
"""


def new_execution_id() -> str:
    return str(uuid.uuid4())


def run_ledger_root(run_dir: Path) -> Path:
    for parent in run_dir.resolve().parents:
        if parent.name == "runs":
            return parent.parent
        if parent.name == "sandbox" and parent.parent.name == "tmp":
            return parent.parent.parent
        if parent.name == "cases" and (parent.parent / "loop_state.json").is_file():
            return parent.parent.parent
    return run_dir.parent


def exception_failure(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, KeyboardInterrupt):
        code = "interrupted_by_user"
    elif isinstance(exc, TimeoutError):
        code = "timeout"
    elif isinstance(exc, ValueError):
        code = "validation_failed"
    else:
        code = "exception"
    failure = {"code": code, "exception_type": type(exc).__name__}
    if isinstance(exc, OSError) and exc.errno is not None:
        failure["errno"] = exc.errno
    return failure


def _json(value: object) -> str | None:
    return None if value is None else json.dumps(redact(value), ensure_ascii=False, sort_keys=True)


def _process_exited(pid: int) -> bool:
    if os.name != "posix" or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


@dataclass
class Task:
    ledger: TaskLedger
    task_id: str
    execution_id: str
    status: TaskStatus = "completed"
    failure: dict[str, Any] | None = None

    def mark(self, status: TaskStatus, failure: dict[str, Any] | None = None) -> None:
        self.status = status
        self.failure = failure

    def checkpoint(self, stage: str, *, recovery_mode: str | None = None, **metadata: Any) -> None:
        self.ledger._write(
            "UPDATE task_entries SET checkpoint = ?, recovery_mode = COALESCE(?, recovery_mode) WHERE task_id = ?",
            (_json({"stage": stage, **metadata}), recovery_mode, self.task_id),
        )

    def bind_execution(self, execution_id: object) -> None:
        if valid_execution_id(execution_id):
            self.execution_id = str(execution_id)
            self.ledger._write(
                "UPDATE task_entries SET execution_id = ? WHERE task_id = ? OR parent_task_id = ?",
                (self.execution_id, self.task_id, self.task_id),
            )

    def step(self, name: str):
        return self.ledger.start(name, execution_id=self.execution_id, parent_task_id=self.task_id, is_step=True)


class TaskLedger:
    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        self.path = self.root / "state" / "tasks.sqlite3"
        self._owners = self.path.parent / "task-owners"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The ledger can describe private local artifacts, so create it with restricted permissions.
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with closing(self._connect()) as db:
            db.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def _write(self, statement: str, values: tuple[Any, ...]) -> None:
        with closing(self._connect()) as db, db:
            db.execute(statement, values)

    def display_path(self, path: Path) -> str:
        resolved = path.resolve()
        if resolved.is_relative_to(self.root):
            return resolved.relative_to(self.root).as_posix()
        return str(redact(str(resolved)))

    @contextmanager
    def _owner_lease(self, task_id: str) -> Iterator[None]:
        if fcntl is None:
            yield
            return
        self._owners.mkdir(mode=0o700, exist_ok=True)
        path = self._owners / task_id
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)
            path.unlink(missing_ok=True)

    @contextmanager
    def start(
        self,
        name: str,
        *,
        execution_id: str | None = None,
        parent_task_id: str | None = None,
        is_step: bool = False,
    ) -> Iterator[Task]:
        task = Task(self, new_execution_id(), execution_id or new_execution_id())
        with self._owner_lease(task.task_id):
            with self._track(task, name, parent_task_id, is_step):
                yield task

    @contextmanager
    def _track(self, task: Task, name: str, parent_task_id: str | None, is_step: bool) -> Iterator[None]:
        self._write(
            """INSERT INTO task_entries
               (task_id, parent_task_id, is_step, name, execution_id, status, owner_pid, created_at, recovery_mode)
               VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
            (task.task_id, parent_task_id, is_step, name, task.execution_id, os.getpid(),
             datetime.now(timezone.utc).isoformat(), None if is_step else "rerun"),
        )
        started = time.monotonic_ns()
        self._write(
            "UPDATE task_entries SET status = 'running', started_monotonic_ns = ? WHERE task_id = ?",
            (started, task.task_id),
        )
        try:
            yield
        except BaseException as exc:
            failure = exception_failure(exc)
            if isinstance(exc, KeyboardInterrupt):
                task.mark("cancelled", failure)
            elif task.status in {"failed", "blocked"}:
                task.mark(task.status, {**failure, **(task.failure or {})})
            else:
                task.mark("failed", failure)
            raise
        finally:
            finished = time.monotonic_ns()
            self._write(
                """UPDATE task_entries SET status = ?, finished_monotonic_ns = ?, duration_ms = ?, failure = ?
                   WHERE task_id = ?""",
                (task.status, finished, (finished - started) / 1_000_000, _json(task.failure), task.task_id),
            )

    def _reconcile_interrupted(self) -> None:
        # An abrupt exit releases the kernel lease without supplying an exact finish time.
        with closing(self._connect()) as db:
            owners = db.execute(
                "SELECT task_id, owner_pid FROM task_entries WHERE status IN ('queued', 'running')"
            ).fetchall()
        interrupted = []
        for row in owners:
            task_id = row["task_id"]
            if not valid_execution_id(task_id):
                continue
            lease = self._owners / task_id
            if fcntl is not None:
                try:
                    with lease.open("rb") as held:
                        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        interrupted.append(task_id)
                except BlockingIOError:
                    continue
                except FileNotFoundError:
                    if _process_exited(row["owner_pid"]):
                        interrupted.append(task_id)
            elif _process_exited(row["owner_pid"]):
                interrupted.append(task_id)
        with closing(self._connect()) as db, db:
            db.executemany(
                """UPDATE task_entries SET status = 'failed', failure = ?
                   WHERE task_id = ? AND status IN ('queued', 'running')""",
                [(_json({"code": "process_interrupted"}), task_id) for task_id in interrupted],
            )
        for task_id in interrupted:
            (self._owners / task_id).unlink(missing_ok=True)

    @staticmethod
    def _record(row: sqlite3.Row) -> dict[str, Any]:
        record = dict(row)
        record.pop("is_step")
        for field in ("failure", "checkpoint"):
            record[field] = json.loads(record[field]) if record[field] else None
        record["recoverable"] = bool(
            record["recovery_mode"] in {"rerun", "resume_self_evolve"}
            and (
                record["status"] in {"failed", "blocked", "cancelled"}
                or (
                    record["status"] == "pending_review"
                    and (record["failure"] or {}).get("code") != "human_confirmation_required"
                )
            )
        )
        record["safety"] = SAFETY_DECLARATION
        return record

    def list_tasks(self, *, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        self._reconcile_interrupted()
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT * FROM task_entries WHERE is_step = 0 AND (? IS NULL OR status = ?)
                   ORDER BY rowid DESC LIMIT ?""",
                (status, status, limit),
            )
            return [self._record(row) for row in rows]

    def show_task(self, task_id: str) -> dict[str, Any] | None:
        self._reconcile_interrupted()
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM task_entries WHERE task_id = ? AND is_step = 0", (task_id,)).fetchone()
            if row is None:
                return None
            children = db.execute("SELECT * FROM task_entries WHERE parent_task_id = ? ORDER BY rowid", (task_id,))
            result = self._record(row)
            result["steps"] = []
            result["child_tasks"] = []
            for child in children:
                key = "steps" if child["is_step"] else "child_tasks"
                result[key].append(self._record(child))
            return result
