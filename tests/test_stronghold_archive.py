import hashlib
import json
import sqlite3
import sys
import zipfile
import zlib
from copy import deepcopy
from io import BytesIO

import pytest

from akdp import cli, contract, package
from akdp.merge import merge_trees
from akdp.normalize import normalize_extraction
from akdp.sqlite_artifact import restore_originals, verify_source_blob
from akdp.stronghold_archive import (
    ACTIVITY, ARCHIVE, extract_seed_archive, update_stronghold_archive, validate_archive_file,
)
from akdp.validate import validate_candidate
from test_core import _MIN_ACTIVITY_TABLE, _mk_tree, _write

NOW = "2026-12-01T00:00:00Z"
LATER = "2026-12-02T00:00:00Z"
S1, S2, S3, S4 = (f"act{i}autochess" for i in range(1, 5))
VERIFY = "act1vautochess"
SEED_META = {"source": {"versionId": "old"}, "publicationRevision": 2}


def _table(label, *, seasons=(), versions=None):
    table = deepcopy(_MIN_ACTIVITY_TABLE)
    basic, activity = table["basicInfo"], table["activity"]
    basic[VERIFY] = {"id": VERIFY, "type": "AUTOCHESS_VERIFY1"}
    activity["AUTOCHESS_VERIFY1"] = {VERIFY: {}}
    activity["AUTOCHESS_SEASON"] = {VERIFY: {}}
    data = table["autoChessData"] = {
        "bandDataDict": {key: {"bandId": key, "bandName": label}
                         for key in ("band_a", "band_b", "npc", "unused")},
        "bossInfoDict": {key: {"bossId": key, "enemyId": label} for key in ("boss_1", "unused")},
        "versionInfoDict": {},
        "constData": {"extra": True},
    }

    def payload(key):
        return {
            "bandDataListDict": {"band_a": {"bandId": "band_b", "totalHp": 27}},
            "trainingNpcList": [{"bandId": "npc"}],
            "bossInfoDict": {"boss_1": {"bloodPoint": 123}},
            "charChessDataDict": {"棋子": {"future": [key, label]}},
        }

    for i, sid in enumerate(seasons, 1):
        basic[sid] = {"id": sid, "name": "卫戍协议", "type": "AUTOCHESS_SEASON"}
        activity["AUTOCHESS_SEASON"][sid] = payload(sid)
        for j in (1, 2):
            data["versionInfoDict"][f"V{i}_{j}"] = {"activityId": sid, "versionId": None}
    for sid, vids in (versions or {}).items():
        basic[sid] = {"id": sid, "name": "规程", "type": "AUTOCHESS"}
        activity.setdefault("AUTOCHESS", {})[sid] = {vid: payload(vid) for vid in vids}
        for vid in vids:
            data["versionInfoDict"][vid] = {"activityId": sid, "versionId": vid, "seasonName": label}
    return table


def _candidate(root, table):
    _mk_tree(root, char_names=["阿米娅"])
    _write(root, ACTIVITY, table)
    _write(root, "zh_CN/storyinfo.json", {})
    return root


def _seed(root):
    _write(root, ACTIVITY, _table("old", seasons=[S1, S2]))
    path = root / contract.EXCEL_ASSET
    with zipfile.ZipFile(path, "w") as z:
        z.write(root / ACTIVITY, ACTIVITY)
    asset = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "size": path.stat().st_size}
    _write(root, "manifest.json", {**SEED_META, "assets": {path.name: asset}})
    return path


def _cli(monkeypatch, work, *args):
    monkeypatch.setattr(sys, "argv", ["akdp", "--workdir", str(work), *map(str, args)])
    assert cli.main() == 0


