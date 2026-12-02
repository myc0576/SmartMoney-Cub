from __future__ import annotations

import multiprocessing
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from smartmoney_cub_harness.trader.api.service import TraderService
from smartmoney_cub_harness.trader.auth.identity import LOCAL_CONTEXT
from smartmoney_cub_harness.trader.storage import open_store


def _bars() -> list[dict[str, object]]:
    return [
        {
            "symbol": "TOY-REPLAY",
            "interval": "1d",
            "open_time": f"2026-09-{day:02d}",
            "open": 10.0 + day,
            "high": 11.0 + day,
            "low": 9.0 + day,
            "close": 10.5 + day,
            "volume": 100.0,
        }
        for day in range(1, 5)
    ]


def _hold_replay_guard(root: str, entered, release) -> None:
    store = open_store(root, mode="local")
    service = TraderService(store, resume_watch=False)
    try:
        with service._replay_guard():
            entered.set()
            assert release.wait(30), "parent did not release the replay lock"
    finally:
        service.close()
        store.close()


def _step_replay(root: str, session_id: str, contended, release, result) -> None:
    import fcntl

    flock = fcntl.flock

    def observe_flock(fd: int, operation: int) -> None:
        if operation != fcntl.LOCK_EX:
            flock(fd, operation)
            return
        # Probe the exact descriptor used by replay_action. A failed probe
        # proves contention before the parent signals the holder to unlock.
        try:
            flock(fd, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            contended.set()
        else:
            raise AssertionError("stepper acquired the replay lock while the holder owned it")
        flock(fd, operation)
        assert release.is_set(), "stepper acquired the replay lock before release"

    store = open_store(root, mode="local")
    service = TraderService(store, resume_watch=False)
    try:
        with patch.object(fcntl, "flock", observe_flock):
            response = service.replay_action(LOCAL_CONTEXT, session_id, {"action": "step"})
        result.put(response["session"]["index"])
    finally:
        service.close()
        store.close()


def test_replay_rmw_uses_one_root_lock_across_processes(tmp_path: Path) -> None:
    root = str(tmp_path / "shared-replay")
    store = open_store(root, mode="local")
    service = TraderService(store, resume_watch=False)
    try:
        session = service.create_replay_session(
            LOCAL_CONTEXT,
            {"symbol": "TOY-REPLAY", "interval": "1d", "bars": _bars()},
        )["session"]
        session_id = session["session_id"]
    finally:
        service.close()
        store.close()

    context = multiprocessing.get_context("spawn")
    entered = context.Event()
    contended = context.Event()
    release = context.Event()
    result = context.Queue()
    holder = context.Process(target=_hold_replay_guard, args=(root, entered, release))
    stepper = context.Process(target=_step_replay, args=(root, session_id, contended, release, result))
    holder.start()
    try:
        assert entered.wait(10), "holder did not acquire the replay lock"
        stepper.start()
        assert contended.wait(10), "stepper did not observe contention on the replay lock"
        with closing(open_store(root, mode="local")) as reader:
            document = reader.get_document(LOCAL_CONTEXT.user_id, "replay_session", session_id)
            assert document is not None and document["payload"]["index"] == 0
    finally:
        release.set()
        for process in (holder, stepper):
            if process.pid is not None:
                process.join(10)
                if process.is_alive():
                    process.kill()
                    process.join(10)
    assert holder.exitcode == 0
    assert stepper.exitcode == 0
    assert result.get(timeout=5) == 1
    final_store = open_store(root, mode="local")
    final_service = TraderService(final_store, resume_watch=False)
    try:
        assert final_service.replay_session(LOCAL_CONTEXT, session_id)["session"]["index"] == 1
    finally:
        final_service.close()
        final_store.close()
