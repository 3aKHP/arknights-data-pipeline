"""Build and independently verify the full SQLite sidecar with the Rust compiler."""
from __future__ import annotations

from contextlib import closing
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
from typing import BinaryIO
import zlib

from . import contract

SQLITE_CONTRACT = "prts-mcp-sqlite/v1"
APPLICATION_ID = 0x50525453
SCHEMA_VERSION = 1
INDEX_VERSION = 1


def _hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_descriptor(
    value: dict, *, source_version: str, publication_revision: int,
    asset_size: int, asset_sha256: str,
) -> dict:
    """Validate a DB descriptor against explicit provenance and asset values."""
    if not isinstance(value, dict):
        raise ValueError("missing SQLite descriptor")
    expected = {
        "contractVersion": SQLITE_CONTRACT, "schemaVersion": SCHEMA_VERSION,
        "indexVersion": INDEX_VERSION, "language": "zh_CN",
        "sourceVersion": source_version,
        "publicationRevision": publication_revision,
        "asset": contract.SQLITE_ASSET,
    }
    for key, wanted in expected.items():
        actual = value.get(key)
        if type(actual) is not type(wanted) or actual != wanted:
            raise ValueError(f"SQLite descriptor mismatch: {key}")
    for key in ("size", "compressedSize"):
        if type(value.get(key)) is not int or value[key] <= 0:
            raise ValueError(f"invalid SQLite {key}")
    for key in ("sha256", "compressedSha256"):
        if not isinstance(value.get(key), str) or not re.fullmatch("[0-9a-f]{64}", value[key]):
            raise ValueError(f"invalid SQLite {key}")
    if not isinstance(value.get("compilerVersion"), str) or not value["compilerVersion"]:
        raise ValueError("missing SQLite compilerVersion")
    if (type(asset_size) is not int or asset_sha256 != value["compressedSha256"]
            or asset_size != value["compressedSize"]):
        raise ValueError("SQLite compressed asset differs from descriptor")
    return value


def validate_sqlite_descriptor(manifest: dict) -> dict:
    """Validate the manifest's additive DB descriptor or raise ValueError."""
    asset = manifest.get("assets", {}).get(contract.SQLITE_ASSET, {})
    return validate_descriptor(
        manifest.get("sqlite"),
        source_version=manifest.get("source", {}).get("versionId") or "manual",
        publication_revision=manifest.get("publicationRevision", 1),
        asset_size=asset.get("size"),
        asset_sha256=asset.get("sha256"),
    )


def _verify(database: Path, compressed: Path, value: dict) -> None:
    for path, size, sha in (
        (database, value["size"], value["sha256"]),
        (compressed, value["compressedSize"], value["compressedSha256"]),
    ):
        if path.stat().st_size != size or _hash(path) != sha:
            raise ValueError(f"SQLite compiler output checksum/size mismatch: {path.name}")
    # Verify gzip CRC/EOF and its decoded digest, not just two unrelated files.
    hasher = hashlib.sha256()
    count = 0
    with gzip.open(compressed, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 16), b""):
            count += len(chunk)
            hasher.update(chunk)
    if count != value["size"] or hasher.hexdigest() != value["sha256"]:
        raise ValueError("SQLite gzip does not contain the declared database")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
            raise ValueError("invalid SQLite application ID")
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise ValueError("unsupported SQLite schema")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("SQLite integrity check failed")
        metadata = dict(db.execute("SELECT key,value FROM meta"))
        required = {
            "sources_complete": "1", "derived_complete": "1",
            "compiler_version": value["compilerVersion"],
            "contract": SQLITE_CONTRACT, "index_version": str(INDEX_VERSION),
            "source_version": value["sourceVersion"],
            "publication_revision": str(value["publicationRevision"]),
            "language": "zh_CN",
        }
        if any(metadata.get(k) != v for k, v in required.items()):
            raise ValueError("SQLite metadata differs from descriptor")


