"""DB-регрессии: SLA без API sync и первый AVC после полного hash-прохода."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.models import (
    Job,
    PipelineEvent,
    TelegramBotAccess,
    TelegramOutbox,
    TorrentArchive,
    TorrentFile,
    TorrentPipeline,
)
from app.jobs import hash_torrent
from app.services.file_tracker import TrackTorrentResult
from app.services import hevc_bot, hevc_notifications as notifications, telegram_outbox
from app.services.hevc_bot import HevcReleaseStatus
from app.services.hevc_pairing import sync_hevc_pair_events_for_release


@compiles(JSONB, "sqlite")
def _jsonb(_type, _compiler, **_kwargs):
    return "JSON"


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(
        notifications,
        "query_release_detail",
        lambda db, rid, **kwargs: HevcReleaseStatus(
            release_id=rid,
            alias=f"show-{rid}",
            title="Новое аниме",
            original_title=None,
            executors=[],
            items=[],
        ),
    )
    with Session(engine) as session:
        for bot, subject, tid, status in [
            ("hevc", "chat", -1001, "approved"),
            ("hevc", "chat", -1002, "pending"),
            ("hevc", "chat", -1003, "rejected"),
            ("hevc", "user", 42, "approved"),
            ("primary", "chat", -1004, "approved"),
        ]:
            session.add(
                TelegramBotAccess(
                    bot_key=bot,
                    subject_type=subject,
                    telegram_id=tid,
                    status=status,
                )
            )
        session.commit()
        yield session
    engine.dispose()


def archive(db, *, tid=10, rid=1, codec="AVC", episodes="1-2", created=None, **kwargs):
    row = TorrentArchive(
        info_hash=f"{tid:040x}",
        torrent_id=tid,
        release_id=rid,
        file_path=f"/test/{tid}.torrent",
        release_alias=f"show-{rid}",
        torrent_type=f"WEBRip 1080p {codec}",
        torrent_description=episodes,
        quality_json={
            "type": {"value": "WEBRip"},
            "quality": {"value": "1080p"},
            "codec": {"label": codec},
        },
        created_at=created or datetime(2026, 10, 8),
        api_created_at=created or datetime(2026, 10, 8),
        **kwargs,
    )
    db.add(row)
    db.commit()
    return row


def file(db, row, name="01.mkv", **kwargs):
    defaults = {"selected": True, "media_present": True, "is_checking": False, "ui_status": "new"}
    defaults.update(kwargs)
    item = TorrentFile(
        info_hash=row.info_hash,
        torrent_id=row.torrent_id,
        release_id=row.release_id,
        relative_path=name,
        full_path=f"/anilibria/{name}",
        **defaults,
    )
    db.add(item)
    db.commit()
    return item


def announce(db, row, count=1):
    return notifications.enqueue_new_release_notification(
        db,
        release_id=row.release_id,
        info_hash=row.info_hash,
        hashed_files=count,
    )


NOW = datetime(2026, 12, 24, 4, 46)


@pytest.fixture
def overdue_avc(db, monkeypatch):
    """Новый 1-12 сразу наследует 165 ч просрочки от архивного 1-11."""
    monkeypatch.setattr(notifications, "query_release_detail", hevc_bot.query_release_detail)
    monkeypatch.setattr(notifications, "utcnow", lambda: NOW)
    monkeypatch.setattr(hevc_bot, "utcnow", lambda: NOW)
    base = archive(db, tid=41000, created=NOW - timedelta(days=12), episodes="1-10", api_present=False)
    archive(db, tid=41001, created=NOW - timedelta(days=11), codec="HEVC", episodes="1-10")
    old = archive(db, tid=41100, created=NOW - timedelta(hours=189), episodes="1-11", api_present=False)
    current = archive(db, tid=41275, created=NOW, episodes="1-12")
    file(db, base, "10.mkv")
    file(db, old, "10.mkv", ui_status="changed")
    file(db, old, "11.mkv")
    db.add(TorrentPipeline(release_id=1, torrent_id=41275, info_hash=current.info_hash, status="master_added"))
    db.commit()
    return current


def _queued_overdue(db):
    assert sync_hevc_pair_events_for_release(db, 1, now=NOW) == 1
    assert sync_hevc_pair_events_for_release(db, 1, now=NOW) == 0
    row = db.scalars(select(TelegramOutbox)).one()
    assert "AVC #41275" in row.payload_json["text"]
    assert "просрочка 165 ч" in row.payload_json["text"]
    return row


def _hash_job(db, avc, status):
    db.add(Job(type="hash_torrent", status=status, params_json={
        "info_hash": avc.info_hash, "torrent_id": avc.torrent_id, "release_id": avc.release_id,
    }))
    db.commit()


def test_overdue_before_composition_waits_for_verified_files(db, overdue_avc):
    row = _queued_overdue(db)
    assert "Изменений файлов после HEVC нет" not in row.payload_json["text"]
    assert telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=NOW) is None
    assert row.attempts == 0 and row.status == "pending"
    file(db, overdue_avc, "10.mkv", ui_status="ok")
    file(db, overdue_avc, "11.mkv", ui_status="ok")
    file(db, overdue_avc, "12 & final.mkv")
    for minute, status in enumerate([None, "running", "partial"], start=1):
        if status:
            _hash_job(db, overdue_avc, status)
        assert telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=NOW + timedelta(minutes=minute)) is None
    _hash_job(db, overdue_avc, "success")
    claim = telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=NOW + timedelta(minutes=4))
    assert claim.attempts == 1
    text = claim.payload["text"]
    assert "✏️ 10.mkv — changed" in text
    assert "➕ 11.mkv — new" in text and "➕ 12 &amp; final.mkv — new" in text
    assert "просрочка 165 ч" in text and "24.12.2026 07:46 MSK" in text
    assert row.payload_json["text"] == text


@pytest.mark.parametrize("read_error", [False, True])
def test_overdue_timeout_does_not_block_other_notifications(db, overdue_avc, monkeypatch, read_error):
    row = _queued_overdue(db)
    if read_error:
        monkeypatch.setattr(notifications, "query_release_detail", MagicMock(side_effect=RuntimeError("read")))
    db.add(TelegramOutbox(bot_key="hevc", chat_id="-1001", payload_json={"text": "next"}, created_at=NOW))
    db.commit()
    assert telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=NOW).payload["text"] == "next"
    claim = telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=NOW + timedelta(minutes=15))
    assert claim.id == row.id and claim.attempts == 1
    assert "/status 1" in claim.payload["text"]
    assert "Изменений файлов после HEVC нет" not in claim.payload["text"]


def test_overdue_does_not_pick_up_successor_files(db, overdue_avc):
    row = _queued_overdue(db)
    overdue_avc.api_present = False
    successor = archive(db, tid=41280, created=NOW, episodes="1-13")
    file(db, successor, "13.mkv")
    _hash_job(db, successor, "success")
    claim = telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=NOW + timedelta(minutes=15))
    assert claim.id == row.id and "AVC #41275" in claim.payload["text"]
    assert "13.mkv" not in claim.payload["text"] and "41280" not in claim.payload["text"]
    assert "Изменений файлов после HEVC нет" not in claim.payload["text"]


def test_slow_avc_edits_original_message_across_restart_and_lost_reply(db, overdue_avc, monkeypatch):
    row = _queued_overdue(db)
    clock = NOW + timedelta(minutes=15)
    monkeypatch.setattr(telegram_outbox, "utcnow", lambda: clock)
    monkeypatch.setattr(telegram_outbox, "resolve_telegram_bot_settings", lambda *a: SimpleNamespace(
        enabled=True, token="test", api_base_url="https://example.invalid",
    ))
    requests = []

    async def post(client, url, json):
        requests.append((url.rsplit("/", 1)[1], json))
        if len(requests) == 1:
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 513}})
        if len(requests) == 2:
            raise httpx.ReadTimeout("Lost reply")
        return httpx.Response(400, json={
            "ok": False, "error_code": 400, "description": "Bad Request: message is not modified",
        })

    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    def drain():
        with Session(db.get_bind(), autoflush=False) as fresh:
            return asyncio.run(telegram_outbox.drain_outbox(fresh, bot_key="hevc"))

    assert drain()["sent"] == 1
    db.refresh(row)
    assert row.telegram_message_id == 513 and row.status == "sent"
    assert "/status 1" in requests[0][1]["text"]
    file(db, overdue_avc, "10.mkv", ui_status="ok")
    file(db, overdue_avc, "11.mkv", ui_status="ok")
    file(db, overdue_avc, "12 & final.mkv")
    _hash_job(db, overdue_avc, "partial")
    clock += timedelta(hours=2)
    assert drain()["sent"] == 0 and len(requests) == 1
    _hash_job(db, overdue_avc, "success")
    clock += timedelta(seconds=30)
    assert drain()["failed"] == 1
    clock += timedelta(minutes=2)
    assert drain()["sent"] == 1
    assert drain()["sent"] == 0
    assert [method for method, _ in requests] == ["sendMessage", "editMessageText", "editMessageText"]
    original, edited, repeated = [body for _, body in requests]
    assert edited == repeated and edited["message_id"] == 513
    assert edited["chat_id"] == original["chat_id"] == "-1001"
    assert edited["reply_markup"] == original["reply_markup"]
    assert edited["parse_mode"] == "HTML" and edited["link_preview_options"]["is_disabled"]
    assert "просрочка 165 ч" in edited["text"] and "/status 1" not in edited["text"]
    assert "10.mkv — changed" in edited["text"] and "12 &amp; final.mkv — new" in edited["text"]
    edit = db.scalars(select(TelegramOutbox).where(TelegramOutbox.id != row.id)).one()
    assert (edit.status, edit.attempts, edit.telegram_message_id) == ("sent", 2, 513)
    assert row.payload_json["text"] == original["text"]


def test_slow_avc_no_changes_edits_each_chat_once(db, overdue_avc):
    chat = db.scalar(select(TelegramBotAccess).where(TelegramBotAccess.telegram_id == -1002))
    chat.status = "approved"
    prior = db.scalar(select(TorrentFile).where(
        TorrentFile.torrent_id == 41100, TorrentFile.relative_path == "10.mkv",
    ))
    prior.ui_status = "ok"
    db.commit()
    assert sync_hevc_pair_events_for_release(db, 1, now=NOW) == 1
    now = NOW + timedelta(minutes=15)
    receipts = {"-1001": 44, "-1002": 78}
    for _ in receipts:
        claim = telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=now)
        assert claim.payload["kind"] == "hevc_overdue"
        assert telegram_outbox.finalize_outbox(
            db, claim.id, claim.token, status="sent", message_id=receipts[claim.chat_id], now=now,
        )
    file(db, overdue_avc, "10.mkv", ui_status="ok")
    _hash_job(db, overdue_avc, "success")
    now += timedelta(minutes=1)
    edits = {}
    for _ in receipts:
        claim = telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=now)
        assert claim.payload["kind"] == "hevc_overdue_edit"
        assert "Изменений файлов после HEVC нет." in claim.payload["text"]
        edits[claim.chat_id] = claim.payload["edit_message_id"]
        assert telegram_outbox.finalize_outbox(
            db, claim.id, claim.token, status="sent", message_id=edits[claim.chat_id], now=now,
        )
    assert edits == receipts
    assert telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=now + timedelta(days=1)) is None


@pytest.mark.parametrize("reason", ["avc", "hevc", "acl"])
def test_timeout_edit_cancelled_if_pair_or_access_changes(db, overdue_avc, reason):
    from app.services.telegram_access import cancel_pending_hevc_outbox

    original = _queued_overdue(db)
    now = NOW + timedelta(minutes=15)
    claim = telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=now)
    assert telegram_outbox.finalize_outbox(db, claim.id, claim.token, status="sent", message_id=44, now=now)
    assert not telegram_outbox.finalize_outbox(db, claim.id, claim.token, status="sent", message_id=99, now=now)
    if reason == "avc":
        overdue_avc.api_present = False
        archive(db, tid=41276, created=NOW, episodes="1-13")
    elif reason == "hevc":
        archive(db, tid=41276, created=NOW, episodes="1-11", codec="HEVC")
    else:
        assert cancel_pending_hevc_outbox(db, -1001) == 1
    db.commit()
    assert telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=now + timedelta(minutes=1)) is None
    edit = db.scalars(select(TelegramOutbox).where(TelegramOutbox.id != original.id)).one()
    assert (original.status, original.telegram_message_id) == ("sent", 44)
    assert edit.status == "cancelled" and edit.attempts == 0
    assert edit.last_error_kind == ("acl_rejected" if reason == "acl" else "hevc_pair_changed")


@pytest.mark.parametrize("with_archive", [True, False])
def test_missing_baseline_does_not_report_all_new_or_no_changes(db, overdue_avc, with_archive):
    base = db.scalar(select(TorrentArchive).where(TorrentArchive.torrent_id == 41000))
    db.delete(db.scalar(select(TorrentFile).where(TorrentFile.info_hash == base.info_hash)))
    if not with_archive:
        db.delete(base)
    file(db, overdue_avc, "10.mkv", ui_status="ok")
    _hash_job(db, overdue_avc, "success")
    message = _queued_overdue(db)
    assert "Недостаточно данных" in message.payload_json["text"]
    assert "10.mkv" not in message.payload_json["text"]
    assert "Изменений файлов после HEVC нет" not in message.payload_json["text"]
    assert "pending_file_check" not in message.payload_json


def test_ready_overdue_uses_only_event_avc_and_survives_job_cleanup(db, overdue_avc):
    file(db, overdue_avc, "10.mkv", ui_status="ok")
    file(db, overdue_avc, "11.mkv", ui_status="ok")
    file(db, overdue_avc, "12.mkv")
    other = archive(db, tid=41276, created=NOW, episodes="13-14")
    file(db, other, "13.mkv", is_checking=True)
    pipeline = db.scalar(select(TorrentPipeline))
    db.add(PipelineEvent(pipeline_id=pipeline.id, event_type="hash_done"))
    db.commit()
    message = _queued_overdue(db)
    assert "pending_file_check" not in message.payload_json
    assert "✏️ 10.mkv — changed" in message.payload_json["text"]
    assert "41276" not in message.payload_json["text"]
    assert len(hevc_bot.query_release_detail(db, 1).items) == 2


def test_sla_passage_enqueues_once_without_api_changes(db):
    before = datetime(2026, 10, 8, 12)
    avc = archive(db, created=before - timedelta(hours=23))
    archive(db, tid=11, codec="HEVC", episodes="1", created=before)
    pipeline = TorrentPipeline(
        release_id=1,
        torrent_id=avc.torrent_id,
        info_hash=avc.info_hash,
        status="done",
    )
    db.add(pipeline)
    db.commit()
    sync_hevc_pair_events_for_release(db, 1, now=before)
    assert notifications.sync_overdue_notifications(db, now=before) == 0
    assert db.scalars(select(TelegramOutbox)).all() == []
    after = before + timedelta(hours=2)  # Меняются только часы, не API/архив.
    assert notifications.sync_overdue_notifications(db, now=after) == 1
    assert notifications.sync_overdue_notifications(db, now=after) == 0
    rows = db.scalars(select(TelegramOutbox)).all()
    assert len(rows) == 1
    assert rows[0].chat_id == "-1001"
    assert rows[0].bot_key == "hevc"
    assert rows[0].payload_json["kind"] == "hevc_overdue"
    assert rows[0].status == "pending"
    assert (
        len(
            db.scalars(
                select(PipelineEvent).where(PipelineEvent.to_status == "overdue")
            ).all()
        )
        == 1
    )


def test_periodic_scan_keeps_old_missing_and_ignore_semantics(db):
    old = datetime(2026, 9, 1)
    archive(db, created=old)
    avc = archive(db, tid=20, rid=2, created=old, ignore_hevc=True)
    archive(db, tid=21, rid=2, codec="HEVC", episodes="1", created=old)
    db.add(
        TorrentPipeline(
            release_id=2, torrent_id=20, info_hash=avc.info_hash, status="done"
        )
    )
    db.commit()
    assert (
        notifications.sync_overdue_notifications(db, now=old + timedelta(days=2)) == 0
    )
    assert db.scalars(select(TelegramOutbox)).all() == []


def test_periodic_failure_does_not_block_other_releases(db, monkeypatch):
    old = datetime(2026, 10, 1)
    for rid in (1, 2):
        archive(db, rid=rid, tid=rid * 10, created=old)
        archive(db, rid=rid, tid=rid * 10 + 1, codec="HEVC", episodes="1", created=old)
    checked = []

    def sync(_db, rid, **kwargs):
        checked.append(rid)
        if rid == 1:
            raise RuntimeError("temporary failure")
        return 1

    monkeypatch.setattr(notifications, "sync_hevc_pair_events_for_release", sync)
    assert (
        notifications.sync_overdue_notifications(db, now=old + timedelta(days=2)) == 1
    )
    assert checked == [1, 2]


def test_first_avc_announced_once_only_to_approved_hevc_groups(db):
    first = archive(db)
    file(db, first)
    assert announce(db, first) == 1
    rid, ih = first.release_id, first.info_hash
    db.close()
    assert (
        notifications.enqueue_new_release_notification(
            db, release_id=rid, info_hash=ih, hashed_files=1
        )
        == 0
    )
    rows = db.scalars(select(TelegramOutbox)).all()
    assert len(rows) == 1
    message = rows[0]
    assert message.bot_key == "hevc"
    assert message.chat_id == "-1001"
    assert message.pipeline_id is None
    assert message.payload_json["kind"] == "hevc_new_release"
    assert "Обнаружен новый релиз" in message.payload_json["text"]
    assert "хеширование файлов завершено" in message.payload_json["text"]
    assert (
        message.payload_json["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        == "status:1"
    )


@pytest.mark.parametrize("codec", ["HEVC", "AV1"])
def test_first_non_avc_is_not_announced(db, codec):
    row = archive(db, codec=codec)
    file(db, row)
    assert announce(db, row) == 0


@pytest.mark.parametrize("prior_codec", ["HEVC", "AVC"])
def test_existing_release_not_new_even_when_previous_torrent_removed(db, prior_codec):
    archive(db, codec=prior_codec, api_present=False, superseded=True)
    row = archive(db, tid=11)
    file(db, row)
    assert announce(db, row) == 0


@pytest.mark.parametrize(
    "state", ["no_files", "unselected", "checking", "missing", "partial"]
)
def test_no_announcement_until_all_selected_files_hashed(db, state):
    row = archive(db)
    if state != "no_files":
        file(
            db,
            row,
            selected=state != "unselected",
            is_checking=state == "checking",
            media_present=state != "missing",
        )
    if state == "partial":
        file(db, row, "02.mkv")
    assert announce(db, row) == 0
    assert db.scalars(select(TelegramOutbox)).all() == []


@pytest.mark.parametrize("cached", [False, True])
def test_hash_job_announces_after_tracking_and_supports_cached_hashes(
    db, monkeypatch, cached
):
    row = archive(db)
    monkeypatch.setattr(hash_torrent, "is_stop_requested", lambda *args: False)
    monkeypatch.setattr(hash_torrent, "_pipeline_for_hash", lambda *args: None)

    def track(**kwargs):
        assert db.scalars(select(TelegramOutbox)).all() == []
        file(db, row)
        return TrackTorrentResult(
            files_upserted=1, hashed=int(not cached), gated=int(cached)
        )

    tracker = MagicMock()
    tracker.track_torrent.side_effect = track
    monkeypatch.setattr(
        hash_torrent, "FileTrackerService", lambda *args, **kwargs: tracker
    )
    asyncio.run(
        hash_torrent.run_hash_torrent(
            db,
            1,
            {
                "release_id": row.release_id,
                "torrent_id": row.torrent_id,
                "info_hash": row.info_hash,
            },
        )
    )
    assert len(db.scalars(select(TelegramOutbox)).all()) == 1


@pytest.mark.parametrize(
    "result",
    [
        TrackTorrentResult(skipped_reason="торрент не api_present (архивный)"),
        TrackTorrentResult(files_upserted=1, errors=1, hashed=1),
        TrackTorrentResult(files_upserted=1),
    ],
)
def test_hash_job_does_not_announce_skip_errors_or_empty_hash_pass(
    db, monkeypatch, result
):
    row = archive(db)
    file(db, row)
    monkeypatch.setattr(hash_torrent, "is_stop_requested", lambda *args: False)
    monkeypatch.setattr(hash_torrent, "_pipeline_for_hash", lambda *args: None)
    tracker = MagicMock()
    tracker.track_torrent.return_value = result
    monkeypatch.setattr(
        hash_torrent, "FileTrackerService", lambda *args, **kwargs: tracker
    )
    asyncio.run(
        hash_torrent.run_hash_torrent(
            db,
            1,
            {
                "release_id": row.release_id,
                "torrent_id": row.torrent_id,
                "info_hash": row.info_hash,
            },
        )
    )
    assert db.scalars(select(TelegramOutbox)).all() == []


@pytest.mark.parametrize("offset, expected", [(-1, 0), (0, 1), (1, 1)])
def test_missing_sla_only_for_releases_added_since_october_first(db, offset, expected):
    created = notifications.MISSING_RELEASE_ADDED_SINCE + timedelta(seconds=offset)
    archive(db, created=created)
    assert (
        notifications.sync_overdue_notifications(
            db, now=created + timedelta(hours=23, minutes=59)
        )
        == 0
    )
    assert (
        notifications.sync_overdue_notifications(db, now=created + timedelta(hours=24))
        == expected
    )
    assert (
        notifications.sync_overdue_notifications(db, now=created + timedelta(days=3))
        == 0
    )
    rows = db.scalars(select(TelegramOutbox)).all()
    assert len(rows) == expected
    if expected:
        assert rows[0].payload_json["kind"] == "hevc_missing_sla"
        assert rows[0].chat_id == "-1001"
        assert rows[0].bot_key == "hevc"
        assert "HEVC не появился за 24 часа" in rows[0].payload_json["text"]
    # Новое уведомление не изменяет состояние pairing на overdue.
    assert db.scalars(select(PipelineEvent)).all() == []


def test_missing_new_avc_on_old_release_does_not_send(db):
    archive(db, created=datetime(2026, 9, 1), api_present=False, superseded=True)
    archive(db, tid=11, created=datetime(2026, 10, 2))
    assert notifications.sync_overdue_notifications(db, now=datetime(2026, 10, 4)) == 0
    assert db.scalars(select(TelegramOutbox)).all() == []


def test_missing_ignored_new_release_does_not_send(db):
    archive(db, created=datetime(2026, 10, 2), ignore_hevc=True)
    assert notifications.sync_overdue_notifications(db, now=datetime(2026, 10, 4)) == 0
    assert db.scalars(select(TelegramOutbox)).all() == []


def test_missing_resolved_before_deadline_does_not_send(db):
    created = datetime(2026, 10, 2)
    archive(db, created=created)
    assert (
        notifications.sync_overdue_notifications(db, now=created + timedelta(hours=23))
        == 0
    )
    archive(db, tid=11, codec="HEVC", created=created + timedelta(hours=23))
    assert (
        notifications.sync_overdue_notifications(db, now=created + timedelta(hours=25))
        == 0
    )
    assert db.scalars(select(TelegramOutbox)).all() == []


@pytest.mark.parametrize("change", ["avc", "hevc", "transient", "unchanged"])
def test_edit_retry_rechecks_original_pair_after_hashes_ready(db, overdue_avc, monkeypatch, change):
    original = _queued_overdue(db)
    clock = NOW + timedelta(minutes=15)
    claim = telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=clock)
    assert telegram_outbox.finalize_outbox(db, claim.id, claim.token, status="sent", message_id=123, now=clock)
    file(db, overdue_avc, "10.mkv", ui_status="ok")
    file(db, overdue_avc, "12.mkv")
    _hash_job(db, overdue_avc, "success")
    clock += timedelta(minutes=1)
    edit = telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=clock)
    assert "pending_file_check" not in edit.payload
    assert edit.payload["edit_pair"]["avc_archive_id"] == overdue_avc.id
    assert telegram_outbox.finalize_outbox(
        db, edit.id, edit.token, status="pending", error_kind="temporary",
        now=clock, next_attempt_at=clock + timedelta(minutes=1),
    )
    if change == "avc":
        overdue_avc.api_present = False
    elif change == "hevc":
        archive(db, tid=41276, created=NOW, episodes="1-11", codec="HEVC")
    elif change == "transient":
        monkeypatch.setattr(notifications, "query_release_detail", MagicMock(side_effect=RuntimeError("busy")))
    db.commit()
    again = telegram_outbox.claim_next_outbox(db, bot_key="hevc", now=clock + timedelta(minutes=2))
    assert (original.status, original.telegram_message_id) == ("sent", 123)
    row = db.get(TelegramOutbox, edit.id)
    if change == "unchanged":
        assert again.payload == edit.payload and again.payload["edit_message_id"] == 123
    else:
        assert again is None and row.attempts == 1
        assert row.status == ("pending" if change == "transient" else "cancelled")


@pytest.mark.parametrize("resolution", ["missing", "paired", "removed", "local_time"])
def test_baseline_age_cannot_spend_new_missing_notification(db, monkeypatch, resolution):
    monkeypatch.setattr(notifications, "query_release_detail", hevc_bot.query_release_detail)
    monkeypatch.setattr(hevc_bot, "utcnow", lambda: NOW + timedelta(hours=24))
    baseline = archive(db, tid=10, episodes="1-2", created=NOW - timedelta(days=20),
                       notification_baseline=True)
    assert notifications.sync_overdue_notifications(db, now=NOW) == 0
    fresh = archive(db, tid=20, episodes="3-4", created=NOW)
    if resolution == "local_time":
        fresh.api_created_at = None
    else:
        fresh.created_at = NOW - timedelta(days=2)
    db.commit()
    assert notifications.sync_overdue_notifications(db, now=NOW + timedelta(hours=23, minutes=59)) == 0
    if resolution == "paired":
        archive(db, tid=21, episodes="3-4", created=NOW + timedelta(hours=23), codec="HEVC")
    elif resolution == "removed":
        fresh.api_present = False
        db.commit()
    expected = int(resolution in {"missing", "local_time"})
    assert notifications.sync_overdue_notifications(db, now=NOW + timedelta(hours=24)) == expected
    assert notifications.sync_overdue_notifications(db, now=NOW + timedelta(hours=30)) == 0
    assert baseline.notification_baseline and baseline.api_present
    rows = db.scalars(select(TelegramOutbox)).all()
    assert len(rows) == expected
    if expected:
        assert rows[0].payload_json["kind"] == "hevc_missing_sla"
