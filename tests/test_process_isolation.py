from __future__ import annotations

import errno
import json
import socket
import sys
from pathlib import Path

import pytest

from smartmoney_cub_harness import process_isolation
from smartmoney_cub_harness.run_capture import capture_run
from smartmoney_cub_harness.run_envelope import validate_run_envelope

PROBE = """
import json
import os
import resource
import socket
import sys
from pathlib import Path

def errno_for(operation):
    try:
        operation()
    except OSError as error:
        return error.errno
    return None

def connect():
    with socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=1):
        pass

Path(os.environ["SMCUB_WORK_DIR"], "allowed").write_text("inside")
print(json.dumps({
    "network_errno": errno_for(connect),
    "write_errno": errno_for(lambda: Path(sys.argv[2]).write_text("outside")),
    "read_errno": errno_for(lambda: Path(sys.argv[3]).read_text()),
    "removed": all(name not in os.environ for name in sys.argv[4:]),
    "limits": {
        name: resource.getrlimit(getattr(resource, name))
        for name in ("RLIMIT_CPU", "RLIMIT_FSIZE", "RLIMIT_NOFILE")
    }
}))
"""


@pytest.mark.skipif(sys.platform != "darwin", reason="requires the macOS kernel sandbox")
def test_kernel_blocks_network_outside_write_and_credential_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    credentials = tmp_path / ".ssh"
    credentials.mkdir()
    canary = credentials / "toy"
    canary.write_text("synthetic credential", encoding="utf-8")
    outside = tmp_path / "must-remain-absent"
    sensitive = ("BROKER_CREDENTIAL", "LLM_CREDENTIAL", "CLOUD_CREDENTIAL", "SSH_AUTH_SOCK", "HTTPS_PROXY")
    for name in sensitive:
        monkeypatch.setenv(name, "toy-environment-canary")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        with socket.create_connection(listener.getsockname(), timeout=1), listener.accept()[0]:
            pass
        run = capture_run(tmp_path, "after-close", [{
            "name": "probe", "argv": [
                sys.executable, "-c", PROBE, str(listener.getsockname()[1]), str(outside), str(canary), *sensitive,
            ],
        }], timeout_seconds=10, sandbox=True)
    envelope = run["run_envelope"]
    scope = envelope["permission_scope"]
    assert scope["enforcement_mode"] == "os_sandbox"
    assert envelope["permission_scope_verified"] is True
    evidence = scope["isolation_evidence"]
    assert evidence["backend"] == "sandbox-exec"
    assert all(evidence[check] is True for check in process_isolation.ISOLATION_CHECKS)
    assert validate_run_envelope(envelope)["permission_scope_verified"] is True

    root = Path(run["run_dir"])
    actual = json.loads((root / "artifacts/probe.stdout.txt").read_bytes())
    assert actual["network_errno"] == actual["write_errno"] == actual["read_errno"] == errno.EPERM
    assert actual["removed"]
    assert actual["limits"] == {"RLIMIT_CPU": [10, 10], "RLIMIT_FSIZE": [8388608, 8388608], "RLIMIT_NOFILE": [128, 128]}
    assert (root / "work/allowed").read_text() == "inside"
    assert not outside.exists()
    assert "toy-environment-canary" not in (root / "artifacts/probe.stderr.txt").read_text()

    envelope["permission_scope"]["isolation_evidence"]["network_blocked"] = False
    assert validate_run_envelope(envelope)["valid"] is False


def test_unavailable_backend_reports_unverified_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_isolation, "_sandbox_arguments", lambda *args: (None, [], "test_unavailable"))
    run = capture_run(tmp_path, "after-close", [{"name": "toy", "argv": ["python", "-c", "print('toy')"]}])
    envelope = run["run_envelope"]
    assert envelope["permission_scope_verified"] is False
    assert envelope["permission_scope"]["enforcement_mode"] == "declarative"
    assert envelope["permission_scope"]["isolation_evidence"]["reason"] == "test_unavailable"
    assert validate_run_envelope(envelope)["valid"] is True