def test_seed_real_shape_and_deterministic_repair(tmp_path):
    seed = _seed(tmp_path / "seed")
    live = _table("new", versions={S3: ["V3_1", "V3_1_1"]})
    candidate = _candidate(tmp_path / "candidate", live)
    raw = (candidate / ACTIVITY).read_bytes()
    args = (tmp_path / "baseline", tmp_path / "normalized", candidate)
    result = update_stronghold_archive(*args, seed_path=seed, now=NOW)
    assert result == extract_seed_archive(seed.parent, live, now=NOW)
    assert result["schemaVersion"] == "prts-mcp-stronghold-archive/v1"
    assert set(result["seasons"]) == {S1, S2}
    seed_bytes = (seed.parent / ACTIVITY).read_bytes()
    original = json.loads(seed_bytes)
    assert len(original["autoChessData"]["versionInfoDict"]) == 4
    for sid, season in result["seasons"].items():
        assert season["kind"] == "AUTOCHESS_SEASON" and "versions" not in season
        assert season["season"] == original["activity"]["AUTOCHESS_SEASON"][sid]
        assert season["basicInfo"] == original["basicInfo"][sid]
        data = season["autoChessData"]
        assert data["versionInfoDict"] == {}
        assert set(data["bandDataDict"]) == {"band_a", "band_b", "npc"}
        assert set(data["bossInfoDict"]) == {"boss_1"}
        assert season["source"] == {
            "versionId": "old", "publicationRevision": 2, "releaseTag": "datarev-old-r2",
            "activityTableSha256": hashlib.sha256(seed_bytes).hexdigest(),
            "firstCaptured": NOW, "lastVerified": NOW,
        }
    expected = (json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    assert (candidate / ARCHIVE).read_bytes() == expected
    update_stronghold_archive(*args, seed_path=seed, now=LATER)
    assert (candidate / ARCHIVE).read_bytes() == expected
    assert (candidate / ACTIVITY).read_bytes() == raw
    seed.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="checksum"):
        update_stronghold_archive(*args, seed_path=seed)
    assert (candidate / ARCHIVE).read_bytes() == expected


@pytest.mark.parametrize("manifest", [
    {}, SEED_META, {**SEED_META, "assets": None}, {**SEED_META, "assets": {}},
    {**SEED_META, "assets": {contract.EXCEL_ASSET: {}}},
    {**SEED_META, "assets": {contract.EXCEL_ASSET: {"sha256": "invalid"}}},
])
def test_seed_zip_requires_checksum_even_with_explicit_identity(tmp_path, manifest):
    seed = _seed(tmp_path / "seed")
    _write(seed.parent, "manifest.json", manifest)
    with pytest.raises(ValueError, match="assets|zh_CN-excel.zip|checksum|sha256"):
        extract_seed_archive(seed, _MIN_ACTIVITY_TABLE, seed_meta=SEED_META)


@pytest.mark.parametrize("use_zip", [False, True])
def test_seed_cli_without_manifest(tmp_path, monkeypatch, use_zip):
    seed = tmp_path / "seed"
    if use_zip:
        seed = _seed(seed)
        (seed.parent / "manifest.json").unlink()
    else:
        _write(seed, ACTIVITY, _table("old", seasons=[S1, S2]))
    candidate = _candidate(tmp_path / "candidate", _table("live", seasons=[S2]))
    args = ("stronghold-seed", "--seed", seed)
    with pytest.raises(ValueError):
        _cli(monkeypatch, tmp_path, *args)
    _cli(monkeypatch, tmp_path, *args, "--release-tag", "data-old", "--version-id", "old",
         "--revision", 1)
    seasons = validate_archive_file(candidate / ARCHIVE)["seasons"]
    assert set(seasons) == {S1}
    assert seasons[S1]["source"]["releaseTag"] == "data-old"


def test_seed_respects_live_season_and_rejects_wrong_identity(tmp_path):
    seed = tmp_path / "seed"
    _write(seed, ACTIVITY, _table("old", versions={S3: ["V3_1", "V3_2"]}))
    _write(seed, "manifest.json", SEED_META)
    live = _table("new", versions={S3: ["V3_2"]})
    assert not extract_seed_archive(seed, live)["seasons"]
    with pytest.raises(ValueError, match="identity"):
        extract_seed_archive(seed, live, version_id="different", release_tag="data-different",
                             publication_revision=1)
    candidate = _candidate(tmp_path / "candidate", _MIN_ACTIVITY_TABLE)
    normalized = _candidate(tmp_path / "normalized", live)
    with pytest.raises(ValueError, match="differs"):
        update_stronghold_archive(tmp_path / "absent", normalized, candidate, seed_path=seed)
    assert not (candidate / ARCHIVE).exists()


