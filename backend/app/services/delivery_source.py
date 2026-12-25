"""Проверка точной версии перед повторной доставкой в qB."""

from app.db.models import Release, TorrentPipeline
from app.providers.anilibria.client import AniLibriaNotFoundError
from app.providers.anilibria.sources import (
    ReleaseSourceClient, SourceCheckDeferred, complete_torrent_list,
)
from app.services.job_runner import JobAlreadyRunningError, JobStopRequested
from app.services.qbittorrent import sanitize_info_hash


def _schedule_replacement(db, release_id: int) -> None:
    from app.api.rest import job_runner

    try:
        job = job_runner.create_job(db, "force_release_sync", {
            "release": str(release_id), "release_scope": f"id:{release_id}",
        })
    except JobAlreadyRunningError:
        return
    job_runner.schedule_job(job.id)


async def torrent_still_in_api(client, pipeline: TorrentPipeline, *, db=None, cache=None) -> bool:
    """False — доказанное отсутствие. При сомнении сохраняем ожидание."""
    rid = pipeline.release_id
    if db is not None and not isinstance(client, ReleaseSourceClient):
        release = db.get(Release, rid, populate_existing=True)
        if release is not None and release.source == "backoffice":
            raise SourceCheckDeferred("Nova отключена, последняя публикация сохранена")
    try:
        if cache is not None and rid in cache:
            versions = cache[rid]
        else:
            try:
                payload = await client.get_torrents_for_release(rid)
            except AniLibriaNotFoundError:
                # 404 списка не равнозначен снятию самого релиза.
                try:
                    await client.get_release(rid)
                except AniLibriaNotFoundError:
                    return False
                raise
            if rid in getattr(client, "source_check_errors", {}):
                raise SourceCheckDeferred("Не удалось подтвердить текущий источник")
            versions = {
                item["id"]: sanitize_info_hash(str(item.get("hash") or item.get("info_hash") or ""))
                for item in complete_torrent_list(payload, rid)
            }
            if cache is not None:
                cache[rid] = versions
        expected = sanitize_info_hash(pipeline.info_hash)
    except JobStopRequested:
        raise
    except Exception as exc:
        raise SourceCheckDeferred(f"Релиз {rid}: версия не подтверждена ({type(exc).__name__})") from exc
    actual = versions.get(pipeline.torrent_id)
    if actual == expected:
        return True
    if actual is not None and db is not None:
        _schedule_replacement(db, rid)
    return False
