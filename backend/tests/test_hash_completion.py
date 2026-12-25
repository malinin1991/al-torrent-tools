"""После master_complete отдельные файлы ещё могут переименовываться из .!qB."""

import asyncio
from datetime import datetime
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base import Base
from app.db.models import (
    EncoderFileReadiness, FileChangeEvent, Job, JobLog, PipelineEvent, TelegramOutbox,
    TorrentArchive, TorrentFile, TorrentPipeline,
)
from app.jobs.hash_torrent import run_hash_torrent
from app.jobs.waiting_slave_retry import run_waiting_slave_retry
from app.services import file_tracker, hevc_bot, hevc_notifications, job_runner, telegram_outbox
from app.services.file_hasher import hash_file_against_torrent, hash_file_blake3
from app.services.file_tracker import FileTrackerService
from app.services.hevc_bot import format_release_detail, query_release_detail
from app.services.hevc_pairing import sync_hevc_pair_events_for_release
from app.services.pipeline import TorrentPipelineService
from app.services.qbittorrent import torrent_info_hash
from app.services.torrent_files_meta import extract_qb_file_priorities


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(*_args, **_kwargs):
    return "JSON"


def _name(episode):
    return f"Saukyosoubi_[{episode:02}].mkv"


def _archive(db, root, tid, day, codec, count):
    torrent = root / f"{tid}.torrent"
    files = []
    data = bytearray()
    for episode in range(1, count + 1):
        name = _name(episode)
        content = (root / "Show" / name).read_bytes()
        data.extend(content)
        files.append(f"d6:lengthi{len(content)}e4:pathl{len(name)}:{name}ee")
    # Куски по 4 байта, в том числе общие для двух серий.
    pieces = b"".join(hashlib.sha1(data[i:i+4]).digest() for i in range(0, len(data), 4))
    torrent.write_bytes(
        ("d4:infod5:filesl" + "".join(files) + "e4:name4:Show12:piece lengthi4e").encode()
        + f"6:pieces{len(pieces)}:".encode() + pieces + f"6:source{len(codec)}:{codec}ee".encode()
    )
    row = TorrentArchive(
        release_id=10308, torrent_id=tid, info_hash=torrent_info_hash(torrent),
        file_path=str(torrent), torrent_type=f"WEB-DL 1080p {codec}",
        torrent_description=f"1-{count}", created_at=datetime(2026, 12, day),
        api_created_at=datetime(2026, 12, day), quality_json={},
    )
    db.add(row)
    db.commit()
    return row


@pytest.fixture
def release(tmp_path, monkeypatch):
    media = tmp_path / "Show"
    media.mkdir()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(settings, "anilibria_media_root", str(tmp_path))
    monkeypatch.setattr(settings, "file_hash_workers", 1)
    monkeypatch.setattr(job_runner, "_hold_run_lock", lambda _id: object())
    monkeypatch.setattr(job_runner, "_release_run_lock", lambda *_args: None)
    read_layout = FileTrackerService._qb_paths_and_priorities
    priorities, progress = {}, {}
    monkeypatch.setattr(
        FileTrackerService, "_qb_paths_and_priorities",
        lambda *_: (str(tmp_path), str(media), priorities, progress),
    )
    monkeypatch.setattr(
        "app.services.mediainfo.mediainfo_paths_parallel",
        lambda *_args, **_kwargs: {"updated": 0, "skipped": 0, "stopped": 0},
    )
    runner = job_runner.JobRunner()
    runner.register("hash_torrent", run_hash_torrent)
    with Session(engine, autoflush=False) as db:
        for episode in range(1, 11):
            (media / _name(episode)).write_bytes(b"old")
        previous = _archive(db, tmp_path, 41085, 7, "AVC", 10)
        tracker = FileTrackerService(db)
        tracker.track_torrent(info_hash=previous.info_hash, torrent_id=41085, release_id=10308)
        previous.api_present = False
        _archive(db, tmp_path, 41102, 8, "HEVC", 10)
        for episode in range(7, 12):
            (media / _name(episode)).write_bytes(b"rebuilt")
        current = _archive(db, tmp_path, 41188, 16, "AVC", 11)
        params = dict(info_hash=current.info_hash, torrent_id=41188, release_id=10308)
        db.add(TorrentPipeline(**params, status="done"))
        db.commit()

        def run():
            job = Job(type="hash_torrent", params_json=params)
            db.add(job)
            db.commit()
            return asyncio.run(runner.run_job(db, job.id))

        def detail():
            return query_release_detail(db, 10308, now=datetime(2026, 12, 16, 1))

        yield SimpleNamespace(
            db=db, run=run, detail=detail, file=lambda n: media / _name(n),
            priorities=priorities, progress=progress, params=params, runner=runner,
            read_layout=read_layout,
        )
    engine.dispose()