def test_malformed_version_metadata_cannot_be_captured(tmp_path):
    old = _table("old", versions={S3: ["V3_1"]})
    old["autoChessData"]["versionInfoDict"]["V3_1"]["versionId"] = None
    baseline = _candidate(tmp_path / "old", old)
    candidate = _candidate(tmp_path / "new", _MIN_ACTIVITY_TABLE)
    with pytest.raises(ValueError, match="versionId"):
        update_stronghold_archive(baseline, tmp_path / "absent", candidate)
    assert not (candidate / ARCHIVE).exists()


@pytest.mark.parametrize("scenario", ["new", "changed", "kept"])
def test_merge_stats_include_final_archive(tmp_path, monkeypatch, scenario):
    base = tmp_path / "baseline"
    old = _table("old", seasons=[S1])
    _write(base, ACTIVITY, old)
    if scenario != "new":
        update_stronghold_archive(tmp_path / "absent", tmp_path / "normalized", base,
                                  seed_path=_seed(tmp_path / "seed"), now=NOW)
    live = old if scenario == "kept" else _MIN_ACTIVITY_TABLE
    _write(tmp_path / "extract/cn", "gamedata/excel/activity_table.json", live)
    _cli(monkeypatch, tmp_path, "merge")
    stats = json.loads((tmp_path / "merge.json").read_text())["stats"]
    assert stats["added_files"] == ([contract.STRONGHOLD_ARCHIVE_REL] if scenario == "new" else [])
    changed = [] if scenario == "kept" else ["gamedata/excel/activity_table.json"]
    if scenario == "changed":
        changed.append(contract.STRONGHOLD_ARCHIVE_REL)
    assert stats["changed_files"] == sorted(changed)
    assert stats["kept_from_baseline"] == int(scenario == "kept")
    assert sum(stats[k] for k in ("added", "changed", "unchanged", "kept_from_baseline")) == 2


def test_continuous_accumulation_merge_and_reappearance(tmp_path, monkeypatch):
    first = _candidate(tmp_path / "baseline", _table("one", versions={S3: ["V3_1", "V3_1_1"]}))
    _write(first, "manifest.json", {"source": {"versionId": "one"}, "publicationRevision": 3})
    seeded = update_stronghold_archive(tmp_path / "empty", tmp_path / "absent", first,
                                       seed_path=_seed(tmp_path / "seed"), now=NOW)
    live2 = _table("two", versions={S3: ["V3_1_1", "V3_2"]})
    _write(tmp_path / "extract/cn", "gamedata/excel/activity_table.json", live2)
    _cli(monkeypatch, tmp_path, "merge")
    second = tmp_path / "candidate"
    original = (second / ARCHIVE).read_bytes()
    _cli(monkeypatch, tmp_path, "merge")
    assert (second / ARCHIVE).read_bytes() == original
    records = validate_archive_file(second / ARCHIVE)["seasons"]
    assert set(records) == {S1, S2, S3}
    assert all(records[sid] == old for sid, old in seeded["seasons"].items())
    assert set(records[S3]["versions"]) == {"V3_1"}
    retired = records[S3]["versions"]["V3_1"]
    assert retired["source"]["releaseTag"] == "datarev-one-r3"
    assert retired["source"]["activityTableSha256"] == hashlib.sha256((first / ACTIVITY).read_bytes()).hexdigest()
    assert validate_candidate(second, first).ok

    third = _candidate(tmp_path / "third", _table("three", versions={S4: ["V4_1"]}))
    absent = tmp_path / "absent"
    archive = update_stronghold_archive(second, absent, third, baseline_meta={"versionId": "two"}, now=LATER)
    assert validate_candidate(third, second).ok
    assert set(archive["seasons"]) == {S1, S2, S3}
    versions = archive["seasons"][S3]["versions"]
    assert set(versions) == {"V3_1", "V3_1_1", "V3_2"}
    assert versions["V3_1"] == retired
    for vid, entry in versions.items():
        gen = "one" if vid == "V3_1" else "two"
        assert entry["source"]["versionId"] == gen
        data = entry["autoChessData"]
        assert set(data["versionInfoDict"]) == {vid}
        assert data["versionInfoDict"][vid]["seasonName"] == gen
        assert data["bandDataDict"]["band_a"]["bandName"] == gen
        assert data["bossInfoDict"]["boss_1"]["enemyId"] == gen
        assert entry["payload"]["charChessDataDict"]["棋子"]["future"] == [vid, gen]

    fourth = _candidate(tmp_path / "fourth", _table("four", versions={S4: ["V4_1"]}))
    update_stronghold_archive(third, absent, fourth)
    assert (fourth / ARCHIVE).read_bytes() == (third / ARCHIVE).read_bytes()
    fifth = _candidate(tmp_path / "fifth", _table("five", seasons=[S2],
                                                   versions={S3: ["V3_1"], S4: ["V4_1"]}))
    pruned = update_stronghold_archive(fourth, absent, fifth)["seasons"]
    assert set(pruned) == {S1, S3}
    assert set(pruned[S3]["versions"]) == {"V3_1_1", "V3_2"}
    assert validate_candidate(fifth, fourth).ok
    sixth = _candidate(tmp_path / "sixth", _table("six", seasons=[S1, S2],
                       versions={S3: list(versions), S4: ["V4_1"]}))
    update_stronghold_archive(fifth, absent, sixth)
    assert validate_archive_file(sixth / ARCHIVE)["seasons"] == {}
    assert validate_candidate(sixth, fifth).ok


