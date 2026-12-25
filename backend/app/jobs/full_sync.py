import asyncio
from collections import defaultdict
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import JobLog, Release, Setting, TorrentArchive
from app.providers.anilibria.client import AniLibriaNotFoundError
from app.providers.anilibria.sources import ReleaseSourceClient, eligible
from app.services.release_lock import release_lock
from app.services.file_tracker import mark_missing_api_present_false
from app.services.job_runner import JobStopRequested, is_stop_requested
from app.services.release_checkpoint import normalize_api_datetime
from app.services.runtime_settings import build_anilibria_client
from app.services.torrent_processor import TorrentProcessor
from app.services.sync_outcomes import CatalogScan, current_outcome, sync_job


def _setting_int(db: Session, key: str, default: int) -> int:
    row = db.get(Setting, key)
    if row is None:
        return default
    try:
        return int(row.value)
    except (TypeError, ValueError):
        return default


def _add_log(db: Session, job_id: int, message: str, level: str = "info") -> None:
    db.add(JobLog(job_id=job_id, level=level, message=message))
    db.commit()


def _extract_list(payload: Any) -> list[dict[str, Any]]:
    from app.jobs.ongoing import _validated_items
    return _validated_items(payload)


def _extract_total_pages(payload: Any) -> int:
    if not isinstance(payload, dict):
        return 1
    meta = payload.get("meta")
    if not isinstance(meta, dict):
        return 1
    pagination = meta.get("pagination")
    if not isinstance(pagination, dict):
        return 1
    value = pagination.get("total_pages")
    if isinstance(value, int) and value > 0:
        return value
    return 1


def _extract_total_releases(payload: Any) -> int | None:
    if not isinstance(payload, dict):
        return None
    meta = payload.get("meta")
    if not isinstance(meta, dict):
        return None
    pagination = meta.get("pagination")
    if not isinstance(pagination, dict):
        return None
    value = pagination.get("total")
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _flush_batch_summary(
    db: Session,
    job_id: int,
    *,
    prefix: str,
    batch: dict[str, int],
    releases: int,
) -> dict[str, int]:
    if releases <= 0:
        return TorrentProcessor.empty_release_stats()
    _add_log(
        db,
        job_id,
        TorrentProcessor.format_batch_summary(prefix, batch, releases=releases),
    )
    return TorrentProcessor.empty_release_stats()


async def _recheck_missing_releases(db, job_id, client, processor, initial, *, force_qb_load):
    """Only revisit releases absent from both passes. A catalog omission is not proof."""
    outcome = current_outcome(db, job_id)
    public = client.public if isinstance(client, ReleaseSourceClient) else client
    protected = set(db.scalars(select(Release.release_id).where(Release.source == "backoffice")))
    checked = {int(rid) for rid in outcome.releases}
    removed = 0
    for rid in sorted(initial.keys() - checked - protected):
        if is_stop_requested(db, job_id):
            raise JobStopRequested()
        try:
            with release_lock(db, rid):
                release = db.get(Release, rid, populate_existing=True)
                if release and release.source == "backoffice":
                    continue
                try:
                    card = await public.get_release(rid)
                except AniLibriaNotFoundError:
                    # Only release-level 404, never an error loading its torrents.
                    removed += mark_missing_api_present_false(
                        db, initial[rid], release_id=rid, preserve_release_ids=protected,
                    )
                    continue
                if not isinstance(card, dict) or card.get("id") != rid:
                    raise ValueError("Некорректная публичная карточка релиза")
                if eligible(card) and not isinstance(client, ReleaseSourceClient):
                    continue
                part = await processor.process_release(
                    release_id=rid, refresh_qb_meta=True, force_qb_load=force_qb_load,
                )
                outcome.release(rid, part)
        except JobStopRequested:
            raise
        except Exception as exc:
            db.rollback()
            outcome.failure(release_id=rid, source="site", message=exc)
    return removed


