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
        self.tags = set()

    def torrents_add_tags(self, *, torrent_hashes, tags):
        self.tags.update(tags)

    def torrents_info(self, *, torrent_hashes, status_filter=None):
        assert torrent_hashes and "all" not in torrent_hashes
        if status_filter == "stopped":
            return []
        # Даже если клиент игнорирует фильтр, соседняя раздача защищена.
        return [{"hash": h, "state": state, "tags": ", ".join(self.tags)} for h, state in self.states.items()]

    def torrents_start(self, *, torrent_hashes):
        assert torrent_hashes and FOREIGN not in torrent_hashes
        self.events.append(("start", self.role, torrent_hashes))
        for h in torrent_hashes:
            self.states[h] = "stalledUP" if self.states[h].endswith("UP") else "downloading"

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
    monkeypatch.setattr(service, "classify_master_torrent", lambda _: "complete")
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


@pytest.mark.parametrize("bad_response", [[], None, [{"name": "b.mkv"}, {"size": 0}],
                                          [{"name": "Show/../ep.mkv"}], [{"name": "."}]])
def test_partial_inventory_never_deletes_or_prunes_media(lab, monkeypatch, tmp_path, bad_response):
    from app.core.config import settings
    from app.db.models import TorrentFile, DiskFileHash
    from app.jobs import orphan_cleanup
    from app.services import qb_inventory

    monkeypatch.setattr(settings, "anilibria_media_root", str(tmp_path))
    monkeypatch.setattr(settings, "cleanup_allow_delete", True)
    for name in ("a.mkv", "b.mkv", "other.mkv"):
        (tmp_path / name).write_bytes(b"x")
    q = MagicMock()
    q.torrents_info.return_value = [SimpleNamespace(hash=h, save_path=str(tmp_path)) for h in (OLD, HEVC)]
    q.torrents_files.side_effect = lambda torrent_hash: [{"name": "a.mkv"}] if torrent_hash == OLD else bad_response
    path = str((tmp_path / "b.mkv").resolve())
    lab.db.add_all([TorrentFile(release_id=RID, torrent_id=78, info_hash=HEVC,
                                relative_path="b.mkv", full_path=path), DiskFileHash(full_path=path)])
    lab.db.commit()
    inv = qb_inventory.build_inventory(lab.db, q)
    assert inv.failed_hashes == {HEVC} and inv.valid_hashes == {OLD}
    assert [f.relative_path for f in inv.files] == ["a.mkv"]
    assert q.torrents_files.call_count == 3
    qb_inventory.upsert_torrent_files_inventory(lab.db, inv)
    qb_inventory.prune_stale_inventory(lab.db, inv)
    assert lab.db.scalar(select(TorrentFile).where(TorrentFile.info_hash == HEVC))
    assert lab.db.scalar(select(DiskFileHash).where(DiskFileHash.full_path == path))
    monkeypatch.setattr(orphan_cleanup, "connect_master", lambda _: q)
    monkeypatch.setattr(orphan_cleanup, "media_root_writable_status", lambda p: (True, "ok"))
    deleted = []
    monkeypatch.setattr(orphan_cleanup, "_delete_files", lambda paths, **kw: (deleted.extend(paths) or 0, 0))
    asyncio.run(orphan_cleanup.run_orphan_cleanup(lab.db, 1, {"apply": True, "dry_run": False}))
    assert not deleted
    q.torrents_files.side_effect = [[{"name": "a.mkv"}], [], [{"name": "b.mkv"}]]
    repaired = qb_inventory.build_inventory(lab.db, q)
    assert not repaired.failed_hashes and repaired.valid_hashes == {OLD, HEVC}