@pytest.mark.parametrize("rel", ["excel/_akdp/x", "gamedata/excel/_akdp/stronghold_protocol.json"])
def test_reserved_extraction_rejected_before_copy(tmp_path, rel):
    src = tmp_path / "extract"
    _write(src / "cn", rel, {})
    (src / "cn/gamedata").mkdir(exist_ok=True)
    with pytest.raises(ValueError, match="reserved"):
        normalize_extraction(src, tmp_path / "normalized")
    with pytest.raises(ValueError, match="reserved"):
        merge_trees(tmp_path / "base", src / "cn", tmp_path / "candidate")


@pytest.mark.parametrize("bad", [None, "{", [], {}, {**_MIN_ACTIVITY_TABLE, "basicInfo": {}},
                                 {**_MIN_ACTIVITY_TABLE, "activity": {}},
                                 {**_MIN_ACTIVITY_TABLE, "autoChessData": None}])
def test_invalid_activity_never_uses_inherited_copy(tmp_path, bad):
    base = _candidate(tmp_path / "base", _table("old", seasons=[S1]))
    normalized = tmp_path / "normalized"
    normalized.mkdir()
    candidate = _candidate(tmp_path / "candidate", _MIN_ACTIVITY_TABLE)
    if bad is not None:
        _write(normalized, ACTIVITY, bad)
    with pytest.raises(ValueError):
        update_stronghold_archive(base, normalized, candidate)
    assert not (candidate / ARCHIVE).exists()
    (candidate / ACTIVITY).unlink()
    if bad is not None:
        _write(candidate, ACTIVITY, bad)
    with pytest.raises(ValueError):
        update_stronghold_archive(base, tmp_path / "absent", candidate)
    assert not validate_candidate(candidate).ok
    with pytest.raises(ValueError):
        update_stronghold_archive(candidate, tmp_path / "absent", base)


@pytest.fixture
def history(tmp_path):
    base = _candidate(tmp_path / "old", _table("old", seasons=[S1, S2],
                                               versions={S3: ["V3_1", "V3_2"]}))
    candidate = _candidate(tmp_path / "retired", _MIN_ACTIVITY_TABLE)
    result = update_stronghold_archive(base, tmp_path / "absent", candidate, now=NOW)
    assert validate_candidate(candidate, base).ok
    return base, candidate, result


