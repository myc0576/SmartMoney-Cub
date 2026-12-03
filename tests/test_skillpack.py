import argparse
import json
import re
import shlex

import pytest

from smartmoney_cub_harness import cli, skillpack
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION


def test_skill_commands_match_cli_parser():
    text = skillpack.skill_text()
    parser = cli.build_parser()
    subcommands = next(
        action.choices for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    documented = set(re.findall(r"\bsmcub\s+([\w-]+)", text))
    assert documented
    assert not (unknown := documented - subcommands.keys()), f"Unregistered skill commands: {sorted(unknown)}"

    # Parse complete examples too, including nested actions and version flags.
    for block in re.findall(r"```sh\n(.*?)\n```", text, flags=re.DOTALL):
        for line in block.replace("\\\n", " ").splitlines():
            program, *args = shlex.split(line)
            assert program == parser.prog
            parser.parse_args(args)


@pytest.mark.parametrize(
    ("target", "relative_path"),
    [
        ("codex", ".codex/skills/smartmoney-cub"),
        ("claude", ".claude/skills/smartmoney-cub"),
        ("deepseek-harness", ".deepseek/skills/smartmoney-cub"),
        (None, "custom skills/review"),
    ],
)
def test_install_and_uninstall_skill(tmp_path, target, relative_path):
    destination = tmp_path / relative_path
    target = str(destination) if target is None else target
    options = {"target": target, "home": tmp_path}

    installed = skillpack.install_skill(**options)
    assert installed == {
        "status": "ok",
        "target": target,
        "destination": str(destination),
        "files": ["SKILL.md"],
        "safety": SAFETY_DECLARATION,
    }
    skill_file = destination / "SKILL.md"
    assert skill_file.read_text(encoding="utf-8") == skillpack.skill_text()

    skill_file.write_text("local edit\n", encoding="utf-8")
    exists = skillpack.install_skill(**options)
    assert exists["status"] == "exists"
    assert exists["safety"] == SAFETY_DECLARATION
    assert skill_file.read_text(encoding="utf-8") == "local edit\n"
    assert skillpack.install_skill(**options, force=True)["status"] == "ok"
    assert skill_file.read_text(encoding="utf-8") == skillpack.skill_text()

    removed = skillpack.uninstall_skill(**options)
    assert removed == {"status": "ok", "destination": str(destination), "safety": SAFETY_DECLARATION}
    assert not destination.exists()
    assert skillpack.uninstall_skill(**options) == {**removed, "status": "absent"}


def test_cli_installs_packaged_skill(tmp_path, capsys):
    destination = tmp_path / "skill"
    assert cli.main(["skill", "install", "--target", str(destination), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ok"
    assert result["safety"] == SAFETY_DECLARATION

    assert cli.main(["skill", "show"]) == 0
    shown = capsys.readouterr().out
    assert SAFETY_DECLARATION in shown
    assert (destination / "SKILL.md").read_text(encoding="utf-8") == shown == skillpack.skill_text()
