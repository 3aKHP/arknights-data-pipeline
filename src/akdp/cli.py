"""akdp CLI: fetch / baseline / merge / validate / package / publish / run.

Image pipeline sub-commands: images-fetch / images-extract / images-index /
images-variants / images-package / images-publish.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def _load_dotenv() -> None:
    """Load .env in CWD into os.environ (no external dependency)."""
    p = Path(".env")
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip().strip("'\"")
        os.environ.setdefault(key, val)


_load_dotenv()

from . import baseline as baseline_mod
from . import check as check_mod
from . import contract
from . import fetch as fetch_mod
from . import merge as merge_mod
from . import package as package_mod
from . import publish as publish_mod
from . import signing as signing_mod
from . import story as story_mod
from . import story_supplement as story_supplement_mod
from . import stronghold_archive
from . import summarize as summarize_mod
from . import validate as validate_mod
from .images_state import (
    BUILD_STATE_ASSET,
    build_next_state,
    load_build_state,
    merge_incremental_index,
    state_matches_previous_index,
    write_build_state,
)
from .normalize import normalize_extraction, policy_manifest


def _load_probes(workdir: Path, args: argparse.Namespace) -> dict:
    probes: dict = {}
    for pf in (getattr(args, "probes_file", None), workdir / "probes.json"):
        if pf is not None and pf.exists():
            probes.update(json.loads(pf.read_text(encoding="utf-8")))
    if args.probe_operator:
        probes.setdefault("operators", []).extend(args.probe_operator)
    if args.probe_event:
        probes.setdefault("events", []).extend(args.probe_event)
    return probes


def _tool_versions() -> dict:
    import importlib.metadata

    versions = {}
    for pkg in ("arkprts", "unitypy"):
        try:
            versions[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            pass
    astr = Path("vendor/ASTR-Script") / ".git"
    if astr.exists():
        proc = subprocess.run(
            ["git", "-C", str(astr.parent), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode == 0:
            versions["ASTR-Script"] = {
                "sourceCommit": proc.stdout.strip(),
                "source": "050644zf/ASTR-Script",
            }
    flatc = shutil.which("flatc")
    if flatc:
        proc = subprocess.run([flatc, "--version"], capture_output=True, text=True, check=False)
        versions["flatc"] = {
            "version": proc.stdout.strip() or proc.stderr.strip(),
            "sourceCommit": contract.TORAPPU_FLATC_COMMIT,
        }
    return versions


def cmd_baseline(args: argparse.Namespace) -> int:
    baseline_mod.download_baseline(args.workdir / "baseline", clobber=args.clobber)
    print(f"baseline ready at {args.workdir / 'baseline'}")
    return 0


def cmd_fetch(args: argparse.Namespace) -> int:
    extract = args.workdir / "extract"
    fetch_mod.run_arkprts(extract, server=args.server, attempts=args.attempts)
    problems = fetch_mod.check_extraction(extract, server=args.server)
    if problems:
        for p in problems:
            print(f"[fetch] ERROR: {p}", file=sys.stderr)
        return 1
    print(f"extraction ready at {extract}")
    return 0


def _update_stronghold(workdir: Path, **kwargs) -> dict:
    baseline = workdir / "baseline"
    manifest = baseline / contract.MANIFEST_ASSET
    meta = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else None
    return stronghold_archive.update_stronghold_archive(
        baseline, workdir / "normalized", workdir / "candidate", baseline_meta=meta, **kwargs,
    )


def cmd_stronghold_seed(args: argparse.Namespace) -> int:
    meta = None
    if any(value is not None for value in (args.release_tag, args.version_id, args.revision)):
        if not (args.release_tag and args.version_id and args.revision):
            raise ValueError("provide --release-tag, --version-id and --revision together")
        meta = {"releaseTag": args.release_tag, "versionId": args.version_id,
                "publicationRevision": args.revision}
    archive = _update_stronghold(args.workdir, seed_path=args.seed, seed_meta=meta)
    print(f"Stronghold archive: {len(archive['seasons'])} seasons")
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    workdir = args.workdir
    zh_view = normalize_extraction(workdir / "extract", workdir / "normalized", server=args.server)
    capture_time = stronghold_archive.retry_capture_time(workdir)
    baseline = workdir / "baseline" / "zh_CN"
    candidate = workdir / "candidate" / "zh_CN"
    stats = merge_mod.merge_trees(baseline, zh_view, candidate)
    _update_stronghold(workdir, now=capture_time)
    stats.reconcile_generated(baseline, candidate, contract.STRONGHOLD_ARCHIVE_REL)
    info = merge_mod.load_hot_update_version(workdir / "extract")
    (workdir / "merge.json").write_text(
        json.dumps({"stats": stats.to_dict(), "source": info}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    d = stats.to_dict()
    print(f"merged: +{d['added']} ~{d['changed']} ={d['unchanged']} kept {d['kept_from_baseline']}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    remote = check_mod.fetch_remote_version(args.server)
    from . import provenance
    status, event = provenance.inspect_remote(remote, check_mod.DIST_REPO)
    provenance.report(status, event, args.workdir)
    if status == "content_drift":
        return 1
    published = check_mod.latest_published_version()
    changed = status == "new_version"
    print(f"remote versionId:    {remote['versionId']} (manifest {remote['manifestVersion']})")
    print(f"published versionId: {published}")
    print("CHANGED" if changed else "UNCHANGED")
    return 0 if changed else 2


def cmd_story(args: argparse.Namespace) -> int:
    candidate = args.workdir / "candidate"
    zh = candidate / "zh_CN"
    # Regenerate the roguelike supplement catalog on every run (cheap, pure
    # table-driven) so merge-inherited stale copies cannot survive.
    merge_path = args.workdir / "merge.json"
    merge_info = json.loads(merge_path.read_text(encoding="utf-8")) if merge_path.exists() else {}
    source_version = (merge_info.get("source") or {}).get("versionId")
    supplement = story_supplement_mod.build_supplement(zh, source_version=source_version)
    (zh / story_supplement_mod.SUPPLEMENT_FILENAME).write_text(
        json.dumps(supplement, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    print(f"story supplement: {len(supplement['events'])} events, "
          f"{sum(len(e['chapters']) for e in supplement['events'])} chapters, "
          f"skipped missing source {len(supplement['skipped_missing_source'])}")
    stats = story_mod.convert_stories(candidate, args.astr_path)
    (args.workdir / "story.json").write_text(
        json.dumps(stats.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"story: converted {len(stats.converted)}, "
          f"missing source {len(stats.missing_source)}, failed {len(stats.failed)}")
    for f in stats.failed:
        print(f"[story] FAIL {f['story']}: {f['error']}", file=sys.stderr)
    return 1 if stats.failed else 0


def cmd_summarize(args: argparse.Namespace) -> int:
    merge_path = args.workdir / "merge.json"
    merge_info = json.loads(merge_path.read_text(encoding="utf-8")) if merge_path.exists() else {}
    stats = summarize_mod.run_summarize(
        args.workdir / "candidate",
        run_meta={
            "version_id": (merge_info.get("source") or {}).get("versionId"),
            "publication_revision": getattr(args, "revision", 1),
        },
    )
    (args.workdir / "summarize.json").write_text(
        json.dumps(stats.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return 1 if stats.failed_details else 0


def cmd_validate(args: argparse.Namespace) -> int:
    merge_path = args.workdir / "merge.json"
    merge_info = json.loads(merge_path.read_text(encoding="utf-8")) if merge_path.exists() else {}
    result = validate_mod.validate_candidate(
        args.workdir / "candidate",
        baseline=args.workdir / "baseline",
        probes=_load_probes(args.workdir, args),
        expected_source_version=(merge_info.get("source") or {}).get("versionId"),
    )
    (args.workdir / "validation.json").write_text(
        json.dumps(
            {"errors": result.errors, "warnings": result.warnings, "metrics": result.metrics},
            ensure_ascii=False, indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    for w in result.warnings:
        print(f"[validate] WARN: {w}")
    for e in result.errors:
        print(f"[validate] ERROR: {e}", file=sys.stderr)
    print(f"validation {'PASS' if result.ok else 'FAIL'}")
    return 0 if result.ok else 1


def cmd_package(args: argparse.Namespace) -> int:
    workdir = args.workdir
    merge_info = json.loads((workdir / "merge.json").read_text(encoding="utf-8")) if (workdir / "merge.json").exists() else {}
    validation = json.loads((workdir / "validation.json").read_text(encoding="utf-8")) if (workdir / "validation.json").exists() else {}
    story_stats = json.loads((workdir / "story.json").read_text(encoding="utf-8")) if (workdir / "story.json").exists() else {}
    summarize_stats = json.loads((workdir / "summarize.json").read_text(encoding="utf-8")) if (workdir / "summarize.json").exists() else {}
    manifest = package_mod.package_candidate(
        workdir / "candidate",
        workdir / "dist",
        source_info=merge_info.get("source"),
        merge_stats=merge_info.get("stats"),
        validation=validation,
        story_stats=story_stats,
        summarize_stats=summarize_stats,
        tool_versions=_tool_versions(),
        normalization=policy_manifest(),
        revision=getattr(args, "revision", 1),
        llm_ledger=workdir / "llm-ledger.jsonl",
        sqlite_compiler=getattr(args, "sqlite_compiler", None),
        baseline=workdir / "baseline",
    )
    for name, meta in manifest["assets"].items():
        print(f"packaged {name} ({meta['size'] / 1e6:.1f} MB, sha256 {meta['sha256'][:12]}…)")
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    workdir = args.workdir
    merge_info = json.loads((workdir / "merge.json").read_text(encoding="utf-8"))
    source = merge_info.get("source") or {}
    source_id = source.get("versionId") or "manual"
    publish_mod.publish(
        workdir / "dist", source_id=source_id,
        title_suffix=source_id, dry_run=not args.execute,
        revision=getattr(args, "revision", 1),
        signing_key_text=signing_mod.load_signing_key_text(),
        require_signature=getattr(args, "require_signature", False),
    )
    return 0


def cmd_sign_file(args: argparse.Namespace) -> int:
    try:
        key_text = signing_mod.load_signing_key_text(key_file=args.key_file)
        if key_text is None:
            raise RuntimeError(
                f"no signing key configured (pass --key-file or set "
                f"{signing_mod.ENV_SIGNING_KEY} / {signing_mod.ENV_SIGNING_KEY_FILE})"
            )
        sk = signing_mod.parse_secret_key(key_text, algorithm=args.algorithm)
        out = signing_mod.sign_file(
            args.path,
            sk,
            tag=args.tag,
            asset_name=args.asset_name,
            output_path=args.output,
            algorithm=args.algorithm,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[sign-file] ERROR: {exc}", file=sys.stderr)
        return 1
    bound_name = args.asset_name if args.asset_name is not None else args.path.name
    print(
        f"signed {args.path} -> {out} "
        f"(algorithm={sk.algorithm}, key_id={sk.key_id}, tag={args.tag}, file={bound_name})"
    )
    return 0


def cmd_verify_file(args: argparse.Namespace) -> int:
    try:
        pubkey_input = args.pubkey
        try:
            pk = signing_mod.parse_public_key(pubkey_input, algorithm=args.algorithm)
        except signing_mod.SigningError:
            if "\n" not in pubkey_input and "\r" not in pubkey_input and Path(pubkey_input).is_file():
                pk = signing_mod.parse_public_key(
                    Path(pubkey_input).read_text(encoding="utf-8"),
                    algorithm=args.algorithm,
                )
            else:
                raise
        verified = signing_mod.verify_file(
            args.path,
            args.sig,
            pk,
            expected_tag=args.tag,
            expected_file=args.asset_name,
            algorithm=args.algorithm,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[verify-file] FAIL: {exc}", file=sys.stderr)
        return 1
    print(
        f"verified {args.path} "
        f"(algorithm={verified.algorithm}, key_id={verified.key_id}, "
        f"tag={verified.tag}, file={verified.file})"
    )
    return 0


def cmd_release_notes(args: argparse.Namespace) -> int:
    from .notes_refresh import refresh
    results = refresh(args.tag, args.workdir / 'release-notes-refresh',
                      repo=args.repo, execute=args.execute)
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


def _image_baseline_needed(args, previous, version):
    if getattr(args, "image_format", "v1") != "v2":
        return previous is None
    if getattr(args, "rebaseline", False) or not previous or previous.get("schemaVersion") != "akdp-images/v2":
        return True
    def quarter(value):
        import re
        match = re.match(r"^(\d{2,4})-(\d{2})-", value)
        if not match or not 1 <= int(match[2]) <= 12:
            raise ValueError("image version must start with a valid year-month-date")
        return int(match[1]), (int(match[2]) - 1) // 3
    return quarter(previous["baselineVersion"]) != quarter(version)


def cmd_images_fetch(args: argparse.Namespace) -> int:
    from . import images_fetch
    from .images_extract import _load_skin_ids

    cache_dir = args.workdir / "images-cache"
    previous_index = None
    previous_index_path = args.workdir / "images-prev" / "index.json"
    if previous_index_path.exists():
        try:
            previous_index = json.loads(previous_index_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    previous_state = load_build_state(args.workdir / "images-prev" / BUILD_STATE_ASSET)
    excel_dir = getattr(args, "excel_dir", None)
    valid_skin_ids: set[str] = set()
    if excel_dir is not None and excel_dir.is_dir():
        valid_skin_ids = _load_skin_ids(excel_dir)

    from .images_inventory import inventory_usable
    rebuild_inventory = not inventory_usable(previous_state)
    rebaseline = False
    if getattr(args, "image_format", "v1") == "v2":
        remote = check_mod.fetch_remote_version(args.server)
        rebaseline = _image_baseline_needed(args, previous_index, remote["versionId"])
    incremental = bool(
        not rebuild_inventory and not rebaseline and previous_state
        and valid_skin_ids
        and state_matches_previous_index(previous_state, previous_index)
    )
    if not incremental and not (
        getattr(args, "allow_inventory_rebuild", False)
        and os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    ):
        print("[images-fetch] inventory rebuild requires --allow-inventory-rebuild on a GitHub-hosted runner; no bundles downloaded", file=sys.stderr)
        return 1

    previous_hashes = previous_state.bundle_hashes if incremental and previous_state else {}
    new_skin_ids = valid_skin_ids - previous_state.valid_skin_ids if incremental and previous_state else set()
    required_bundles = previous_state.bundles_for(new_skin_ids) if incremental and previous_state else set()
    if incremental:
        from .images_inventory import classify
        coverage = classify(excel_dir, valid_skin_ids, previous_state.inventory)
        for skin, evidence in coverage.items():
            if skin in new_skin_ids or evidence != previous_state.coverage.get(skin):
                required_bundles.update(source[0] for source in evidence["sources"])

    stats, info = images_fetch.fetch_image_bundles(
        cache_dir,
        server=args.server,
        prev_hashes=previous_hashes,
        required_bundles=required_bundles,
        reuse_cached=not incremental,
    )
    (cache_dir / "hashes.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    plan = {
        "incremental": incremental,
        "excelDir": str(excel_dir.resolve()) if excel_dir else None,
        "sourceFingerprint": info.get("contentFingerprint", ""),
        "versionId": info.get("versionId", ""),
        "bundleHashes": info.get("hashes", {}),
        "downloadedBundles": stats.downloaded,
        "removedBundles": stats.removed,
        "currentValidSkinIds": sorted(valid_skin_ids),
        "newSkinIds": sorted(new_skin_ids),
        "requiredBundles": sorted(required_bundles),
    }
    (args.workdir / "images-plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    d = stats.to_dict()
    print(f"images-fetch: downloaded {d['downloaded']}, "
          f"changed {d['changed']}, required {d['required']}, "
          f"unchanged {d['skipped_unchanged']}, failed {d['failed']}, bytes {d['downloaded_bytes']} "
          f"(versionId={info.get('versionId')})")
    for f in stats.failed:
        print(f"[images-fetch] FAIL {f['bundle']}: {f['error']}", file=sys.stderr)
    return 1 if stats.failed else 0


def cmd_images_extract(args: argparse.Namespace) -> int:
    from . import images_extract

    excel = args.excel_dir
    if not excel.is_dir():
        print(f"[images-extract] excel dir not found: {excel}", file=sys.stderr)
        print("  Pass --excel-dir <path> pointing at gamedata/excel/", file=sys.stderr)
        return 1

    plan_path = args.workdir / "images-plan.json"
    bundle_paths = None
    if plan_path.exists():
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        bundle_paths = set(plan.get("downloadedBundles", []))
    output = args.workdir / "images-out"
    # extract_images clears old PNGs; also discard the previous derived index.
    (output / "index.json").unlink(missing_ok=True)
    from .images_inventory import scan_bundle
    from .images_fetch import _safe_filename
    inventory = {}
    if plan_path.exists() and plan.get("incremental"):
        previous_state = load_build_state(args.workdir / "images-prev" / BUILD_STATE_ASSET)
        if previous_state:
            inventory.update(previous_state.inventory)
    hashes = plan.get("bundleHashes", {}) if plan_path.exists() else {}
    inventory = {name: record for name, record in inventory.items() if name in hashes}
    try:
        selected = sorted(bundle_paths or set())
        for number, bundle in enumerate(selected, 1):
            inventory[bundle] = scan_bundle(
                (args.workdir / "images-cache" / _safe_filename(bundle)).read_bytes(), hashes[bundle])
            if number % 50 == 0 or number == len(selected):
                print(f"images-scan: {number}/{len(selected)} bundles inspected", flush=True)
    except Exception as exc:
        print(f"[images-extract] inventory scan failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    (args.workdir / "images-inventory.json").write_text(json.dumps(inventory, indent=2) + "\n")
    stats = images_extract.extract_images(
        args.workdir / "images-cache", output, excel, bundle_paths,
    )
    (args.workdir / "images-extract.json").write_text(
        json.dumps(stats.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    d = stats.to_dict()
    print(f"images-extract: {d['extracted']} sprites extracted, "
          f"{d['skipped_not_skin']} skipped, {d['failed']} failed "
          f"({d['bundles_processed']} bundles)")
    for f in stats.failed:
        label = f.get('name') or f.get('bundle', '?')
        print(f"[images-extract] FAIL {label}: {f['error']}", file=sys.stderr)
    return 1 if stats.failed else 0


def cmd_images_index(args: argparse.Namespace) -> int:
    from . import images_index

    excel = args.excel_dir
    if not excel.is_dir():
        print(f"[images-index] excel dir not found: {excel}", file=sys.stderr)
        print("  Pass --excel-dir <path> pointing at gamedata/excel/", file=sys.stderr)
        return 1

    # Read versionId from hashes.json if available.
    version_id = _images_version_id(args.workdir)

    index, stats = images_index.generate_index(
        args.workdir / "images-out",
        args.excel_dir,
        version_id=version_id,
    )
    images_index.write_index_atomic(args.workdir / "images-out" / "index.json", index)
    d = stats.to_dict()
    print(f"images-index: {d['indexed']} indexed, {d['skipped']} skipped "
          f"(versionId={version_id})")
    if d["missing_from_tables"]:
        print(f"[images-index] WARN: {d['missing_from_tables']} PNGs not in skin_table")
    return 0


def cmd_images_variants(args: argparse.Namespace) -> int:
    from . import images_variants

    images_dir = args.workdir / "images-out"
    index_path = images_dir / "index.json"
    if not index_path.exists():
        print("[images-variants] index.json not found; run images-index first", file=sys.stderr)
        return 1

    stats = images_variants.generate_variants(images_dir, index_path)
    d = stats.to_dict()
    print(f"images-variants: {d['generated']} generated, {d['failed']} failed")
    for f in stats.failed:
        print(f"[images-variants] FAIL {f['skin_id']}.{f['tier']}: {f['error']}", file=sys.stderr)
    return 1 if stats.failed else 0


def _images_version_id(workdir: Path) -> str:
    """Read versionId from images-cache/hashes.json."""
    hashes_file = workdir / "images-cache" / "hashes.json"
    if hashes_file.exists():
        return json.loads(hashes_file.read_text(encoding="utf-8")).get("versionId", "")
    return ""


def cmd_images_package(args: argparse.Namespace) -> int:
    from . import images_package

    index_path = args.workdir / "images-out" / "index.json"
    if not index_path.exists():
        print("[images-package] index.json not found; run images-index first", file=sys.stderr)
        return 1

    version_id = _images_version_id(args.workdir)
    if not version_id:
        print("[images-package] versionId unknown (hashes.json not found)", file=sys.stderr)
        return 1

    prev_index = args.workdir / "images-prev" / "index.json"
    plan_path = args.workdir / "images-plan.json"
    if plan_path.exists():
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    else:
        plan = None
    if plan is not None:
        partial_index = json.loads(index_path.read_text(encoding="utf-8"))
        previous_index = None
        if prev_index.exists():
            previous_index = json.loads(prev_index.read_text(encoding="utf-8"))
        previous_state = load_build_state(args.workdir / "images-prev" / BUILD_STATE_ASSET)
        valid_skin_ids = set(plan.get("currentValidSkinIds", []))
        processed_bundles = set(plan.get("downloadedBundles", []))
        removed_bundles = set(plan.get("removedBundles", []))
        extract_stats = json.loads((args.workdir / "images-extract.json").read_text(encoding="utf-8"))
        if extract_stats.get("failed", 0):
            print("[images-package] extraction failures prevent publication", file=sys.stderr)
            return 1
        processed_candidates = extract_stats.get("bundle_candidates", {})
        if not all(isinstance(v, list) for v in processed_candidates.values()):
            print("[images-package] invalid extracted bundle candidates", file=sys.stderr)
            return 1
        known_affected = set(partial_index.get("artworks", {}))
        if previous_state and plan.get("incremental"):
            known_affected |= previous_state.candidates_for(processed_bundles | removed_bundles)
            known_affected |= previous_state.valid_skin_ids - valid_skin_ids
        if not plan.get("incremental"):
            known_affected |= set((previous_index or {}).get("artworks", {}))
        merged_index = merge_incremental_index(
            previous_index,
            partial_index,
            valid_skin_ids=valid_skin_ids,
            affected_skin_ids=known_affected,
        )
        if not merged_index.get("currentVersion"):
            print("[images-package] merged index lacks currentVersion", file=sys.stderr)
            return 1
        from .images_inventory import SCANNER_VERSION, classify, inventory_complete, validate_coverage
        try:
            inventory = json.loads((args.workdir / "images-inventory.json").read_text())
            if not inventory_complete(inventory, plan.get("bundleHashes", {})) or not plan.get("sourceFingerprint"):
                raise ValueError("incomplete or stale resource inventory")
            coverage = classify(Path(plan["excelDir"]), valid_skin_ids, inventory)
            report = {"scannerVersion": SCANNER_VERSION, "sourceFingerprint": plan["sourceFingerprint"],
                      "coverage": coverage}
            (args.workdir / "images-coverage.json").write_text(json.dumps(report, indent=2) + "\n")
            print("images-coverage: " + ", ".join(f"{status}={sum(v['status'] == status for v in coverage.values())}"
                  for status in ("available", "no_standalone_art", "unresolved")))
            validate_coverage(coverage, merged_index["artworks"], (previous_index or {}).get("artworks", {}), valid_skin_ids)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            print(f"[images-package] {exc}", file=sys.stderr)
            return 1
        from .images_index import write_index_atomic

        write_index_atomic(index_path, merged_index)
        (args.workdir / "images-dist").mkdir(parents=True, exist_ok=True)
        next_state = build_next_state(
            previous_state if plan.get("incremental") else None,
            version_id=merged_index["currentVersion"],
            bundle_hashes=plan.get("bundleHashes", {}),
            processed_candidates=processed_candidates,
            valid_skin_ids=valid_skin_ids,
        )
        next_state = replace(next_state, inventory=inventory, scanner_version=SCANNER_VERSION,
                             source_fingerprint=plan["sourceFingerprint"], coverage=coverage)
        write_build_state(args.workdir / "images-dist" / BUILD_STATE_ASSET, next_state)
    else:
        print("[images-package] resource inventory plan is required", file=sys.stderr)
        return 1
    if getattr(args, "image_format", "v1") == "v2":
        from . import images_parts
        previous = json.loads(prev_index.read_text()) if prev_index.exists() else None
        if _image_baseline_needed(args, previous, version_id):
            previous = None
        raw = json.loads(index_path.read_text())
        raw["currentVersion"] = version_id
        # Each candidate has its own directory so persistent workdirs can advance versions.
        candidate_dist = args.workdir / "images-dist" / images_parts.flat(version_id)
        final_index = images_parts.package(
            args.workdir / "images-out", raw, candidate_dist,
            previous, getattr(args, "part_target_bytes", 1024**3),
        )
        if previous is not None:
            images_parts.atomic_json(candidate_dist / "previous-index.json", previous)
        state = args.workdir / "images-dist" / BUILD_STATE_ASSET
        if state.exists():
            build_state = load_build_state(state)
            if build_state is None or not state_matches_previous_index(build_state, final_index):
                raise ValueError("candidate build state does not match packaged version")
            shutil.copy2(state, candidate_dist / BUILD_STATE_ASSET)
        parts = final_index["deltaParts"] if previous else final_index["baselineParts"]
        summary = {"imageFormat": "v2", "versionId": version_id, "mode": "delta" if previous else "baseline", "baselineVersion": final_index["baselineVersion"], "delta": {"empty": not parts}, "parts": len(parts), "totalBytes": sum(part["bytes"] for part in parts)}
        (args.workdir / "images-package.json").write_text(json.dumps(summary, indent=2) + "\n")
        from .release_notes import prepare_images
        prepare_images(candidate_dist, final_index, previous, getattr(args, "excel_dir", None),
                       repo=getattr(args, "image_repo", check_mod.DIST_REPO))
        print(f"images-package: v2 {summary['mode']}, {len(parts)} parts")
        return 0
    final_index, stats = images_package.package_images(
        args.workdir / "images-out",
        args.workdir / "images-dist",
        prev_index,
        version_id,
    )
    (args.workdir / "images-package.json").write_text(
        json.dumps(stats.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    d = stats.to_dict()
    from .release_notes import prepare_images, read_json
    prepare_images(args.workdir / "images-dist", final_index,
                   read_json(prev_index) if prev_index.exists() else None,
                   getattr(args, "excel_dir", None), repo=getattr(args, "image_repo", check_mod.DIST_REPO))
    if d["mode"] == "baseline":
        print(f"images-package: BASELINE {d['baselineVersion']} "
              f"({len(d['shards'])} shards, {d['totalBytes']/1e9:.2f} GB)")
    else:
        delta = d["delta"]
        print(f"images-package: DELTA {d['baselineVersion']} → {version_id} "
              f"(+{delta['added']} ~{delta['changed']} -{delta['removed']}, "
              f"{d['totalBytes']/1e6:.1f} MB)")
    return 0


def cmd_images_publish(args: argparse.Namespace) -> int:
    from . import images_publish

    pkg_file = args.workdir / "images-package.json"
    pkg = json.loads(pkg_file.read_text()) if pkg_file.exists() else {}
    dist_dir = args.workdir / "images-dist"
    if pkg.get("imageFormat") == "v2":
        from .images_parts import flat
        dist_dir = dist_dir / flat(pkg["versionId"])
    dist_index = dist_dir / "index.json"
    if not dist_index.exists():
        print("[images-publish] images-dist/index.json not found; run images-package first", file=sys.stderr)
        return 1

    # Read authoritative version from the packaged index, not hashes.json.
    manifest = json.loads(dist_index.read_text(encoding="utf-8"))
    version_id = manifest.get("currentVersion", "")
    if not version_id:
        print("[images-publish] currentVersion missing from index.json", file=sys.stderr)
        return 1

    pkg_file = args.workdir / "images-package.json"
    if not pkg_file.exists():
        print("[images-publish] run images-package first", file=sys.stderr)
        return 1
    pkg = json.loads(pkg_file.read_text(encoding="utf-8"))
    mode = pkg.get("mode", "")
    delta_empty = pkg.get("delta", {}).get("empty", False)
    if mode not in ("baseline", "delta"):
        print(f"[images-publish] unknown mode: {mode}", file=sys.stderr)
        return 1

    require_signature = getattr(args, "require_signature", False)
    if manifest.get("schemaVersion") == "akdp-images/v2":
        if require_signature:
            raise RuntimeError("release signing (--require-signature) is not yet supported for akdp-images/v2")
        from .images_publish_v2 import publish
        previous_path = dist_dir / "previous-index.json"
        if not previous_path.exists():
            previous_path = args.workdir / "images-prev" / "index.json"
        previous = json.loads(previous_path.read_text()) if previous_path.exists() else None
        if manifest["baselineVersion"] == version_id:
            previous = None
        publish(dist_dir, getattr(args, "image_repo", check_mod.DIST_REPO), previous, dry_run=not args.execute)
    else:
        images_publish.publish_images(
            dist_dir, version_id=version_id, mode=mode,
            dry_run=not args.execute, delta_empty=delta_empty,
            signing_key_text=signing_mod.load_signing_key_text(),
            require_signature=require_signature,
        )

    if args.execute:
        # Advance prev index on successful publish.
        prev_dir = args.workdir / "images-prev"
        prev_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            dist_dir / "index.json",
            prev_dir / "index.json",
        )
        state_path = dist_dir / BUILD_STATE_ASSET
        if state_path.exists():
            shutil.copy2(state_path, prev_dir / BUILD_STATE_ASSET)
        print("[images-publish] prev index advanced")
    return 0


def _run_pipeline(
    args: argparse.Namespace,
    steps: tuple,
    published_fn,
    publish_fn,
    log_prefix: str,
) -> int:
    """Shared orchestration for JSON and image pipelines."""
    from . import provenance

    remote = check_mod.fetch_remote_version(args.server)
    status, event = provenance.inspect_remote(remote, check_mod.DIST_REPO)
    provenance.report(status, event, args.workdir)
    if status == "content_drift":
        print(f"[{log_prefix}] same-version content drift; use the datarev repair SOP", file=sys.stderr)
        return 1
    if not args.force:
        if log_prefix == "run" and status in ("unchanged", "baseline_unknown"):
            print(f"[{log_prefix}] same published version; nothing to do")
            return 0
        published = published_fn()
        if not check_mod.version_changed(
            remote["versionId"], published, force=args.force,
        ):
            print(f"[{log_prefix}] versionId unchanged ({published}), nothing to do")
            return 0
        print(f"[{log_prefix}] version changed: {published} -> {remote['versionId']}")
    if getattr(args, "publish", False) and getattr(args, "require_signature", False):
        try:
            key_text = signing_mod.load_signing_key_text()
            if key_text is None:
                raise RuntimeError(
                    f"signing required (--require-signature) but no signing key configured "
                    f"(set {signing_mod.ENV_SIGNING_KEY} or {signing_mod.ENV_SIGNING_KEY_FILE})"
                )
            signing_mod.parse_secret_key(key_text)
        except (RuntimeError, signing_mod.SigningError) as exc:
            print(f"[{log_prefix}] {exc}", file=sys.stderr)
            return 1
    for cmd in steps:
        rc = cmd(args)
        if rc != 0:
            print(f"[{log_prefix}] step {cmd.__name__} failed, stopping (fail-closed)", file=sys.stderr)
            return rc
    if getattr(args, "publish", False):
        if log_prefix == "images-run":
            built = json.loads((args.workdir / "images-cache" / "hashes.json").read_text())
        else:
            built = json.loads((args.workdir / "merge.json").read_text())["source"]
        built_status, built_event = provenance.inspect_remote(built, check_mod.DIST_REPO)
        provenance.report(built_status, built_event, args.workdir)
        if built_status == "content_drift":
            print(f"[{log_prefix}] build input drifted; publication stopped", file=sys.stderr)
            return 1
        print(f"[{log_prefix}] auto-publishing")
        args.execute = True
        return publish_fn(args)
    return 0


def cmd_images_run(args: argparse.Namespace) -> int:
    """Orchestrate the full image pipeline: fetch → extract → index → variants → package → publish."""
    return _run_pipeline(
        args,
        (cmd_images_fetch, cmd_images_extract, cmd_images_index,
         cmd_images_variants, cmd_images_package),
        lambda: check_mod.latest_published_image_version(image_format=getattr(args, "image_format", "v1"), repo=getattr(args, "image_repo", check_mod.DIST_REPO)),
        cmd_images_publish,
        "images-run",
    )


def cmd_images_latest_tag(args: argparse.Namespace) -> int:
    """Print the latest published image delta tag (empty if none)."""
    image_format = getattr(args, "image_format", "v1")
    version = check_mod.latest_published_image_version(image_format=image_format, repo=getattr(args, "image_repo", check_mod.DIST_REPO))
    if version:
        prefix = "images2-" if image_format == "v2" else "images-"
        print(prefix + version)
    else:
        print("")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    return _run_pipeline(
        args,
        (cmd_baseline, cmd_fetch, cmd_merge, cmd_story, cmd_summarize,
         cmd_validate, cmd_package),
        check_mod.latest_published_version,
        cmd_publish,
        "run",
    )


def _publication_revision(value: str) -> int:
    revision = int(value)
    if revision < 1:
        raise argparse.ArgumentTypeError("publication revision must be a positive integer")
    return revision


def main() -> int:
    ap = argparse.ArgumentParser(prog="akdp", description=__doc__)
    ap.add_argument("--workdir", type=Path, default=Path("work"))
    ap.add_argument("--server", default="cn")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser('release-notes', help='preview or update descriptions of explicit published releases')
    p.add_argument('--tag', action='append', required=True)
    p.add_argument('--repo', default=check_mod.DIST_REPO)
    p.add_argument('--execute', action='store_true', help='update titles and bodies only')
    p.set_defaults(func=cmd_release_notes)

    p = sub.add_parser("baseline", help="download current releases as baseline")
    p.add_argument("--clobber", action="store_true")
    p.set_defaults(func=cmd_baseline)

    p = sub.add_parser("fetch", help="run arkprts extraction with retries")
    p.add_argument("--attempts", type=int, default=5)
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("check", help="compare remote versionId with latest published release")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("story", help="convert story txt to JSON via ASTR-Script")
    p.add_argument("--astr-path", type=Path, default=Path("vendor/ASTR-Script"))
    p.set_defaults(func=cmd_story)

    p = sub.add_parser("summarize", help="generate incremental LLM story/event summaries")
    p.add_argument("--revision", type=_publication_revision, default=1,
                   help="candidate publicationRevision recorded in the private ledger")
    p.set_defaults(func=cmd_summarize)

    p = sub.add_parser("merge", help="normalize + merge into candidate tree")
    p.set_defaults(func=cmd_merge)

    p = sub.add_parser("stronghold-seed", help="seed a repair candidate from a historical release")
    p.add_argument("--seed", type=Path, required=True, help="release directory or zh_CN-excel.zip")
    p.add_argument("--release-tag", help="source release tag if no manifest is available")
    p.add_argument("--version-id", help="source versionId")
    p.add_argument("--revision", type=_publication_revision, help="source publicationRevision")
    p.set_defaults(func=cmd_stronghold_seed)

    p = sub.add_parser("package", help="build LTS zips, full SQLite database and manifest")
    p.add_argument("--sqlite-compiler", type=Path, help="Rust compiler path (or PRTS_DATA_COMPILER)")
    p.add_argument("--revision", type=_publication_revision, default=1,
                   help="publicationRevision stamped into the manifest "
                        "(>=2 for datarev repair revisions)")
    p.set_defaults(func=cmd_package)

    p = sub.add_parser("validate", help="run validation gates")
    p.add_argument("--probes-file", type=Path, default=Path("config/probes.json"))
    p.add_argument("--probe-operator", action="append")
    p.add_argument("--probe-event", action="append")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("publish", help="publish releases (dry-run by default)")
    p.add_argument("--execute", action="store_true", help="actually create GitHub releases")
    p.add_argument("--revision", type=_publication_revision, default=1,
                   help="1 publishes data-<versionId>; >=2 publishes an immutable "
                        "datarev-<versionId>-r<N> repair revision (never --latest)")
    p.add_argument("--require-signature", action="store_true",
                   help="fail closed if no release signing key is configured")
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("sign-file", help="sign an asset file into a detached .sig sidecar")
    p.add_argument("path", type=Path, help="path to asset file to sign")
    p.add_argument("--tag", required=True, help="release tag bound in trusted comment")
    p.add_argument("--asset-name", default=None,
                   help="asset filename bound in trusted comment (defaults to input basename)")
    p.add_argument("--output", type=Path, default=None,
                   help="output signature path (defaults to <path>.sig)")
    p.add_argument("--key-file", type=Path, default=None,
                   help="path to signing secret key file (overrides env)")
    p.add_argument("--algorithm", default=signing_mod.ALGORITHM_MINISIGN_ED25519,
                   help="signing algorithm identifier")
    p.set_defaults(func=cmd_sign_file)

    p = sub.add_parser("verify-file", help="verify a detached .sig sidecar against an asset file")
    p.add_argument("path", type=Path, help="path to asset file to verify")
    p.add_argument("--sig", type=Path, required=True, help="path to detached .sig file")
    p.add_argument("--pubkey", required=True,
                   help="public key string, algorithm-prefixed key, or path to .pub file")
    p.add_argument("--tag", required=True, help="expected release tag in trusted comment")
    p.add_argument("--asset-name", default=None,
                   help="expected asset filename in trusted comment (defaults to input basename)")
    p.add_argument("--algorithm", default=None,
                   help="optional expected signing algorithm identifier")
    p.set_defaults(func=cmd_verify_file)

    p = sub.add_parser("images-fetch", help="download changed chararts/skinpack AB bundles")
    p.add_argument("--image-format", choices=("v1", "v2"), default="v1")
    p.add_argument("--rebaseline", action="store_true", help="rebuild complete baseline (v2 only)")
    p.add_argument("--part-target-bytes", type=int, default=1024**3)
    p.add_argument("--excel-dir", type=Path,
                   help="optional gamedata/excel path for durable incremental planning")
    p.add_argument("--allow-inventory-rebuild", action="store_true", help="allow complete inventory scan on GitHub-hosted runners")
    p.set_defaults(func=cmd_images_fetch)

    p = sub.add_parser("images-extract", help="extract Sprite PNGs from cached AB bundles")
    p.add_argument("--excel-dir", type=Path, required=True,
                   help="path to gamedata/excel/ (containing skin_table.json + character_table.json)")
    p.set_defaults(func=cmd_images_extract)

    p = sub.add_parser("images-index", help="generate index.json from extracted PNGs")
    p.add_argument("--excel-dir", type=Path, required=True,
                   help="path to gamedata/excel/")
    p.set_defaults(func=cmd_images_index)

    p = sub.add_parser("images-variants", help="generate large/preview PNGs + update index")
    p.set_defaults(func=cmd_images_variants)

    p = sub.add_parser("images-package", help="package baseline/delta zips + final index")
    p.add_argument("--image-format", choices=("v1", "v2"), default="v1")
    p.add_argument("--rebaseline", action="store_true", help="rebuild complete baseline (v2 only)")
    p.add_argument("--part-target-bytes", type=int, default=1024**3)
    p.set_defaults(func=cmd_images_package)

    p = sub.add_parser("images-publish", help="publish image releases (dry-run by default)")
    p.add_argument("--image-repo", default=check_mod.DIST_REPO)
    p.add_argument("--execute", action="store_true", help="actually create GitHub releases")
    p.add_argument("--require-signature", action="store_true",
                   help="fail closed if no release signing key is configured")
    p.set_defaults(func=cmd_images_publish)

    p = sub.add_parser("images-run", help="full image pipeline: fetch → extract → index → variants → package → publish")
    p.add_argument("--image-repo", default=check_mod.DIST_REPO)
    p.add_argument("--image-format", choices=("v1", "v2"), default="v1")
    p.add_argument("--rebaseline", action="store_true", help="rebuild complete baseline (v2 only)")
    p.add_argument("--part-target-bytes", type=int, default=1024**3)
    p.add_argument("--force", action="store_true", help="run even if versionId is unchanged")
    p.add_argument("--publish", action="store_true", help="auto-publish after successful run")
    p.add_argument("--require-signature", action="store_true",
                   help="fail closed if no release signing key is configured")
    p.add_argument("--excel-dir", type=Path, required=True,
                   help="path to gamedata/excel/")
    p.add_argument("--allow-inventory-rebuild", action="store_true", help="allow complete inventory scan on GitHub-hosted runners")
    p.set_defaults(func=cmd_images_run)

    p = sub.add_parser("images-latest-tag", help="print latest published image delta tag")
    p.add_argument("--image-format", choices=("v1", "v2"), default="v1")
    p.add_argument("--image-repo", default=check_mod.DIST_REPO)
    p.set_defaults(func=cmd_images_latest_tag)

    p = sub.add_parser("run", help="check -> baseline -> fetch -> merge -> story -> summarize -> validate -> package")
    p.add_argument("--sqlite-compiler", type=Path, help="Rust compiler path (or PRTS_DATA_COMPILER)")
    p.add_argument("--clobber", action="store_true")
    p.add_argument("--force", action="store_true", help="run even if versionId is unchanged")
    p.add_argument("--publish", action="store_true", help="auto-publish after successful run")
    p.add_argument("--require-signature", action="store_true",
                   help="fail closed if no release signing key is configured")
    p.add_argument("--attempts", type=int, default=5)
    p.add_argument("--astr-path", type=Path, default=Path("vendor/ASTR-Script"))
    p.add_argument("--probes-file", type=Path, default=Path("config/probes.json"))
    p.add_argument("--probe-operator", action="append")
    p.add_argument("--probe-event", action="append")
    p.set_defaults(func=cmd_run)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