@pytest.mark.parametrize("sid,damage", [
    (S3, "versionId"), (S3, "activityId"), (S3, "bandDataDict"), (S3, "bossInfoDict"),
    (S1, "bandDataDict"), (S1, "bossInfoDict"), (S1, "id"), (S3, "type"),
    (S1, "bandId"), (S3, "bossId"), (S1, "formal_type"), (S3, "formal_type"),
])
def test_bad_live_reappearance_cannot_replace_history(history, tmp_path, monkeypatch, sid, damage):
    _, retired, archive = history
    baseline = tmp_path / "baseline"
    retired.rename(baseline)
    original = (baseline / ARCHIVE).read_bytes()
    live = _table("new", seasons=[S1]) if sid == S1 else _table("new", versions={S3: ["V3_1"]})
    data = live["autoChessData"]
    if damage == "bandDataDict":
        del data[damage]["npc"]
    elif damage == "bossInfoDict":
        del data[damage]["boss_1"]
    elif damage == "bandId":
        data["bandDataDict"]["band_a"]["bandId"] = "band_b"
    elif damage == "bossId":
        data["bossInfoDict"]["boss_1"]["bossId"] = "boss_2"
    elif damage == "formal_type":
        live["basicInfo"][sid]["type"] = "AUTOCHESS" if sid == S1 else "AUTOCHESS_SEASON"
    elif damage in ("id", "type"):
        live["basicInfo"][sid][damage] = S2 if damage == "id" else "AUTOCHESS_VERIFY1"
    else:
        data["versionInfoDict"]["V3_1"][damage] = None if damage == "versionId" else S2

    _write(tmp_path / "extract/cn", "gamedata/excel/activity_table.json", live)
    with pytest.raises(ValueError):
        _cli(monkeypatch, tmp_path, "merge")
    candidate = tmp_path / "candidate"
    assert (candidate / ARCHIVE).read_bytes() == (baseline / ARCHIVE).read_bytes() == original

    # Simulate the previous producer's incorrect pruning. Coverage alone would pass.
    if sid == S1:
        del archive["seasons"][sid]
    else:
        del archive["seasons"][sid]["versions"]["V3_1"]
    _write(candidate, ARCHIVE, archive)
    result = validate_candidate(candidate, baseline)
    field = "basicInfo" if damage in ("id", "type", "formal_type") else damage
    assert any("Stronghold archive" in error and field in error for error in result.errors)


@pytest.mark.parametrize("name,key,field", [
    ("bandDataDict", "band_a", "bandId"), ("bossInfoDict", "boss_1", "bossId"),
])
@pytest.mark.parametrize("bad_id", ["wrong", None, 123])
def test_archive_rejects_contradictory_embedded_id(history, name, key, field, bad_id):
    _, candidate, archive = history
    data = archive["seasons"][S3]["versions"]["V3_1"]["autoChessData"]
    data[name][key][field] = bad_id
    _write(candidate, ARCHIVE, archive)
    with pytest.raises(ValueError, match=field):
        validate_archive_file(candidate / ARCHIVE)
    assert any(field in message for message in validate_candidate(candidate).errors)


@pytest.mark.parametrize("sid,kind", [(S1, "AUTOCHESS"), (S3, "AUTOCHESS_SEASON")])
def test_archive_rejects_conflicting_formal_type(history, sid, kind):
    _, candidate, archive = history
    archive["seasons"][sid]["basicInfo"]["type"] = kind
    _write(candidate, ARCHIVE, archive)
    with pytest.raises(ValueError, match="basicInfo"):
        validate_archive_file(candidate / ARCHIVE)


def test_optional_identity_fields_and_unreferenced_metadata(tmp_path):
    table = _table("old", seasons=[S1], versions={S3: ["V3_1"]})
    del table["basicInfo"][S1]["type"]
    table["basicInfo"][S3]["type"] = "DEFAULT"
    data = table["autoChessData"]
    del data["bandDataDict"]["band_a"]["bandId"]
    del data["bossInfoDict"]["boss_1"]["bossId"]
    data["bandDataDict"]["unused"]["bandId"] = "other"
    base = _candidate(tmp_path / "base", table)
    candidate = _candidate(tmp_path / "candidate", _MIN_ACTIVITY_TABLE)
    update_stronghold_archive(base, tmp_path / "absent", candidate)
    assert validate_candidate(candidate, base).ok


