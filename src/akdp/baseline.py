"""Baseline handling: download the current factory release and extract it.

Primary source: the newest data Release across both tag namespaces —
``data-<versionId>`` normal releases and ``datarev-<versionId>-r<N>``
immutable repair revisions — compared as (versionId, revision) tuples, so
a published revision supersedes the original release it repairs. Without
this, repaired summaries would never enter the normal lineage and every
subsequent normal release would re-ship the broken baseline entries.
If no data Release exists, the operator must provide a controlled local
baseline; this pipeline never fetches the legacy upstream repos.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from uuid import uuid4

from . import contract
from .check import parse_release_tag
from .package import _sha256
from .publish import DIST_REPO
from .sqlite_artifact import restore_originals, validate_sqlite_descriptor


def _gh_download(repo: str, tag: str | None, asset: str, dest: Path) -> None:
    cmd = ["gh", "release", "download"]
    if tag is not None:
        cmd.append(tag)
    cmd.extend(["-R", repo, "-p", asset, "--clobber", "-D", str(dest)])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)  # one retry
    if proc.returncode != 0:
        raise RuntimeError(f"baseline download failed: {' '.join(cmd)}\n{proc.stderr}")


def _list_release_tags() -> list[str]:
    proc = subprocess.run(
        ["gh", "release", "list", "-R", DIST_REPO,
         "--json", "tagName,isDraft,isPrerelease", "--limit", "200"],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        error = (proc.stderr or proc.stdout).lower()
        if "no releases" in error or "not found" in error or "404" in error:
            return []
        raise RuntimeError(f"factory release listing failed: {proc.stderr.strip()}")
    try:
        releases = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("factory release listing returned invalid JSON") from exc
    return [
        rel["tagName"] for rel in releases
        if not rel.get("isDraft") and not rel.get("isPrerelease")
        and isinstance(rel.get("tagName"), str)
    ]


def select_baseline_release(tags: list[str]) -> tuple[str, tuple[str, int]] | None:
    """Pick the newest (versionId, revision) data release from tag names."""
    best: tuple[str, tuple[str, int]] | None = None
    for tag in tags:
        parsed = parse_release_tag(tag)
        if parsed is None:
            continue
        if best is None or parsed > best[1]:
            best = (tag, parsed)
    return best


def _factory_release_info() -> dict | None:
    selected = select_baseline_release(_list_release_tags())
    if selected is None:
        return None
    proc = subprocess.run(
        ["gh", "release", "view", selected[0], "-R", DIST_REPO,
         "--json", "tagName,isDraft,assets"],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        error = (proc.stderr or proc.stdout).lower()
        if "no releases" in error or "not found" in error or "404" in error:
            return None
        raise RuntimeError(f"factory release lookup failed: {proc.stderr.strip()}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("factory release lookup returned invalid JSON") from exc


def _verify_asset_digest(path: Path, metadata: dict) -> None:
    expected_size = metadata.get("size")
    expected_digest = metadata.get("digest")
    actual_size = path.stat().st_size
    if not isinstance(expected_size, int):
        raise RuntimeError(f"baseline asset metadata has no valid size for {path.name}")
    if expected_size != actual_size:
        raise RuntimeError(
            f"baseline asset size mismatch for {path.name}: "
            f"expected {expected_size}, got {actual_size}"
        )
    if not isinstance(expected_digest, str) or not expected_digest.startswith("sha256:"):
        raise RuntimeError(f"baseline asset metadata has no valid digest for {path.name}")
    actual_digest = f"sha256:{_sha256(path)}"
    if expected_digest != actual_digest:
        raise RuntimeError(
            f"baseline asset digest mismatch for {path.name}: "
            f"expected {expected_digest}, got {actual_digest}"
        )


def _verify_manifest(staging: Path, release: dict) -> dict | None:
    manifest_path = staging / contract.MANIFEST_ASSET
    tag = str(release.get("tagName", ""))
    parsed = parse_release_tag(tag)
    if not manifest_path.exists():
        if tag.startswith("datarev-"):
            raise RuntimeError("repair baseline requires a manifest")
        return None  # Transition compatibility for the first factory Release.
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest["contractVersion"] != contract.CONTRACT_VERSION:
            raise ValueError(f"unsupported contractVersion {manifest['contractVersion']!r}")
        source = manifest.get("source", {})
        if not isinstance(source, dict):
            raise TypeError("manifest source must be an object")
        source_version = source.get("versionId")
        if parsed is not None and source_version != parsed[0]:
            raise ValueError("manifest source version does not match release tag")
        revision = manifest.get("publicationRevision", 1)
        if parsed is not None and (type(revision) is not int or revision != parsed[1]):
            raise ValueError("manifest publication revision does not match release tag")
        for name in (contract.EXCEL_ASSET, contract.LEVELS_ASSET, contract.STORY_ASSET):
            expected = manifest["assets"][name]
            _verify_asset_digest(staging / name, {
                "size": int(expected["size"]),
                "digest": f"sha256:{expected['sha256']}",
            })
        return manifest
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(f"factory manifest verification failed: {exc}") from exc


def _baseline_ready(baseline: Path) -> bool:
    required = [
        *(baseline / "zh_CN/gamedata/excel" / name
          for name in contract.REQUIRED_EXCEL_FILES),
        *(baseline / "zh_CN/gamedata/levels" / name
          for name in contract.REQUIRED_LEVELS_FILES),
        *(baseline / "zh_CN" / name for name in contract.REQUIRED_STORY_FILES),
    ]
    return all(path.is_file() for path in required)


def _activate_baseline(candidate: Path, baseline: Path) -> None:
    """Replace the baseline only after a complete candidate has been built."""
    previous = baseline.with_name(f".{baseline.name}.previous-{uuid4().hex}")
    had_previous = baseline.exists()
    if had_previous:
        baseline.replace(previous)
    try:
        candidate.replace(baseline)
    except Exception:
        if had_previous and previous.exists():
            previous.replace(baseline)
        raise
    if previous.exists():
        shutil.rmtree(previous)


def download_baseline(baseline: Path, *, clobber: bool = False) -> None:
    """Fetch the factory release assets into `baseline` and unzip them."""
    if not clobber and _baseline_ready(baseline):
        return
    baseline.parent.mkdir(parents=True, exist_ok=True)
    candidate = Path(tempfile.mkdtemp(
        prefix=f".{baseline.name}.staging-", dir=baseline.parent,
    ))
    staging = candidate / ".zips"
    staging.mkdir()
    try:
        factory = _factory_release_info()
        use_factory = factory is not None
        if use_factory:
            tag = factory.get("tagName")
            if not isinstance(tag, str) or not tag:
                raise RuntimeError("factory release has no tag")
            remote_assets = {
                asset.get("name"): asset for asset in factory.get("assets", [])
            }
            required = (contract.EXCEL_ASSET, contract.LEVELS_ASSET, contract.STORY_ASSET)
            if any(name not in remote_assets for name in required):
                raise RuntimeError(f"factory release {tag} is missing a required data asset")
            for asset in required:
                _gh_download(DIST_REPO, tag, asset, staging)
                _verify_asset_digest(staging / asset, remote_assets[asset])
            if contract.MANIFEST_ASSET in remote_assets:
                _gh_download(DIST_REPO, tag, contract.MANIFEST_ASSET, staging)
            manifest = _verify_manifest(staging, factory)
            has_sqlite = contract.SQLITE_ASSET in remote_assets or (
                manifest is not None and (
                    "sqlite" in manifest or contract.SQLITE_ASSET in manifest["assets"]
                )
            )
            if has_sqlite:
                if manifest is None or contract.SQLITE_ASSET not in remote_assets:
                    raise RuntimeError("SQLite baseline requires its manifest and compressed asset")
                value = validate_sqlite_descriptor(manifest)
                _gh_download(DIST_REPO, tag, contract.SQLITE_ASSET, staging)
                _verify_asset_digest(staging / contract.SQLITE_ASSET,
                                     remote_assets[contract.SQLITE_ASSET])
        else:
            raise RuntimeError(
                "factory has no published Release; seed work/baseline from a "
                "controlled snapshot before running the pipeline"
            )

        for asset in (contract.EXCEL_ASSET, contract.LEVELS_ASSET, contract.STORY_ASSET):
            with zipfile.ZipFile(staging / asset) as zf:
                zf.extractall(candidate)
        if has_sqlite:
            restore_originals(staging / contract.SQLITE_ASSET, value, candidate)
        if manifest is not None:
            # Keep the verified source identity outside the distributed zh_CN tree.
            (staging / contract.MANIFEST_ASSET).replace(candidate / contract.MANIFEST_ASSET)
        shutil.rmtree(staging)
        if not _baseline_ready(candidate):
            raise RuntimeError("downloaded baseline is missing required contract files")
        _activate_baseline(candidate, baseline)
    except Exception:
        shutil.rmtree(candidate, ignore_errors=True)
        raise