@pytest.mark.parametrize("role", ["master", "slave"])
@pytest.mark.parametrize("answer", ["replaced", "timeout", "missing_hash", "partial", "disabled"])
def test_deferred_delivery_requires_published_version(lab, monkeypatch, role, answer):
    from app.db.models import Release
    from app.jobs import waiting_master_retry as master, waiting_slave_retry as slave
    from app.services import delivery_source

    mod = master if role == "master" else slave
    retry = master.retry_waiting_master_pipelines if role == "master" else slave.retry_waiting_slave_pipelines
    p = TorrentPipeline(release_id=RID, torrent_id=41085, info_hash=OLD, status=f"waiting_{role}")
    lab.db.add(p)
    lab.db.add(Release(release_id=RID, source="backoffice" if answer == "disabled" else "site"))
    lab.db.commit()
    lab.api.get_torrents_for_release.return_value = [{"id": 41085, "hash": NEW}]
    if answer == "timeout":
        lab.api.get_torrents_for_release.side_effect = TimeoutError()
    elif answer == "missing_hash":
        lab.api.get_torrents_for_release.return_value = [{"id": 41085}]
    elif answer == "partial":
        lab.api.get_torrents_for_release.return_value = {"data": [], "meta": {"total_pages": 2}}
    monkeypatch.setattr(mod, "test_qb_connection", lambda **kw: None)
    monkeypatch.setattr(mod, "build_anilibria_client", lambda db: lab.api)
    monkeypatch.setattr(mod, "ensure_passkey_stored", AsyncMock(return_value=None))
    sync = MagicMock()
    monkeypatch.setattr(delivery_source, "_schedule_replacement", sync)
    add = MagicMock()
    monkeypatch.setattr(master, "qb_add_torrent", add)
    monkeypatch.setattr("app.services.pipeline.qb_add_torrent", add)
    stats = asyncio.run(retry(lab.db, job_id=1))
    add.assert_not_called()
    if answer == "replaced":
        assert p.status == "cancelled" and stats["cancelled"] == 1
        sync.assert_called_once_with(lab.db, RID)
    else:
        assert p.status == f"waiting_{role}" and stats["still_waiting"] == 1
        sync.assert_not_called()
    if answer == "disabled":
        lab.api.get_torrents_for_release.assert_not_called()


@pytest.mark.parametrize("status", ["waiting_slave", "master_complete"])
def test_master_recheck_blocks_late_delivery_and_hash(lab, status):
    from app.api.rest import _qb_complete_master_role

    p = TorrentPipeline(release_id=RID, torrent_id=41085, info_hash=OLD, status=status)
    lab.db.add(p)
    lab.db.commit()
    service = TorrentPipelineService(lab.db)
    service.classify_master_torrent = MagicMock(return_value="in_progress")
    service._add_to_slave = MagicMock()
    service._enqueue_hash_torrent = MagicMock()
    assert not asyncio.run(_qb_complete_master_role(lab.db, service, p))["ok"]
    assert service.process_completion(p, DATA).status == "waiting_slave"
    service._add_to_slave.assert_not_called()
    service._enqueue_hash_torrent.assert_not_called()
    service.classify_master_torrent.return_value = "complete"
    service._add_to_slave.side_effect = lambda row, _: service.mark_slave_added(row)
    service.classify_slave_torrent = MagicMock(return_value="in_progress")
    assert service.process_completion(p, DATA).status == "slave_added"
    service._add_to_slave.assert_called_once()
    service._enqueue_hash_torrent.assert_called_once()