def test_training_overrides_are_local_to_training_gameplay(tmp_path):
    table = _table("live", versions={S3: ["V3_1"]})
    payload = table["activity"]["AUTOCHESS"][S3]["V3_1"]
    local = "band_training_amiya"
    training = payload["trainingData"] = {
        "overrideAutoChessData": {"bandDataDict": {local: {"bandId": local}}},
        "bandDataListDict": {local: {"bandId": local}},
        "trainingNpcList": [{"bandId": local}, {"bandId": "npc"}],
    }
    payload["trainingNpcList"] = []
    base = _candidate(tmp_path / "base", table)
    candidate = _candidate(tmp_path / "candidate", _MIN_ACTIVITY_TABLE)
    archive = update_stronghold_archive(base, tmp_path / "absent", candidate)
    entry = archive["seasons"][S3]["versions"]["V3_1"]
    assert entry["payload"]["trainingData"] == training
    assert set(entry["autoChessData"]["bandDataDict"]) == {"band_a", "band_b", "npc"}
    assert validate_candidate(candidate, base).ok

    training["overrideAutoChessData"]["bandDataDict"][local]["bandId"] = "other"
    _write(base, ACTIVITY, table)
    assert any("bandId" in error for error in validate_candidate(base).errors)
    training["overrideAutoChessData"]["bandDataDict"][local]["bandId"] = local

    # A local definition cannot satisfy a missing global reference.
    payload["trainingNpcList"].append({"bandId": local})
    _write(base, ACTIVITY, table)
    assert any(local in error for error in validate_candidate(base).errors)


@pytest.fixture
def training_boss_table():
    table = _table("live", versions={S3: ["V3_1"]})
    payload = table["activity"]["AUTOCHESS"][S3]["V3_1"]
    payload["bossInfoDict"] = {}  # Only the nested training battle references boss_1.
    payload["trainingData"] = {
        "battleDataDict": {"mode_training_2": {"4": [{"bossId": "boss_1"}, {"bossId": None}]}},
        "overrideAutoChessData": {"bossInfoDict": {
            "boss_1": {"bossId": "boss_1", "enemyId": "training"},
            "unused": {"bossId": "not_a_reference"},
        }},
    }
    return table


@pytest.mark.parametrize("local", [True, False])
def test_training_battle_selects_local_boss_then_global(training_boss_table, tmp_path, local):
    table = training_boss_table
    training = table["activity"]["AUTOCHESS"][S3]["V3_1"]["trainingData"]
    if not local:
        del training["overrideAutoChessData"]["bossInfoDict"]["boss_1"]
    base = _candidate(tmp_path / "base", table)
    candidate = _candidate(tmp_path / "candidate", _MIN_ACTIVITY_TABLE)
    update_stronghold_archive(base, tmp_path / "absent", candidate)
    archive = validate_archive_file(candidate / ARCHIVE)
    entry = archive["seasons"][S3]["versions"]["V3_1"]
    assert entry["payload"]["trainingData"] == training
    global_boss = table["autoChessData"]["bossInfoDict"]["boss_1"]
    assert entry["autoChessData"]["bossInfoDict"] == ({} if local else {"boss_1": global_boss})
    assert validate_candidate(candidate, base).ok


@pytest.mark.parametrize("damage", ["local_mismatch", "global_mismatch", "missing"])
def test_invalid_training_boss_preserves_history(
    history, training_boss_table, tmp_path, monkeypatch, damage,
):
    _, retired, _ = history
    baseline = tmp_path / "baseline"
    retired.rename(baseline)
    original = (baseline / ARCHIVE).read_bytes()
    table = training_boss_table
    training = table["activity"]["AUTOCHESS"][S3]["V3_1"]["trainingData"]
    local = training["overrideAutoChessData"]["bossInfoDict"]
    fallback = table["autoChessData"]["bossInfoDict"]
    if damage == "local_mismatch":
        local["boss_1"]["bossId"] = "wrong"  # A valid global record must not hide this.
    else:
        del local["boss_1"]
        if damage == "global_mismatch":
            fallback["boss_1"]["bossId"] = "wrong"
        else:
            del fallback["boss_1"]

    _write(tmp_path / "extract/cn", "gamedata/excel/activity_table.json", table)
    with pytest.raises(ValueError, match="bossInfoDict.*boss_1"):
        _cli(monkeypatch, tmp_path, "merge")
    candidate = tmp_path / "candidate"
    assert (candidate / ARCHIVE).read_bytes() == (baseline / ARCHIVE).read_bytes() == original
    assert any("bossInfoDict[boss_1]" in error for error in validate_candidate(candidate).errors)