@pytest.mark.parametrize("slow", [False, True])
def test_overdue_outbox_delivers_only_settled_changes_once(release, monkeypatch, slow):
    db = release.db
    clock = datetime(2026, 12, 18)
    for module in (hevc_notifications, hevc_bot, telegram_outbox):
        monkeypatch.setattr(module, "utcnow", lambda: clock)
    monkeypatch.setattr(hevc_notifications, "list_approved_group_ids", lambda *a, **kw: [-1001])
    monkeypatch.setattr("app.services.telegram_access.hevc_recipient_is_approved", lambda *a: True)
    monkeypatch.setattr(telegram_outbox, "resolve_telegram_bot_settings", lambda *a: SimpleNamespace(
        enabled=True, token="test", api_base_url="https://example.invalid",
    ))
    sent = []

    async def send(**kwargs):
        assert not db.in_transaction()
        sent.append(kwargs["payload"])
        return 77

    monkeypatch.setattr(telegram_outbox, "send_outbox_message", send)
    release.priorities.update(dict.fromkeys(range(11), 1))
    release.progress.update(dict.fromkeys(range(11), 1.0))
    FileTrackerService(db).sync_torrent_composition(**release.params, notify=False)
    assert sync_hevc_pair_events_for_release(db, 10308, now=clock) == 1
    assert asyncio.run(telegram_outbox.drain_outbox(db, bot_key="hevc"))["sent"] == 0
    assert not sent
    if slow:
        clock = datetime(2026, 12, 18, 0, 15)
        assert asyncio.run(telegram_outbox.drain_outbox(db, bot_key="hevc"))["sent"] == 1
        assert "/status 10308" in sent[0]["text"] and "edit_message_id" not in sent[0]
        assert _name(11) not in sent[0]["text"]
        clock = datetime(2026, 12, 18, 1, 0)
        assert asyncio.run(telegram_outbox.drain_outbox(db, bot_key="hevc"))["sent"] == 0
    assert release.run().status == "success"
    clock = datetime(2026, 12, 18, int(slow), 1)
    assert asyncio.run(telegram_outbox.drain_outbox(db, bot_key="hevc"))["sent"] == 1
    assert asyncio.run(telegram_outbox.drain_outbox(db, bot_key="hevc"))["sent"] == 0
    assert len(sent) == (2 if slow else 1)
    if slow:
        assert sent[1]["edit_message_id"] == 77
        assert sent[1]["reply_markup"] == sent[0]["reply_markup"]
    text = sent[-1]["text"]
    assert "/status 10308" not in text
    for n in range(7, 11):
        assert f"✏️ {_name(n)} — changed" in text
    assert f"➕ {_name(11)} — new" in text
    assert _name(6) not in text and "просрочка 24 ч" in text
    rows = db.scalars(select(TelegramOutbox).where(TelegramOutbox.bot_key == "hevc")).all()
    assert len(rows) == len(sent)
    assert all((row.status, row.attempts, row.telegram_message_id) == ("sent", 1, 77) for row in rows)


