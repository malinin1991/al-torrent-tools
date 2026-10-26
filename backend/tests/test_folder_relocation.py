"""Folder relocation through real composition, hashing, persistence and UI reads."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from blake3 import blake3
import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base import Base
from app.db.models import (
    DiskFileHash, EncoderAutoItem, EncoderAutoSource, EncoderFileReadiness,
    FileChangeEvent, Job, JobLog, ReleaseEncoderPolicy, TorrentArchive, TorrentFile, TrackedRelease,
)
from app.jobs.hash_torrent import run_hash_torrent
from app.services.file_hasher import upsert_disk_hash
from app.services.file_tracker import FileTrackerService
from app.services.qb_inventory import InventoryFile, InventoryResult, upsert_torrent_files_inventory
from app.services.releases_view import _recent_events_by_info_hash


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(*_args, **_kwargs):
    return "JSON"


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "media"
    root.mkdir()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(settings, "anilibria_media_root", str(root))
    monkeypatch.setattr(settings, "file_hash_workers", 1)
    versions = {}
    progress = {}
    sent = []
    monkeypatch.setattr(
        "app.services.file_tracker.parse_torrent_file_list",
        lambda raw: versions[raw.decode()][1],
    )
    monkeypatch.setattr(
        FileTrackerService, "_qb_paths_and_priorities",
        lambda _self, version: (str(root), None, {}, progress.get(version, {})),
    )
    monkeypatch.setattr(FileTrackerService, "_emit_ui_status_pipeline_event", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "app.services.telegram_notify.enqueue_file_changes_notification",
        lambda _db, **kwargs: sent.append([(ev.kind, ev.relative_path) for ev in kwargs["events"]]),
    )
    with Session(engine) as db:
        db.add(TrackedRelease(release_id=42, release_alias="show", enabled=True))
        db.commit()
        service = FileTrackerService(db)

        def version(name, files, *, torrent_id=10):
            archive = TorrentArchive(
                info_hash=name, torrent_id=torrent_id, release_id=42,
                file_path=name + ".torrent", torrent_type="WEBRip 1080p AVC", quality_json={},
            )
            db.add(archive)
            metas = []
            for index, (relative, content) in enumerate(files.items()):
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                metas.append(SimpleNamespace(relative_path=relative, size=len(content), file_index=index))
            versions[name] = archive, metas
            db.commit()
            return archive

        def track(name, **kwargs):
            archive = versions[name][0]
            return service.track_torrent(
                info_hash=name, torrent_id=archive.torrent_id, release_id=42,
                torrent_bytes=name.encode(), **kwargs,
            )

        def supersede(name):
            archive = versions[name][0]
            archive.superseded, archive.api_present = True, False
            db.commit()
            for meta in versions[name][1]:
                (root / meta.relative_path).unlink(missing_ok=True)
            sent.clear()

        def statuses(name):
            return {row.relative_path: row.ui_status for row in db.scalars(
                select(TorrentFile).where(TorrentFile.info_hash == name)
            ).all()}

        def events(name, *, kind=None):
            statement = select(FileChangeEvent).where(FileChangeEvent.info_hash == name)
            if kind:
                statement = statement.where(FileChangeEvent.kind == kind)
            return list(db.scalars(statement).all())

        def auto_source(name):
            db.add_all([
                ReleaseEncoderPolicy(release_id=42, generation=1, participating=True),
                EncoderAutoSource(release_id=42, generation=1, info_hash=name, baseline=False),
            ])
            db.commit()

        yield SimpleNamespace(
            db=db, root=root, service=service, version=version, track=track,
            supersede=supersede, statuses=statuses, events=events, auto_source=auto_source,
            sent=sent, progress=progress, versions=versions,
        )
    engine.dispose()


def _changes(result):
    return {(change.kind, change.relative_path) for change in result.changes}


def _ui_removed(env, version):
    return {relative for relative, _full, _kind in _recent_events_by_info_hash(
        env.db, [42]
    )[version].removed_candidates}


def test_same_torrent_folder_move_survives_missing_old_file_and_is_ready_as_ok(env):
    env.version("old", {"Old/ep01.mkv": b"unchanged episode"})
    env.track("old")
    env.supersede("old")
    env.version("current", {"New/ep01.mkv": b"unchanged episode"})
    env.auto_source("current")

    result = env.track("current")

    assert not (env.root / "Old/ep01.mkv").exists()
    assert result.has_prior_version is True
    assert env.statuses("current") == {"New/ep01.mkv": "ok"}
    assert _changes(result) == {("relocated", "New/ep01.mkv")}
    proofs = env.events("current", kind="relocated")
    assert len(proofs) == 1
    assert proofs[0].details_json == {
        "prior_info_hash": "old", "prior_relative_path": "Old/ep01.mkv",
        "prior_full_path": str(env.root / "Old/ep01.mkv"),
        "content_hash": blake3(b"unchanged episode").hexdigest(), "hash_algo": "blake3",
    }
    assert _ui_removed(env, "current") == set()
    assert env.sent == []
    ready = env.db.scalar(select(EncoderFileReadiness).where(EncoderFileReadiness.info_hash == "current"))
    assert ready.ui_status == "ok"
    assert ready.prior_info_hash == "old"
    assert env.db.scalar(select(EncoderAutoItem).where(EncoderAutoItem.info_hash == "current")) is None


def test_folder_move_keeps_real_additions_deletions_and_rebuilt_files(env):
    env.version("old", {
        "Old/moved.mkv": b"same", "Shared/rebuilt.mkv": b"old-body",
        "Old/deleted.mkv": b"deleted", "Old/changed.mkv": b"before-folder-move",
    })
    env.track("old")
    env.supersede("old")
    env.version("current", {
        "New/moved.mkv": b"same", "Shared/rebuilt.mkv": b"new-body",
        "New/changed.mkv": b"after-folder-move", "New/fresh.mkv": b"fresh",
    })

    result = env.track("current")

    assert env.statuses("current") == {
        "New/moved.mkv": "ok", "Shared/rebuilt.mkv": "changed",
        "New/changed.mkv": "new", "New/fresh.mkv": "new",
    }
    expected = {
        ("relocated", "New/moved.mkv"), ("modified", "Shared/rebuilt.mkv"),
        ("added", "New/changed.mkv"), ("added", "New/fresh.mkv"),
        ("removed", "Old/changed.mkv"), ("removed", "Old/deleted.mkv"),
    }
    assert _changes(result) == expected
    assert _ui_removed(env, "current") == {"Old/deleted.mkv", "Old/changed.mkv"}
    assert set(env.sent[0]) == expected - {("relocated", "New/moved.mkv")}


@pytest.mark.parametrize("condition", ["unknown_prior_hash", "partial", "hash_failure"])
def test_unproven_folder_moves_remain_new_and_removed(env, condition, monkeypatch):
    env.version("old", {"Old/ep01.mkv": b"same episode"})
    env.track("old")
    env.supersede("old")
    env.version("current", {"New/ep01.mkv": b"same episode"})
    target = env.root / "New/ep01.mkv"
    if condition == "unknown_prior_hash":
        env.db.execute(delete(EncoderFileReadiness).where(EncoderFileReadiness.info_hash == "old"))
        env.db.execute(delete(DiskFileHash))
        env.db.commit()
    elif condition == "partial":
        target.rename(Path(str(target) + ".!qB"))
        env.progress["current"] = {0: 0.5}
    else:
        from app.services import file_hasher

        real_hash = file_hasher.hash_file_blake3

        def inaccessible(path, **kwargs):
            if Path(path).resolve() == target.resolve():
                raise PermissionError("Current source cannot be read")
            return real_hash(path, **kwargs)

        monkeypatch.setattr(file_hasher, "hash_file_blake3", inaccessible)

    result = env.track("current")

    assert env.statuses("current") == {"New/ep01.mkv": "new"}
    assert not env.events("current", kind="relocated")
    assert {("added", "New/ep01.mkv"), ("removed", "Old/ep01.mkv")} <= _changes(result)
    assert _ui_removed(env, "current") == {"Old/ep01.mkv"}
    if condition == "hash_failure":
        assert result.errors == 1


def test_repeated_hash_sync_and_inventory_keep_persisted_move_identity(env):
    env.version("old", {"Old/ep01.mkv": b"same"})
    env.track("old")
    env.supersede("old")
    env.version("current", {"New/ep01.mkv": b"same"})
    env.track("current")
    second = env.track("current")
    synced = env.service.sync_torrent_composition(
        info_hash="current", torrent_id=10, release_id=42, torrent_bytes=b"current",
    )
    # Recreate from inventory, rather than merely preserving an existing ok row.
    env.db.execute(delete(TorrentFile).where(TorrentFile.info_hash == "current"))
    env.db.commit()
    inventory = InventoryResult(files=[InventoryFile(
        info_hash="current", torrent_id=10, release_id=42, relative_path="New/ep01.mkv",
        size=4, file_index=0, selected=True, full_path=str(env.root / "New/ep01.mkv"),
        folder_key=str(env.root / "New"), progress=1.0,
    )], valid_hashes={"current"})
    assert upsert_torrent_files_inventory(env.db, inventory) == 1

    assert second.gated == 1
    assert not second.changes
    assert not synced.changes
    assert env.statuses("current") == {"New/ep01.mkv": "ok"}
    assert len(env.events("current", kind="relocated")) == 1
    # The audit history is retained; the UI applies the durable relocation proof.
    assert env.events("current", kind="added")
    assert env.events("current", kind="removed")
    assert _ui_removed(env, "current") == set()
    assert env.sent == []


def test_new_torrent_id_selects_hash_confirmed_historical_prior(env):
    env.version("old", {"Old/ep01.mkv": b"same"}, torrent_id=10)
    env.track("old")
    env.supersede("old")
    env.version("current", {"New/ep01.mkv": b"same"}, torrent_id=20)
    early = env.service.sync_torrent_composition(
        info_hash="current", torrent_id=20, release_id=42,
        torrent_bytes=b"current", notify=False,
    )
    assert early.has_prior_version is False
    assert env.statuses("current") == {"New/ep01.mkv": "new"}

    result = env.track("current")

    assert result.has_prior_version is True
    assert result.prior_info_hash == "old"
    assert env.statuses("current") == {"New/ep01.mkv": "ok"}
    assert _changes(result) == {("relocated", "New/ep01.mkv")}
    assert _ui_removed(env, "current") == set()
    assert env.sent == []


def test_true_first_baseline_stays_new_and_registers_automatic_candidate(env):
    env.version("current", {"New/ep01.mkv": b"first episode"})
    env.auto_source("current")
    result = env.track("current")

    assert result.has_prior_version is False
    assert env.statuses("current") == {"New/ep01.mkv": "new"}
    assert _changes(result) == {("added", "New/ep01.mkv")}
    ready = env.db.scalar(select(EncoderFileReadiness).where(EncoderFileReadiness.info_hash == "current"))
    item = env.db.scalar(select(EncoderAutoItem).where(EncoderAutoItem.info_hash == "current"))
    assert ready.ui_status == "new"
    assert item.relative_path == "New/ep01.mkv"
    assert not env.events("current", kind="relocated")


def test_same_absolute_path_legacy_cache_cannot_prove_prior_folder_content(env, monkeypatch):
    env.version("old", {"Old/ep01.mkv": b"previous version"})
    env.track("old")
    env.supersede("old")
    env.version("current", {"New/ep01.mkv": b"replacement version"})
    reused = env.root / "Old/ep01.mkv"
    reused.write_bytes(b"replacement version")
    # A previous pass already overwrote this path's mutable cache. There is no
    # per-version record left of the old version's actual contents.
    upsert_disk_hash(env.db, reused)
    env.db.execute(delete(EncoderFileReadiness).where(EncoderFileReadiness.info_hash == "old"))
    env.db.commit()
    monkeypatch.setattr(
        "app.services.file_tracker.resolve_full_path", lambda *_args, **_kwargs: reused,
    )

    result = env.track("current")

    assert result.gated == 1
    assert env.statuses("current") == {"New/ep01.mkv": "new"}
    assert not env.events("current", kind="relocated")
    assert _changes(result) == {("added", "New/ep01.mkv"), ("removed", "Old/ep01.mkv")}
    assert _ui_removed(env, "current") == {"Old/ep01.mkv"}


def test_hash_job_collects_mediainfo_for_relocated_file_without_new_addition(env, monkeypatch):
    env.version("old", {"Old/ep01.mkv": b"same episode"})
    env.track("old")
    env.supersede("old")
    env.version("current", {"New/ep01.mkv": b"same episode"})
    env.db.add(Job(id=99, type="hash_torrent", status="running"))
    env.db.commit()
    monkeypatch.setattr(FileTrackerService, "_load_torrent_bytes", lambda *_a, **_kw: b"current")
    media_calls = []

    def collect_media(_db, paths, **kwargs):
        media_calls.append((paths, kwargs["force"]))
        return {"updated": len(paths), "skipped": 0, "stopped": 0}

    monkeypatch.setattr("app.services.mediainfo.mediainfo_paths_parallel", collect_media)

    asyncio.run(run_hash_torrent(
        env.db, 99, {"info_hash": "current", "torrent_id": 10, "release_id": 42},
    ))

    assert media_calls == [([str(env.root / "New/ep01.mkv")], False)]
    assert env.statuses("current") == {"New/ep01.mkv": "ok"}
    logs = env.db.scalars(select(JobLog.message).where(JobLog.job_id == 99)).all()
    assert any("changes: relocated=1; ui: new=0 changed=0 ok=1" in message for message in logs)
    assert _ui_removed(env, "current") == set()
    assert env.sent == []


def test_returning_file_is_new_after_deletion_in_proven_intermediate_version(env):
    env.version("first", {"A/ep01.mkv": b"one", "A/ep02.mkv": b"two"}, torrent_id=10)
    env.track("first")
    env.supersede("first")
    env.version("second", {"B/ep01.mkv": b"one"}, torrent_id=20)
    intermediate = env.track("second")
    assert intermediate.prior_info_hash == "first"
    assert env.statuses("second") == {"B/ep01.mkv": "ok"}
    assert _ui_removed(env, "second") == {"A/ep02.mkv"}
    env.supersede("second")
    env.version("current", {"C/ep01.mkv": b"one", "C/ep02.mkv": b"two"}, torrent_id=30)

    result = env.track("current")

    assert result.prior_info_hash == "second"
    assert env.statuses("current") == {"C/ep01.mkv": "ok", "C/ep02.mkv": "new"}
    assert _changes(result) == {("relocated", "C/ep01.mkv"), ("added", "C/ep02.mkv")}
    assert _ui_removed(env, "current") == set()
    assert env.sent == [[("added", "C/ep02.mkv")]]
