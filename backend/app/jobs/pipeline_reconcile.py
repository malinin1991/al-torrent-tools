from typing import Any

from sqlalchemy.orm import Session

from app.db.models import JobLog, TorrentPipeline
from app.providers.anilibria.sources import SourceCheckDeferred
from app.services.torrent_policy import MissingPasskey
from app.services.delivery_source import torrent_still_in_api
from app.services.anilibria_auth import ensure_passkey_stored
from app.services.job_runner import JobStopRequested, is_stop_requested
from app.services.pipeline import TorrentPipelineService
from app.services.qbittorrent import ensure_announce_passkey
from app.services.runtime_settings import build_anilibria_client


async def load_torrent_bytes_with_fallback(
    db: Session,
    pipeline_service: TorrentPipelineService,
    pipeline: TorrentPipeline,
    *,
    client=None,
    versions=None,
) -> bytes | None:
    """Архив → fallback скачивание с AniLibria."""
    original_status = pipeline.status
    if versions is not None or original_status in (
        pipeline_service.STATUS_MASTER_COMPLETE, pipeline_service.STATUS_WAITING_SLAVE,
    ):
        client = client or build_anilibria_client(db)
        if not await torrent_still_in_api(client, pipeline, db=db, cache=versions):
            db.refresh(pipeline)
            if pipeline.status == original_status:
                pipeline_service.mark_cancelled(pipeline, "Версия отсутствует в AniLibria API")
            raise SourceCheckDeferred("Версия больше не опубликована")
    try:
        torrent_bytes = pipeline_service.load_torrent_bytes_from_archive(pipeline)
    except MissingPasskey:
        if not await ensure_passkey_stored(db):
            raise
        torrent_bytes = pipeline_service.load_torrent_bytes_from_archive(pipeline)
    if torrent_bytes is not None:
        return torrent_bytes
    al_client = client or build_anilibria_client(db)
    passkey = await ensure_passkey_stored(db)
    if passkey:
        al_client.passkey = passkey
    torrent_bytes = await al_client.download_torrent_file(pipeline.torrent_id)
    return ensure_announce_passkey(torrent_bytes, al_client.passkey)


async def run_pipeline_reconcile(db: Session, job_id: int, params: dict[str, Any]) -> None:
    """Сверка pipeline без slave с master (кнопка / scheduler)."""
    _ = params
    service = TorrentPipelineService(db, job_id=job_id)
    cache: dict[int, bytes] = {}

    versions = {}
    client = build_anilibria_client(db)
    verified_recovery = set()
    candidates = [*service.get_pipelines_awaiting_slave(), *service.get_failed_qb_wait_pipelines()]
    for pipeline in candidates:
        if is_stop_requested(db, job_id):
            db.add(
                JobLog(
                    job_id=job_id,
                    level="warning",
                    message="pipeline_reconcile: остановка по запросу",
                )
            )
            db.commit()
            raise JobStopRequested()
        try:
            state = service.classify_master_torrent(pipeline)
            if state != "complete":
                if state == "in_progress" and pipeline.status == service.STATUS_FAILED:
                    if await torrent_still_in_api(client, pipeline, db=db, cache=versions):
                        verified_recovery.add(pipeline.id)
                    else:
                        service.mark_cancelled(pipeline, "Версия отсутствует в AniLibria API")
                continue
            torrent_bytes = await load_torrent_bytes_with_fallback(
                db, service, pipeline, client=client, versions=versions,
            )
            if torrent_bytes is not None:
                cache[pipeline.id] = torrent_bytes
                if pipeline.status == service.STATUS_FAILED:
                    verified_recovery.add(pipeline.id)
        except JobStopRequested:
            raise
        except (SourceCheckDeferred, MissingPasskey) as exc:
            service._add_log(str(exc), "warning")
        except Exception:
            db.rollback()
            service._add_log(f"Pipeline {pipeline.id}: проверка версии отложена", "warning")

    if is_stop_requested(db, job_id):
        db.add(
            JobLog(
                job_id=job_id,
                level="warning",
                message="pipeline_reconcile: остановка по запросу",
            )
        )
        db.commit()
        raise JobStopRequested()

    def load_cached(pipeline: TorrentPipeline) -> bytes | None:
        if pipeline.id in cache:
            return cache[pipeline.id]
        # Отказ проверки и новые pipeline нельзя обойти во втором проходе.
        raise SourceCheckDeferred("Досылка ожидает подтверждения версии")

    stats = service.reconcile_with_master(
        load_torrent_bytes=load_cached, verified_recovery=verified_recovery,
    )
    db.add(
        JobLog(
            job_id=job_id,
            level="info",
            message=(
                "Reconcile с master: "
                f"checked={stats['checked']}, sent={stats['sent_to_slave']}, "
                f"waiting={stats['waiting']}, cancelled={stats['cancelled']}, "
                f"recovered={stats.get('recovered', 0)}, errors={stats['errors']}"
            ),
        )
    )
    db.commit()