@pytest.mark.parametrize("new_id", [41085, 42000])
def test_first_inventory_never_compares_to_future_archive(lab, monkeypatch, tmp_path, new_id):
    from app.core.config import settings
    from app.db.models import TorrentFile
    from app.services import qb_inventory
    from app.services.file_tracker import FileTrackerService

    root = tmp_path.resolve()
    monkeypatch.setattr(settings, "anilibria_media_root", str(root))
    lab.old.torrent_type = "WEBRip 1080p AVC"
    lab.old.api_present = False
    lab.old.superseded = new_id == 41085
    ep = "Show/1.mkv"
    path = str(root / ep)
    new = archive(NEW, new_id, torrent_type=lab.old.torrent_type)
    first, second = [
        TorrentFile(release_id=RID, torrent_id=tid, info_hash=key, relative_path=ep,
                    full_path=path, selected=True, ui_status=status)
        for tid, key, status in [(41085, OLD, "new"), (new_id, NEW, "ok")]
    ]
    lab.db.add_all([new, first, second])
    lab.db.commit()
    data = qb_inventory.InventoryResult(files=[
        qb_inventory.InventoryFile(OLD, 41085, RID, ep, 1, 0, True, path, str(root), 1)
    ], valid_hashes={OLD})
    prior = FileTrackerService(lab.db)._prior_version_archive
    assert prior(torrent_id=41085, current_hash=OLD, release_id=RID, current_paths={ep}) is None
    assert prior(torrent_id=new_id, current_hash=NEW, release_id=RID, current_paths={ep}) == lab.old
    qb_inventory.upsert_torrent_files_inventory(lab.db, data)
    assert (first.ui_status, second.ui_status) == ("new", "ok")



def test_archive_passkey_db_env_and_profile(lab, monkeypatch, tmp_path, caplog):
    from app.core.config import settings
    from app.db.models import Release, Setting
    from app.jobs.pipeline_reconcile import load_torrent_bytes_with_fallback
    from app.services import anilibria_auth
    from app.services.file_tracker import FileTrackerService
    from app.services.torrent_policy import MissingPasskey

    monkeypatch.setattr(settings, "anilibria_passkey", "only-from-env")
    lab.db.add(Release(release_id=RID, source="backoffice", is_hidden=True))
    lab.old.info_hash = NEW
    lab.old.backoffice_trackers = True
    lab.old.file_path = str(tmp_path / "release.torrent")
    (tmp_path / "release.torrent").write_bytes(DATA)
    pipe = TorrentPipeline(release_id=RID, torrent_id=41085, info_hash=NEW, status="master_added")
    lab.db.add(pipe)
    lab.db.commit()
    service = TorrentPipelineService(lab.db, actor="poll")
    tracker = FileTrackerService(lab.db)
    profile = SimpleNamespace(bearer_token="demo", get_my_passkey=AsyncMock(return_value="profile-key"))
    monkeypatch.setattr(anilibria_auth, "build_anilibria_client", lambda db: profile)

    def verify(expected):
        assert asyncio.run(anilibria_auth.ensure_passkey_stored(lab.db)) == expected
        for data in (service.load_torrent_bytes_from_archive(pipe),
                     tracker._load_torrent_bytes(lab.old, torrent_id=41085, info_hash=NEW)):
            assert torrent_info_hash(data) == NEW
            assert b"pk=" + expected.encode() in data

    verify("only-from-env")
    assert lab.db.get(Setting, "anilibria_passkey") is None
    lab.db.add(Setting(key="anilibria_passkey", value="db-key"))
    lab.db.commit()
    verify("db-key")
    profile.get_my_passkey.assert_not_awaited()
    lab.db.delete(lab.db.get(Setting, "anilibria_passkey"))
    lab.db.commit()
    monkeypatch.setattr(settings, "anilibria_passkey", "")
    profile.bearer_token = ""
    with pytest.raises(MissingPasskey):
        asyncio.run(load_torrent_bytes_with_fallback(lab.db, service, pipe))
    assert pipe.status == "master_added"
    assert (tmp_path / "release.torrent").read_bytes() == DATA
    profile.bearer_token = "demo"
    assert b"pk=profile-key" in asyncio.run(load_torrent_bytes_with_fallback(lab.db, service, pipe))
    verify("profile-key")
    profile.get_my_passkey.assert_awaited_once()
    assert not any(key in caplog.text for key in ("profile-key", "db-key", "only-from-env"))


