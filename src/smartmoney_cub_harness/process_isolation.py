"""Run offline capture commands in a bounded child process."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Any

OUTPUT_LIMIT = 8 * 1024 * 1024
LIMITS = {"RLIMIT_FSIZE": OUTPUT_LIMIT, "RLIMIT_NOFILE": 128, "RLIMIT_CORE": 0}
ISOLATION_CHECKS = (
    "network_blocked", "fs_write_scoped", "env_sanitized", "rlimits_applied", "sensitive_reads_blocked",
)
RESTRICTED_HOME_PATHS = (
    ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".codex", ".claude",
    ".config/gh", ".config/gcloud", ".config/op", ".netrc", ".npmrc", ".pypirc",
    ".git-credentials", "Library/Keychains",
)
LAUNCHER = Path(__file__).resolve()


def _environment(run_dir: Path, work_dir: Path) -> dict[str, str]:
    search = (str(Path(sys.executable).parent), os.defpath, "/usr/local/bin", "/opt/homebrew/bin")
    env = {
        "PATH": os.pathsep.join(search),
        "HOME": str(work_dir),
        "TMPDIR": str(work_dir),
        "TMP": str(work_dir),
        "TEMP": str(work_dir),
        "LC_ALL": "C",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "SMCUB_RUN_DIR": str(run_dir),
        "SMCUB_WORK_DIR": str(work_dir),
    }
    if os.name == "nt" and "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    return env


def _sensitive_paths(cwd: Path) -> set[Path]:
    homes = {Path.home()}
    if os.name == "posix":
        import pwd

        try:
            homes.add(Path(pwd.getpwuid(os.getuid()).pw_dir))
        except KeyError:
            pass
    paths = {home / name for home in homes for name in RESTRICTED_HOME_PATHS}
    for directory in {*homes, cwd}:
        paths.add(directory / ".env")
        paths.update(directory.glob(".env.*"))
    return {path.resolve() for path in paths}


def _sandbox_arguments(
    cwd: Path, work: Path, credentials: Path | None = None
) -> tuple[str | None, list[str], str]:
    sensitive = _sensitive_paths(cwd)
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        profile = [
            "(version 1)",
            "(deny default)",
            "(allow process-exec process-fork sysctl-read file-map-executable file-read*)",
            "(deny network*)",
            f'(allow file-write* (subpath {json.dumps(str(work))}) (literal "/dev/null"))',
            f"(deny file-write-unlink (literal {json.dumps(str(work))}))",
            '(deny file-read* (regex #"/([.]ssh|[.]gnupg|[.]env([.][^/]*)?)(/|$)"))',
            "(deny file-read* " + " ".join(f"(subpath {json.dumps(str(path))})" for path in sorted(sensitive)) + ")",
        ]
        profile_text = "\n".join(profile)
        return "sandbox-exec", ["/usr/bin/sandbox-exec", "-p", profile_text], profile_text
    if sys.platform == "linux":
        bwrap = shutil.which("bwrap", path=os.defpath + ":/usr/local/bin")
        if not bwrap:
            # unshare alone does not restrict filesystem writes.
            if shutil.which("unshare", path=os.defpath):
                return None, [], "unshare_without_filesystem_policy"
            return None, [], "bwrap_unavailable"
        args = [
            bwrap, "--unshare-all", "--die-with-parent", "--cap-drop", "ALL",
            "--ro-bind", "/", "/", "--dev", "/dev", "--remount-ro", "/dev", "--proc", "/proc",
            "--remount-ro", "/proc",
        ]
        if credentials is not None:
            sensitive.add(credentials)
        for path in sorted(sensitive):
            if path.is_dir():
                args.extend(("--tmpfs", str(path), "--remount-ro", str(path)))
            elif path.is_file():
                args.extend(("--ro-bind", "/dev/null", str(path)))
        args.extend(("--bind", str(work), str(work), "--chdir", str(cwd), "--"))
        return "bwrap", args, json.dumps(args)
    return None, [], "os_sandbox_unavailable"


def _stop(process: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass
    process.wait()


def _launch_failure(exc: OSError | ValueError) -> dict[str, Any]:
    error_number = exc.errno if isinstance(exc, OSError) else None
    return {
        "code": "launch_failed",
        "exception_type": type(exc).__name__,
        "errno": error_number,
        "errno_name": errno.errorcode.get(error_number),
    }


@dataclass(frozen=True)
class ProcessIsolation:
    cwd: Path
    env: dict[str, str]
    prefix: list[str]
    verification: dict[str, Any]

    def execute(self, argv: list[str], timeout: int) -> dict[str, Any]:
        marker = ("smcub-launch-" + secrets.token_hex(16) + " ").encode("ascii")
        command = [
            *self.prefix, sys.executable, "-I", "-B", str(LAUNCHER),
            "exec", marker.decode("ascii"), str(timeout),
            "linux-filter" if self.prefix and sys.platform == "linux" else "limits-only",
            *argv,
        ]
        run_dir = self.env["SMCUB_RUN_DIR"]
        with TemporaryFile(dir=run_dir) as stdout, TemporaryFile(dir=run_dir) as stderr:
            try:
                process = subprocess.Popen(
                    command, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL,
                    stdout=stdout, stderr=stderr, start_new_session=os.name == "posix",
                )
            except (OSError, ValueError) as exc:
                failure = _launch_failure(exc)
                return {
                    "returncode": 127, "stdout": "", "stderr": _failure_text(failure),
                    "timed_out": False, "failure": failure, "os_sandbox_activated": False, "rlimits_applied": False,
                }
            timed_out = False
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _stop(process)
            except BaseException:
                _stop(process)
                raise
            stdout.seek(0)
            stderr.seek(0)
            output = stdout.read(OUTPUT_LIMIT).decode("utf-8", errors="replace")
            messages = stderr.read(OUTPUT_LIMIT)

        ready: dict[str, Any] = {}
        failure = None
        if messages.startswith(marker):
            header, _, messages = messages.partition(b"\n")
            ready = json.loads(header[len(marker):])
            if messages.startswith(marker):
                header, _, messages = messages.partition(b"\n")
                failure = json.loads(header[len(marker):])
        if timed_out:
            failure = {"code": "timeout", "exception_type": "TimeoutExpired", "timeout_seconds": timeout}
        elif not ready:
            failure = {"code": "sandbox_start_failed" if self.prefix else "launcher_start_failed"}
        elif failure is None and process.returncode != 0:
            failure = {"code": "nonzero_exit"}
        if failure is not None and not messages:
            messages = _failure_text(failure).encode("utf-8")
        returncode = 124 if timed_out else process.returncode
        return {
            "returncode": returncode or (127 if failure is not None else 0),
            "stdout": output, "stderr": messages.decode("utf-8", errors="replace"),
            "timed_out": timed_out, "failure": failure,
            "os_sandbox_activated": bool(self.prefix and ready),
            "rlimits_applied": bool(ready.get("rlimits_applied")),
        }


def _failure_text(failure: dict[str, Any]) -> str:
    return failure["code"] + (f" ({failure['errno_name']})" if failure.get("errno_name") else "")


def prepare_isolation(cwd: Path, run_dir: Path, timeout: int) -> ProcessIsolation:
    work = run_dir / "work"
    work.mkdir(mode=0o700)
    env = _environment(run_dir, work)
    with TemporaryDirectory(dir=run_dir, prefix=".probe-") as scratch:
        scratch_path = Path(scratch)
        credentials = scratch_path / ".ssh"
        credentials.mkdir()
        (credentials / "probe").write_bytes(b"synthetic sandbox canary")
        backend, prefix, profile = _sandbox_arguments(cwd, work, credentials)
        if not prefix:
            return ProcessIsolation(cwd, env, [], {"reason": profile})
        process = ProcessIsolation(cwd, env, prefix, {})
        try:
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                result = process.execute(
                    [
                        sys.executable, "-I", "-B", str(LAUNCHER), "probe",
                        str(listener.getsockname()[1]), str(scratch_path), str(work), json.dumps(sorted(env)),
                    ],
                    min(timeout, 5),
                )
            checks = json.loads(result["stdout"]) if result["returncode"] == 0 and result["os_sandbox_activated"] else {}
        except (OSError, ValueError):
            checks = {}
        checks["rlimits_applied"] = checks.get("rlimits_applied") is True
        if not all(checks.get(check) is True for check in ISOLATION_CHECKS):
            return ProcessIsolation(cwd, env, [], {"reason": "sandbox_probe_failed", "backend": backend})
        if backend == "bwrap":
            # Only the probe profile needs the synthetic credential directory mounted out of view.
            backend, prefix, profile = _sandbox_arguments(cwd, work)
        verification = {
            "backend": backend,
            "profile_sha256": hashlib.sha256(profile.encode()).hexdigest(),
            "profile_summary": "Deny network and credential reads. Scope writes to the command work directory.",
            **checks,
        }
        return ProcessIsolation(cwd, env, prefix, verification)


def _apply_limits(timeout: int) -> bool:
    try:
        import resource
    except ImportError:
        return False
    applied = {}
    for name, ceiling in {**LIMITS, "RLIMIT_CPU": timeout}.items():
        if not hasattr(resource, name):
            continue
        limit = getattr(resource, name)
        try:
            soft, hard = resource.getrlimit(limit)
            upper = min(value for value in (ceiling, soft, hard) if value >= 0)
            resource.setrlimit(limit, (upper, upper))
            applied[name] = resource.getrlimit(limit) == (upper, upper)
        except (OSError, ValueError):
            applied[name] = False
    return all(applied.get(name) for name in ("RLIMIT_CPU", "RLIMIT_FSIZE", "RLIMIT_NOFILE"))


def _block_linux_sockets() -> None:
    # A network namespace isolates TCP/IP. The syscall filter also denies host Unix sockets.
    import ctypes

    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    context = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not context:
        raise OSError("seccomp_init failed")
    try:
        deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO
        for name in (b"socket", b"socketcall", b"connect", b"io_uring_setup"):
            syscall = lib.seccomp_syscall_resolve_name(name)
            # Negative pseudo-numbers do not identify a native kernel entry point.
            if syscall >= 0 and lib.seccomp_rule_add(context, deny, syscall, 0):
                raise OSError("seccomp_rule_add failed")
        if lib.seccomp_load(context):
            raise OSError("seccomp_load failed")
    finally:
        lib.seccomp_release(context)


def _exec(marker: str, timeout: str, backend: str, *argv: str) -> int:
    os.umask(0o077)
    if backend == "linux-filter":
        _block_linux_sockets()
    applied = _apply_limits(int(timeout))
    print(marker + json.dumps({"rlimits_applied": applied}), file=sys.stderr, flush=True)
    try:
        if not argv:
            raise ValueError("empty command")
        os.execvpe(argv[0], argv, os.environ)
    except (OSError, ValueError) as exc:
        print(marker + json.dumps(_launch_failure(exc)), file=sys.stderr, flush=True)
        return 127


def _probe(port: str, scratch: str, work: str, environment_keys: str) -> None:
    import resource

    def error_number(operation) -> int | None:
        try:
            operation()
        except OSError as exc:
            return exc.errno
        return None

    def network_connect() -> None:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
            pass

    allowed = Path(work) / (".probe-" + secrets.token_hex(8))
    allowed.write_bytes(b"ok")
    allowed.unlink()
    network = error_number(network_connect)
    outside = error_number(lambda: (Path(scratch) / "outside").write_bytes(b"unexpected"))
    sensitive = error_number(lambda: (Path(scratch) / ".ssh" / "probe").read_bytes())
    limits = {
        key: resource.getrlimit(getattr(resource, key))[1]
        for key in ("RLIMIT_CPU", "RLIMIT_FSIZE", "RLIMIT_NOFILE")
    }
    print(json.dumps({
        "network_blocked": network in (errno.EPERM, errno.EACCES),
        "fs_write_scoped": outside in (errno.EPERM, errno.EACCES, errno.EROFS),
        "env_sanitized": sorted(os.environ) == json.loads(environment_keys),
        "rlimits_applied": (
            limits["RLIMIT_CPU"] > 0 and 0 < limits["RLIMIT_FSIZE"] <= OUTPUT_LIMIT
            and 0 < limits["RLIMIT_NOFILE"] <= LIMITS["RLIMIT_NOFILE"]
        ),
        "sensitive_reads_blocked": sensitive in (errno.EPERM, errno.EACCES, errno.ENOENT),
        "network_errno": network,
        "outside_write_errno": outside,
        "sensitive_read_errno": sensitive,
    }))


if __name__ == "__main__":
    if sys.argv[1] == "exec":
        raise SystemExit(_exec(*sys.argv[2:]))
    if sys.argv[1] == "probe":
        _probe(*sys.argv[2:])
