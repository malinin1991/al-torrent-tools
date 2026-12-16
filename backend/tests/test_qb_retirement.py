"""Полный список релиза → stop на всех клиентах → разрешение на новый add."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.models import (
    Job, JobLog, PipelineEvent, QbClient, SeenTorrent, TorrentArchive, TorrentPipeline,
)
from app.jobs.waiting_master_retry import _add_pipeline_to_master
from app.providers.anilibria.sources import ReleaseSourceClient
from app.services import qb_retirement, torrent_processor
from app.services.pipeline import TorrentPipelineService
from app.services.qb_retirement import RetirementPending
from app.services.qbittorrent import torrent_info_hash
from app.services.torrent_processor import TorrentProcessor


@compiles(JSONB, "sqlite")
def _jsonb(*args, **kwargs):
    return "JSON"


OLD, HEVC, FOREIGN, SHARED = (letter * 40 for letter in "abcd")
DATA = b"d4:infod4:name4:test6:lengthi1eee"
NEW = torrent_info_hash(DATA)
NEW_ITEM = {"id": 41188, "hash": NEW}
RID = 10308


class Client:
    def __init__(self, role, events):
        self.role = role
        self.events = events
        self.states = {OLD: "stalledUP" if role == "master" else "downloading", FOREIGN: "stalledUP"}
        self.auth_log_in = MagicMock()
        self.stuck = False

    def torrents_info(self, *, torrent_hashes, status_filter=None):
        assert torrent_hashes and "all" not in torrent_hashes
        if status_filter == "stopped":
            return []
        # Даже если клиент игнорирует фильтр, соседняя раздача защищена.
        return [{"hash": h, "state": state} for h, state in self.states.items()]

    def torrents_stop(self, *, torrent_hashes):
        assert torrent_hashes and FOREIGN not in torrent_hashes
        self.events.append(("stop", self.role, torrent_hashes))
        if not self.stuck:
            for h in torrent_hashes:
                self.states[h] = "stoppedUP" if self.states[h].endswith("UP") else "stoppedDL"


def archive(h, tid, rid=RID, **kwargs):
    return TorrentArchive(info_hash=h, torrent_id=tid, release_id=rid, file_path=f"{h}.torrent", **kwargs)


@pytest.fixture
def lab(monkeypatch, tmp_path):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    events = []
    clients = {role: Client(role, events) for role in ("master", "slave")}
    monkeypatch.setattr(qb_retirement.qbittorrentapi, "Client", lambda host, **kw: clients[host])
    monkeypatch.setattr(qb_retirement, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(torrent_processor, "ensure_passkey_stored", AsyncMock(return_value=None))
    monkeypatch.setattr("app.services.torrent_archive.resolve_torrent_storage_root", lambda: tmp_path)
    monkeypatch.setattr(TorrentPipelineService, "_sync_composition_best_effort", lambda *_: None)
    monkeypatch.setattr(torrent_processor, "enqueue_pipeline_telegram_notification", MagicMock())

    def add(qb, data, **kwargs):
        events.append(("add", qb.role, torrent_info_hash(data)))
        return True, True, True

    monkeypatch.setattr(torrent_processor, "qb_add_torrent", add)
    api = SimpleNamespace(
        get_release=AsyncMock(return_value={"id": RID, "name": {"main": "Test"}}),
        get_torrents_for_release=AsyncMock(return_value=[NEW_ITEM]),
        download_torrent_file=AsyncMock(return_value=DATA), passkey="", base_url="https://site.test",
    )
    with Session(engine, autoflush=False) as db:
        db.add(Job(id=1, type="ongoing", status="running", params_json={}))
        for role in clients:
            db.add(QbClient(name=role, role=role, host=role, username="user"))
        old = archive(OLD, 41085)
        db.add(old)
        db.commit()
        processor = TorrentProcessor(db, 1, api)
        yield SimpleNamespace(
            db=db, old=old, clients=clients, events=events, api=api, processor=processor,
            sync=lambda **kwargs: asyncio.run(processor.process_release(RID, **kwargs)),
        )
    engine.dispose()


@pytest.mark.parametrize("same_id", [False, True])
def test_replacement_stops_both_before_master_add_and_repeated_sync_is_safe(lab, same_id):
    if same_id:
        lab.old.torrent_id = NEW_ITEM["id"]
        lab.db.commit()
    assert lab.sync()["added"] == 1
    assert lab.events == [("stop", "master", [OLD]), ("stop", "slave", [OLD]), ("add", "master", NEW)]
    assert not lab.old.api_present and lab.old.superseded == same_id
    assert lab.db.scalar(select(TorrentArchive).where(TorrentArchive.info_hash == NEW)).api_present
    assert lab.sync()["skipped"] == 1
    assert len(lab.events) == 3
    logs = lab.db.scalars(select(JobLog.message).where(JobLog.message.contains("к остановке"))).all()
    assert len(logs) == 2 and all(OLD in line and FOREIGN not in line for line in logs)


def test_published_hash_shared_elsewhere_and_unpublished_history(lab):
    lab.db.add_all([archive(SHARED, 12), archive(SHARED, 13, RID + 1), archive(HEVC, 14, api_present=False),
                    SeenTorrent(release_id=RID, torrent_id=41085, info_hash=OLD)])
    lab.db.commit()
    for client in lab.clients.values():
        client.states.update({HEVC: "uploading", SHARED: "stalledUP"})
    lab.clients["slave"].states[HEVC] = "pausedUP"
    lab.sync(prefetched_torrents=[{"id": 41085, "info_hash": OLD.upper()}])
    assert lab.events == [("stop", "master", [HEVC])]


def test_empty_confirmed_list_and_missing_hash_on_one_client(lab):
    del lab.clients["master"].states[OLD]
    assert lab.sync(prefetched_torrents=[])["total"] == 0
    assert lab.events == [("stop", "slave", [OLD])]
    assert not lab.old.api_present


@pytest.mark.parametrize("payload", [
    None, {"data": [], "meta": {"pagination": {"total_pages": 2}}},
    {"data": [], "error": "timeout"}, {"items": [], "data": [NEW_ITEM]}, {"items": [], "offset": 1},
    {"data": [NEW_ITEM], "meta": {"pagination": {"links": {"next": "?page=2"}}}},
    {"data": [NEW_ITEM], "meta": {"pagination": {"count": 2}}},
    {"data": [NEW_ITEM], "pagination": {"count": True}},
    {"data": [NEW_ITEM], "meta": {"links": {"prev": "?page=1"}}},
    {"data": [NEW_ITEM], "pagination": {"per_page": 0}},
    {"items": [NEW_ITEM], "total": 2}, {"list": [], "links": {"next": "page2"}},
    [NEW_ITEM, NEW_ITEM], [NEW_ITEM, {"id": 12}], [dict(NEW_ITEM, release_id=5)],
    [dict(NEW_ITEM, info_hash=OLD)], [dict(NEW_ITEM, hash="all")],
])
def test_incomplete_response_preserves_presence_and_never_touches_qb(lab, payload):
    lab.api.get_torrents_for_release.return_value = payload
    with pytest.raises((ValueError, RetirementPending)):
        lab.sync()
    assert lab.old.api_present and not lab.events
    for client in lab.clients.values():
        client.auth_log_in.assert_not_called()


def test_source_adapter_rejects_partial_pages_before_caching(lab):
    lab.api.get_torrents_for_release.return_value = {"data": [], "meta": {"total": 2}}
    client = ReleaseSourceClient(lab.api, MagicMock())
    client.get_release = AsyncMock(return_value={"_source": "site"})
    with pytest.raises(ValueError, match="Неполный"):
        asyncio.run(client.get_torrents_for_release(RID))


@pytest.mark.parametrize("cause", ["offline", "stuck", "source", "scoped", "bad_response"])
def test_failed_checks_block_force_and_allow_next_full_pass(lab, cause):
    slave = lab.clients["slave"]
    options = {}
    if cause == "offline":
        slave.auth_log_in.side_effect = ConnectionError()
    elif cause == "stuck":
        slave.stuck = True
    elif cause == "source":
        lab.api.source_check_errors = {RID: "site timeout"}
    elif cause == "bad_response":
        slave.torrents_info = MagicMock(return_value=None)
    else:
        options = dict(retry_targets=[{"torrent_id": 41188, "info_hash": NEW, "source": "site"}],
                       retry_operation="force_load")
    with pytest.raises(RetirementPending):
        lab.sync(force_qb_load=True, **options)
    assert not lab.events or (cause == "stuck" and all(e[0] == "stop" for e in lab.events))
    lab.api.download_torrent_file.assert_not_awaited()
    slave.auth_log_in.side_effect = None
    slave.stuck = False
    lab.api.source_check_errors = {}
    if cause == "bad_response":
        del slave.torrents_info
    assert lab.sync()["added"] == 1
    assert lab.events[-1] == ("add", "master", NEW)


def test_source_hash_mismatch_cannot_restore_stopped_version(lab):
    lab.api.get_torrents_for_release.return_value = [dict(NEW_ITEM, hash=HEVC)]
    assert lab.sync()["errors"] == 1
    assert all(e[0] == "stop" for e in lab.events)


@pytest.mark.parametrize("status", ["master_added", "master_complete", "waiting_slave", "waiting_master"])
def test_late_delivery_does_not_restore_removed_version(lab, monkeypatch, status):
    pipeline = TorrentPipeline(release_id=RID, torrent_id=41085, info_hash=OLD, status=status)
    lab.db.add(pipeline)
    lab.db.commit()
    lab.sync(prefetched_torrents=[])
    service = TorrentPipelineService(lab.db, actor="webhook")
    add = MagicMock()
    monkeypatch.setattr("app.services.pipeline.qb_add_torrent", add)
    monkeypatch.setattr("app.jobs.waiting_master_retry.qb_add_torrent", add)
    if status == "waiting_master":
        monkeypatch.setattr(service, "load_torrent_bytes_from_archive", lambda _: DATA)
        assert not asyncio.run(_add_pipeline_to_master(service, lab.api, lab.clients["master"], pipeline))
    else:
        for _ in range(2):
            assert service.process_completion(pipeline, DATA).status == "cancelled"
    add.assert_not_called()
    assert pipeline.status == "cancelled"
    assert len(lab.db.scalars(select(PipelineEvent).where(PipelineEvent.event_type == "cancelled")).all()) == 1


def test_disabled_and_already_stopped_clients(lab):
    master = lab.clients["master"]
    slave = lab.clients["slave"]
    lab.db.scalar(select(QbClient).where(QbClient.role == "slave")).enabled = False
    lab.db.commit()
    master.states[OLD] = "missingFiles"
    master.torrents_info = MagicMock(return_value=[{"hash": OLD, "state": "missingFiles"}])
    lab.sync(prefetched_torrents=[])
    assert master.torrents_info.call_args.kwargs["status_filter"] == "stopped"
    slave.auth_log_in.assert_not_called()
    assert lab.events == []


def test_deferred_delivery_waits_for_full_sync_if_old_download_was_restarted(lab, monkeypatch):
    assert lab.sync()["added"] == 1
    lab.clients["slave"].states[OLD] = "downloading"
    pipe = lab.db.scalar(select(TorrentPipeline).where(TorrentPipeline.info_hash == NEW))
    service = TorrentPipelineService(lab.db, actor="poll")
    monkeypatch.setattr(service, "_enqueue_hash_torrent", MagicMock())
    monkeypatch.setattr(service, "_resolve_qb_meta", lambda _: (None, None, None, []))
    monkeypatch.setattr(service, "classify_slave_torrent", lambda _: "complete")
    add = MagicMock(return_value=(True, True, True))
    monkeypatch.setattr("app.services.pipeline.qb_add_torrent", add)
    assert service.process_completion(pipe, DATA).status == "waiting_slave"
    add.assert_not_called()
    assert len(lab.events) == 3
    lab.sync()
    assert lab.events[-1] == ("stop", "slave", [OLD])
    assert service.process_completion(pipe, DATA).status == "done"
    add.assert_called_once()


def test_mismatching_bytes_on_late_delivery_never_reach_slave(lab, monkeypatch):
    assert lab.sync()["added"] == 1
    pipe = lab.db.scalar(select(TorrentPipeline).where(TorrentPipeline.info_hash == NEW))
    add = MagicMock()
    monkeypatch.setattr("app.services.pipeline.qb_add_torrent", add)
    with pytest.raises(RuntimeError, match="другой версии"):
        TorrentPipelineService(lab.db).process_completion(pipe, DATA.replace(b"test", b"diff"))
    add.assert_not_called()


def test_unreachable_slave_preserves_new_archive_until_both_confirm_stop(lab, monkeypatch):
    slave = lab.clients["slave"]
    slave.auth_log_in.side_effect = ConnectionError()
    stats = lab.sync()
    assert stats["waiting_master"] == 1 and not lab.events
    pipe = lab.db.scalar(select(TorrentPipeline).where(TorrentPipeline.info_hash == NEW))
    service = TorrentPipelineService(lab.db)
    assert pipe.status == "waiting_master"
    assert service.load_torrent_bytes_from_archive(pipe) == DATA
    slave.auth_log_in.side_effect = None
    add = MagicMock()
    monkeypatch.setattr("app.jobs.waiting_master_retry.qb_add_torrent", add)
    monkeypatch.setattr(service, "_resolve_qb_meta", lambda _: (None, None, None, []))

    def retry():
        return asyncio.run(_add_pipeline_to_master(service, lab.api, lab.clients["master"], pipe))

    with pytest.raises(RetirementPending):
        retry()
    assert not lab.events
    add.assert_not_called()
    assert lab.sync()["skipped"] == 1
    assert lab.events == [("stop", "master", [OLD]), ("stop", "slave", [OLD])]
    assert retry()
    add.assert_called_once()
    assert pipe.status == "master_added"

def test_republished_hash_under_new_id_remains_active_and_deliverable(lab, monkeypatch):
    lab.old.info_hash = NEW
    for client in lab.clients.values():
        client.states[NEW] = client.states.pop(OLD)
    lab.db.add(SeenTorrent(release_id=RID, torrent_id=41085, info_hash=NEW))
    lab.db.commit()
    assert lab.sync()["errors"] == 0
    assert lab.old.torrent_id == 41188 and lab.old.api_present and not lab.old.superseded
    assert not any(action == "stop" for action, *_ in lab.events)
    pipe = lab.db.scalar(select(TorrentPipeline).where(TorrentPipeline.torrent_id == 41188))
    assert pipe is not None
    service = TorrentPipelineService(lab.db)
    assert service.delivery_allowed(pipe, DATA)
    assert lab.sync()["skipped"] == 1
    assert lab.api.download_torrent_file.await_count == 1


def test_confirmed_stop_retires_only_inflight_pipelines_once(lab):
    from app.services.pipeline import is_qb_missing_cancel_reason

    statuses = ("master_added", "slave_added", "waiting_master", "waiting_slave", "master_complete")
    def pipeline(status, h=OLD):
        return TorrentPipeline(release_id=RID, torrent_id=41085, info_hash=h, status=status)

    pending = [pipeline(status) for status in statuses]
    done, foreign = pipeline("done"), pipeline("master_added", FOREIGN)
    lab.db.add_all([*pending, done, foreign])
    lab.db.commit()
    lab.clients["slave"].stuck = True
    with pytest.raises(RetirementPending):
        lab.sync(prefetched_torrents=[])
    assert [row.status for row in pending] == list(statuses)
    lab.clients["slave"].stuck = False
    lab.sync(prefetched_torrents=[])
    lab.sync(prefetched_torrents=[])
    assert all(row.status == "cancelled" and not is_qb_missing_cancel_reason(row.error) for row in pending)
    assert done.status == "done" and foreign.status == "master_added"
    events = lab.db.scalars(select(PipelineEvent).where(PipelineEvent.event_type == "cancelled")).all()
    assert sorted(e.from_status for e in events) == sorted(statuses)
    assert all(e.to_status == "cancelled" and e.job_id == 1 for e in events)
