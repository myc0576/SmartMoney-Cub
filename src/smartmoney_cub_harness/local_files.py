"""Atomic writes for local artifacts and restart checkpoints."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from smartmoney_cub_harness.safety import is_relative_artifact_path


def atomic_write_bytes(path: Path, content: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, prefix=".write-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def scoped_artifact(root: Path, relative_path: str) -> Path:
    if not is_relative_artifact_path(relative_path):
        raise ValueError("artifact paths must be relative")
    artifact = root / Path(relative_path)
    for path in (artifact, *artifact.parents):
        if path == root:
            break
        if path.is_symlink():
            raise ValueError("artifact paths must stay within their root and cannot use symlinks")
    return artifact