@pytest.mark.parametrize("field,value", [
    ("schemaVersion", "v2"), ("kind", "AUTOCHESS_VERIFY1"), ("versions", {}),
    ("basicInfo", None), ("season", {}), ("payload", {}), ("autoChessData", None),
    ("source", None), ("bandDataDict", {}), ("bossInfoDict", {}), ("versionId", None),
    ("activityId", S1), ("fabricated", {"V1_1": {"versionId": "V1_1", "activityId": S1}}),
    ("sid", VERIFY), ("sid", ".."), ("sid", ""), ("vid", "x/y"), ("vid", "x\\y"),
])
def test_invalid_archive_blocks_gate_and_next_merge(history, tmp_path, field, value):
    _, candidate, result = history
    seasons = result["seasons"]
    versions = seasons[S3]["versions"]
    entry = versions["V3_1"]
    if field == "sid":
        seasons[value] = seasons.pop(S1)
        seasons[value]["basicInfo"]["id"] = value
    elif field == "vid":
        versions[value] = versions.pop("V3_1")
    elif field == "fabricated":
        seasons[S1]["autoChessData"]["versionInfoDict"] = value
    elif field in ("activityId", "versionId"):
        entry["autoChessData"]["versionInfoDict"]["V3_1"][field] = value
    else:
        owner = next(obj for obj in (result, seasons[S1], seasons[S3], entry, entry["autoChessData"])
                     if field in obj)
        owner[field] = value
    _write(candidate, ARCHIVE, result)
    assert any("Stronghold archive" in err for err in validate_candidate(candidate).errors)
    other = _candidate(tmp_path / "next", _MIN_ACTIVITY_TABLE)
    with pytest.raises(ValueError):
        update_stronghold_archive(candidate, tmp_path / "absent", other)
    assert not (other / ARCHIVE).exists()


def test_missing_references_and_corrupt_baseline_leave_archive_untouched(history, tmp_path):
    old, candidate, _ = history
    original = (candidate / ARCHIVE).read_bytes()
    _write(old, ARCHIVE, "{broken")
    with pytest.raises(ValueError):
        update_stronghold_archive(old, tmp_path / "absent", candidate)
    assert (candidate / ARCHIVE).read_bytes() == original
    (old / ARCHIVE).unlink()
    broken = _table("bad", seasons=[S2])
    del broken["autoChessData"]["bandDataDict"]["npc"]
    _write(old, ACTIVITY, broken)
    with pytest.raises(ValueError, match="npc"):
        update_stronghold_archive(old, tmp_path / "absent", _candidate(tmp_path / "new", _MIN_ACTIVITY_TABLE))


@pytest.mark.parametrize("loss", ["season", "version"])
def test_gate_detects_loss_from_both_live_and_archived_baselines(history, tmp_path, loss):
    old, retired, archive = history
    candidate = _candidate(tmp_path / "next", _MIN_ACTIVITY_TABLE)
    if loss == "season":
        del archive["seasons"][S1]
    else:
        del archive["seasons"][S3]["versions"]["V3_1"]
    _write(candidate, ARCHIVE, archive)
    for base in (old, retired):
        result = validate_candidate(candidate, base)
        assert any("dropped Stronghold" in err for err in result.errors)


@pytest.mark.parametrize("live", [
    _table("new", seasons=[S1]), _table("new", versions={S3: ["V3_2"]}),
    _table("new", versions={S1: ["V1"]}), _table("new", seasons=[S3]),
])
def test_gate_rejects_overlap_or_conflicting_kind(history, live):
    _, candidate, _ = history
    _write(candidate, ACTIVITY, live)
    assert any("overlap" in err or "conflicting kind" in err for err in validate_candidate(candidate).errors)


def test_no_empty_stub_or_silent_first_retirement(tmp_path):
    candidate = _candidate(tmp_path / "candidate", _MIN_ACTIVITY_TABLE)
    base = tmp_path / "base"
    update_stronghold_archive(base, tmp_path / "absent", candidate)
    assert not (candidate / ARCHIVE).exists()
    _candidate(base, _table("old", seasons=[S1]))
    assert not validate_candidate(candidate, base).ok