@pytest.mark.parametrize("progress,partial,expected", [(1.0, False, False), (.75, False, True), (1.0, True, True)])
def test_hash_exception_recovers_only_temporary_overlay(lab, monkeypatch, tmp_path, progress, partial, expected):
    from app.core.config import settings
    from app.db.models import TorrentFile
    from app.services import qb_inventory
    from app.services.file_tracker import FileTrackerService, TrackTorrentResult

    monkeypatch.setattr(settings, "anilibria_media_root", str(tmp_path.resolve()))
    row = TorrentFile(release_id=RID, torrent_id=41085, info_hash=OLD, relative_path="a.mkv",
                      full_path=str(tmp_path / "a.mkv"), selected=True, ui_status="new")
    if partial:
        (tmp_path / "a.mkv.!qB").write_bytes(b"partial")
    lab.db.add(row)
    lab.db.commit()
    tracker = FileTrackerService(lab.db, job_id=1)
    monkeypatch.setattr(tracker, "_sync_composition", lambda **kw: SimpleNamespace(
        result=TrackTorrentResult(), save_path=str(tmp_path), content_path=None))
    monkeypatch.setattr(tracker, "_hash_selected_files", MagicMock(side_effect=RuntimeError("test error")))
    monkeypatch.setattr(qb_inventory, "fetch_master_file_progress", lambda *_: {0: progress})
    with pytest.raises(RuntimeError, match="test error"):
        tracker.track_torrent(info_hash=OLD, torrent_id=41085, release_id=RID, torrent_bytes=DATA)
    lab.db.rollback()
    assert (row.is_checking, row.checking_job_id, row.ui_status) == (expected, 1 if expected else None, "new")
    if expected:
        lab.db.get(Job, 1).status = "failed"
        lab.db.commit()
        assert qb_inventory.recover_hash_checks(lab.db) == 0
        if partial:
            (tmp_path / "a.mkv.!qB").rename(tmp_path / "a.mkv")
        monkeypatch.setattr(qb_inventory, "fetch_master_file_progress", lambda *_: {0: 1.0})
        assert qb_inventory.recover_hash_checks(lab.db) == 1
        assert not row.is_checking and row.checking_job_id is None and row.ui_status == "new"


def test_reclaim_crashed_hash_waits_for_master_and_other_hash_job(lab, monkeypatch):
    from app.db.models import TorrentFile
    from app.services import qb_inventory

    row, historical = [TorrentFile(release_id=RID, torrent_id=41085, info_hash=OLD, relative_path=name,
                        selected=True, ui_status="changed", is_checking=True, checking_job_id=owner)
                       for name, owner in [("a.mkv", 1), ("b.mkv", None)]]
    lab.db.add_all([row, historical])
    lab.db.commit()
    monkeypatch.setattr(qb_inventory, "fetch_master_file_progress", lambda *_: None)
    assert qb_inventory.recover_hash_checks(lab.db) == 0
    lab.db.get(Job, 1).status = "cancelled"
    lab.db.commit()
    assert qb_inventory.recover_hash_checks(lab.db) == 0
    assert row.is_checking and row.checking_job_id == 1
    other = Job(type="hash_torrent", status="running", params_json={"info_hash": OLD.upper()})
    lab.db.add(other)
    lab.db.commit()
    monkeypatch.setattr(qb_inventory, "fetch_master_file_progress", lambda *_: {0: 1.0})
    assert qb_inventory.recover_hash_checks(lab.db) == 0
    other.status = "failed"
    lab.db.commit()
    assert qb_inventory.recover_hash_checks(lab.db) == 1
    assert not row.is_checking and row.ui_status == "changed"
    assert historical.is_checking
    assert qb_inventory.recover_hash_checks(lab.db) == 0


def _withdraw(lab, status="done"):
    pipe = TorrentPipeline(release_id=RID, torrent_id=41085, info_hash=OLD, status=status, tg_status="sent")
    lab.db.add_all([pipe, SeenTorrent(release_id=RID, torrent_id=41085, info_hash=OLD)])
    lab.db.commit()
    lab.sync(prefetched_torrents=[])
    lab.events.clear()
    return pipe