@pytest.mark.parametrize("late", ["partial", "partial_with_old", "late_with_neighbor", "missing", "old_size"])
def test_late_files_join_same_hash_job_and_hevc_detail(release, monkeypatch, late):
    # qB 5.3.0 уже может отдавать progress=1 и штатные имена во время rename.
    release.priorities.update(dict.fromkeys(range(11), 1))
    release.progress.update(dict.fromkeys(range(11), 1.0))
    FileTrackerService(release.db).sync_torrent_composition(**release.params, notify=False)
    # Как у #41188, у трёх неизменённых по содержимому файлов обновился mtime.
    for n in (1, 2, 6):
        target = release.file(n)
        stamp = target.stat().st_mtime + 10
        os.utime(target, (stamp, stamp))
    for n in (8, 9):
        target = release.file(n)
        if late in {"partial", "partial_with_old", "late_with_neighbor"}:
            target.rename(Path(str(target) + ".!qB"))
            if late == "partial_with_old":
                target.write_bytes(b"legacy!")  # тот же размер, что у rebuilt
        elif late == "missing":
            target.unlink()
        else:
            target.write_bytes(b"old")
    batches = []
    hash_batch = file_tracker.hash_paths_parallel

    def finish_download(db, paths, **kwargs):
        batches.append({p.name for p in paths})
        stats = hash_batch(db, paths, **kwargs)
        if len(batches) == 1:
            for n in (8, 9):
                target = release.file(n)
                if late in {"partial", "partial_with_old", "late_with_neighbor"}:
                    Path(str(target) + ".!qB").replace(target)
                    if late == "late_with_neighbor":
                        Path(str(target) + ".!qB").write_bytes(b"legacy!")
                else:
                    target.write_bytes(b"rebuilt")
        return stats

    monkeypatch.setattr(file_tracker, "hash_paths_parallel", finish_download)
    job = release.run()
    assert job.status == "success", job.error
    detail = release.detail()
    assert not detail.changes_checking
    assert [(c.basename, c.status) for c in detail.changes if c.status != "ok"] == [
        *[(_name(n), "changed") for n in range(7, 11)], (_name(11), "new"),
    ]
    expected = [{_name(n) for n in range(1, 12) if n not in (8, 9)}]
    if late == "late_with_neighbor":
        for n in (8, 9):
            assert Path(str(release.file(n)) + ".!qB").read_bytes() == b"legacy!"
    else:
        expected.append({_name(8), _name(9)})
    assert batches == expected
    assert "Saukyosoubi_[08].mkv — changed" in format_release_detail(detail)
    db = release.db
    done = db.scalar(select(PipelineEvent).where(PipelineEvent.event_type == "hash_done"))
    assert (done.details_json["hashed"], done.details_json["gated"]) == (8, 3)
    assert done.details_json["ui_transitions_total"] == 4
    assert not db.scalars(select(FileChangeEvent).where(FileChangeEvent.kind == "missing")).all()
    assert len(db.scalars(select(EncoderFileReadiness).where(
        EncoderFileReadiness.info_hash == release.params["info_hash"]
    )).all()) == 11
    assert release.run().status == "success"
    assert len(db.scalars(select(FileChangeEvent).where(FileChangeEvent.kind == "modified")).all()) == 4


@pytest.fixture
def retry_tick(release, monkeypatch):
    """Штатная постановка в pipeline с перехватом только dispatch и PG-lock."""
    from app.api.rest import job_runner as dispatcher

    db = release.db
    dispatched = []

    def create(session, kind, params):
        assert kind == "hash_torrent"
        job = Job(type=kind, params_json=params)
        session.add(job)
        session.commit()
        return job

    monkeypatch.setattr(dispatcher, "create_job", create)
    monkeypatch.setattr(dispatcher, "schedule_job", dispatched.append)

    def tick():
        dispatched.clear()
        parent = Job(type="waiting_slave_retry", status="running")
        db.add(parent)
        db.commit()
        asyncio.run(run_waiting_slave_retry(db, parent.id, {}))
        return [db.get(Job, jid) for jid in dispatched]

    return tick


