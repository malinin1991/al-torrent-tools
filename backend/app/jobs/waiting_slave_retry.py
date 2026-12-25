"""Досылка pipeline в статусе waiting_slave, когда slave снова доступен."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.db.models import JobLog
from app.providers.anilibria.sources import SourceCheckDeferred
from app.services.torrent_policy import MissingPasskey
from app.services.delivery_source import torrent_still_in_api
from app.services.anilibria_auth import ensure_passkey_stored
from app.services.job_runner import JobStopRequested, STATUS_PARTIAL, is_stop_requested, latest_hash_jobs
from app.services.pipeline import TorrentPipelineService
from app.services.qbittorrent import (
    ensure_announce_passkey,
    is_qb_wait_error_text,
    qb_client_wait_message,
    should_wait_for_qb,
    test_qb_connection,
)
from app.services.runtime_settings import build_anilibria_client

_STATUS_WAITING_SLAVE = TorrentPipelineService.STATUS_WAITING_SLAVE
_STATUS_CANCELLED = TorrentPipelineService.STATUS_CANCELLED
_SLAVE_REACHED = TorrentPipelineService._SLAVE_REACHED


def _check_stop(db: Session, job_id: int | None) -> None:
    if job_id is None:
        return
    if is_stop_requested(db, job_id):
        db.add(
            JobLog(
                job_id=job_id,
                level="warning",
                message="waiting_slave_retry: остановка по запросу",
            )
        )
        db.commit()
        raise JobStopRequested()


async def run_waiting_slave_retry(db: Session, job_id: int, params: dict[str, Any]) -> None:
    _ = params
    stats = await retry_waiting_slave_pipelines(db, job_id=job_id)
    # Финальное переименование на master может запоздать даже до перехода
    # slave_added → done. Состояние основного pipeline при повторе не меняем.
    service = TorrentPipelineService(db, job_id=job_id)
    for job in latest_hash_jobs(db, statuses=(STATUS_PARTIAL,)):
        _check_stop(db, job_id)
        service.retry_partial_hash(job)
    db.add(
        JobLog(
            job_id=job_id,
            level="info",
            message=(
                "Retry waiting_slave: "
                f"checked={stats['checked']}, submitted={stats['submitted']}, "
                f"cancelled={stats['cancelled']}, still_waiting={stats['still_waiting']}, "
                f"errors={stats['errors']}, slave_up={stats['slave_up']}"
            ),
        )
    )
    db.commit()


async def retry_waiting_slave_pipelines(db: Session, *, job_id: int | None = None) -> dict[str, Any]:
    pipeline_service = TorrentPipelineService(db, job_id=job_id)
    stats: dict[str, Any] = {
        "checked": 0,
        "submitted": 0,
        "cancelled": 0,
        "still_waiting": 0,
        "errors": 0,
        "slave_up": False,
    }

    candidates = pipeline_service.get_waiting_slave_pipelines()
    if not candidates:
        return stats

    slave = pipeline_service._get_qb_client("slave")
    if slave is None:
        stats["still_waiting"] = len(candidates)
        return stats

    try:
        test_qb_connection(
            host=slave.host,
            port=slave.port,
            username=slave.username,
            password=slave.password_encrypted,
        )
    except Exception as exc:
        reason = qb_client_wait_message("slave", exc) if should_wait_for_qb(exc) else str(exc)
        for pipeline in candidates:
            try:
                pipeline_service.mark_waiting_slave(pipeline, reason)
            except Exception:
                db.rollback()
        stats["still_waiting"] = len(candidates)
        return stats

    stats["slave_up"] = True

    al_client = build_anilibria_client(db)
    passkey = await ensure_passkey_stored(db)
    if passkey:
        al_client.passkey = passkey

    versions = {}
    for pipeline in candidates:
        _check_stop(db, job_id)
        stats["checked"] += 1
        try:
            if not await torrent_still_in_api(al_client, pipeline, db=db, cache=versions):
                pipeline_service.mark_cancelled(
                    pipeline,
                    "Торрент отсутствует в AniLibria API (по hash) — pipeline cancelled",
                )
                stats["cancelled"] += 1
                continue

            master_state = pipeline_service.classify_master_torrent(pipeline)
            if master_state == "in_progress":
                pipeline_service.mark_waiting_slave(pipeline, "Master занят загрузкой или проверкой")
                stats["still_waiting"] += 1
                continue
            if master_state == "missing":
                pipeline_service.mark_cancelled(
                    pipeline,
                    "Торрент отсутствует на master — pipeline cancelled",
                )
                stats["cancelled"] += 1
                continue

            torrent_bytes = pipeline_service.load_torrent_bytes_from_archive(pipeline)
            if torrent_bytes is None:
                torrent_bytes = await al_client.download_torrent_file(pipeline.torrent_id)
                torrent_bytes = ensure_announce_passkey(torrent_bytes, al_client.passkey)

            updated = pipeline_service.process_completion(pipeline, torrent_bytes)
            if updated.status == _STATUS_CANCELLED:
                stats["cancelled"] += 1
                continue
            if updated.status == _STATUS_WAITING_SLAVE:
                stats["still_waiting"] += 1
                if not is_qb_wait_error_text(updated.error):
                    continue
                stats["slave_up"] = False
                break
            if updated.status in _SLAVE_REACHED:
                stats["submitted"] += 1
            else:
                stats["errors"] += 1
                pipeline_service.mark_failed(
                    pipeline, f"waiting_slave retry: неожиданный status={updated.status}"
                )
        except (SourceCheckDeferred, MissingPasskey) as exc:
            pipeline_service._add_log(str(exc), "warning")
            stats["still_waiting"] += 1
        except JobStopRequested:
            raise
        except Exception as exc:
            if should_wait_for_qb(exc):
                pipeline_service.mark_waiting_slave(pipeline, qb_client_wait_message("slave", exc))
                stats["still_waiting"] += 1
                stats["slave_up"] = False
                break
            stats["errors"] += 1
            try:
                pipeline_service.mark_failed(pipeline, f"waiting_slave retry: {exc}")
            except Exception:
                db.rollback()

    return stats
