from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization

from smartmoney_cub_harness.cli import main
from smartmoney_cub_harness.evidence_pack import build_evidence_pack, replay_evidence_pack
from smartmoney_cub_harness.evidence_signing import SIGNATURE_NAME, canonical_bytes, generate_keypair
from test_evidence_pack import _alert, _make_run


@pytest.fixture
def signed_pack(tmp_path: Path) -> tuple[Path, Path, Path]:
    private = tmp_path / "keys" / "toy.key"
    public = tmp_path / "keys" / "toy.pub"
    generate_keypair(private, public)
    run = _make_run(tmp_path, "sample", _alert(), {"d1_return_pct": 4.0})
    pack = tmp_path / "pack"
    build_evidence_pack(pack, [run], {"rule_id": "toy-rule"}, signing_key=private, signer="Lab 01")
    return pack, private, public


def test_signed_pack_authenticates_manifest_and_inventory(signed_pack: tuple[Path, Path, Path]) -> None:
    pack, private, public = signed_pack
    replay = replay_evidence_pack(pack, trusted_keys_dir=public.parent, require_signature=True)
    key = serialization.load_pem_public_key(public.read_bytes())
    fingerprint = hashlib.sha256(
        key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    ).hexdigest()
    sig = json.loads((pack / SIGNATURE_NAME).read_bytes())
    assert replay["evidence_status"] == replay["signature_status"] == "verified"
    assert replay["signer"] == "Lab 01"
    assert replay["signer_fingerprint"] == sig["public_key_sha256"] == sig["key_id"] == fingerprint
    assert replay["pack_sha256"] == sig["pack_sha256"] == (pack / "evidence_pack.sha256").read_text().strip()
    if os.name == "posix":
        assert stat.S_IMODE(private.stat().st_mode) == 0o600
    assert not any(b"PRIVATE KEY" in path.read_bytes() for path in pack.rglob("*") if path.is_file())


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ("sample", "verified"),
        ("reseal", "invalid_signature"),
        ("signature", "invalid_signature"),
        ("stripped_signature", "invalid_signature"),
        ("wrong_key", "untrusted_key"),
        ("embedded_key", "untrusted_key"),
    ],
)
def test_signature_and_integrity_rejections(
    signed_pack: tuple[Path, Path, Path], tmp_path: Path, mutation: str, expected: str,
) -> None:
    pack, _, trusted = signed_pack
    manifest_path = pack / "evidence_pack.json"
    sig_path = pack / SIGNATURE_NAME
    if mutation == "sample":
        sample = pack / "samples/sample/decision.json"
        sample.write_bytes(sample.read_bytes() + b" ")
    elif mutation == "reseal":
        manifest = json.loads(manifest_path.read_bytes())
        manifest["signing"]["signer"] = "Another signer"
        content = canonical_bytes(manifest)
        manifest_path.write_bytes(content)
        (pack / "evidence_pack.sha256").write_text(hashlib.sha256(content).hexdigest() + "\n")
    elif mutation == "signature":
        payload = json.loads(sig_path.read_bytes())
        value = bytearray(base64.b64decode(payload["signature"]))
        value[0] ^= 1
        payload["signature"] = base64.b64encode(value).decode("ascii")
        sig_path.write_bytes(canonical_bytes(payload))
    elif mutation == "stripped_signature":
        sig_path.unlink()
    elif mutation == "embedded_key":
        trusted = Path(shutil.copyfile(trusted, pack / "embedded.pub"))
    else:
        trusted = tmp_path / "unknown.pub"
        generate_keypair(tmp_path / "unknown.key", trusted)

    replay = replay_evidence_pack(pack, trusted_keys=[trusted], require_signature=True)
    assert replay["signature_status"] == expected
    assert replay["evidence_status"] == "pending_review"
    if mutation == "sample":
        assert replay["hash_mismatches"] == ["samples/sample/decision.json"]
    assert replay["promotion_gate"]["eligible_for_human_review"] is False
    assert replay["promotion_gate"]["champion_mutated"] is False


def test_required_signature_rejects_unsigned_pack_in_cli(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    run = _make_run(tmp_path, "sample", _alert(), {"d1_return_pct": 4.0})
    unsigned = tmp_path / "unsigned"
    build_evidence_pack(unsigned, [run], {"rule_id": "toy-rule"})
    assert main(["replay-evidence-pack", str(unsigned), "--require-signature"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["signature_status"] == "unsigned"
    assert report["result_mismatches"] == ["signature_required"]
    assert report["promotion_gate"]["champion_mutated"] is False
    assert replay_evidence_pack(unsigned)["evidence_status"] == "verified"


def test_keygen_cannot_replace_files_or_put_private_key_in_pack(tmp_path: Path) -> None:
    private = tmp_path / "toy.key"
    public = tmp_path / "toy.pub"
    generate_keypair(private, public)
    original = private.read_bytes()
    with pytest.raises(FileExistsError):
        generate_keypair(private, public)
    assert private.read_bytes() == original
    duplicate = tmp_path / "new.key"
    with pytest.raises(FileExistsError):
        generate_keypair(duplicate, public)
    assert not duplicate.exists()

    run = _make_run(tmp_path, "sample", _alert(), {"d1_return_pct": 4.0})
    with pytest.raises(ValueError, match="outside the evidence directory"):
        build_evidence_pack(tmp_path, [run], {"rule_id": "toy"}, signing_key=private)