def _restore(lab):
    return lab.sync(prefetched_torrents=[{"id": 41085, "hash": OLD}])


def test_return_resumes_only_confirmed_master_and_never_replays_done(lab):
    from app.services.releases_view import build_archive_page_rows

    lab.clients["slave"].states[OLD] = "pausedDL"
    pipe = _withdraw(lab)
    proof = lab.old.qb_retirement
    assert proof["phase"] == "retired" and proof["reason"] == "api_absent"
    master, slave = proof["clients"]
    assert master["prior_state"] == "stalledUP" and master["confirmed_at"] and master["client_id"]
    assert slave["prior_state"] == "pausedDL" and not slave["confirmed_at"]
    _restore(lab)
    _restore(lab)
    assert lab.events == [("start", "master", [OLD])]
    assert pipe.status == "done" and pipe.tg_status == "sent"
    assert lab.clients["slave"].states[OLD] == "pausedDL"
    assert "Требуется решение" in build_archive_page_rows(lab.db, [lab.old])[0].return_notice
    lab.api.download_torrent_file.assert_not_awaited()


@pytest.mark.parametrize("reason", ["legacy", "changed_client", "removed", "decision", "other_state"])
def test_return_without_unambiguous_evidence_never_starts_master(lab, reason):
    pipe = _withdraw(lab, "slave_added")
    if reason == "legacy":
        lab.old.qb_retirement = None
    elif reason == "changed_client":
        lab.db.scalar(select(QbClient).where(QbClient.role == "master")).id = 777
    elif reason == "removed":
        del lab.clients["master"].states[OLD]
    elif reason == "other_state":
        lab.clients["master"].states[OLD] = "pausedDL"
    else:
        TorrentPipelineService(lab.db).mark_cancelled(pipe, "Остановлено вручную")
    lab.db.commit()
    _restore(lab)
    _restore(lab)
    assert not lab.events and pipe.status == "cancelled"
    assert lab.old.qb_retirement["phase"] == "manual"


def test_return_slave_waits_for_master_then_resumes_once(lab):
    lab.clients["master"].states[OLD] = "downloading"
    pipe = _withdraw(lab, "slave_added")
    _restore(lab)
    _restore(lab)
    assert pipe.status == "cancelled"
    assert lab.events == [("start", "master", [OLD])]
    assert lab.old.qb_retirement["phase"] == "returning"
    lab.clients["master"].states[OLD] = "stalledUP"
    _restore(lab)
    _restore(lab)
    assert lab.events == [("start", "master", [OLD]), ("start", "slave", [OLD])]
    assert pipe.status == "slave_added" and pipe.tg_status == "sent"
    assert [e.event_type for e in pipe.events].count("publication_return") == 1


def test_return_before_first_slave_add_resumes_polling_only(lab):
    del lab.clients["slave"].states[OLD]
    pipe = _withdraw(lab, "master_added")
    _restore(lab)
    assert pipe.status == "master_added" and pipe.slave_added_at is None
    assert lab.events == [("start", "master", [OLD])]


def test_return_lost_response_does_not_repeat_start(lab):
    pipe = _withdraw(lab)
    master = lab.clients["master"]
    start = master.torrents_start

    def lost(**kwargs):
        start(**kwargs)
        raise TimeoutError

    master.torrents_start = lost
    _restore(lab)
    assert lab.old.qb_retirement["phase"] == "returning"
    _restore(lab)
    assert lab.events == [("start", "master", [OLD]), ("start", "slave", [OLD])]
    assert pipe.status == "done" and lab.old.qb_retirement["phase"] == "resumed"


