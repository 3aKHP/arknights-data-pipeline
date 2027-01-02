"""Algorithm-agile release signing and verification (ADR-0031).

Phase 1 implements standard prehashed Minisign (``ED``: BLAKE2b-512 prehash +
Ed25519), 100% interoperable with ``jedisct1/minisign 2.0.1``.

All signing and verification dispatch through an explicit algorithm registry so
future post-quantum backends (e.g. SLH-DSA / ML-DSA) can be added without
changing callers or the algorithm-neutral ``<asset>.sig`` naming contract.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
import hashlib
import hmac
import os
from pathlib import Path
import secrets
import tempfile
from typing import Protocol
import unicodedata

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from . import contract

ALGORITHM_MINISIGN_ED25519 = "minisign-ed25519"

ENV_SIGNING_KEY = "AKDP_SIGNING_KEY"
ENV_SIGNING_KEY_FILE = "AKDP_SIGNING_KEY_FILE"

DEFAULT_UNTRUSTED_COMMENT = "signature from akdp release key"
MAX_SIGNATURE_BYTES = 4096

_UNTRUSTED_COMMENT_PREFIX = "untrusted comment: "
_TRUSTED_COMMENT_PREFIX = "trusted comment: "

_MINISIGN_SIG_ALG_LEGACY = b"Ed"
_MINISIGN_SIG_ALG_PREHASH = b"ED"
_MINISIGN_KDF_NONE = b"\x00\x00"
_MINISIGN_KDF_SCRYPT = b"Sc"
_MINISIGN_CHK_BLAKE2B = b"B2"
_MINISIGN_SK_BLOB_LEN = 158
_MINISIGN_PK_BLOB_LEN = 42
_MINISIGN_SIG_BLOB_LEN = 74
_ED25519_SIG_LEN = 64


class SigningError(ValueError):
    """Raised when signing key parsing or signature generation fails."""


class VerificationError(SigningError):
    """Raised when signature parsing or cryptographic verification fails."""


@dataclass(frozen=True)
class PublicKey:
    """Parsed public key with explicit algorithm identity."""

    algorithm: str
    key_id: str
    keynum: bytes
    raw_public_key: bytes
    encoded: str

    def prefixed(self) -> str:
        """Return ``<algorithm>:<encoded>`` canonical representation."""
        return f"{self.algorithm}:{self.encoded}"

    def to_minisign_text(self, comment: str | None = None) -> str:
        """Format as standard 2-line minisign public key text."""
        if self.algorithm != ALGORITHM_MINISIGN_ED25519:
            raise SigningError(
                f"minisign text format is not defined for algorithm {self.algorithm!r}"
            )
        label = comment if comment is not None else f"minisign public key {self.key_id}"
        _validate_single_line("comment", label)
        return f"{_UNTRUSTED_COMMENT_PREFIX}{label}\n{self.encoded}\n"


@dataclass(frozen=True)
class SecretKey:
    """Parsed signing secret key; never exposes secret material in repr/str."""

    algorithm: str
    key_id: str
    keynum: bytes
    public_key: PublicKey
    _material: object = field(repr=False, compare=False)

    def __repr__(self) -> str:
        return f"SecretKey(algorithm={self.algorithm!r}, key_id={self.key_id!r})"

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class VerifiedSignature:
    """Result of a successful signature verification."""

    algorithm: str
    key_id: str
    tag: str
    file: str
    trusted_comment: str


class SigningBackend(Protocol):
    """Algorithm backend interface for agile signing/verification dispatch."""

    name: str

    def generate_keypair(self, *, comment: str | None = None) -> tuple[str, str]: ...

    def parse_secret_key(self, key_text: str) -> SecretKey: ...

    def parse_public_key(self, pubkey_text: str) -> PublicKey: ...

    def sign_bytes(
        self,
        data: bytes,
        secret_key: SecretKey,
        *,
        tag: str,
        asset_name: str,
        untrusted_comment: str | None = None,
    ) -> str: ...

    def verify_bytes(
        self,
        data: bytes,
        sig_text: str,
        public_key: PublicKey,
        *,
        expected_tag: str,
        expected_file: str,
    ) -> VerifiedSignature: ...


def _validate_single_line(field_name: str, value: str) -> None:
    if not isinstance(value, str):
        raise SigningError(f"{field_name} must be a string")
    if "\r" in value or "\n" in value or "\x00" in value:
        raise SigningError(f"{field_name} must not contain newline or NUL characters")


def _validate_trusted_field(field_name: str, value: str) -> None:
    if not isinstance(value, str) or not value:
        raise SigningError(f"{field_name} must be a non-empty string")
    for ch in value:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or unicodedata.category(ch) in ("Cc", "Zl", "Zp"):
            raise SigningError(
                f"{field_name} must not contain control characters"
            )


def _decode_strict_b64(encoded: str, *, label: str) -> bytes:
    if not encoded or any(ch.isspace() for ch in encoded):
        raise SigningError(f"invalid base64 in {label}")
    try:
        raw = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise SigningError(f"invalid base64 in {label}") from None
    if base64.b64encode(raw).decode("ascii") != encoded:
        raise SigningError(f"non-canonical base64 in {label}")
    return raw


def _keynum_to_key_id(keynum: bytes) -> str:
    return keynum[::-1].hex().upper()


def _parse_trusted_comment(trusted_comment: str) -> dict[str, str]:
    if not trusted_comment:
        raise VerificationError("trusted comment is empty")
    for ch in trusted_comment:
        code = ord(ch)
        if ch != "\t" and (code < 0x20 or code == 0x7F or unicodedata.category(ch) in ("Cc", "Zl", "Zp")):
            raise VerificationError("trusted comment contains invalid control character")
    fields: dict[str, str] = {}
    for token in trusted_comment.split("\t"):
        if "=" not in token:
            raise VerificationError("malformed trusted comment field")
        key, _, value = token.partition("=")
        if not key or not value:
            raise VerificationError("empty key or value in trusted comment")
        if key in fields:
            raise VerificationError(f"duplicate trusted comment key: {key}")
        fields[key] = value
    return fields


class MinisignEd25519Backend:
    """Standard jedisct1/minisign 2.0.1 prehashed (``ED``) Ed25519 backend."""

    name = ALGORITHM_MINISIGN_ED25519

    def generate_keypair(self, *, comment: str | None = None) -> tuple[str, str]:
        """Generate an unencrypted minisign keypair ``(secret_key_text, public_key_text)``."""
        priv = Ed25519PrivateKey.generate()
        sk_seed = priv.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        pk_bytes = priv.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )
        keynum = secrets.token_bytes(8)
        key_id = _keynum_to_key_id(keynum)

        chk = hashlib.blake2b(
            _MINISIGN_SIG_ALG_LEGACY + keynum + sk_seed + pk_bytes,
            digest_size=32,
        ).digest()
        sk_blob = (
            _MINISIGN_SIG_ALG_LEGACY
            + _MINISIGN_KDF_NONE
            + _MINISIGN_CHK_BLAKE2B
            + (b"\x00" * 32)  # salt
            + (b"\x00" * 8)   # opslimit
            + (b"\x00" * 8)   # memlimit
            + keynum
            + sk_seed
            + pk_bytes
            + chk
        )
        assert len(sk_blob) == _MINISIGN_SK_BLOB_LEN

        pk_blob = _MINISIGN_SIG_ALG_LEGACY + keynum + pk_bytes
        assert len(pk_blob) == _MINISIGN_PK_BLOB_LEN

        sk_comment = comment if comment is not None else "minisign secret key"
        _validate_single_line("comment", sk_comment)
        sk_text = (
            f"{_UNTRUSTED_COMMENT_PREFIX}{sk_comment}\n"
            f"{base64.b64encode(sk_blob).decode('ascii')}\n"
        )
        pk_text = (
            f"{_UNTRUSTED_COMMENT_PREFIX}minisign public key {key_id}\n"
            f"{base64.b64encode(pk_blob).decode('ascii')}\n"
        )
        return sk_text, pk_text

    def parse_secret_key(self, key_text: str) -> SecretKey:
        if not isinstance(key_text, str) or not key_text.strip():
            raise SigningError("signing secret key text is empty")
        if "\x00" in key_text:
            raise SigningError("signing secret key contains NUL byte")
        normalized = key_text.replace("\r\n", "\n").strip()
        if "\r" in normalized:
            raise SigningError("signing secret key contains bare CR")
        lines = normalized.split("\n")
        if len(lines) != 2 or not lines[0].startswith("untrusted comment:"):
            raise SigningError(
                "invalid minisign secret key format (expected 2 lines with untrusted comment header)"
            )

        raw = _decode_strict_b64(lines[1], label="minisign secret key")
        if len(raw) != _MINISIGN_SK_BLOB_LEN:
            raise SigningError(
                f"invalid minisign secret key length: expected {_MINISIGN_SK_BLOB_LEN} bytes, got {len(raw)}"
            )

        sig_alg = raw[0:2]
        kdf_alg = raw[2:4]
        chk_alg = raw[4:6]
        # salt = raw[6:38], opslimit = raw[38:46], memlimit = raw[46:54]
        keynum = raw[54:62]
        sk_seed = raw[62:94]
        pk_bytes = raw[94:126]
        chk = raw[126:158]

        if sig_alg != _MINISIGN_SIG_ALG_LEGACY:
            raise SigningError("unsupported minisign secret key signature algorithm")
        if kdf_alg == _MINISIGN_KDF_SCRYPT:
            raise SigningError(
                "encrypted minisign secret keys (Sc) are not supported; provide an unencrypted key"
            )
        if kdf_alg != _MINISIGN_KDF_NONE:
            raise SigningError("unsupported minisign secret key KDF algorithm")
        if chk_alg != _MINISIGN_CHK_BLAKE2B:
            raise SigningError("unsupported minisign secret key checksum algorithm")

        expected_chk = hashlib.blake2b(
            _MINISIGN_SIG_ALG_LEGACY + keynum + sk_seed + pk_bytes,
            digest_size=32,
        ).digest()
        if not hmac.compare_digest(chk, expected_chk):
            raise SigningError("minisign secret key checksum mismatch")

        try:
            priv = Ed25519PrivateKey.from_private_bytes(sk_seed)
            derived_pk = priv.public_key().public_bytes(
                serialization.Encoding.Raw,
                serialization.PublicFormat.Raw,
            )
        except Exception:
            raise SigningError("invalid Ed25519 secret key material") from None

        if not hmac.compare_digest(derived_pk, pk_bytes):
            raise SigningError("minisign secret key public key does not match private seed")

        key_id = _keynum_to_key_id(keynum)
        encoded_pk = base64.b64encode(_MINISIGN_SIG_ALG_LEGACY + keynum + pk_bytes).decode("ascii")
        pub = PublicKey(
            algorithm=self.name,
            key_id=key_id,
            keynum=keynum,
            raw_public_key=pk_bytes,
            encoded=encoded_pk,
        )
        return SecretKey(
            algorithm=self.name,
            key_id=key_id,
            keynum=keynum,
            public_key=pub,
            _material=priv,
        )

    def parse_public_key(self, pubkey_text: str) -> PublicKey:
        if not isinstance(pubkey_text, str) or not pubkey_text.strip():
            raise SigningError("public key text is empty")
        if "\x00" in pubkey_text:
            raise SigningError("public key contains NUL byte")
        normalized = pubkey_text.replace("\r\n", "\n").strip()
        if "\r" in normalized:
            raise SigningError("public key contains bare CR")
        lines = normalized.split("\n")
        if len(lines) == 2:
            if not lines[0].startswith("untrusted comment:"):
                raise SigningError("invalid 2-line minisign public key header")
            b64_line = lines[1]
        elif len(lines) == 1:
            b64_line = lines[0]
        else:
            raise SigningError(
                f"invalid minisign public key format (expected 1 or 2 lines, got {len(lines)})"
            )

        raw = _decode_strict_b64(b64_line, label="minisign public key")
        if len(raw) != _MINISIGN_PK_BLOB_LEN:
            raise SigningError(
                f"invalid minisign public key length: expected {_MINISIGN_PK_BLOB_LEN} bytes, got {len(raw)}"
            )
        sig_alg = raw[0:2]
        keynum = raw[2:10]
        pk_bytes = raw[10:42]
        if sig_alg != _MINISIGN_SIG_ALG_LEGACY:
            raise SigningError("unsupported minisign public key signature algorithm")
        try:
            Ed25519PublicKey.from_public_bytes(pk_bytes)
        except Exception as exc:
            raise SigningError("invalid Ed25519 public key bytes") from exc

        key_id = _keynum_to_key_id(keynum)
        canonical = base64.b64encode(raw).decode("ascii")
        return PublicKey(
            algorithm=self.name,
            key_id=key_id,
            keynum=keynum,
            raw_public_key=pk_bytes,
            encoded=canonical,
        )

    def sign_bytes(
        self,
        data: bytes,
        secret_key: SecretKey,
        *,
        tag: str,
        asset_name: str,
        untrusted_comment: str | None = None,
    ) -> str:
        if not isinstance(data, (bytes, bytearray)):
            raise SigningError("data must be bytes")
        if secret_key.algorithm != self.name or not isinstance(secret_key._material, Ed25519PrivateKey):
            raise SigningError(f"secret key algorithm mismatch: expected {self.name!r}")
        _validate_trusted_field("tag", tag)
        _validate_trusted_field("asset_name", asset_name)
        comment = DEFAULT_UNTRUSTED_COMMENT if untrusted_comment is None else untrusted_comment
        _validate_single_line("untrusted_comment", comment)

        priv = secret_key._material
        prehash = hashlib.blake2b(data, digest_size=64).digest()
        sig = priv.sign(prehash)
        sig_blob = _MINISIGN_SIG_ALG_PREHASH + secret_key.keynum + sig
        assert len(sig_blob) == _MINISIGN_SIG_BLOB_LEN

        trusted_comment = f"tag={tag}\tfile={asset_name}"
        global_sig = priv.sign(sig + trusted_comment.encode("utf-8"))
        assert len(global_sig) == _ED25519_SIG_LEN

        return (
            f"{_UNTRUSTED_COMMENT_PREFIX}{comment}\n"
            f"{base64.b64encode(sig_blob).decode('ascii')}\n"
            f"{_TRUSTED_COMMENT_PREFIX}{trusted_comment}\n"
            f"{base64.b64encode(global_sig).decode('ascii')}\n"
        )

    def verify_bytes(
        self,
        data: bytes,
        sig_text: str,
        public_key: PublicKey,
        *,
        expected_tag: str,
        expected_file: str,
    ) -> VerifiedSignature:
        if not isinstance(data, (bytes, bytearray)):
            raise VerificationError("data must be bytes")
        if public_key.algorithm != self.name:
            raise VerificationError(
                f"public key algorithm mismatch: expected {self.name!r}, got {public_key.algorithm!r}"
            )
        _validate_trusted_field("expected_tag", expected_tag)
        _validate_trusted_field("expected_file", expected_file)

        if not isinstance(sig_text, str) or not sig_text:
            raise VerificationError("signature text is empty")
        if len(sig_text.encode("utf-8")) > MAX_SIGNATURE_BYTES:
            raise VerificationError(
                f"signature exceeds maximum allowed size ({MAX_SIGNATURE_BYTES} bytes)"
            )
        if "\x00" in sig_text:
            raise VerificationError("signature contains NUL byte")

        normalized = sig_text.replace("\r\n", "\n")
        if "\r" in normalized:
            raise VerificationError("signature contains bare CR")
        if normalized.endswith("\n"):
            normalized = normalized[:-1]
        lines = normalized.split("\n")
        if len(lines) != 4:
            raise VerificationError(f"expected 4 lines in minisign signature, got {len(lines)}")

        if not lines[0].startswith(_UNTRUSTED_COMMENT_PREFIX):
            raise VerificationError("missing untrusted comment header in signature")
        if not lines[2].startswith(_TRUSTED_COMMENT_PREFIX):
            raise VerificationError("missing trusted comment header in signature")

        try:
            sig_blob = _decode_strict_b64(lines[1], label="signature line")
            global_sig = _decode_strict_b64(lines[3], label="global signature line")
        except SigningError as exc:
            raise VerificationError(str(exc)) from exc

        if len(sig_blob) != _MINISIGN_SIG_BLOB_LEN:
            raise VerificationError(
                f"invalid signature blob length: expected {_MINISIGN_SIG_BLOB_LEN} bytes, got {len(sig_blob)}"
            )
        if len(global_sig) != _ED25519_SIG_LEN:
            raise VerificationError(
                f"invalid global signature length: expected {_ED25519_SIG_LEN} bytes, got {len(global_sig)}"
            )

        sig_alg = sig_blob[0:2]
        if sig_alg != _MINISIGN_SIG_ALG_PREHASH:
            raise VerificationError(
                "unsupported signature header: prehashed minisign signature (ED) required"
            )
        sig_keynum = sig_blob[2:10]
        if not hmac.compare_digest(sig_keynum, public_key.keynum):
            raise VerificationError(
                f"signature key ID {_keynum_to_key_id(sig_keynum)} does not match public key {public_key.key_id}"
            )
        sig = sig_blob[10:74]

        trusted_comment = lines[2][len(_TRUSTED_COMMENT_PREFIX):]
        ed_pk = Ed25519PublicKey.from_public_bytes(public_key.raw_public_key)

        prehash = hashlib.blake2b(data, digest_size=64).digest()
        try:
            ed_pk.verify(sig, prehash)
        except InvalidSignature as exc:
            raise VerificationError("payload Ed25519 signature verification failed") from exc

        try:
            ed_pk.verify(global_sig, sig + trusted_comment.encode("utf-8"))
        except InvalidSignature as exc:
            raise VerificationError("trusted comment global signature verification failed") from exc

        fields = _parse_trusted_comment(trusted_comment)
        actual_tag = fields.get("tag")
        actual_file = fields.get("file")
        if actual_tag != expected_tag:
            raise VerificationError(
                f"trusted comment tag mismatch: expected {expected_tag!r}, got {actual_tag!r}"
            )
        if actual_file != expected_file:
            raise VerificationError(
                f"trusted comment file mismatch: expected {expected_file!r}, got {actual_file!r}"
            )

        return VerifiedSignature(
            algorithm=self.name,
            key_id=public_key.key_id,
            tag=actual_tag,
            file=actual_file,
            trusted_comment=trusted_comment,
        )


_BACKENDS: dict[str, SigningBackend] = {}


def register_algorithm(backend: SigningBackend) -> None:
    """Register a signing/verification algorithm backend."""
    _BACKENDS[backend.name] = backend


def supported_algorithms() -> tuple[str, ...]:
    """Return registered algorithm identifiers."""
    return tuple(_BACKENDS.keys())


def get_backend(algorithm: str) -> SigningBackend:
    """Look up a registered algorithm backend or fail closed."""
    backend = _BACKENDS.get(algorithm)
    if backend is None:
        raise SigningError(f"unsupported signing algorithm: {algorithm!r}")
    return backend


register_algorithm(MinisignEd25519Backend())


def generate_keypair(
    *,
    algorithm: str = ALGORITHM_MINISIGN_ED25519,
    comment: str | None = None,
) -> tuple[str, str]:
    """Generate a keypair ``(secret_key_text, public_key_text)`` for *algorithm*."""
    return get_backend(algorithm).generate_keypair(comment=comment)


def parse_secret_key(
    key_text: str,
    *,
    algorithm: str = ALGORITHM_MINISIGN_ED25519,
) -> SecretKey:
    """Parse a signing secret key using the specified algorithm backend."""
    return get_backend(algorithm).parse_secret_key(key_text)


def parse_public_key(
    pubkey_text: str,
    *,
    algorithm: str | None = None,
) -> PublicKey:
    """Parse a public key, supporting ``<algorithm>:<payload>`` prefixes."""
    if not isinstance(pubkey_text, str) or not pubkey_text.strip():
        raise SigningError("public key text is empty")
    stripped = pubkey_text.strip()
    target_alg = algorithm
    payload = pubkey_text

    if (
        "\n" not in stripped
        and "\r" not in stripped
        and not stripped.startswith("untrusted comment:")
        and ":" in stripped
    ):
        prefix, _, rest = stripped.partition(":")
        if target_alg is not None and prefix != target_alg:
            raise SigningError(
                f"public key algorithm mismatch: expected {target_alg!r}, got {prefix!r}"
            )
        target_alg = prefix
        payload = rest

    resolved_alg = target_alg or ALGORITHM_MINISIGN_ED25519
    return get_backend(resolved_alg).parse_public_key(payload)


def load_signing_key_text(
    explicit_key_text: str | None = None,
    *,
    key_file: Path | str | None = None,
) -> str | None:
    """Load raw signing key text without ever leaking key contents in errors.

    Resolution order:
    1. *explicit_key_text* (if passed; blank/whitespace returns ``None``)
    2. *key_file* (if explicitly passed)
    3. ``AKDP_SIGNING_KEY`` environment variable
    4. ``AKDP_SIGNING_KEY_FILE`` environment variable
    """
    if explicit_key_text is not None:
        return explicit_key_text if explicit_key_text.strip() else None

    if key_file is not None:
        return _read_key_file(Path(key_file), source="--key-file")

    env_key = os.environ.get(ENV_SIGNING_KEY)
    if env_key is not None and env_key.strip():
        return env_key

    env_file = os.environ.get(ENV_SIGNING_KEY_FILE)
    if env_file is not None and env_file.strip():
        return _read_key_file(Path(env_file.strip()), source=ENV_SIGNING_KEY_FILE)

    return None


def _read_key_file(path: Path, *, source: str) -> str:
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        raise RuntimeError(f"failed to read signing key from {source}") from None
    if not content.strip():
        raise RuntimeError(f"signing key file from {source} is empty")
    return content


def sign_bytes(
    data: bytes,
    secret_key: SecretKey | str,
    *,
    tag: str,
    asset_name: str,
    algorithm: str | None = None,
    untrusted_comment: str | None = None,
) -> str:
    """Sign *data* and immediately self-verify with the derived public key."""
    if isinstance(secret_key, str):
        sk = parse_secret_key(
            secret_key,
            algorithm=algorithm or ALGORITHM_MINISIGN_ED25519,
        )
    else:
        sk = secret_key
        if algorithm is not None and sk.algorithm != algorithm:
            raise SigningError(
                f"signing algorithm mismatch: expected {algorithm!r}, got {sk.algorithm!r}"
            )

    backend = get_backend(sk.algorithm)
    sig_text = backend.sign_bytes(
        data,
        sk,
        tag=tag,
        asset_name=asset_name,
        untrusted_comment=untrusted_comment,
    )
    # Fail-closed local self-verification against the derived public key.
    verify_bytes(
        data,
        sig_text,
        sk.public_key,
        expected_tag=tag,
        expected_file=asset_name,
        algorithm=sk.algorithm,
    )
    return sig_text


def verify_bytes(
    data: bytes,
    sig_text: str,
    public_key: PublicKey | str,
    *,
    expected_tag: str,
    expected_file: str,
    algorithm: str | None = None,
) -> VerifiedSignature:
    """Verify detached *sig_text* over *data* with strict tag/file binding."""
    if isinstance(public_key, str):
        try:
            pk = parse_public_key(public_key, algorithm=algorithm)
        except SigningError as exc:
            raise VerificationError(str(exc)) from exc
    else:
        pk = public_key
        if algorithm is not None and pk.algorithm != algorithm:
            raise VerificationError(
                f"verification algorithm mismatch: expected {algorithm!r}, got {pk.algorithm!r}"
            )

    backend = get_backend(pk.algorithm)
    return backend.verify_bytes(
        data,
        sig_text,
        pk,
        expected_tag=expected_tag,
        expected_file=expected_file,
    )


def sign_file(
    path: Path,
    secret_key: SecretKey | str,
    *,
    tag: str,
    asset_name: str | None = None,
    output_path: Path | None = None,
    algorithm: str | None = None,
) -> Path:
    """Sign a file on disk and atomically write its ``.sig`` sidecar."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"file to sign not found: {target}")
    bound_name = asset_name if asset_name is not None else target.name
    out = (
        Path(output_path)
        if output_path is not None
        else target.with_name(contract.sig_asset_name(target.name))
    )
    sig_text = sign_bytes(
        target.read_bytes(),
        secret_key,
        tag=tag,
        asset_name=bound_name,
        algorithm=algorithm,
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".tmp", dir=out.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(sig_text)
        os.replace(tmp_path, out)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return out


def verify_file(
    path: Path,
    sig_path: Path,
    public_key: PublicKey | str,
    *,
    expected_tag: str,
    expected_file: str | None = None,
    algorithm: str | None = None,
) -> VerifiedSignature:
    """Verify a detached ``.sig`` file against *path*."""
    target = Path(path)
    sig_file = Path(sig_path)
    if not target.is_file():
        raise FileNotFoundError(f"file to verify not found: {target}")
    if not sig_file.is_file():
        raise FileNotFoundError(f"signature file not found: {sig_file}")
    bound_name = expected_file if expected_file is not None else target.name
    return verify_bytes(
        target.read_bytes(),
        sig_file.read_text(encoding="utf-8"),
        public_key,
        expected_tag=expected_tag,
        expected_file=bound_name,
        algorithm=algorithm,
    )