@sync_job
async def run_full_sync(db: Session, job_id: int, params: dict[str, Any]) -> None:
    force_qb_load = bool(params.get("force_qb_load", False))
    _add_log(db, job_id, "Full sync: инициализация клиента AniLibria и TorrentProcessor")
    if force_qb_load:
        _add_log(
            db,
            job_id,
            "Full sync: включён force_qb_load — повторная загрузка .torrent на master и slave",
            "warning",
        )
    al_client = build_anilibria_client(db)
    processor = TorrentProcessor(db=db, job_id=job_id, client=al_client)
    pause_every = _setting_int(db, "scrape_pause_every", settings.scrape_pause_every)
    pause_sec = _setting_int(db, "scrape_pause_sec", settings.scrape_pause_sec)
    catalog_limit = 50
    _add_log(
        db,
        job_id,
        f"Full sync: каталог limit={catalog_limit}, "
        f"пауза каждые {pause_every} релизов по {pause_sec} сек"
        + (", force_qb_load=on" if force_qb_load else ""),
    )

    scan = CatalogScan(current_outcome(db, job_id))
    page = 1
    total_pages = 1
    total_releases: int | None = None
    processed_releases = 0
    total_stats = TorrentProcessor.empty_release_stats()
    batch_stats = TorrentProcessor.empty_release_stats()
    batch_releases = 0
    # Freeze archive identities, never a global negative list of torrent IDs.
    initial = defaultdict(set)
    for rid, archive_id in db.execute(select(TorrentArchive.release_id, TorrentArchive.id).where(
        TorrentArchive.api_present.is_(True), TorrentArchive.superseded.is_(False),
        ~select(Release.release_id).where(
            Release.release_id == TorrentArchive.release_id, Release.source == "backoffice"
        ).exists(),
    )):
        initial[rid].add(archive_id)
    has_public_torrents = False

    while page <= total_pages:
        if is_stop_requested(db, job_id):
            _add_log(db, job_id, "Full sync: остановка по запросу", "warning")
            raise JobStopRequested()
        try:
            payload = await al_client.catalog_releases(
                page=page,
                limit=catalog_limit,
                include=["id", "alias", "names", "season", "updated_at", "fresh_at"],
            )
        except JobStopRequested:
            raise
        except Exception as exc:
            current_outcome(db, job_id).failure(source="site", operation="catalog",
                code="catalog_unavailable", message=exc, retryable=False)
            _add_log(db, job_id, f"Full sync: публичный каталог недоступен ({type(exc).__name__}); переходим к обходу админки", "warning")
            break
        releases, total_pages = scan.accept(payload, page)
        if total_releases is None:
            total_releases = _extract_total_releases(payload)
            if total_releases is not None:
                _add_log(
                    db,
                    job_id,
                    f"Full sync: всего релизов в каталоге={total_releases}, "
                    f"страниц={total_pages}",
                )
        _add_log(
            db,
            job_id,
            f"Full sync: страница {page}/{total_pages}, релизов на странице: {len(releases)}",
            level="debug",
        )

        for release in releases:
            release_id = release.get("id")
            if not isinstance(release_id, int):
                continue
            processed_releases += 1
            batch_releases += 1
            release_alias = release.get("alias") if isinstance(release.get("alias"), str) else None
            updated_at = normalize_api_datetime(release.get("updated_at"))
            fresh_at = normalize_api_datetime(release.get("fresh_at"))

            # Не пропускаем по markers: нужно обновить comment у уже известных торрентов.
            _add_log(
                db,
                job_id,
                f"Full sync: обработка релиза id={release_id}, alias={release_alias or '-'} (#{processed_releases})",
                level="debug",
            )
            try:
                part = await processor.process_release(
                    release_id=release_id,
                    release_alias=release_alias,
                    list_updated_at=updated_at,
                    list_fresh_at=fresh_at,
                    refresh_qb_meta=True,
                    force_qb_load=force_qb_load,
                )
                if not has_public_torrents:
                    has_public_torrents = db.scalar(select(TorrentArchive.id).where(
                        TorrentArchive.release_id == release_id, TorrentArchive.api_present.is_(True),
                    ).limit(1)) is not None

                TorrentProcessor.merge_release_stats(batch_stats, part)
                TorrentProcessor.merge_release_stats(total_stats, part)

                current_outcome(db, job_id).release(release_id, part)
            except JobStopRequested:
                raise
            except Exception as exc:
                db.rollback()
                current_outcome(db, job_id).failure(release_id=release_id, source="site", message=exc)
                _add_log(db, job_id, f"Релиз {release_id}: {type(exc).__name__}; подробности в результате", "warning")

            if pause_every > 0 and pause_sec > 0 and processed_releases % pause_every == 0:
                batch_stats = _flush_batch_summary(
                    db,
                    job_id,
                    prefix=f"Full sync: сводка за {batch_releases} релизов (пауза)",
                    batch=batch_stats,
                    releases=batch_releases,
                )
                batch_releases = 0
                _add_log(
                    db,
                    job_id,
                    f"Full sync: пауза {pause_sec} сек после {processed_releases}"
                    + (f"/{total_releases}" if total_releases is not None else "")
                    + f" релизов (scrape_pause_every={pause_every})",
                )
                await asyncio.sleep(pause_sec)
        page += 1

    if isinstance(al_client, ReleaseSourceClient):
        from app.jobs.backoffice_sync import run_backoffice_sync
        _add_log(db, job_id, "Full sync: обход админки — скрытые, copyright-blocked и геоблокированные релизы")
        await run_backoffice_sync(db, job_id, {"force_qb_load": True} if force_qb_load else {})
    if not scan.complete or current_outcome(db, job_id).failures:
        _add_log(db, job_id, "Full sync: пропуск глобального api_present sweep — есть ошибки обхода", "warning")
    elif has_public_torrents:
        archived = await _recheck_missing_releases(
            db, job_id, al_client, processor, initial, force_qb_load=force_qb_load,
        )
        _add_log(db, job_id, f"Full sync: api_present=false для отсутствующих в API: {archived}")
    else:
        _add_log(
            db,
            job_id,
            "Full sync: пропуск api_present sweep — каталог API не вернул торренты",
            "warning",
        )

    if batch_releases > 0:
        _flush_batch_summary(
            db,
            job_id,
            prefix="Full sync: сводка",
            batch=batch_stats,
            releases=batch_releases,
        )

    _add_log(
        db,
        job_id,
        "Full sync: финальный backfill comment/tags из torrent_archive на master/slave",
    )
    backfill = processor.backfill_qb_comments_from_archive()
    _add_log(
        db,
        job_id,
        "Full sync: готово, "
        + (
            f"каталог={total_releases}, "
            if total_releases is not None
            else ""
        )
        + TorrentProcessor.format_batch_summary("итого", total_stats, releases=processed_releases)
        + f"; backfill: архивов={backfill['archives']}, "
        f"comments={backfill['updated']}, tags={backfill.get('tags_updated', 0)}, "
        f"пропущено={backfill['missing']}",
    )