@pytest.mark.parametrize("damage,reason", [
    ("truncated", "incomplete"), ("concatenated", "trailing data"),
    ("short_length", "exceeds declared size"), ("long_length", "length mismatch"),
    ("same_length_change", "checksum"),
])
def test_strict_multichunk_source_blob(damage, reason):
    raw = bytes(range(256)) * 300  # 75 KiB, beyond the decoder's 64 KiB chunk
    digest = hashlib.sha256(raw).hexdigest()
    length = len(raw)
    encoded = zlib.compress(raw)
    output = BytesIO()
    verify_source_blob(encoded, length, digest, output=output)
    assert output.getvalue() == raw

    if damage == "truncated":
        encoded = encoded[:-1]
    elif damage == "concatenated":
        encoded += zlib.compress(b"second stream")
    elif damage == "short_length":
        length -= 1
    elif damage == "long_length":
        length += 1
    else:
        encoded = zlib.compress(raw[:-1] + b"!")
    with pytest.raises(ValueError, match=reason):
        verify_source_blob(encoded, length, digest)


def test_package_and_restore_originals(history, tmp_path):
    _, candidate, _ = history
    dist = tmp_path / "dist"
    manifest = package.package_candidate(candidate, dist, source_info={"versionId": "current"})
    digest = hashlib.sha256((candidate / ARCHIVE).read_bytes()).digest()
    member = "zh_CN/gamedata/excel/_akdp/stronghold_protocol.json"
    for name in ("zh_CN-excel.zip", "zh_CN.zip"):
        with zipfile.ZipFile(dist / name) as z:
            assert hashlib.sha256(z.read(member)).digest() == digest
    with sqlite3.connect(dist / "zh_CN.sqlite") as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        for ns, path in (("original", member), ("excel", "_akdp/stronghold_protocol.json"),
                         ("story", member)):
            row = db.execute(
                "SELECT b.body FROM sources s JOIN source_blobs b USING(sha256) "
                "WHERE s.namespace=? AND s.path=?", (ns, path),
            ).fetchone()
            assert hashlib.sha256(zlib.decompress(row[0])).digest() == digest

    restored = tmp_path / "restored"
    restore_originals(dist / contract.SQLITE_ASSET, manifest["sqlite"], restored)
    assert (restored / ARCHIVE).read_bytes() == (candidate / ARCHIVE).read_bytes()
    assert (restored / ACTIVITY).read_bytes() == (candidate / ACTIVITY).read_bytes()
    merge_trees(restored / "zh_CN", tmp_path / "empty", tmp_path / "next/zh_CN")
    assert (tmp_path / "next" / ARCHIVE).read_bytes() == (candidate / ARCHIVE).read_bytes()


@pytest.mark.parametrize("damage", [
    "zh_CN-excel.zip", "zh_CN.zip", "original", "excel", "story", "blob", "trailing",
])
def test_packaging_blocks_mismatched_copies(history, tmp_path, monkeypatch, damage):
    _, candidate, _ = history
    dist = tmp_path / "dist"
    build = package.build_sqlite

    def corrupt(*args, **kwargs):
        result = build(*args, **kwargs)
        if damage.endswith(".zip"):
            with zipfile.ZipFile(dist / damage, "w") as z:
                z.writestr(ARCHIVE.as_posix(), b"{}")
        else:
            with sqlite3.connect(dist / contract.SQLITE_DATABASE) as db:
                if damage == "blob":
                    db.execute("UPDATE source_blobs SET body=?", (zlib.compress(b"{}"),))
                elif damage == "trailing":
                    raw = (candidate / ARCHIVE).read_bytes()
                    digest = hashlib.sha256(raw).hexdigest()
                    body, = db.execute(
                        "SELECT body FROM source_blobs WHERE sha256=?", (digest,)
                    ).fetchone()
                    db.execute("UPDATE source_blobs SET body=? WHERE sha256=?", (body + b"junk", digest))
                else:
                    db.execute("DELETE FROM sources WHERE namespace=?", (damage,))
        return result

    monkeypatch.setattr(package, "build_sqlite", corrupt)
    error = "Stronghold archive.*trailing data" if damage == "trailing" else "Stronghold archive"
    with pytest.raises(ValueError, match=error):
        package.package_candidate(candidate, dist)
    assert not (dist / "manifest.json").exists()
