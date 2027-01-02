"""Tests for algorithm-agile release signing, publishers, and CLI."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from akdp import cli, contract, images_publish, publish, signing


@pytest.fixture(autouse=True)
def _clean_signing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(signing.ENV_SIGNING_KEY, raising=False)
    monkeypatch.delenv(signing.ENV_SIGNING_KEY_FILE, raising=False)


def _decode_sk_blob(sk_text: str) -> bytearray:
    lines = sk_text.strip().splitlines()
    assert len(lines) == 2
    return bytearray(base64.b64decode(lines[1]))


def _encode_sk_blob(blob: bytes | bytearray, comment: str = "minisign secret key") -> str:
    return f"untrusted comment: {comment}\n{base64.b64encode(bytes(blob)).decode('ascii')}\n"


def _make_data_dist(root: Path, *, source_id: str = "27-01-02_abc123", revision: int = 1) -> Path:
    dist = root / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    for name in (
        contract.EXCEL_ASSET,
        contract.LEVELS_ASSET,
        contract.STORY_ASSET,
        contract.SQLITE_ASSET,
    ):
        (dist / name).write_bytes(name.encode("utf-8"))
    assets = {
        name: {
            "size": (dist / name).stat().st_size,
            "sha256": hashlib.sha256((dist / name).read_bytes()).hexdigest(),
        }
        for name in (
            contract.EXCEL_ASSET,
            contract.LEVELS_ASSET,
            contract.STORY_ASSET,
            contract.SQLITE_ASSET,
        )
    }
    sql_asset = assets[contract.SQLITE_ASSET]
    manifest = {
        "contractVersion": contract.CONTRACT_VERSION,
        "publicationRevision": revision,
        "source": {"versionId": source_id},
        "validation": {"errors": []},
        "assets": assets,
        "sqlite": {
            "contractVersion": "prts-mcp-sqlite/v1",
            "schemaVersion": 1,
            "indexVersion": 1,
            "language": "zh_CN",
            "sourceVersion": source_id,
            "publicationRevision": revision,
            "asset": contract.SQLITE_ASSET,
            "compilerVersion": "test",
            "sha256": "a" * 64,
            "size": 1,
            "compressedSha256": sql_asset["sha256"],
            "compressedSize": sql_asset["size"],
        },
    }
    (dist / contract.MANIFEST_ASSET).write_text(json.dumps(manifest), encoding="utf-8")
    return dist


def _make_images_dist(root: Path, *, version_id: str = "27-01-02_img", mode: str = "delta") -> Path:
    dist = root / "images-dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / f"images-delta-{version_id}.zip").write_bytes(b"delta-zip-bytes")
    shards = {}
    if mode == "baseline":
        shard_name = f"images-baseline-{version_id}-chararts-original.zip"
        (dist / shard_name).write_bytes(b"shard-bytes")
        shards = {"chararts-original": shard_name}
    index = {
        "schemaVersion": "akdp-images/v1",
        "baselineVersion": version_id if mode == "baseline" else "26-12-01_base",
        "currentVersion": version_id,
        "shards": shards,
        "artworks": {},
    }
    (dist / contract.IMAGE_INDEX_ASSET).write_text(json.dumps(index), encoding="utf-8")
    return dist


# ---------------------------------------------------------------------------
# Key generation, parsing, and validation
# ---------------------------------------------------------------------------


def test_generate_and_parse_keypair_formats() -> None:
    sk_text, pk_text = signing.generate_keypair()
    sk = signing.parse_secret_key(sk_text)
    pk_from_text = signing.parse_public_key(pk_text)
    pk_from_bare = signing.parse_public_key(pk_from_text.encoded)
    pk_from_prefixed = signing.parse_public_key(pk_from_text.prefixed())

    assert sk.algorithm == signing.ALGORITHM_MINISIGN_ED25519
    assert len(sk.key_id) == 16
    assert sk.key_id == sk.keynum[::-1].hex().upper()
    assert sk.public_key == pk_from_text == pk_from_bare == pk_from_prefixed
    assert pk_from_text.encoded.startswith("RW")
    assert pk_from_text.prefixed().startswith(f"{signing.ALGORITHM_MINISIGN_ED25519}:RW")
    # SecretKey repr/str must never expose raw key lines
    sk_b64 = sk_text.strip().splitlines()[1]
    assert sk_b64 not in repr(sk)
    assert sk_b64 not in str(sk)


def test_secret_key_rejects_corrupted_checksum() -> None:
    sk_text, _ = signing.generate_keypair()
    blob = _decode_sk_blob(sk_text)
    blob[-1] ^= 0xFF
    bad_text = _encode_sk_blob(blob)
    with pytest.raises(signing.SigningError, match="checksum mismatch"):
        signing.parse_secret_key(bad_text)


def test_secret_key_rejects_encrypted_sc_key() -> None:
    sk_text, _ = signing.generate_keypair()
    blob = _decode_sk_blob(sk_text)
    blob[2:4] = b"Sc"
    bad_text = _encode_sk_blob(blob, comment="minisign encrypted secret key")
    with pytest.raises(signing.SigningError, match="encrypted minisign secret keys \\(Sc\\)"):
        signing.parse_secret_key(bad_text)


def test_secret_key_rejects_mismatched_public_key() -> None:
    sk_text, _ = signing.generate_keypair()
    blob = _decode_sk_blob(sk_text)
    # Replace pk (bytes 94..126) with another valid Ed25519 pubkey and recompute checksum.
    other_pk = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    blob[94:126] = other_pk
    keynum = bytes(blob[54:62])
    sk_seed = bytes(blob[62:94])
    blob[126:158] = hashlib.blake2b(b"Ed" + keynum + sk_seed + other_pk, digest_size=32).digest()
    bad_text = _encode_sk_blob(blob)
    with pytest.raises(signing.SigningError, match="does not match private seed"):
        signing.parse_secret_key(bad_text)


@pytest.mark.parametrize("field,offset,value,match", [
    ("sig_alg", 0, b"ED", "signature algorithm"),
    ("kdf_alg", 2, b"XX", "KDF algorithm"),
    ("chk_alg", 4, b"S2", "checksum algorithm"),
])
def test_secret_key_rejects_invalid_headers(field: str, offset: int, value: bytes, match: str) -> None:
    sk_text, _ = signing.generate_keypair()
    blob = _decode_sk_blob(sk_text)
    blob[offset:offset + 2] = value
    with pytest.raises(signing.SigningError, match=match):
        signing.parse_secret_key(_encode_sk_blob(blob))


def test_secret_key_error_does_not_leak_secret_material() -> None:
    sentinel_secret = "SUPER_SECRET_SENTINEL_VALUE_DO_NOT_LEAK"
    bad_key = f"untrusted comment: secret\n{sentinel_secret}!!!\n"
    with pytest.raises(signing.SigningError) as exc_info:
        signing.parse_secret_key(bad_key)
    assert sentinel_secret not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


# ---------------------------------------------------------------------------
# Prehashed ED signing & verification
# ---------------------------------------------------------------------------


def test_sign_and_verify_bytes_roundtrip() -> None:
    sk_text, pk_text = signing.generate_keypair()
    payload = b'{"contractVersion":"prts-mcp-data/v1"}\n'
    sig_text = signing.sign_bytes(
        payload,
        sk_text,
        tag="data-27-01-02_abc",
        asset_name="manifest.json",
    )

    assert "\r" not in sig_text
    assert sig_text.endswith("\n")
    lines = sig_text.rstrip("\n").split("\n")
    assert len(lines) == 4
    assert lines[0] == "untrusted comment: signature from akdp release key"
    assert lines[1].startswith("RU")
    assert lines[2] == "trusted comment: tag=data-27-01-02_abc\tfile=manifest.json"
    assert len(base64.b64decode(lines[1])) == 74
    assert len(base64.b64decode(lines[3])) == 64

    pk = signing.parse_public_key(pk_text)
    for key_input in (pk, pk_text, pk.encoded, pk.prefixed()):
        verified = signing.verify_bytes(
            payload,
            sig_text,
            key_input,
            expected_tag="data-27-01-02_abc",
            expected_file="manifest.json",
        )
        assert verified.algorithm == signing.ALGORITHM_MINISIGN_ED25519
        assert verified.key_id == pk.key_id
        assert verified.tag == "data-27-01-02_abc"
        assert verified.file == "manifest.json"


@pytest.mark.parametrize("bad_tag,bad_file", [
    ("", "manifest.json"),
    ("data-1", ""),
    ("data-1\tfile=evil", "manifest.json"),
    ("data-1\nnext", "manifest.json"),
    ("data-1\rnext", "manifest.json"),
    ("data-1", "manifest\t.json"),
    ("data-1", "manifest\n.json"),
    ("data-1", "manifest\x00.json"),
])
def test_sign_rejects_invalid_tag_or_asset_name(bad_tag: str, bad_file: str) -> None:
    sk_text, _ = signing.generate_keypair()
    with pytest.raises(signing.SigningError):
        signing.sign_bytes(b"payload", sk_text, tag=bad_tag, asset_name=bad_file)


def test_verify_rejects_tampered_payload() -> None:
    sk_text, pk_text = signing.generate_keypair()
    sig_text = signing.sign_bytes(b"original", sk_text, tag="data-1", asset_name="manifest.json")
    with pytest.raises(signing.VerificationError, match="payload"):
        signing.verify_bytes(b"tampered", sig_text, pk_text, expected_tag="data-1", expected_file="manifest.json")


def test_verify_rejects_tampered_trusted_comment() -> None:
    sk_text, pk_text = signing.generate_keypair()
    sig_text = signing.sign_bytes(b"data", sk_text, tag="data-1", asset_name="manifest.json")
    lines = sig_text.splitlines()
    lines[2] = "trusted comment: tag=data-2\tfile=manifest.json"
    tampered = "\n".join(lines) + "\n"
    with pytest.raises(signing.VerificationError, match="global signature"):
        signing.verify_bytes(b"data", tampered, pk_text, expected_tag="data-2", expected_file="manifest.json")


def test_verify_rejects_wrong_tag_and_wrong_file() -> None:
    sk_text, pk_text = signing.generate_keypair()
    sig_text = signing.sign_bytes(b"data", sk_text, tag="data-1", asset_name="manifest.json")
    with pytest.raises(signing.VerificationError, match="tag mismatch"):
        signing.verify_bytes(b"data", sig_text, pk_text, expected_tag="data-2", expected_file="manifest.json")
    with pytest.raises(signing.VerificationError, match="file mismatch"):
        signing.verify_bytes(b"data", sig_text, pk_text, expected_tag="data-1", expected_file="index.json")


def test_verify_rejects_duplicate_trusted_comment_keys() -> None:
    sk_text, pk_text = signing.generate_keypair()
    sk = signing.parse_secret_key(sk_text)
    priv = sk._material
    assert isinstance(priv, Ed25519PrivateKey)
    data = b"payload"
    sig = priv.sign(hashlib.blake2b(data, digest_size=64).digest())
    sig_blob = b"ED" + sk.keynum + sig
    dup_comment = "tag=data-1\tfile=manifest.json\ttag=data-2"
    global_sig = priv.sign(sig + dup_comment.encode("utf-8"))
    forged = (
        "untrusted comment: test\n"
        f"{base64.b64encode(sig_blob).decode('ascii')}\n"
        f"trusted comment: {dup_comment}\n"
        f"{base64.b64encode(global_sig).decode('ascii')}\n"
    )
    with pytest.raises(signing.VerificationError, match="duplicate trusted comment key"):
        signing.verify_bytes(data, forged, pk_text, expected_tag="data-1", expected_file="manifest.json")


def test_verify_rejects_wrong_public_key_and_legacy_header_and_truncation() -> None:
    sk_text, pk_text = signing.generate_keypair()
    _, other_pk_text = signing.generate_keypair()
    sig_text = signing.sign_bytes(b"data", sk_text, tag="data-1", asset_name="manifest.json")

    with pytest.raises(signing.VerificationError, match="key ID"):
        signing.verify_bytes(b"data", sig_text, other_pk_text, expected_tag="data-1", expected_file="manifest.json")

    # Truncated signature (3 lines)
    lines = sig_text.splitlines()
    with pytest.raises(signing.VerificationError, match="expected 4 lines"):
        signing.verify_bytes(b"data", "\n".join(lines[:3]) + "\n", pk_text, expected_tag="data-1", expected_file="manifest.json")

    # Legacy non-prehashed "Ed" header must be rejected
    blob = bytearray(base64.b64decode(lines[1]))
    blob[0:2] = b"Ed"
    legacy_sig = "\n".join([lines[0], base64.b64encode(bytes(blob)).decode("ascii"), lines[2], lines[3]]) + "\n"
    with pytest.raises(signing.VerificationError, match="prehashed minisign signature \\(ED\\) required"):
        signing.verify_bytes(b"data", legacy_sig, pk_text, expected_tag="data-1", expected_file="manifest.json")

    # Oversized signature rejected
    oversized = f"untrusted comment: {'x' * (signing.MAX_SIGNATURE_BYTES + 10)}\n" + "\n".join(lines[1:]) + "\n"
    with pytest.raises(signing.VerificationError, match="maximum allowed size"):
        signing.verify_bytes(b"data", oversized, pk_text, expected_tag="data-1", expected_file="manifest.json")


def test_algorithm_mismatch_rejected() -> None:
    sk_text, pk_text = signing.generate_keypair()
    pk = signing.parse_public_key(pk_text)
    sig_text = signing.sign_bytes(b"data", sk_text, tag="data-1", asset_name="manifest.json")

    with pytest.raises(signing.SigningError, match="unsupported signing algorithm"):
        signing.parse_public_key(f"slh-dsa-sha2-128s:{pk.encoded}")

    with pytest.raises(signing.SigningError, match="algorithm mismatch"):
        signing.parse_public_key(pk.prefixed(), algorithm="slh-dsa-sha2-128s")

    with pytest.raises(signing.VerificationError, match="algorithm mismatch"):
        signing.verify_bytes(
            b"data",
            sig_text,
            pk,
            expected_tag="data-1",
            expected_file="manifest.json",
            algorithm="slh-dsa-sha2-128s",
        )

    with pytest.raises(signing.SigningError, match="algorithm mismatch"):
        signing.sign_bytes(
            b"data",
            signing.parse_secret_key(sk_text),
            tag="data-1",
            asset_name="manifest.json",
            algorithm="slh-dsa-sha2-128s",
        )


def test_load_signing_key_text_env_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sk1, _ = signing.generate_keypair()
    sk2, _ = signing.generate_keypair()
    key_file = tmp_path / "key.sec"
    key_file.write_text(sk2, encoding="utf-8")

    monkeypatch.setenv(signing.ENV_SIGNING_KEY_FILE, str(key_file))
    assert signing.load_signing_key_text() == sk2

    # AKDP_SIGNING_KEY takes precedence over AKDP_SIGNING_KEY_FILE
    monkeypatch.setenv(signing.ENV_SIGNING_KEY, sk1)
    assert signing.load_signing_key_text() == sk1

    # Blank AKDP_SIGNING_KEY falls through to AKDP_SIGNING_KEY_FILE
    monkeypatch.setenv(signing.ENV_SIGNING_KEY, "   \n")
    assert signing.load_signing_key_text() == sk2

    # Missing key file raises RuntimeError
    monkeypatch.delenv(signing.ENV_SIGNING_KEY)
    monkeypatch.setenv(signing.ENV_SIGNING_KEY_FILE, str(tmp_path / "missing.sec"))
    with pytest.raises(RuntimeError, match="AKDP_SIGNING_KEY_FILE"):
        signing.load_signing_key_text()


# ---------------------------------------------------------------------------
# Publisher integration (publish.py & images_publish.py)
# ---------------------------------------------------------------------------


def test_publish_fail_closed_when_signature_required_without_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = _make_data_dist(tmp_path)
    monkeypatch.setattr(publish, "_release_state", lambda _tag: pytest.fail("remote called"))
    monkeypatch.setattr(publish, "_run_with_retry", lambda *a: pytest.fail("remote called"))

    with pytest.raises(RuntimeError, match="require-signature"):
        publish.publish(dist, source_id="27-01-02_abc123", title_suffix="27-01-02_abc123",
                        dry_run=False, require_signature=True)
    with pytest.raises(RuntimeError, match="require-signature"):
        publish.publish(dist, source_id="27-01-02_abc123", title_suffix="27-01-02_abc123",
                        dry_run=True, require_signature=True)
    assert not (dist / contract.MANIFEST_SIG_ASSET).exists()


@pytest.mark.parametrize("revision,expected_tag", [
    (1, "data-27-01-02_abc123"),
    (2, "datarev-27-01-02_abc123-r2"),
])
def test_publish_signs_and_uploads_manifest_sig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    revision: int, expected_tag: str,
) -> None:
    sk_text, pk_text = signing.generate_keypair()
    dist = _make_data_dist(tmp_path, revision=revision)

    # Dry-run generates + self-checks manifest.json.sig and prints it in assets list.
    publish.publish(
        dist,
        source_id="27-01-02_abc123",
        title_suffix="27-01-02_abc123",
        dry_run=True,
        revision=revision,
        signing_key_text=sk_text,
        require_signature=True,
    )
    out = capsys.readouterr().out
    assert contract.MANIFEST_SIG_ASSET in out
    sig_path = dist / contract.MANIFEST_SIG_ASSET
    assert sig_path.is_file()
    signing.verify_file(
        dist / contract.MANIFEST_ASSET,
        sig_path,
        pk_text,
        expected_tag=expected_tag,
        expected_file=contract.MANIFEST_ASSET,
    )

    # Execute uploads manifest.json.sig alongside RELEASE_ASSETS and verifies remote digest.
    expected_names = [*publish.RELEASE_ASSETS, contract.MANIFEST_SIG_ASSET]
    complete_state = {
        "isDraft": True,
        "assets": [
            {
                "name": name,
                "size": (dist / name).stat().st_size,
                "digest": f"sha256:{hashlib.sha256((dist / name).read_bytes()).hexdigest()}",
            }
            for name in expected_names
        ],
    }
    states = [None, {"isDraft": True, "assets": []}, complete_state]
    commands: list[list[str]] = []
    monkeypatch.setattr(publish, "_existing_revisions", lambda _sid: [1])
    monkeypatch.setattr(publish, "_release_state", lambda _tag: states.pop(0))
    monkeypatch.setattr(publish, "_run_with_retry", lambda cmd, _desc: commands.append(cmd))

    publish.publish(
        dist,
        source_id="27-01-02_abc123",
        title_suffix="27-01-02_abc123",
        dry_run=False,
        revision=revision,
        signing_key_text=sk_text,
        require_signature=True,
    )
    uploaded = [cmd[-1] for cmd in commands if "upload" in cmd]
    assert str(sig_path) in uploaded
    # Private key must never be written into dist
    sk_b64 = sk_text.strip().splitlines()[1]
    for p in dist.iterdir():
        if p.is_file():
            assert sk_b64.encode("ascii") not in p.read_bytes()


@pytest.mark.parametrize("mode", ["baseline", "delta"])
def test_publish_images_fail_closed_when_signature_required_without_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    dist = _make_images_dist(tmp_path, mode=mode)
    monkeypatch.setattr(images_publish, "_release_exists", lambda _tag: pytest.fail("remote called"))
    monkeypatch.setattr(images_publish, "_run_with_retry", lambda *a: pytest.fail("remote called"))

    with pytest.raises(RuntimeError, match="require-signature"):
        images_publish.publish_images(
            dist, version_id="27-01-02_img", mode=mode, dry_run=False, require_signature=True
        )
    with pytest.raises(RuntimeError, match="require-signature"):
        images_publish.publish_images(
            dist, version_id="27-01-02_img", mode=mode, dry_run=True, require_signature=True
        )
    assert not (dist / contract.IMAGE_INDEX_SIG_ASSET).exists()


@pytest.mark.parametrize("mode", ["baseline", "delta"])
def test_publish_images_signs_and_uploads_index_sig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    sk_text, pk_text = signing.generate_keypair()
    dist = _make_images_dist(tmp_path, mode=mode)

    # Dry run creates + self-verifies index.json.sig without touching remote.
    images_publish.publish_images(
        dist,
        version_id="27-01-02_img",
        mode=mode,
        dry_run=True,
        signing_key_text=sk_text,
        require_signature=True,
    )
    out = capsys.readouterr().out
    assert contract.IMAGE_INDEX_SIG_ASSET in out
    sig_path = dist / contract.IMAGE_INDEX_SIG_ASSET
    assert sig_path.is_file()
    signing.verify_file(
        dist / contract.IMAGE_INDEX_ASSET,
        sig_path,
        pk_text,
        expected_tag="images-27-01-02_img",
        expected_file=contract.IMAGE_INDEX_ASSET,
    )

    commands: list[list[str]] = []
    monkeypatch.setattr(images_publish, "_release_exists", lambda _tag: False)
    monkeypatch.setattr(images_publish, "_run_with_retry", lambda cmd, _desc: commands.append(cmd))

    images_publish.publish_images(
        dist,
        version_id="27-01-02_img",
        mode=mode,
        dry_run=False,
        signing_key_text=sk_text,
        require_signature=True,
    )
    upload_cmds = [cmd for cmd in commands if "upload" in cmd and "images-27-01-02_img" in cmd]
    uploaded_order = [cmd[-1] for cmd in upload_cmds]
    assert str(sig_path) in uploaded_order
    assert str(dist / contract.IMAGE_INDEX_ASSET) in uploaded_order
    assert uploaded_order.index(str(sig_path)) < uploaded_order.index(str(dist / contract.IMAGE_INDEX_ASSET))
    assert all(len([arg for arg in cmd if arg.startswith(str(dist))]) == 1 for cmd in upload_cmds)

    # Private key must never be written into dist
    sk_b64 = sk_text.strip().splitlines()[1]
    for p in dist.iterdir():
        if p.is_file():
            assert sk_b64.encode("ascii") not in p.read_bytes()


# ---------------------------------------------------------------------------
# CLI round-trip (sign-file, verify-file, --require-signature)
# ---------------------------------------------------------------------------


def test_cli_sign_and_verify_file_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sk_text, pk_text = signing.generate_keypair()
    sk_file = tmp_path / "release.key"
    pk_file = tmp_path / "release.pub"
    sk_file.write_text(sk_text, encoding="utf-8")
    pk_file.write_text(pk_text, encoding="utf-8")

    target = tmp_path / "manifest.json"
    target.write_text('{"hello":"world"}\n', encoding="utf-8")

    # 1. sign-file via --key-file with default <path>.sig output
    monkeypatch.setattr(
        "sys.argv",
        ["akdp", "sign-file", str(target), "--tag", "data-v1", "--key-file", str(sk_file)],
    )
    assert cli.main() == 0
    sig_path = tmp_path / "manifest.json.sig"
    assert sig_path.is_file()
    assert "signed " in capsys.readouterr().out

    # 2. verify-file with inline pubkey, prefixed pubkey, and .pub file path
    pk = signing.parse_public_key(pk_text)
    for pub_arg in (pk.encoded, pk.prefixed(), str(pk_file)):
        monkeypatch.setattr(
            "sys.argv",
            [
                "akdp", "verify-file", str(target),
                "--sig", str(sig_path),
                "--pubkey", pub_arg,
                "--tag", "data-v1",
            ],
        )
        assert cli.main() == 0
        assert "verified " in capsys.readouterr().out

    # 3. verify-file fails with exit 1 on wrong tag or tampered content
    monkeypatch.setattr(
        "sys.argv",
        [
            "akdp", "verify-file", str(target),
            "--sig", str(sig_path),
            "--pubkey", pk.prefixed(),
            "--tag", "data-wrong",
        ],
    )
    assert cli.main() == 1
    assert "tag mismatch" in capsys.readouterr().err

    target.write_text('{"hello":"tampered"}\n', encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv",
        [
            "akdp", "verify-file", str(target),
            "--sig", str(sig_path),
            "--pubkey", pk.prefixed(),
            "--tag", "data-v1",
        ],
    )
    assert cli.main() == 1
    assert "verification failed" in capsys.readouterr().err


def test_cli_sign_file_env_and_custom_output_and_missing_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sk_text, pk_text = signing.generate_keypair()
    target = tmp_path / "payload.json"
    target.write_bytes(b"payload-bytes")
    custom_sig = tmp_path / "out" / "custom.sig"

    # Missing key -> exit 1
    monkeypatch.setattr(
        "sys.argv",
        ["akdp", "sign-file", str(target), "--tag", "images-v1"],
    )
    assert cli.main() == 1
    assert "no signing key configured" in capsys.readouterr().err

    # Via AKDP_SIGNING_KEY + --asset-name + --output
    monkeypatch.setenv(signing.ENV_SIGNING_KEY, sk_text)
    monkeypatch.setattr(
        "sys.argv",
        [
            "akdp", "sign-file", str(target),
            "--tag", "images-v1",
            "--asset-name", "index.json",
            "--output", str(custom_sig),
        ],
    )
    assert cli.main() == 0
    assert custom_sig.is_file()
    capsys.readouterr()

    monkeypatch.setattr(
        "sys.argv",
        [
            "akdp", "verify-file", str(target),
            "--sig", str(custom_sig),
            "--pubkey", pk_text,
            "--tag", "images-v1",
            "--asset-name", "index.json",
        ],
    )
    assert cli.main() == 0


def test_cli_publish_and_images_publish_require_signature_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # publish --require-signature fails closed without key
    _make_data_dist(tmp_path)
    (tmp_path / "merge.json").write_text(
        json.dumps({"source": {"versionId": "27-01-02_abc123"}}), encoding="utf-8"
    )
    monkeypatch.setattr(
        "sys.argv",
        ["akdp", "--workdir", str(tmp_path), "publish", "--require-signature"],
    )
    with pytest.raises(RuntimeError, match="require-signature"):
        cli.main()

    # images-publish --require-signature fails closed without key
    _make_images_dist(tmp_path, mode="delta")
    (tmp_path / "images-package.json").write_text(
        json.dumps({"mode": "delta", "delta": {"empty": False}}), encoding="utf-8"
    )
    monkeypatch.setattr(
        "sys.argv",
        ["akdp", "--workdir", str(tmp_path), "images-publish", "--require-signature"],
    )
    with pytest.raises(RuntimeError, match="require-signature"):
        cli.main()
