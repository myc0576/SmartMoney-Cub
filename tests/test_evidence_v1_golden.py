"""Outputs captured with unmodified d583a9ed code before introducing v2."""

import json
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from smartmoney_cub_harness import mycevo_bridge
from smartmoney_cub_harness.cli import main

FIXTURE = Path(__file__).parent / "fixtures" / "evidence_v1_d583a9ed"


@pytest.mark.parametrize("kind", ["signed", "unsigned"])
def test_legacy_golden_pack_replay_and_mycevo(kind, tmp_path, capsys, monkeypatch):
    fixture = FIXTURE / kind
    expected = json.loads((fixture / "expected.json").read_bytes())
    captured_at = datetime.fromisoformat(json.loads((fixture / "mycevo" / "run.json").read_bytes())["created_at"])

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return captured_at.astimezone(tz) if tz else captured_at.replace(tzinfo=None)

    monkeypatch.setattr(mycevo_bridge, "datetime", FrozenClock)
    pack = tmp_path / "pack"
    export = tmp_path / "mycevo"
    shutil.copytree(fixture / "pack", pack)
    trust = ["--trusted-key", str(FIXTURE / "toy.pub"), "--require-signature"] if kind == "signed" else []

    for replay_key, bridge_key, exit_code in (("replay", "bridge", 0), ("tampered", "rejected", 2)):
        assert main(["replay-evidence-pack", str(pack), *trust]) == exit_code
        replay = json.loads(capsys.readouterr().out)
        replay.pop("task_id")
        assert replay == expected[replay_key]
        assert main(["export-mycevo-candidate", str(pack), "--output-dir", str(export), *trust]) == exit_code
        assert json.loads(capsys.readouterr().out) == expected[bridge_key]

        if exit_code == 0:
            assert main(["export-mycevo-candidate", str(pack), "--output-dir", str(export), *trust]) == 0
            assert json.loads(capsys.readouterr().out) == expected["bridge"]
            for file in (fixture / "mycevo").iterdir():
                assert (export / file.name).read_bytes() == file.read_bytes()
            sample = pack / "samples" / "toy-sample" / "decision.json"
            sample.write_bytes(sample.read_bytes() + b" ")
