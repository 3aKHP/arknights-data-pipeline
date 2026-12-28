"""Accumulate retired Stronghold seasons and versions alongside the live table."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import contract

SCHEMA_VERSION = "prts-mcp-stronghold-archive/v1"
ACTIVITY = Path("zh_CN/gamedata/excel/activity_table.json")
ARCHIVE = Path("zh_CN") / contract.STRONGHOLD_ARCHIVE_REL
SEASON = "AUTOCHESS_SEASON"
VERSIONED = "AUTOCHESS"
VERIFY = "act1vautochess"


def _object(value, label: str, *, nonempty: bool = False) -> dict:
    if not isinstance(value, dict) or (nonempty and not value):
        raise ValueError(f"{label} must be a {'non-empty ' if nonempty else ''}JSON object")
    return value


def _fields(value, label: str, expected: set[str]) -> None:
    if _object(value, label).keys() != expected:
        raise ValueError(f"invalid {label} fields: {sorted(value.keys() ^ expected)}")


def _id(value, label: str) -> str:
    if (not isinstance(value, str) or not value.strip() or value in (".", "..", VERIFY)
            or any(c in value for c in ("/", "\\", "\0"))):
        raise ValueError(f"invalid {label}: {value!r}")
    return value


def _unique(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str):
    raise ValueError(f"non-finite JSON number: {value}")


def _parse(raw: bytes, label: str) -> dict:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                           parse_constant=_reject_constant)
        return _object(value, label)
    except ValueError as exc:
        raise ValueError(f"invalid {label}: {exc}") from exc


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc


def _validate_basic(sid: str, basic: dict, expected_kind: str) -> None:
    _object(basic, f"basicInfo[{sid}]", nonempty=True)
    kind = basic.get("type")
    if basic.get("id", sid) != sid or kind == "AUTOCHESS_VERIFY1":
        raise ValueError(f"invalid basicInfo for {sid}")
    if kind in (SEASON, VERSIONED) and kind != expected_kind:
        raise ValueError(f"conflicting basicInfo.type for {sid}: {kind} != {expected_kind}")


def _live(table: dict) -> dict[str, dict]:
    """Index only formal gameplay blocks. None denotes a single unversioned payload."""
    _object(table, "activity_table.json")
    _object(table.get("basicInfo"), "activity_table.json basicInfo", nonempty=True)
    activity = _object(table.get("activity"), "activity_table.json activity", nonempty=True)
    data = _object(table.get("autoChessData"), "activity_table.json autoChessData")
    result = {}
    for kind in (SEASON, VERSIONED):
        for sid, block in _object(activity.get(kind, {}), kind).items():
            if sid == VERIFY:
                continue
            _id(sid, "season id")
            if sid in result:
                raise ValueError(f"conflicting live kind for {sid}")
            _validate_basic(sid, table["basicInfo"].get(sid), kind)
            _object(block, f"{kind}[{sid}]", nonempty=True)
            # Only validated gameplay can replace history. Legacy metadata-only
            # entries with null versionId never enter this index.
            entries = {None: block} if kind == SEASON else block
            for vid, payload in entries.items():
                if kind == VERSIONED:
                    _id(vid, "version id")
                    _object(payload, f"{sid}/{vid} payload", nonempty=True)
                _metadata(data, sid, vid, payload)
            result[sid] = entries
    return result


def _gameplay_refs(block: dict) -> dict[str, set[str]]:
    bands = set(_object(block.get("bandDataListDict", {}), "bandDataListDict"))
    bosses = set(_object(block.get("bossInfoDict", {}), "bossInfoDict"))
    targets = {"bandId": bands, "bossId": bosses}

    # NPCs and battle rounds can reference IDs absent from the gameplay dictionaries.
    def collect(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "overrideAutoChessData":
                    continue  # Definitions are not references.
                if key in targets and value is not None:
                    targets[key].add(_id(value, key))
                else:
                    collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)

    collect(block)
    return {"bandDataDict": bands, "bossInfoDict": bosses}


def _metadata(data: dict, sid: str, vid: str | None, payload: dict) -> dict:
    def select(source: dict, name: str, ids: set, id_field: str | None = None) -> dict:
        entries = _object(source.get(name, {}), name)
        result = {}
        for key in sorted(ids):
            _id(key, name)
            entry = _object(entries.get(key), f"{sid} {name}[{key}]", nonempty=True)
            if id_field is not None and entry.get(id_field, key) != key:
                raise ValueError(f"invalid {id_field} for {sid} {name}[{key}]")
            result[key] = entry
        return result

    versions = {}
    if vid is not None:
        versions = select(data, "versionInfoDict", {vid})
        entry = versions[vid]
        if entry.get("versionId") != vid or entry.get("activityId") != sid:
            raise ValueError(f"invalid versionId or activityId for {sid}/{vid}")

    # Training overrides stay inside the payload. Only references from that
    # subtree can use them; unresolved training IDs still require global data.
    gameplay = payload.copy()
    training = gameplay.pop("trainingData", None)
    refs = _gameplay_refs(gameplay)
    fields = {"bandDataDict": "bandId", "bossInfoDict": "bossId"}
    if training is not None:
        training = _object(training, "trainingData")
        overrides = _object(training.get("overrideAutoChessData", {}), "overrideAutoChessData")
        for name, ids in _gameplay_refs(training).items():
            local = _object(overrides.get(name, {}), name)
            select(overrides, name, ids & local.keys(), fields[name])
            refs[name].update(ids - local.keys())

    result = {"versionInfoDict": versions}
    for name, ids in refs.items():
        result[name] = select(data, name, ids, fields[name])
    return result


def _validate_source(source: dict) -> None:
    _fields(source, "source", {"releaseTag", "versionId", "publicationRevision",
                               "activityTableSha256", "firstCaptured", "lastVerified"})
    _id(source["releaseTag"], "releaseTag")
    _id(source["versionId"], "versionId")
    revision = source["publicationRevision"]
    if type(revision) is not int or revision < 1:
        raise ValueError("invalid publicationRevision")
    tag = source["releaseTag"]
    if tag.startswith(("data-", "datarev-")) and tag != _release_tag(source["versionId"], revision):
        raise ValueError("release tag does not match source versionId and publicationRevision")
    digest = source["activityTableSha256"]
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid activityTableSha256")
    for key in ("firstCaptured", "lastVerified"):
        stamp = source[key]
        if not isinstance(stamp, str) or datetime.fromisoformat(stamp).utcoffset() != timedelta(0):
            raise ValueError(f"invalid UTC timestamp: {key}")


def _entries(season: dict) -> dict:
    return {None: season} if season["kind"] == SEASON else season["versions"]


def _validate_archive(archive: dict) -> None:
    _fields(archive, "archive", {"schemaVersion", "seasons"})
    if archive["schemaVersion"] != SCHEMA_VERSION:
        raise ValueError("unsupported Stronghold archive schemaVersion")
    for sid, season in _object(archive["seasons"], "seasons").items():
        _id(sid, "season id")
        kind = _object(season, sid).get("kind")
        if kind == SEASON:
            _fields(season, sid, {"kind", "basicInfo", "source", "autoChessData", "season"})
        elif kind == VERSIONED:
            _fields(season, sid, {"kind", "basicInfo", "versions"})
            _object(season["versions"], f"{sid} versions", nonempty=True)
        else:
            raise ValueError(f"invalid kind for {sid}")
        _validate_basic(sid, season["basicInfo"], kind)
        for vid, entry in _entries(season).items():
            if kind == VERSIONED:
                _id(vid, "version id")
                _fields(entry, f"{sid}/{vid}", {"source", "autoChessData", "payload"})
            _validate_source(entry["source"])
            key = "season" if kind == SEASON else "payload"
            payload = _object(entry[key], f"{sid} {key}", nonempty=True)
            data = _object(entry["autoChessData"], "autoChessData")
            if data != _metadata(data, sid, vid, payload):
                raise ValueError(f"unscoped or incomplete autoChessData for {sid}/{vid}")


def validate_archive_file(path: Path) -> dict:
    archive = _parse(_read(path), str(path))
    _validate_archive(archive)
    return archive


def _archive(root: Path) -> dict:
    path = root / ARCHIVE
    if path.exists() or path.is_symlink():
        return validate_archive_file(path)
    return {"schemaVersion": SCHEMA_VERSION, "seasons": {}}


def _coverage(live: dict, seasons: dict) -> set[tuple[str, str | None]]:
    keys = {(sid, vid) for sid, block in live.items() for vid in block}
    for sid, season in seasons.items():
        if sid in live and (None in live[sid]) != (season["kind"] == SEASON):
            raise ValueError(f"conflicting kind for {sid}")
        for vid in _entries(season):
            if (sid, vid) in keys:
                raise ValueError(f"live/archive overlap: {sid}/{vid}")
            keys.add((sid, vid))
    return keys


def validate_history(candidate: Path, baseline: Path | None) -> None:
    def coverage(root: Path) -> set:
        table = _parse(_read(root / ACTIVITY), str(root / ACTIVITY))
        return _coverage(_live(table), _archive(root)["seasons"])

    current = coverage(candidate)
    if baseline is not None and baseline.exists():
        if (baseline / ARCHIVE).exists() and not (candidate / ARCHIVE).exists():
            raise ValueError("missing inherited Stronghold archive")
        missing = coverage(baseline) - current
        if missing:
            raise ValueError(f"dropped Stronghold season/version: {sorted(missing)}")


def _release_tag(version: str, revision: int) -> str:
    return f"data-{version}" if revision == 1 else f"datarev-{version}-r{revision}"


def _source(meta: dict, raw: bytes, now: str | datetime | None, *, manual: bool = False) -> dict:
    _object(meta, "source metadata")
    source = _object(meta.get("source", {}), "manifest source")
    version = meta.get("versionId", meta.get("version_id", source.get("versionId")))
    if version is None and manual:
        version = "manual"
    _id(version, "source versionId")
    revision = meta.get("publicationRevision", meta.get("publication_revision", 1))
    tag = _release_tag(version, revision)
    stamp = datetime.now(UTC) if now is None else now
    if isinstance(stamp, datetime):
        if stamp.tzinfo is None:
            raise ValueError("capture time must include a timezone")
        stamp = stamp.astimezone(UTC).isoformat().replace("+00:00", "Z")
    result = {
        "releaseTag": meta.get("releaseTag", meta.get("release_tag", tag)),
        "versionId": version,
        "publicationRevision": revision,
        "activityTableSha256": hashlib.sha256(raw).hexdigest(),
        "firstCaptured": stamp,
        "lastVerified": stamp,
    }
    _validate_source(result)
    if "activityTableSha256" in meta and meta["activityTableSha256"] != result["activityTableSha256"]:
        raise ValueError("activity_table.json checksum mismatch")
    return result


def _retired(table: dict, previous: dict, live: dict, source: dict, *, seed: bool = False) -> dict:
    """Only a consecutive baseline can establish a partial version retirement."""
    retired = {}
    for sid, block in previous.items():
        current = live.get(sid, {})
        if seed and current:
            continue
        if current and (None in current) != (None in block):
            raise ValueError(f"conflicting kind for {sid}")
        missing = block.keys() - current.keys()
        if not missing:
            continue
        basic = table["basicInfo"][sid]
        data = table["autoChessData"]
        if None in missing:
            retired[sid] = {
                "kind": SEASON, "basicInfo": basic, "source": source, "season": block[None],
                "autoChessData": _metadata(data, sid, None, block[None]),
            }
        else:
            retired[sid] = {
                "kind": VERSIONED, "basicInfo": basic,
                "versions": {
                    vid: {"source": source, "payload": block[vid],
                          "autoChessData": _metadata(data, sid, vid, block[vid])}
                    for vid in sorted(missing)
                },
            }
    return retired


def _merge_history(seasons: dict, additions: dict) -> None:
    for sid, incoming in additions.items():
        if sid not in seasons:
            seasons[sid] = incoming
        elif seasons[sid]["kind"] != incoming["kind"]:
            raise ValueError(f"conflicting archived kind for {sid}")
        elif incoming["kind"] == VERSIONED:
            for vid, entry in incoming["versions"].items():
                seasons[sid]["versions"].setdefault(vid, entry)


def _read_seed(seed_path: Path, manifest: dict | None) -> bytes:
    path = seed_path / contract.EXCEL_ASSET if seed_path.is_dir() else seed_path
    if seed_path.is_dir() and not path.exists():
        return _read(seed_path / ACTIVITY)
    try:
        with path.open("rb") as stream:
            if manifest is not None:
                assets = _object(manifest.get("assets"), "assets")
                asset = _object(assets.get(contract.EXCEL_ASSET), contract.EXCEL_ASSET)
                digest = asset.get("sha256")
                if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                    raise ValueError(f"invalid seed sha256 for {contract.EXCEL_ASSET}")
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError(f"seed checksum mismatch: {path}")
                stream.seek(0)
            with zipfile.ZipFile(stream) as archive:
                if archive.namelist().count(ACTIVITY.as_posix()) != 1:
                    raise ValueError(f"expected exactly one {ACTIVITY} in {path}")
                return archive.read(ACTIVITY.as_posix())
    except (OSError, zipfile.BadZipFile) as exc:
        raise ValueError(f"invalid seed ZIP {path}: {exc}") from exc


def extract_seed_archive(
    seed_path: Path, live_activity: dict, *, seed_meta: dict | None = None,
    release_tag: str | None = None, version_id: str | None = None,
    publication_revision: int | None = None, now: str | datetime | None = None,
) -> dict:
    """Read a release directory or Excel ZIP without extracting the whole tree."""
    root = seed_path if seed_path.is_dir() else seed_path.parent
    manifest_path = root / contract.MANIFEST_ASSET
    manifest = None
    if manifest_path.exists() or manifest_path.is_symlink():
        manifest = _parse(_read(manifest_path), str(manifest_path))
    raw = _read_seed(seed_path, manifest)
    meta = dict(seed_meta or {})
    if release_tag is not None:
        meta["releaseTag"] = release_tag
    if version_id is not None:
        meta["versionId"] = version_id
    if publication_revision is not None:
        meta["publicationRevision"] = publication_revision
    source = _source(meta or manifest or {}, raw, now)
    if manifest and meta and source != _source(manifest, raw, source["firstCaptured"]):
        raise ValueError("seed identity does not match manifest")
    table = _parse(raw, str(ACTIVITY))
    retired = _retired(table, _live(table), _live(live_activity), source, seed=True)
    result = {"schemaVersion": SCHEMA_VERSION, "seasons": retired}
    _validate_archive(result)
    return result


def _prune(seasons: dict, live: dict) -> None:
    for sid in seasons.keys() & live.keys():
        season = seasons[sid]
        if (None in live[sid]) != (season["kind"] == SEASON):
            raise ValueError(f"conflicting kind for {sid}")
        if season["kind"] == SEASON:
            del seasons[sid]
        else:
            for vid in live[sid]:
                season["versions"].pop(vid, None)
            if not season["versions"]:
                del seasons[sid]


def _write_archive(target: Path, archive: dict) -> None:
    encoded = json.dumps(archive, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(encoded.encode("utf-8"))
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)


def retry_capture_time(workdir: Path) -> str | None:
    """Recover the capture clock before merge_trees clears a previous attempt.

    Only reuse a timestamp for the same pair of activity tables. Never carry
    records from a stale candidate into a new merge.
    """
    candidate = workdir / "candidate"
    baseline = workdir / "baseline" / ACTIVITY
    if not (candidate / ARCHIVE).is_file() or not baseline.is_file():
        return None
    if (not (candidate / ACTIVITY).is_file()
            or _read(candidate / ACTIVITY) != _read(workdir / "normalized" / ACTIVITY)):
        return None
    digest = hashlib.sha256(_read(baseline)).hexdigest()
    for season in validate_archive_file(candidate / ARCHIVE)["seasons"].values():
        for entry in _entries(season).values():
            if entry["source"]["activityTableSha256"] == digest:
                return entry["source"]["firstCaptured"]
    return None


def update_stronghold_archive(
    baseline_dir: Path, normalized_dir: Path, candidate_dir: Path, *,
    baseline_meta: dict | None = None, seed_path: Path | None = None,
    seed_meta: dict | None = None, now: str | datetime | None = None,
) -> dict:
    """Overlay retired records, prune live records, then atomically replace the archive."""
    # The file overlay would hide a missing extraction behind the baseline copy.
    root = normalized_dir if normalized_dir.exists() else candidate_dir
    raw_live = _read(root / ACTIVITY)
    table = _parse(raw_live, str(root / ACTIVITY))
    live = _live(table)
    if seed_path is not None and root != candidate_dir and _read(candidate_dir / ACTIVITY) != raw_live:
        raise ValueError("candidate activity_table.json differs from normalized extraction")
    archive = _archive(baseline_dir)
    seasons = archive["seasons"]
    target = candidate_dir / ARCHIVE
    if baseline_dir.exists():
        raw = _read(baseline_dir / ACTIVITY)
        previous = _parse(raw, str(baseline_dir / ACTIVITY))
        previous_live = _live(previous)
        _coverage(previous_live, seasons)
        source = _source(baseline_meta or {}, raw, now, manual=True)
        retired = _retired(previous, previous_live, live, source)
    else:
        retired = {}

    # A repair can be repeated or seeded from multiple historical releases.
    if target.exists():
        _merge_history(seasons, validate_archive_file(target)["seasons"])
    _prune(seasons, live)
    _merge_history(seasons, retired)
    if seed_path is not None:
        seed = extract_seed_archive(seed_path, table, seed_meta=seed_meta, now=now)
        _merge_history(seasons, seed["seasons"])

    _validate_archive(archive)
    _coverage(live, seasons)
    if seasons or (baseline_dir / ARCHIVE).exists():
        _write_archive(target, archive)
    elif target.exists():
        # A standalone repair may have pruned the last candidate-only record.
        target.unlink()
    return archive