def test_partial_is_not_success_and_gets_rechecked_after_pipeline_done(release, retry_tick):
    db = release.db
    target = release.file(8)
    partial = Path(str(target) + ".!qB")
    target.rename(partial)
    release.file(9).unlink()
    job = release.run()
    assert job.status == "partial", job.error
    event = db.scalar(select(PipelineEvent).where(PipelineEvent.event_type == "hash_fail"))
    assert event.details_json["unverified"] == {
        f"Show/{_name(8)}": "partial", f"Show/{_name(9)}": "missing",
    }
    assert not db.scalars(select(PipelineEvent).where(PipelineEvent.event_type == "hash_done")).all()
    assert db.scalar(select(TorrentPipeline.status)) == "done"
    assert any(_name(8) in line and _name(9) in line for line in db.scalars(
        select(JobLog.message).where(JobLog.job_id == job.id)
    ))

    partial.rename(target)
    release.file(9).write_bytes(b"rebuilt")
    # Даже если inventory увидел полные пути, sticky ещё не проверен.
    for row in db.scalars(select(TorrentFile).where(TorrentFile.info_hash == release.params["info_hash"])):
        row.is_checking, row.media_present = False, True
    db.commit()
    assert release.detail().changes_checking
    assert _name(7) not in format_release_detail(release.detail())
    retry, = retry_tick()
    assert retry.params_json == {**release.params, "hash_retry": 1}
    assert retry_tick() == []
    completed = asyncio.run(release.runner.run_job(db, retry.id))
    assert completed.status == "success", completed.error
    assert retry_tick() == []
    assert not release.detail().changes_checking
    assert [c.basename for c in release.detail().changes if c.status == "changed"] == [
        _name(n) for n in range(7, 11)
    ]
    assert len(db.scalars(select(FileChangeEvent).where(FileChangeEvent.kind == "modified")).all()) == 4
    assert db.scalar(select(TorrentPipeline.status)) == "done"


@pytest.mark.parametrize("episode", [1, 8, 9, 11])
def test_stale_qb_neighbor_does_not_hide_verified_file(release, retry_tick, episode):
    target = release.file(episode)
    stale = Path(str(target) + ".!qB")
    stale.write_bytes(b"x" * target.stat().st_size)
    release.progress[episode - 1] = 1.0
    job = release.run()
    assert job.status == "success", job.error
    assert stale.read_bytes() == b"x" * target.stat().st_size
    assert retry_tick() == []
    detail = release.detail()
    assert not detail.changes_checking
    assert [c.basename for c in detail.changes if c.status == "changed"] == [
        _name(n) for n in range(7, 11)
    ]
    assert [c.basename for c in detail.changes if c.status == "new"] == [_name(11)]
    snapshot = release.db.scalar(select(EncoderFileReadiness).where(
        EncoderFileReadiness.info_hash == release.params["info_hash"],
        EncoderFileReadiness.relative_path == f"Show/{target.name}",
    ))
    assert snapshot.content_hash == hash_file_blake3(target)


def test_piece_check_single_file_streaming_and_truncated_final_piece(release, tmp_path):
    target = tmp_path / "large.mkv"
    data = b"x" * (2 * 1024 * 1024) + b"end"
    target.write_bytes(data)
    pieces = hashlib.sha1(data[:-3]).digest() + hashlib.sha1(data[-3:]).digest()
    torrent = (
        f"d4:infod6:lengthi{len(data)}e4:name9:large.mkv12:piece lengthi2097152e6:pieces40:".encode()
        + pieces + b"ee"
    )
    proof = hash_file_against_torrent(
        release.db, torrent_bytes=torrent, info_hash=torrent_info_hash(torrent),
        relative_path=target.name, full_paths={target.name: str(target)}, media_root=tmp_path,
    )
    assert proof.content_hash == hash_file_blake3(target)


