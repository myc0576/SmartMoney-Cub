"""Ed25519 signatures for sealed evidence pack inventories."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from smartmoney_cub_harness.safety import SHA256_RE, redact
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

SIGNATURE_NAME = "evidence_pack.sig.json"
SIGNATURE_SCHEMA = "smartmoney_cub_evidence_signature.v1"
SIGNATURE_DOMAIN = b"Smartmoney-Cub evidence-pack signature v1\0"
SIGNING_FIELDS = {"algorithm", "key_id", "public_key_sha256", "signer"}
SIGNATURE_FIELDS = SIGNING_FIELDS | {"schema", "pack_sha256", "signature"}
MAX_KEY_BYTES = 4096
MAX_SIGNATURE_BYTES = 4096


def canonical_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _read_small(path: Path, limit: int) -> bytes:
    if not path.is_file():
        raise ValueError("expected a regular file")
    with path.open("rb") as handle:
        content = handle.read(limit + 1)
    if len(content) > limit:
        raise ValueError("file exceeds size limit")
    return content


def _fingerprint(key: Ed25519PublicKey) -> str:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    return hashlib.sha256(key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).hexdigest()


def generate_keypair(private_key_path: str | Path, public_key_path: str | Path) -> dict[str, Any]:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
    except ModuleNotFoundError:
        raise ValueError("Ed25519 key generation requires the signing extra") from None

    private_path = Path(private_key_path).expanduser()
    public_path = Path(public_key_path).expanduser()
    if private_path.resolve() == public_path.resolve():
        raise ValueError("the private and public key paths must be different")
    key = Ed25519PrivateKey.generate()
    public_key = key.public_key()
    created: list[Path] = []
    try:
        for path, mode, content in (
            (private_path, 0o600, key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())),
            (public_path, 0o644, public_key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            created.append(path)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    fingerprint = _fingerprint(public_key)
    return {
        "algorithm": "Ed25519", "key_id": fingerprint, "public_key_sha256": fingerprint,
        "safety": SAFETY_DECLARATION,
    }


def valid_signing_metadata(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != SIGNING_FIELDS or value["algorithm"] != "Ed25519":
        return False
    fingerprint = value["public_key_sha256"]
    signer = value["signer"]
    return (
        isinstance(fingerprint, str) and SHA256_RE.fullmatch(fingerprint) is not None
        and value["key_id"] == fingerprint
        and isinstance(signer, str) and 0 < len(signer.strip()) <= 128
    )


@dataclass(frozen=True)
class PackSigner:
    key: Ed25519PrivateKey = field(repr=False)
    metadata: dict[str, str]

    @classmethod
    def load(cls, path: str | Path, signer: str) -> PackSigner:
        try:
            from cryptography.exceptions import UnsupportedAlgorithm
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives.serialization import load_pem_private_key
        except ModuleNotFoundError:
            raise ValueError("Ed25519 signing requires the signing extra") from None
        try:
            key = load_pem_private_key(_read_small(Path(path).expanduser(), MAX_KEY_BYTES), None)
        except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
            raise ValueError("unable to load the Ed25519 signing key") from None
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("the signing key must be an Ed25519 private key")
        identity = str(redact(signer.strip()))
        if not 0 < len(identity) <= 128:
            raise ValueError("signer identity must contain 1 to 128 characters")
        fingerprint = _fingerprint(key.public_key())
        return cls(key, {
            "algorithm": "Ed25519", "key_id": fingerprint,
            "public_key_sha256": fingerprint, "signer": identity,
        })

    def sign(self, manifest: bytes, pack_sha256: str) -> bytes:
        metadata = {"schema": SIGNATURE_SCHEMA, **self.metadata, "pack_sha256": pack_sha256}
        signed = self.key.sign(_signature_message(manifest, metadata))
        return canonical_bytes({**metadata, "signature": base64.b64encode(signed).decode("ascii")})


def _signature_message(manifest: bytes, metadata: dict[str, Any]) -> bytes:
    return SIGNATURE_DOMAIN + canonical_bytes(metadata) + manifest


def _key_paths(paths: Iterable[str | Path], directory: str | Path | None) -> Iterable[Path]:
    yield from (Path(path).expanduser() for path in paths)
    if directory is not None:
        try:
            yield from sorted(Path(directory).expanduser().iterdir())
        except OSError:
            return


def verify_signature(
    path: Path,
    pack: dict[str, Any] | None,
    pack_sha256: str | None,
    *,
    trusted_keys: Iterable[str | Path],
    trusted_keys_dir: str | Path | None,
) -> dict[str, Any]:
    signing = pack.get("signing") if pack else None
    result: dict[str, Any] = {
        "signature_status": "invalid_signature",
        "signer_fingerprint": signing["public_key_sha256"] if valid_signing_metadata(signing) else None,
        "signer": signing["signer"] if valid_signing_metadata(signing) else None,
    }
    if not path.exists() and not path.is_symlink():
        if signing is None:
            result["signature_status"] = "unsigned"
        return result
    try:
        if path.is_symlink():
            return result
        payload = json.loads(_read_small(path, MAX_SIGNATURE_BYTES))
        if not isinstance(payload, dict) or set(payload) != SIGNATURE_FIELDS:
            return result
        metadata = {field: payload[field] for field in SIGNING_FIELDS}
        if not valid_signing_metadata(metadata):
            return result
        result.update(signer_fingerprint=metadata["public_key_sha256"], signer=metadata["signer"])
        if not (
            pack is not None and payload["schema"] == SIGNATURE_SCHEMA
            and metadata == signing and payload["pack_sha256"] == pack_sha256
        ):
            return result
        encoded = payload.pop("signature")
        signature = base64.b64decode(encoded, validate=True)
        if len(signature) != 64 or base64.b64encode(signature).decode("ascii") != encoded:
            return result
    except (OSError, TypeError, ValueError):
        return result

    result["signature_status"] = "untrusted_key"
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
    except ModuleNotFoundError:
        result["signature_error"] = "signing_extra_required"
        return result
    for trusted in _key_paths(trusted_keys, trusted_keys_dir):
        try:
            if trusted.resolve().is_relative_to(path.parent):
                continue
            key = load_pem_public_key(_read_small(trusted, MAX_KEY_BYTES))
        except (OSError, ValueError, UnsupportedAlgorithm):
            continue
        if isinstance(key, Ed25519PublicKey) and _fingerprint(key) == metadata["public_key_sha256"]:
            try:
                key.verify(signature, _signature_message(canonical_bytes(pack), payload))
            except InvalidSignature:
                result["signature_status"] = "invalid_signature"
            else:
                result["signature_status"] = "verified"
            return result
    return result