def test_return_waits_for_qb_to_report_started_without_repeating_command(lab, monkeypatch):
    _withdraw(lab)
    master = lab.clients["master"]
    call = master.torrents_info
    lag = [True]

    def delayed(**kwargs):
        if lab.events and lag:
            lag.pop()
            return [{"hash": OLD, "state": "stoppedUP"}]
        return call(**kwargs)

    monkeypatch.setattr(master, "torrents_info", delayed)
    _restore(lab)
    assert lab.events == [("start", "master", [OLD]), ("start", "slave", [OLD])]
    assert lab.old.qb_retirement["phase"] == "resumed"


def test_return_never_starts_over_another_published_version(lab):
    from app.db.models import TorrentFile

    _withdraw(lab)
    lab.db.add_all([archive(NEW, 41188), SeenTorrent(release_id=RID, torrent_id=41188, info_hash=NEW)])
    for key, tid in [(OLD, 41085), (NEW, 41188)]:
        lab.db.add(TorrentFile(release_id=RID, info_hash=key, torrent_id=tid,
                               relative_path="ep.mkv", full_path="/test/ep.mkv"))
    lab.db.commit()
    lab.sync(prefetched_torrents=[{"id": 41085, "hash": OLD}, NEW_ITEM])
    assert not lab.events and lab.old.qb_retirement["phase"] == "manual"


@pytest.mark.parametrize("answer", ["timeout", "replacement", "unconfirmed"])
def test_reconcile_requires_one_complete_list_before_failed_recovery(lab, monkeypatch, answer):
    from app.jobs import pipeline_reconcile
    from app.services import delivery_source

    rows = [TorrentPipeline(release_id=RID, torrent_id=tid, info_hash=key, status=status,
                            error="Master недоступен: Connection refused")
            for tid, key, status in [(41085, OLD, "failed"), (41086, HEVC, "master_complete")]]
    lab.db.add_all(rows)
    lab.db.commit()
    monkeypatch.setattr(pipeline_reconcile, "build_anilibria_client", lambda db: lab.api)
    monkeypatch.setattr(TorrentPipelineService, "classify_master_torrent", lambda *_: "complete")
    add = MagicMock()
    schedule = MagicMock()
    monkeypatch.setattr(TorrentPipelineService, "_add_to_slave", add)
    monkeypatch.setattr(delivery_source, "_schedule_replacement", schedule)
    lab.api.get_torrents_for_release.return_value = [{"id": 41085, "hash": NEW}]
    if answer == "timeout":
        lab.api.get_torrents_for_release.side_effect = TimeoutError
    elif answer == "unconfirmed":
        lab.api.source_check_errors = {RID: "offline"}
    asyncio.run(pipeline_reconcile.run_pipeline_reconcile(lab.db, 1, {}))
    add.assert_not_called()
    if answer == "replacement":
        assert [p.status for p in rows] == ["cancelled", "cancelled"]
        lab.api.get_torrents_for_release.assert_awaited_once()
        schedule.assert_called_once_with(lab.db, RID)
    else:
        assert [p.status for p in rows] == ["failed", "master_complete"]
        schedule.assert_not_called()


@pytest.mark.parametrize("changed", ["server", "added_on"])
def test_return_rejects_reconfigured_client_or_readded_torrent(lab, changed):
    master = lab.clients["master"]
    call = master.torrents_info
    stamp = 100

    def info(**kwargs):
        return [dict(row, added_on=stamp) for row in call(**kwargs)]

    master.torrents_info = info
    _withdraw(lab)
    if changed == "server":
        lab.db.scalar(select(QbClient).where(QbClient.role == "master")).port += 1
        lab.db.commit()
    else:
        stamp += 1
    _restore(lab)
    assert not lab.events and lab.old.qb_retirement["phase"] == "manual"


def test_return_does_not_replace_manual_slave_add_during_absence(lab):
    del lab.clients["slave"].states[OLD]
    pipe = _withdraw(lab, "master_added")
    lab.clients["slave"].states[OLD] = "stoppedDL"
    _restore(lab)
    assert pipe.status == "cancelled" and lab.old.qb_retirement["phase"] == "manual"
    assert lab.events == [("start", "master", [OLD])]