@pytest.mark.parametrize("invalid", ["temporary", "outside", "missing", "no_pieces"])
def test_piece_check_never_uses_unverified_boundary_data(release, tmp_path, invalid):
    torrent = (tmp_path / "41188.torrent").read_bytes()
    paths = {f"Show/{_name(i)}": str(release.file(i)) for i in range(1, 12)}
    neighbor = f"Show/{_name(7)}"
    if invalid == "no_pieces":
        torrent = torrent.replace(b"6:pieces", b"6:unused")
    elif invalid == "missing":
        del paths[neighbor]
    else:
        other = tmp_path / "outside" if invalid == "outside" else Path(paths[neighbor] + ".!qB")
        other.write_bytes(release.file(7).read_bytes())
        paths[neighbor] = str(other)
    assert hash_file_against_torrent(
        release.db, torrent_bytes=torrent, info_hash=torrent_info_hash(torrent),
        relative_path=f"Show/{_name(8)}", full_paths=paths, media_root=tmp_path / "Show",
    ) is None


@pytest.mark.parametrize("case", ["old_mkv", "bad_boundary", "progress", "wrong_archive"])
def test_coexisting_files_need_proof_for_current_torrent(release, monkeypatch, case):
    target = release.file(8)
    Path(str(target) + ".!qB").write_bytes(target.read_bytes())
    release.progress[7] = 1.0
    if case == "old_mkv":
        target.write_bytes(b"legacy!")  # длина совпадает
    elif case == "bad_boundary":
        # Первый кусок 8-й серии включает последний байт 7-й.
        release.file(7).write_bytes(b"rebuilX")
    elif case == "progress":
        release.progress[7] = 0.7
        monkeypatch.setattr("app.services.qb_inventory.fetch_master_file_progress", lambda *_: None)
    else:
        archive = release.db.scalar(select(TorrentArchive).where(TorrentArchive.torrent_id == 41188))
        path = Path(archive.file_path)
        path.write_bytes(path.read_bytes().replace(b"6:source3:AVC", b"6:source3:OLD"))
    job = release.run()
    assert job.status == "partial", job.error
    assert _name(8) in job.error
    assert release.detail().changes_checking
    assert release.db.scalar(select(EncoderFileReadiness).where(
        EncoderFileReadiness.info_hash == release.params["info_hash"],
        EncoderFileReadiness.relative_path == f"Show/{target.name}",
    )) is None


def test_repeated_completion_does_not_reset_retry_limit(release, retry_tick):
    release.file(8).unlink()
    assert release.run().status == "partial"
    db = release.db
    service = TorrentPipelineService(db)
    pipeline = db.scalar(select(TorrentPipeline))
    for attempt in (1, 2, 3):
        service._enqueue_hash_torrent(pipeline)
        retry, = retry_tick()
        assert retry.params_json["hash_retry"] == attempt
        assert asyncio.run(release.runner.run_job(db, retry.id)).status == "partial"
    service._enqueue_hash_torrent(pipeline)
    assert retry_tick() == []
    assert len(db.scalars(select(Job).where(Job.type == "hash_torrent")).all()) == 4
    assert release.detail().changes_checking


@pytest.mark.parametrize("reason", ["archive", "superseded", "cancelled", "other_version", "limit"])
def test_retry_requires_current_exact_version_and_budget(release, retry_tick, reason):
    db = release.db
    params = release.params.copy()
    archive = db.scalar(select(TorrentArchive).where(TorrentArchive.torrent_id == 41188))
    if reason == "archive":
        archive.api_present = False
    elif reason == "superseded":
        archive.superseded = True
    elif reason == "other_version":
        params["info_hash"] = "b" * 40
    elif reason == "limit":
        params["hash_retry"] = 3
    db.add(Job(type="hash_torrent", status="partial", params_json=params))
    if reason == "cancelled":
        db.add(Job(type="hash_torrent", status="cancelled", params_json=params))
    db.commit()
    assert retry_tick() == []


