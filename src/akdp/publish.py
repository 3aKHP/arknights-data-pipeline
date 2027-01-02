"""Publish step: upload LTS ZIPs, SQLite gzip and manifest as one release.

The factory repo (3aKHP/arknights-data-pipeline) is its own distribution
point — one Release per game version, retaining all three LTS ZIP assets.

Tag convention: data-<versionId> (e.g. data-26-08-03-23-34-20_a745fc)
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from . import contract
from . import signing
from .package import _sha256
from .sqlite_artifact import validate_sqlite_descriptor

#: this repo is the distribution repo
DIST_REPO = "3aKHP/arknights-data-pipeline"
TAG_PREFIX = "data-"
#: immutable repair revisions live in their own tag namespace so 1.7-era
#: consumers (which filter on the data- prefix or follow the GitHub latest
#: flag) never see them; they are never marked --latest
DATAREV_TAG_PREFIX = "datarev-"

#: all assets go into a single release
RELEASE_ASSETS = [
    contract.EXCEL_ASSET,
    contract.LEVELS_ASSET,
    contract.STORY_ASSET,
    contract.MANIFEST_ASSET,
    contract.SQLITE_ASSET,
]

MAX_RETRIES = 3
RETRY_DELAY = 10.0


def _run_with_retry(cmd: list[str], desc: str) -> None:
    """Run a command, retry on network failures."""
    last_err = ""
    for attempt in range(1, MAX_RETRIES + 1):
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return
        last_err = f"rc={proc.returncode} stderr={proc.stderr.strip()} stdout={proc.stdout.strip()}"
        if attempt < MAX_RETRIES:
            wait = RETRY_DELAY * attempt
            print(f"  [{desc}] attempt {attempt}/{MAX_RETRIES} failed: {last_err[:200]}")
            print(f"  retrying in {wait}s...")
            time.sleep(wait)
    raise RuntimeError(f"{desc} failed after {MAX_RETRIES} attempts: {last_err}")


def _release_state(tag: str) -> dict | None:
    proc = subprocess.run(
        ["gh", "release", "view", tag, "-R", DIST_REPO,
         "--json", "isDraft,assets"],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def _asset_matches(path: Path, remote: dict) -> bool:
    if remote.get("size") != path.stat().st_size:
        return False
    digest = remote.get("digest")
    return isinstance(digest, str) and digest == f"sha256:{_sha256(path)}"


def _missing_or_invalid_assets(state: dict, asset_paths: list[Path]) -> list[Path]:
    remote = {asset.get("name"): asset for asset in state.get("assets", [])}
    return [path for path in asset_paths
            if not _asset_matches(path, remote.get(path.name, {}))]


def _existing_revisions(source_id: str) -> list[int]:
    """Publication revisions already published for this source version."""
    proc = subprocess.run(
        ["gh", "release", "list", "-R", DIST_REPO,
         "--json", "tagName,isDraft", "--limit", "500"],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"release listing failed: {proc.stderr.strip()}")
    prefix = f"{DATAREV_TAG_PREFIX}{source_id}-r"
    revisions = []
    for rel in json.loads(proc.stdout):
        tag = rel.get("tagName")
        if isinstance(tag, str) and tag.startswith(prefix) and not rel.get("isDraft"):
            tail = tag[len(prefix):]
            if tail.isdigit():
                revisions.append(int(tail))
    return revisions


def publish(
    dist: Path,
    *,
    source_id: str,
    title_suffix: str,
    dry_run: bool = True,
    revision: int = 1,
    signing_key_text: str | None = None,
    require_signature: bool = False,
) -> None:
    """Publish dist assets as a single release.

    revision=1 publishes the normal data-<versionId> release and marks it
    --latest. revision>=2 publishes an immutable datarev-<versionId>-r<N>
    repair revision: never --latest, and N must strictly exceed every
    revision already published for the same versionId.

    Two-phase: create the release (lightweight), then upload assets one by
    one with retries. This isolates network failures on large uploads.
    """
    manifest = json.loads((dist / "manifest.json").read_text(encoding="utf-8"))
    if type(revision) is not int or revision < 1:
        raise ValueError("publication revision must be a positive integer")
    manifest_revision = manifest.get("publicationRevision", 1)
    if type(manifest_revision) is not int or manifest_revision != revision:
        raise ValueError(
            f"manifest publicationRevision {manifest_revision} does not match "
            f"requested revision {revision}"
        )

    asset_paths = [dist / name for name in RELEASE_ASSETS]
    missing = [p.name for p in asset_paths if not p.is_file()]
    if missing:
        raise FileNotFoundError(f"missing dist assets: {missing}")
    if manifest.get("contractVersion") != contract.CONTRACT_VERSION:
        raise ValueError("unsupported manifest contractVersion")
    if manifest.get("source", {}).get("versionId") != source_id:
        raise ValueError("manifest source version does not match requested release")
    if manifest.get("validation", {}).get("errors") != []:
        raise ValueError("manifest must contain a successful validation result")
    for path in asset_paths:
        if path.name in (contract.MANIFEST_ASSET, contract.MANIFEST_SIG_ASSET):
            continue
        expected = manifest.get("assets", {}).get(path.name, {})
        if expected.get("size") != path.stat().st_size or expected.get("sha256") != _sha256(path):
            raise ValueError(f"local asset does not match manifest: {path.name}")

    validate_sqlite_descriptor(manifest)

    if revision >= 2:
        tag = f"{DATAREV_TAG_PREFIX}{source_id}-r{revision}"
        title = f"Game Data {title_suffix} rev {revision}"
        mark_latest = False
    else:
        tag = f"{TAG_PREFIX}{source_id}"
        title = f"Game Data {title_suffix}"
        mark_latest = True

    key_text = signing.load_signing_key_text(signing_key_text)
    if key_text is None and require_signature:
        raise RuntimeError(
            "release signing is required (--require-signature) but no signing key is configured "
            f"(set {signing.ENV_SIGNING_KEY} or {signing.ENV_SIGNING_KEY_FILE})"
        )
    if key_text is not None:
        sig_path = signing.sign_file(
            dist / contract.MANIFEST_ASSET,
            key_text,
            tag=tag,
            asset_name=contract.MANIFEST_ASSET,
            output_path=dist / contract.MANIFEST_SIG_ASSET,
        )
        asset_paths.append(sig_path)

    from .release_notes import load_context, render_data, write_preview
    _, body = render_data(manifest, load_context(dist, manifest), repo=DIST_REPO,
                          repair_text=(dist / "repair-description.txt").read_text(encoding="utf-8")
                          if (dist / "repair-description.txt").is_file() else None)
    notes_file = write_preview(dist, title, body)
    if dry_run:
        print(f"[publish:dry-run] {DIST_REPO} tag={tag} (revision {revision})")
        print(f"  assets: {[p.name for p in asset_paths]}")
        print(f"  title:  {title}")
        print(f"  latest: {mark_latest}")
        return

    if revision >= 2:
        max_existing = max(_existing_revisions(source_id), default=1)
        if revision <= max_existing:
            raise ValueError(
                f"revision {revision} must exceed the already published revision {max_existing} for {source_id}"
            )

    # Keep the release draft until every asset has been uploaded and verified.
    # A failed run therefore cannot become `latest` and the next run can resume.
    state = _release_state(tag)
    if state is None:
        _run_with_retry([
            "gh", "release", "create", tag,
            "-R", DIST_REPO,
            "--title", title,
            "--notes-file", str(notes_file),
            "--draft",
            "--latest=false",
        ], "release create draft")
        state = _release_state(tag) or {"isDraft": True, "assets": []}
    elif state.get("isDraft", False):
        _run_with_retry(["gh", "release", "edit", tag, "-R", DIST_REPO,
                         "--title", title, "--notes-file", str(notes_file)], "update draft notes")
    if revision >= 2 and not state.get("isDraft", False):
        raise ValueError(f"published repair release is immutable: {tag}")
    if not state.get("isDraft", False) and _missing_or_invalid_assets(state, asset_paths):
        # GitHub cannot convert a public release back to draft. Upload the
        # manifest first (it is the smallest asset), then replace invalid
        # data assets; consumers that enforce the manifest fail closed while
        # this repair is in progress.
        print(f"  repairing public incomplete release {tag} in place")

    # Upload assets one by one (smallest first, largest last), resuming any
    # already verified uploads left by an interrupted run.
    for asset in sorted(_missing_or_invalid_assets(state, asset_paths),
                        key=lambda p: p.stat().st_size):
        print(f"  uploading {asset.name} ({asset.stat().st_size / 1e6:.1f} MB)")
        _run_with_retry([
            "gh", "release", "upload", tag,
            "-R", DIST_REPO,
            "--clobber",
            str(asset),
        ], f"upload {asset.name}")

    state = _release_state(tag)
    if state is None or _missing_or_invalid_assets(state, asset_paths):
        raise RuntimeError(f"release {tag} is incomplete or has a digest mismatch")
    # Explicit latest control on the publish edit: `gh release edit
    # --draft=false` alone lets GitHub's default rule ("newest non-draft
    # release wins") promote a datarev revision to Latest — which 1.7-era
    # consumers follow via /releases/latest. Pass --latest=true/false
    # explicitly in both modes.
    edit_cmd = [
        "gh", "release", "edit", tag, "-R", DIST_REPO, "--draft=false",
        "--latest=true" if mark_latest else "--latest=false",
    ]
    _run_with_retry(edit_cmd, "publish verified release")
    print(f"[publish] published {tag} on {DIST_REPO}")