def verify_source_blob(
    encoded: bytes, length: int, digest: str, *, output: BinaryIO | None = None,
) -> None:
    """Verify exactly one bounded zlib stream, optionally writing its decoded bytes."""
    if (type(length) is not int or length < 0 or not isinstance(encoded, bytes)
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise ValueError("invalid SQLite source blob")
    decoder = zlib.decompressobj()
    hasher = hashlib.sha256()
    total = 0
    remaining = encoded
    while remaining and not decoder.eof:
        try:
            chunk = decoder.decompress(remaining, min(1 << 16, length - total + 1))
        except zlib.error as exc:
            raise ValueError("invalid SQLite source compression") from exc
        total += len(chunk)
        if total > length:
            raise ValueError("SQLite source exceeds declared size")
        if output is not None:
            output.write(chunk)
        hasher.update(chunk)
        remaining = decoder.unconsumed_tail
    if not decoder.eof or decoder.unused_data:
        raise ValueError("incomplete SQLite source stream or trailing data")
    if total != length or hasher.hexdigest() != digest:
        raise ValueError("SQLite source checksum/length mismatch")


def restore_originals(compressed: Path, value: dict, destination: Path) -> None:
    """Recover the full candidate tree, including files outside the legacy ZIPs."""
    with tempfile.TemporaryDirectory(prefix=".sqlite-restore-", dir=compressed.parent) as temporary:
        database = Path(temporary) / contract.SQLITE_DATABASE
        count = 0
        with gzip.open(compressed, "rb") as source, database.open("wb") as output:
            for chunk in iter(lambda: source.read(1 << 16), b""):
                count += len(chunk)
                if count > value["size"]:
                    raise ValueError("SQLite decoded database exceeds declared size")
                output.write(chunk)
        _verify(database, compressed, value)
        root = destination.resolve()
        restored = 0
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT s.path,b.raw_len,s.sha256,b.body FROM sources s "
                "LEFT JOIN source_blobs b ON s.sha256=b.sha256 "
                "WHERE s.namespace='original' ORDER BY s.path"
            )
            for path, length, digest, encoded in rows:
                parts = path.split("/") if isinstance(path, str) else []
                if (not parts or parts[0] != "zh_CN" or len(parts) < 2
                        or any(part in ("", ".", "..") for part in parts)
                        or "\\" in path or "\0" in path):
                    raise ValueError("unsafe SQLite original source path")
                target = destination.joinpath(*parts)
                if not target.resolve().is_relative_to(root) or target.is_symlink():
                    raise ValueError("unsafe SQLite original source destination")
                # Existing ZIP files must agree; only SQLite-only files need writing.
                if target.exists():
                    if not target.is_file() or target.stat().st_size != length or _hash(target) != digest:
                        raise ValueError("SQLite original source differs from legacy ZIP")
                    verify_source_blob(encoded, length, digest)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("wb") as output:
                        verify_source_blob(encoded, length, digest, output=output)
                restored += 1
        if restored == 0:
            raise ValueError("SQLite baseline has no original source archive")


def build_sqlite(
    candidate: Path, dist: Path, *, source_info: dict | None, revision: int,
    compiler: Path | str | None = None,
) -> dict:
    executable = compiler or os.environ.get("PRTS_DATA_COMPILER") or shutil.which("prts-mcp-data-compiler")
    if not executable:
        raise RuntimeError("PRTS_DATA_COMPILER must name the Rust data compiler; no JSON-only publication fallback")
    dist.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".sqlite-build-", dir=dist) as temporary:
        root = Path(temporary)
        database = root / contract.SQLITE_DATABASE
        compressed = root / contract.SQLITE_ASSET
        command = [
            str(executable), "--input", str(candidate.resolve()),
            "--output", str(database.resolve()), "--source-version",
            (source_info or {}).get("versionId") or "manual", "--revision", str(revision),
        ]
        result = subprocess.run(command, capture_output=True, text=True, timeout=900, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"SQLite compiler failed ({result.returncode}): {result.stderr.strip()}")
        value = json.loads(database.with_name(database.name + ".meta.json").read_text(encoding="utf-8"))
        validate_descriptor(
            value,
            source_version=(source_info or {}).get("versionId") or "manual",
            publication_revision=revision,
            asset_size=compressed.stat().st_size,
            asset_sha256=_hash(compressed),
        )
        _verify(database, compressed, value)
        # The outer manifest is written last by package_candidate.
        os.replace(compressed, dist / contract.SQLITE_ASSET)
        os.replace(database, dist / contract.SQLITE_DATABASE)
        return value