def test_master_progress_blocks_complete_path_until_confirmed(release, monkeypatch):
    release.progress[7] = 0.9
    refresh = []

    def finished(db, info_hash):
        refresh.append(info_hash)
        return {7: 1.0}

    monkeypatch.setattr("app.services.qb_inventory.fetch_master_file_progress", finished)
    assert release.run().status == "success"
    assert refresh == [release.params["info_hash"]]
    assert (_name(8), "changed") in [(c.basename, c.status) for c in release.detail().changes]


def test_unknown_progress_does_not_override_earlier_incomplete_master(release, monkeypatch):
    release.progress[7] = 0.9
    monkeypatch.setattr("app.services.qb_inventory.fetch_master_file_progress", lambda *_: None)
    assert release.run().status == "partial"
    row = release.db.scalar(select(TorrentFile).where(
        TorrentFile.info_hash == release.params["info_hash"], TorrentFile.file_index == 7,
    ))
    assert row.is_checking
    assert release.detail().changes_checking


@pytest.mark.parametrize("extra", [[], [{"index": 7}], *[
    [{"index": 7, "priority": value}] for value in (None, -1, 0.1, False)
]])
def test_incomplete_priority_list_is_not_explicit_deselection(release, extra):
    files = [{"index": i, "priority": 1} for i in range(11) if i != 7]
    release.priorities.update(extract_qb_file_priorities(files + extra))
    job = release.run()
    assert job.status == "partial"
    assert "unknown_priority" in job.error
    assert release.detail().changes_checking


@pytest.mark.parametrize("with_partial", [False, True])
def test_unselected_partial_does_not_block_completed_files(release, retry_tick, with_partial):
    release.priorities.update({i: int(i != 7) for i in range(11)})
    target = release.file(8)
    if with_partial:
        target.rename(Path(str(target) + ".!qB"))
    else:
        target.unlink()
    assert release.run().status == "success"
    assert retry_tick() == []
    assert not release.detail().changes_checking
    assert [c.basename for c in release.detail().changes if c.status == "changed"] == [
        _name(7), _name(9), _name(10),
    ]


def test_failed_read_does_not_reuse_prior_disk_hash(release, monkeypatch):
    from app.services import file_hasher

    original = file_hasher.hash_file_blake3

    def read(path, **kwargs):
        if path.name == _name(8):
            raise PermissionError("locked")
        return original(path, **kwargs)

    monkeypatch.setattr(file_hasher, "hash_file_blake3", read)
    job = release.run()
    assert job.status == "partial", job.error
    assert release.detail().changes_checking
    assert release.db.scalar(select(EncoderFileReadiness).where(
        EncoderFileReadiness.info_hash == release.params["info_hash"],
        EncoderFileReadiness.relative_path == f"Show/{_name(8)}",
    )) is None


def test_stop_before_second_batch_clears_overlay_without_retry(release, monkeypatch, retry_tick):
    target = release.file(8)
    target.unlink()
    original = file_tracker.hash_paths_parallel

    def cancel(db, paths, **kwargs):
        stats = original(db, paths, **kwargs)
        target.write_bytes(b"rebuilt")
        job = db.scalar(select(Job).where(Job.type == "hash_torrent"))
        job_runner.request_stop(db, job.id)
        return stats

    monkeypatch.setattr(file_tracker, "hash_paths_parallel", cancel)
    assert release.run().status == "cancelled"
    assert retry_tick() == []
    assert not any(release.db.scalars(select(TorrentFile.is_checking)))
    assert release.detail().changes_checking

