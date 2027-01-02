"""Publish image packages to GitHub Releases.

Creates Releases with ``images-*`` tag prefix — never sets ``--latest`` so
the JSON data pipeline's ``data-*`` Releases remain the repo's latest.

- Baseline: ``images-baseline-<ver>`` with 6 shard assets
- Delta:    ``images-<ver>`` with delta zip + index.json
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from pathlib import Path

from . import contract
from . import signing
from .images_state import BUILD_STATE_ASSET
from .release_notes import load_context, render_image, write_preview

_logger = logging.getLogger(__name__)

DIST_REPO = "3aKHP/arknights-data-pipeline"
MAX_RETRIES = 3
RETRY_DELAY = 10.0


def _run_with_retry(cmd: list[str], desc: str) -> None:
    last_err = ""
    for attempt in range(1, MAX_RETRIES + 1):
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return
        last_err = f"rc={proc.returncode} stderr={proc.stderr.strip()[:300]}"
        if attempt < MAX_RETRIES:
            wait = RETRY_DELAY * attempt
            _logger.info("  [%s] attempt %d/%d failed, retry in %ss", desc, attempt, MAX_RETRIES, wait)
            time.sleep(wait)
    raise RuntimeError(f"{desc} failed after {MAX_RETRIES} attempts: {last_err}")


def _release_exists(tag: str) -> bool:
    proc = subprocess.run(
        ["gh", "release", "view", tag, "-R", DIST_REPO, "--json", "isDraft"],
        capture_output=True, text=True, check=False,
    )
    return proc.returncode == 0


def _maybe_sign_index(
    dist_dir: Path,
    tag: str,
    *,
    signing_key_text: str | None = None,
    require_signature: bool = False,
) -> Path | None:
    key_text = signing.load_signing_key_text(signing_key_text)
    if key_text is None:
        if require_signature:
            raise RuntimeError(
                "release signing is required (--require-signature) but no signing key is configured "
                f"(set {signing.ENV_SIGNING_KEY} or {signing.ENV_SIGNING_KEY_FILE})"
            )
        return None
    return signing.sign_file(
        dist_dir / contract.IMAGE_INDEX_ASSET,
        key_text,
        tag=tag,
        asset_name=contract.IMAGE_INDEX_ASSET,
        output_path=dist_dir / contract.IMAGE_INDEX_SIG_ASSET,
    )


def publish_images(
    dist_dir: Path,
    *,
    version_id: str,
    mode: str,
    dry_run: bool = True,
    delta_empty: bool = False,
    signing_key_text: str | None = None,
    require_signature: bool = False,
) -> None:
    """Publish packaged images to GitHub Releases.

    *mode* is "baseline" or "delta".  Never sets --latest.
    """
    manifest = json.loads((dist_dir / contract.IMAGE_INDEX_ASSET).read_text(encoding="utf-8"))

    if mode == "baseline":
        _publish_baseline(
            dist_dir,
            version_id,
            manifest,
            dry_run,
            signing_key_text=signing_key_text,
            require_signature=require_signature,
        )
    else:
        _publish_delta(
            dist_dir,
            version_id,
            manifest,
            dry_run,
            delta_empty=delta_empty,
            signing_key_text=signing_key_text,
            require_signature=require_signature,
        )


def _publish_baseline(
    dist_dir: Path,
    version_id: str,
    manifest: dict,
    dry_run: bool,
    *,
    signing_key_text: str | None = None,
    require_signature: bool = False,
) -> None:
    tag = f"images-baseline-{version_id}"

    shard_names = sorted(manifest.get("shards", {}).values())
    shard_paths = [dist_dir / n for n in shard_names if (dist_dir / n).exists()]
    sentinel = dist_dir / f"images-delta-{version_id}.zip"
    index_path = dist_dir / contract.IMAGE_INDEX_ASSET
    state_path = dist_dir / BUILD_STATE_ASSET

    assets = {p.name: p.stat().st_size for p in shard_paths}
    title, body = render_image(manifest, "baseline", assets, load_context(dist_dir, manifest), repo=DIST_REPO)
    notes_file = write_preview(dist_dir, title, body, "baseline-notes.md")
    delta_tag = f"images-{version_id}"
    delta_title, delta_body = render_image(manifest, "index", {}, repo=DIST_REPO)
    delta_notes = write_preview(dist_dir, delta_title, delta_body, "index-notes.md")
    sig_path = _maybe_sign_index(
        dist_dir,
        delta_tag,
        signing_key_text=signing_key_text,
        require_signature=require_signature,
    )
    if dry_run:
        print(f"[images-publish:dry-run] baseline {DIST_REPO} tag={tag}")
        if sig_path is not None:
            print(f"  sentinel tag={delta_tag} signed: {sig_path.name}")
        return

    if not _release_exists(tag):
        _run_with_retry([
            "gh", "release", "create", tag,
            "-R", DIST_REPO,
            "--title", title,
            "--notes-file", str(notes_file),
            "--latest=false",
        ], f"create baseline {tag}")

    else:
        _update_draft_notes(tag, title, notes_file)

    # Upload shard assets.
    for asset in shard_paths + [sentinel]:
        _logger.info("  uploading %s (%.1f MB)", asset.name, asset.stat().st_size / 1e6)
        _run_with_retry([
            "gh", "release", "upload", tag,
            "-R", DIST_REPO, "--clobber", str(asset),
        ], f"upload {asset.name}")

    # Create sentinel delta Release.
    if not _release_exists(delta_tag):
        _run_with_retry([
            "gh", "release", "create", delta_tag,
            "-R", DIST_REPO,
            "--title", delta_title,
            "--notes-file", str(delta_notes),
            "--latest=false",
        ], f"create sentinel {delta_tag}")
    else:
        _update_draft_notes(delta_tag, delta_title, delta_notes)
    sentinel_assets = [sentinel]
    if sig_path is not None:
        sentinel_assets.append(sig_path)
    sentinel_assets.append(index_path)
    if state_path.exists():
        sentinel_assets.append(state_path)
    for asset in sentinel_assets:
        _run_with_retry([
            "gh", "release", "upload", delta_tag,
            "-R", DIST_REPO, "--clobber", str(asset),
        ], f"upload {asset.name}")
    _logger.info("[images-publish] baseline %s + sentinel %s published", tag, delta_tag)


def _publish_delta(
    dist_dir: Path,
    version_id: str,
    manifest: dict,
    dry_run: bool,
    delta_empty: bool = False,
    *,
    signing_key_text: str | None = None,
    require_signature: bool = False,
) -> None:
    tag = f"images-{version_id}"
    delta_zip = dist_dir / f"images-delta-{version_id}.zip"
    index_path = dist_dir / contract.IMAGE_INDEX_ASSET
    state_path = dist_dir / BUILD_STATE_ASSET

    title, body = render_image(manifest, "delta", {delta_zip.name: delta_zip.stat().st_size},
                               load_context(dist_dir, manifest), repo=DIST_REPO)
    notes_file = write_preview(dist_dir, title, body, "delta-notes.md")
    sig_path = _maybe_sign_index(
        dist_dir,
        tag,
        signing_key_text=signing_key_text,
        require_signature=require_signature,
    )
    if dry_run:
        print(f"[images-publish:dry-run] delta {DIST_REPO} tag={tag}")
        if sig_path is not None:
            print(f"  signed: {sig_path.name}")
        return

    if delta_empty and _release_exists(tag):
        _logger.warning("images-publish: empty existing delta %s; skipping", tag)
        return

    if not _release_exists(tag):
        _run_with_retry([
            "gh", "release", "create", tag,
            "-R", DIST_REPO,
            "--title", title,
            "--notes-file", str(notes_file),
            "--latest=false",
        ], f"create delta {tag}")

    else:
        _update_draft_notes(tag, title, notes_file)

    assets = [delta_zip]
    if sig_path is not None:
        assets.append(sig_path)
    assets.append(index_path)
    if state_path.exists():
        assets.append(state_path)
    for asset in assets:
        _logger.info("  uploading %s (%.1f MB)", asset.name, asset.stat().st_size / 1e6)
        _run_with_retry([
            "gh", "release", "upload", tag,
            "-R", DIST_REPO, "--clobber", str(asset),
        ], f"upload {asset.name}")

    _logger.info("[images-publish] delta %s published", tag)


def _update_draft_notes(tag: str, title: str, notes: Path) -> None:
    proc = subprocess.run(["gh", "release", "view", tag, "-R", DIST_REPO, "--json", "isDraft"],
                          capture_output=True, text=True, check=True)
    if json.loads(proc.stdout).get("isDraft"):
        _run_with_retry(["gh", "release", "edit", tag, "-R", DIST_REPO,
                         "--title", title, "--notes-file", str(notes)], "update image draft notes")
