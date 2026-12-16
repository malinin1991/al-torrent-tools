"""Остановка снятых версий в общих каталогах master и slave."""

from collections.abc import Callable, Sequence
import re
import time

import qbittorrentapi
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import QbClient, TorrentArchive

_HASH = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_STOPPED = {"stoppedDL", "stoppedUP", "pausedDL", "pausedUP"}


class RetirementPending(RuntimeError):
    """Добавлять раздачу пока небезопасно. Нужен следующий полный обход релиза."""


def retired_hashes(db: Session, release_id: int, published: dict[int, str | None] | None) -> set[str]:
    """При досылке без списка источника допустима только проверка, без stop."""
    archived = select(TorrentArchive.info_hash).where(TorrentArchive.release_id == release_id)
    hashes = {
        h.lower() for h in db.scalars(archived).all()
        if isinstance(h, str) and _HASH.fullmatch(h.lower())
    }
    if published is not None and hashes:
        if any(not h or not _HASH.fullmatch(h) for h in published.values()):
            raise RetirementPending("В списке источника отсутствует точный info_hash")
        hashes.difference_update(published.values())
    if hashes:
        active = select(TorrentArchive.info_hash).where(
            TorrentArchive.info_hash.in_(hashes),
            TorrentArchive.api_present.is_(True), TorrentArchive.superseded.is_(False)
        )
        if published is not None:
            active = active.where(TorrentArchive.release_id != release_id)
        hashes.difference_update(db.scalars(active).all())
    return hashes


def _running(qb, hashes: set[str]) -> set[str]:
    if not hashes:
        return set()

    def states(wanted, **filters):
        rows = qb.torrents_info(torrent_hashes=sorted(wanted), **filters)
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            raise ValueError("Некорректный список qB")
        result = {}
        for row in rows:
            h, state = row["hash"].lower(), row["state"]
            if not _HASH.fullmatch(h) or not state or h in result:
                raise ValueError("Некорректный ответ qB")
            if h in wanted:
                result[h] = state
        return result

    found = states(hashes)
    running = {h for h, state in found.items() if state not in _STOPPED}
    # У остановленного торрента с потерянными файлами state может остаться missingFiles.
    errors = {h for h in running if found[h] in {"missingFiles", "error"}}
    if errors:
        running.difference_update(states(errors, status_filter="stopped"))
    return running


def ensure_retired(
    db: Session,
    release_id: int,
    *,
    hashes: set[str] | None = None,
    stop_log: Callable[[str], None] | None = None,
) -> None:
    """Полный sync останавливает, scoped retry и поздняя доставка только проверяют."""
    if hashes is None:
        hashes = retired_hashes(db, release_id, None)
        stop_log = None
    if not hashes:
        return
    clients = db.scalars(select(QbClient).where(
        QbClient.enabled.is_(True), QbClient.role.in_(("master", "slave"))
    ).order_by(QbClient.id)).all()
    plans = []
    for row in clients:
        label = f"Релиз {release_id}, qB {row.role} #{row.id}"
        try:
            qb = qbittorrentapi.Client(host=row.host, port=row.port, username=row.username,
                                       password=row.password_encrypted)
            qb.auth_log_in()
            running = _running(qb, hashes)
        except Exception as exc:
            raise RetirementPending(f"{label} недоступен для проверки старых версий") from exc
        if running:
            if stop_log is None:
                raise RetirementPending(f"{label} ожидает остановки снятых версий при синхронизации")
            plans.append((label, qb, running))
            stop_log(f"{label}, к остановке без удаления файлов — {', '.join(sorted(running))}")

    for label, qb, running in plans:
        try:
            qb.torrents_stop(torrent_hashes=sorted(running))
        except Exception as exc:
            raise RetirementPending(f"{label} не принял команду остановки") from exc

    for label, qb, running in plans:
        try:
            for attempt in range(6):
                if attempt:
                    time.sleep(0.2)
                if not _running(qb, hashes):
                    break
            else:
                raise TimeoutError
        except Exception as exc:
            raise RetirementPending(f"{label} не подтвердил остановку снятых версий") from exc
        stop_log(f"{label}, подтверждена остановка или отсутствие версий — {len(running)}")