def test_primary_outbox_waits_and_includes_changes_from_both_attempts(release, retry_tick, monkeypatch):
    from app.db.models import TelegramOutbox, TrackedRelease
    from app.services import telegram_notify

    db = release.db
    db.add(TrackedRelease(release_id=10308, release_alias="test"))
    db.commit()
    monkeypatch.setattr(telegram_notify, "is_telegram_enabled", lambda _: True)
    monkeypatch.setattr(telegram_notify, "get_telegram_chat_id", lambda _: "test-only")
    for n in (8, 9):
        release.file(n).rename(Path(str(release.file(n)) + ".!qB"))
    assert release.run().status == "partial"
    assert not db.scalars(select(TelegramOutbox)).all()
    for n in (8, 9):
        Path(str(release.file(n)) + ".!qB").rename(release.file(n))
    retry, = retry_tick()
    assert asyncio.run(release.runner.run_job(db, retry.id)).status == "success"
    assert release.run().status == "success"
    notification, = db.scalars(select(TelegramOutbox)).all()
    changes = notification.payload_json["changes"]
    assert sorted((c["kind"], c["relative_path"]) for c in changes) == [
        ("added", f"Show/{_name(11)}"), *[("modified", f"Show/{_name(n)}") for n in range(7, 11)]
    ]

@pytest.mark.parametrize("files", [[], [{"index": n, "progress": 1.0} for n in range(11)]])
def test_master_returned_path_but_no_known_priority(release, monkeypatch, files):
    from unittest.mock import MagicMock
    from app.db.models import QbClient

    release.db.add(QbClient(name="master", host="master", role="master", username="test"))
    release.db.commit()
    client = MagicMock()
    media = release.file(8).parent
    client.torrents_info.return_value = [{"save_path": str(media.parent), "content_path": str(media)}]
    client.torrents_files.return_value = files
    monkeypatch.setattr(file_tracker.qbittorrentapi, "Client", lambda **_: client)
    monkeypatch.setattr(FileTrackerService, "_qb_paths_and_priorities", release.read_layout)
    job = release.run()
    assert job.status == "partial"
    assert "unknown_priority" in job.error
    assert release.detail().changes_checking


@pytest.mark.parametrize("old_status", ["success", "partial"])
def test_old_id_same_hash_does_not_block_or_overwrite_new_delivery(release, retry_tick, old_status):
    db = release.db
    old = {**release.params, "torrent_id": 40000}
    stale = TorrentPipeline(**old, status="slave_added")
    db.add_all([stale, Job(type="hash_torrent", status=old_status, params_json=old)])
    db.commit()
    assert FileTrackerService(db).track_torrent(**old).skipped_reason
    service = TorrentPipelineService(db)
    service._enqueue_hash_torrent(stale)
    assert db.scalar(select(Job).where(Job.status == "pending")) is None
    current = db.scalar(select(TorrentPipeline).where(TorrentPipeline.torrent_id == 41188))
    service._enqueue_hash_torrent(current)
    next_job, = db.scalars(select(Job).where(Job.status == "pending")).all()
    assert next_job.params_json == release.params


@pytest.mark.parametrize("available", [True, False])
def test_hash_job_retries_archive_preparation_after_profile_lookup(release, monkeypatch, available):
    from app.core.config import settings
    from app.db.models import Setting, TorrentArchive

    monkeypatch.setattr(settings, "anilibria_passkey", "")
    archive = release.db.scalar(select(TorrentArchive).where(
        TorrentArchive.info_hash == release.params["info_hash"]))
    archive.backoffice_trackers = True
    release.db.commit()
    calls = []

    async def lookup(db):
        calls.append(True)
        if available:
            db.add(Setting(key="anilibria_passkey", value="profile-key"))
            db.commit()
            return "profile-key"
        return None

    monkeypatch.setattr("app.jobs.hash_torrent.ensure_passkey_stored", lookup)
    job = release.run()
    assert calls == [True]
    assert job.status == ("success" if available else "partial"), job.error
    if not available:
        assert "passkey" in job.error
