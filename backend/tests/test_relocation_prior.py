"""Historical line selection requires a verified, unambiguous folder move."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from app.db.models import DiskFileHash, EncoderFileReadiness, FileChangeEvent, TorrentArchive, TorrentFile
from app.services.relocation_prior import find_relocation_prior, load_prior_content_hashes


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(*_args, **_kwargs):
    return "JSON"


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    for model in (TorrentArchive, TorrentFile, DiskFileHash, EncoderFileReadiness, FileChangeEvent):
        model.__table__.create(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def archive(db, version, *, id=1, torrent_id=10, release_id=42,
            historical=True, codec="AVC", family="WEBRip 1080p"):
    row = TorrentArchive(
        id=id, info_hash=version, torrent_id=torrent_id, release_id=release_id,
        file_path=version + ".torrent", torrent_type=f"{family} {codec}".strip(),
        quality_json={}, superseded=historical, api_present=not historical,
    )
    db.add(row)
    db.flush()
    return row


def file(db, version, relative="Old/ep01.mkv", *, content="same", snapshot=True):
    full = "/missing/" + relative
    row = TorrentFile(
        info_hash=version, torrent_id=10, release_id=42, relative_path=relative,
        full_path=full, size=4,
    )
    db.add(row)
    if snapshot:
        db.add(EncoderFileReadiness(
            info_hash=version, relative_path=relative, full_path=full,
            content_hash=content, hash_algo="blake3", size=4, mtime_ns=1,
            ui_status="ok",
        ))
    db.flush()
    return row


def find(db, *, current_paths=None, current_hashes=None):
    return find_relocation_prior(
        db, torrent_id=20, current_hash="current", release_id=42,
        current_paths={"New/ep01.mkv"} if current_paths is None else current_paths,
        current_hashes={"New/ep01.mkv": "same"} if current_hashes is None else current_hashes,
        current_full_paths={"New/ep01.mkv": "/missing/New/ep01.mkv"},
    )


def current(db, **kwargs):
    return archive(db, "current", id=100, torrent_id=20, historical=False, **kwargs)


def relocation_edge(db, child, parent, *, old="A/ep01.mkv", new="B/ep01.mkv",
                    release_id=42, hash_algo="blake3"):
    db.add(FileChangeEvent(
        release_id=release_id, info_hash=child, kind="relocated", relative_path=new,
        full_path="/missing/" + new, details_json={
            "prior_info_hash": parent, "prior_relative_path": old,
            "prior_full_path": "/missing/" + old,
            "content_hash": "one", "hash_algo": hash_algo,
        },
    ))
    db.flush()


def test_prior_hash_snapshot_survives_disk_replacement_and_missing_file(db):
    old = file(db, "old", content=" ORIGINAL ")
    db.add(DiskFileHash(full_path=old.full_path, content_hash="replacement", hash_algo="blake3"))
    db.flush()
    assert load_prior_content_hashes(
        db, prior_hash="OLD", prior_files={old.relative_path: old.full_path}
    ) == {"Old/ep01.mkv": "original"}


def test_prior_hash_legacy_fallback_is_batched_and_canonical(db):
    db.add_all([
        DiskFileHash(full_path="/missing/a.mkv", content_hash="a", hash_algo="blake3"),
        DiskFileHash(full_path="/missing/b.mkv", content_hash="b", hash_algo="blake3"),
        DiskFileHash(full_path="/missing/c.mkv", content_hash="c", hash_algo="sha256"),
    ])
    db.flush()
    assert load_prior_content_hashes(
        db, prior_hash="old", prior_files={
            "Old\\a.mkv": "/missing/a.mkv.!qB", "Old/b.mkv": "/missing/b.mkv",
            "Old/c.mkv": "/missing/c.mkv", "Old/no-path.mkv": None,
        },
    ) == {"Old/a.mkv": "a", "Old/b.mkv": "b"}


def test_prior_hash_unrelated_snapshot_and_wrong_algorithms_prove_nothing(db):
    old = file(db, "old", snapshot=False)
    db.add_all([
        EncoderFileReadiness(info_hash="old", relative_path=old.relative_path,
            full_path=old.full_path, content_hash="sha", hash_algo="sha256",
            size=4, mtime_ns=1, ui_status="ok"),
        EncoderFileReadiness(info_hash="other", relative_path=old.relative_path,
            full_path=old.full_path, content_hash="unrelated", hash_algo="blake3",
            size=4, mtime_ns=1, ui_status="ok"),
    ])
    db.flush()
    assert load_prior_content_hashes(
        db, prior_hash="old", prior_files={old.relative_path: old.full_path}
    ) == {}
    assert load_prior_content_hashes(db, prior_hash="", prior_files={}) == {}


@pytest.mark.parametrize("snapshot", [False, True])
def test_excluded_disk_path_still_allows_per_version_snapshot(db, snapshot):
    old = file(db, "old", snapshot=snapshot)
    db.add(DiskFileHash(full_path=old.full_path, content_hash="replacement", hash_algo="blake3"))
    db.flush()
    assert load_prior_content_hashes(
        db, prior_hash="old", prior_files={old.relative_path: old.full_path},
        exclude_disk_paths={old.full_path + ".!qB"},
    ) == ({"Old/ep01.mkv": "same"} if snapshot else {})


def test_new_torrent_id_prior_uses_hash_confirmed_folder_move(db):
    old = archive(db, "old")
    file(db, "old")
    current(db)
    selected, relocations = find(db)
    assert selected is old
    proof = relocations["New/ep01.mkv"]
    assert proof.prior_info_hash == "old"
    assert proof.prior_relative_path == "Old/ep01.mkv"
    assert proof.full_path == "/missing/New/ep01.mkv"


@pytest.mark.parametrize("snapshot", [False, True])
def test_same_absolute_path_after_rehash_requires_version_snapshot(db, snapshot):
    old = archive(db, "old")
    previous = file(db, "old", snapshot=snapshot)
    previous.full_path = "/missing/New/ep01.mkv"
    db.add(DiskFileHash(full_path=previous.full_path, content_hash="same", hash_algo="blake3"))
    current(db)
    selected, relocations = find(db)
    assert selected is (old if snapshot else None)
    assert bool(relocations) is snapshot


@pytest.mark.parametrize("invalid", [
    {"historical": False}, {"id": 101}, {"release_id": 99},
    {"codec": "HEVC"}, {"family": "BDRip 1080p"}, {"family": ""},
])
def test_parallel_other_family_or_newer_archives_cannot_be_prior(db, invalid):
    archive(db, "unrelated", **invalid)
    file(db, "unrelated")
    current(db)
    assert find(db) == (None, {})


def test_removed_from_api_is_historical_even_without_superseded(db):
    old = archive(db, "old", historical=False)
    old.api_present = False
    file(db, "old")
    current(db)
    assert find(db)[0] is old


@pytest.mark.parametrize("kwargs", [{"codec": ""}, {"family": ""}])
def test_unknown_current_identity_is_not_a_new_lineage(db, kwargs):
    archive(db, "old")
    file(db, "old")
    current(db, **kwargs)
    assert find(db) == (None, {})


@pytest.mark.parametrize("hashes", [{}, {"New/ep01.mkv": "changed"}])
def test_missing_or_changed_current_hash_does_not_match_folder_name(db, hashes):
    archive(db, "old")
    file(db, "old")
    current(db)
    assert find(db, current_hashes=hashes) == (None, {})


def test_missing_current_archive_never_selects_a_prior(db):
    archive(db, "old")
    file(db, "old")
    assert find(db) == (None, {})


def test_maximum_confirmed_overlap_wins_over_newer_partial_line(db):
    old = archive(db, "full", id=1)
    file(db, "full", "Old/ep01.mkv", content="one")
    file(db, "full", "Old/ep02.mkv", content="two")
    archive(db, "partial", id=2, torrent_id=11)
    file(db, "partial", "Other/ep01.mkv", content="one")
    current(db)
    selected, relocations = find(
        db, current_paths={"New/ep01.mkv", "New/ep02.mkv"},
        current_hashes={"New/ep01.mkv": "one", "New/ep02.mkv": "two"},
    )
    assert selected is old
    assert set(relocations) == {"New/ep01.mkv", "New/ep02.mkv"}


def test_repeated_same_lineage_mapping_prefers_freshest_version(db):
    archive(db, "old", id=1)
    file(db, "old")
    recent = archive(db, "recent", id=2)
    file(db, "recent")
    current(db)
    selected, relocations = find(db)
    assert selected is recent
    assert relocations["New/ep01.mkv"].prior_info_hash == "recent"


def test_sequential_folder_moves_with_new_torrent_ids_prefer_immediate_prior(db):
    archive(db, "first", id=1, torrent_id=10)
    file(db, "first", "A/ep01.mkv")
    recent = archive(db, "second", id=2, torrent_id=11)
    file(db, "second", "B/ep01.mkv")
    current(db)
    selected, relocations = find(
        db, current_paths={"C/ep01.mkv"}, current_hashes={"C/ep01.mkv": "same"},
    )
    assert selected is recent
    assert relocations["C/ep01.mkv"].prior_relative_path == "B/ep01.mkv"


def test_proven_descendant_keeps_returning_file_new_despite_larger_ancestor_overlap(db):
    archive(db, "first", id=1, torrent_id=10)
    file(db, "first", "A/ep01.mkv", content="one")
    file(db, "first", "A/ep02.mkv", content="two")
    recent = archive(db, "second", id=2, torrent_id=11)
    file(db, "second", "B/ep01.mkv", content="one")
    relocation_edge(db, "second", "first")
    current(db)

    selected, relocations = find(
        db, current_paths={"C/ep01.mkv", "C/ep02.mkv"},
        current_hashes={"C/ep01.mkv": "one", "C/ep02.mkv": "two"},
    )

    assert selected is recent
    assert set(relocations) == {"C/ep01.mkv"}


def test_proven_descendant_prunes_ancestor_even_when_it_has_no_current_match(db):
    archive(db, "first", id=1, torrent_id=10)
    file(db, "first", "A/ep01.mkv", content="one")
    file(db, "first", "A/ep02.mkv", content="two")
    archive(db, "second", id=2, torrent_id=11)
    file(db, "second", "B/ep01.mkv", content="one")
    relocation_edge(db, "second", "first")
    current(db)

    assert find(db, current_paths={"C/ep02.mkv"}, current_hashes={"C/ep02.mkv": "two"}) == (None, {})


@pytest.mark.parametrize("invalid", ["backward_edge", "wrong_algorithm", "other_release"])
def test_unproven_lineage_edge_does_not_prune_historical_candidate(db, invalid):
    complete = archive(db, "first", id=1, torrent_id=10)
    file(db, "first", "A/ep01.mkv", content="one")
    file(db, "first", "A/ep02.mkv", content="two")
    archive(db, "second", id=2, torrent_id=11)
    file(db, "second", "B/ep01.mkv", content="one")
    if invalid == "backward_edge":
        relocation_edge(db, "first", "second", old="B/ep01.mkv", new="A/ep01.mkv")
    elif invalid == "wrong_algorithm":
        relocation_edge(db, "second", "first", hash_algo="sha256")
    else:
        relocation_edge(db, "second", "first", release_id=99)
    current(db)

    selected, relocations = find(
        db, current_paths={"C/ep01.mkv", "C/ep02.mkv"},
        current_hashes={"C/ep01.mkv": "one", "C/ep02.mkv": "two"},
    )

    assert selected is complete
    assert set(relocations) == {"C/ep01.mkv", "C/ep02.mkv"}


def test_equal_overlap_with_different_current_subsets_is_ambiguous(db):
    archive(db, "first", id=1, torrent_id=10)
    file(db, "first", "A/ep01.mkv", content="one")
    archive(db, "second", id=2, torrent_id=11)
    file(db, "second", "B/ep02.mkv", content="two")
    current(db)
    assert find(
        db, current_paths={"New/ep01.mkv", "New/ep02.mkv"},
        current_hashes={"New/ep01.mkv": "one", "New/ep02.mkv": "two"},
    ) == (None, {})


def test_ambiguous_duplicate_content_in_one_prior_is_not_a_move(db):
    archive(db, "old")
    file(db, "old", "Old/a/ep01.mkv")
    file(db, "old", "Old/b/ep01.mkv")
    current(db)
    assert find(db) == (None, {})
