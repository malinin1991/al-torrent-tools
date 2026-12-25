"""Остановка снятых версий в общих каталогах master и slave."""

from collections.abc import Callable, Sequence
import hashlib
import re
import time

import qbittorrentapi
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import PipelineEvent, QbClient, TorrentArchive, TorrentFile, TorrentPipeline
from app.utils.datetime_fmt import as_utc_iso, utcnow

_HASH = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_STOPPED = {"stoppedDL", "stoppedUP", "pausedDL", "pausedUP"}
_RESUMABLE = {"downloading", "stalledDL", "queuedDL", "forcedDL", "uploading",
              "stalledUP", "queuedUP", "forcedUP", "metaDL", "forcedMetaDL"}


def _endpoint(client):
    # ID может сохраниться после переноса конфигурации на другой сервер.
    value = f"{client.host}\n{client.port}\n{client.username}"
    return hashlib.sha256(value.encode()).hexdigest()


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


def _running(qb, hashes: set[str], *, observed: dict | None = None,
             added: dict | None = None) -> set[str]:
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
                if added is not None and not filters:
                    stamp = row.get("added_on")
                    if isinstance(stamp, int) and stamp > 0:
                        added[h] = stamp
        return result

    found = states(hashes)
    if observed is not None:
        observed.update(found)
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
    observed = {}
    for row in clients:
        label = f"Релиз {release_id}, qB {row.role} #{row.id}"
        try:
            qb = qbittorrentapi.Client(host=row.host, port=row.port, username=row.username,
                                       password=row.password_encrypted)
            qb.auth_log_in()
            before, added = {}, {}
            running = _running(qb, hashes, observed=before, added=added)
            observed[row.id] = (before, running, {}, added)
        except Exception as exc:
            raise RetirementPending(f"{label} недоступен для проверки старых версий") from exc
        if running:
            if stop_log is None:
                raise RetirementPending(f"{label} ожидает остановки снятых версий при синхронизации")
            plans.append((label, qb, running, observed[row.id][2]))
            stop_log(f"{label}, к остановке без удаления файлов — {', '.join(sorted(running))}")

    for label, qb, running, after in plans:
        try:
            qb.torrents_stop(torrent_hashes=sorted(running))
        except Exception as exc:
            raise RetirementPending(f"{label} не принял команду остановки") from exc

    for label, qb, running, after in plans:
        try:
            for attempt in range(6):
                if attempt:
                    time.sleep(0.2)
                after.clear()
                if not _running(qb, hashes, observed=after):
                    break
            else:
                raise TimeoutError
        except Exception as exc:
            raise RetirementPending(f"{label} не подтвердил остановку снятых версий") from exc
        stop_log(f"{label}, подтверждена остановка или отсутствие версий — {len(running)}")

    if stop_log is not None:
        _record_stops(db, release_id, hashes, clients, observed)


def note_publication_change(archive: TorrentArchive, published: dict[int, str | None]) -> None:
    """Вызывается в той же транзакции, что и смена api_present."""
    key = archive.info_hash.lower()
    if archive.torrent_id not in published:
        if key not in published.values():
            archive.qb_retirement = {
                "phase": "retiring", "reason": "api_absent", "info_hash": key,
                "torrent_id": archive.torrent_id, "release_id": archive.release_id,
                "removed_at": as_utc_iso(utcnow()), "clients": [],
            }
    elif published[archive.torrent_id] == key:
        evidence = archive.qb_retirement or {}
        if evidence.get("phase") != "retired":
            evidence = {}
        archive.qb_retirement = {**evidence, "phase": "returning"}


def _record_stops(db, release_id, hashes, clients, observed):
    archives = db.scalars(select(TorrentArchive).where(
        TorrentArchive.release_id == release_id, TorrentArchive.info_hash.in_(hashes),
        TorrentArchive.qb_retirement.is_not(None), TorrentArchive.api_present.is_(False),
        TorrentArchive.superseded.is_(False),
    )).all()
    for archive in archives:
        evidence = archive.qb_retirement or {}
        key = archive.info_hash
        if evidence.get("phase") == "retired":
            # Someone restarted the torrent during its absence. The original
            # stop no longer establishes ownership of a later pause.
            if any(key in running for _, running, _, _ in observed.values()):
                archive.qb_retirement = {**evidence, "phase": "ambiguous"}
            continue
        if evidence.get("phase") != "retiring":
            continue
        snapshots = []
        for client in clients:
            before, running, after, added = observed[client.id]
            confirmed = (key in running and before.get(key) in _RESUMABLE
                         and after.get(key) in _STOPPED)
            snapshots.append({
                "client_id": client.id, "endpoint": _endpoint(client),
                "role": client.role, "prior_state": before.get(key), "added_on": added.get(key),
                "stopped_state": after.get(key) if confirmed else None,
                "confirmed_at": as_utc_iso(utcnow()) if confirmed else None,
            })
        archive.qb_retirement = {**evidence, "phase": "retired", "clients": snapshots}
    if archives:
        db.commit()


class _DecisionRequired(Exception):
    pass


def _check_conflicts(db, archive, published):
    key = archive.info_hash
    if sum(value == key for value in published.values()) != 1:
        raise _DecisionRequired("хеш опубликован под несколькими ID")
    paths = select(TorrentFile.full_path).where(
        TorrentFile.info_hash == key, TorrentFile.full_path.is_not(None),
    )
    if db.scalar(select(TorrentFile.id).where(
        TorrentFile.info_hash.in_(set(published.values()) - {key}),
        TorrentFile.full_path.in_(paths),
    ).limit(1)) is not None:
        raise _DecisionRequired("другая активная версия использует те же файлы")


def _resume_role(db, archive, client, snapshot):
    """Фиксируем намерение перед start. При потере ответа не повторяем вслепую."""
    key = archive.info_hash
    role = client.role
    if not snapshot.get("confirmed_at"):
        raise _DecisionRequired(f"{role} — нет подтверждения остановки сервисом")
    try:
        qb = qbittorrentapi.Client(host=client.host, port=client.port, username=client.username,
                                   password=client.password_encrypted)
        qb.auth_log_in()
        states, added = {}, {}
        _running(qb, {key}, observed=states, added=added)
        if snapshot.get("added_on") and added.get(key) != snapshot["added_on"]:
            raise _DecisionRequired(f"{role} — раздача была добавлена заново")
        state = states.get(key)
        if not state or state in {"missingFiles", "error", "unknown"}:
            raise _DecisionRequired(f"{role} — раздача отсутствует или недоступна")
        if state in _STOPPED:
            if snapshot.get("start_at") or state != snapshot["stopped_state"]:
                raise _DecisionRequired(f"{role} — состояние после остановки изменилось")
            evidence = archive.qb_retirement
            updated = [
                dict(item, start_at=as_utc_iso(utcnow())) if item == snapshot else item
                for item in evidence["clients"]
            ]
            archive.qb_retirement = {**evidence, "clients": updated}
            db.commit()
            qb.torrents_start(torrent_hashes=[key])
            for attempt in range(6):
                if attempt:
                    time.sleep(0.2)
                states.clear()
                _running(qb, {key}, observed=states)
                state = states.get(key)
                if state and state not in _STOPPED:
                    break
            if state not in _RESUMABLE and state not in {"checkingDL", "checkingUP", "checkingResumeData"}:
                raise _DecisionRequired(f"{role} — запуск не подтверждён")
        elif not snapshot.get("start_at"):
            raise _DecisionRequired(f"{role} — раздача уже запущена вне сервиса")
        return state
    except _DecisionRequired:
        raise
    except Exception as exc:
        raise RetirementPending(f"{role} недоступен для проверки возврата") from exc


def _resume_version(db, archive, published, job_id):
    from app.services.pipeline import _qb_torrent_complete_state, record_pipeline_event

    proof = archive.qb_retirement
    key = archive.info_hash
    if (proof.get("reason") != "api_absent" or proof.get("info_hash") != key
            or proof.get("release_id") != archive.release_id or proof.get("torrent_id") != archive.torrent_id):
        raise _DecisionRequired("нет подтверждённой остановки этой версии")
    _check_conflicts(db, archive, published)
    pipeline = db.scalar(select(TorrentPipeline).where(
        TorrentPipeline.release_id == archive.release_id, TorrentPipeline.torrent_id == archive.torrent_id,
        TorrentPipeline.info_hash == key,
    ).order_by(TorrentPipeline.id.desc()).limit(1).execution_options(populate_existing=True))
    previous = None
    if pipeline is not None and pipeline.status != "done":
        event = db.scalar(select(PipelineEvent).where(
            PipelineEvent.pipeline_id == pipeline.id, PipelineEvent.to_status.is_not(None),
            PipelineEvent.event_type != "hevc_status",
        ).order_by(PipelineEvent.id.desc()).limit(1))
        if (pipeline.status != "cancelled" or not event or event.event_type != "cancelled"
                or not (event.details_json or {}).get("retired") or event.details_json.get("info_hash") != key):
            raise _DecisionRequired("последнее решение по доставке не связано со снятием версии")
        previous = event.from_status

    clients = db.scalars(select(QbClient).where(
        QbClient.enabled.is_(True), QbClient.role.in_(("master", "slave")),
    )).all()

    def client_for(role):
        active = [c for c in clients if c.role == role]
        known = [s for s in proof["clients"] if s["role"] == role]
        if (len(active) != 1 or len(known) != 1 or active[0].id != known[0]["client_id"]
                or _endpoint(active[0]) != known[0].get("endpoint")):
            raise _DecisionRequired(f"{role} — клиент изменился или не подтверждён")
        return active[0], known[0]

    master, master_proof = client_for("master")
    master_state = _resume_role(db, archive, master, master_proof)
    slave, slave_proof = client_for("slave")
    delivered = previous == "slave_added" or (pipeline and (pipeline.slave_added_at or pipeline.status == "done"))
    if slave_proof["prior_state"] is None:
        if delivered:
            raise _DecisionRequired("ранее добавленная раздача отсутствовала на slave")
        # При появлении раздачи на slave за время отсутствия публикации
        # нельзя подменять новое решение пользователя штатным add.
        try:
            qb = qbittorrentapi.Client(host=slave.host, port=slave.port, username=slave.username,
                                       password=slave.password_encrypted)
            qb.auth_log_in()
            observed = {}
            _running(qb, {key}, observed=observed)
        except Exception as exc:
            raise RetirementPending("slave недоступен для проверки возврата") from exc
        if key in observed:
            raise _DecisionRequired("раздача появилась на slave вне сервиса")
        next_status = "master_added"
    else:
        if not slave_proof.get("confirmed_at"):
            raise _DecisionRequired("slave — раздача уже была на паузе")
        if not _qb_torrent_complete_state(master_state):
            raise RetirementPending("ожидание готовности master")
        _resume_role(db, archive, slave, slave_proof)
        next_status = "slave_added"
    if previous:
        db.refresh(pipeline, with_for_update=True)
        if pipeline.status != "cancelled":
            raise _DecisionRequired("состояние доставки изменилось")
        pipeline.status, pipeline.error = next_status, None
        record_pipeline_event(
            db, pipeline.id, job_id=job_id, event_type="publication_return",
            from_status="cancelled", to_status=next_status,
            message="Возвращена точная версия после подтверждённой остановки сервисом",
            details={"info_hash": key, "previous": previous}, commit=False,
        )


def resume_publications(db, release_id, published, *, job_id, log):
    """Full list and release lock required. Never repair legacy pauses by inference."""
    if not published:
        return set(), False
    rows = db.scalars(select(TorrentArchive).where(
        TorrentArchive.release_id == release_id, TorrentArchive.info_hash.in_(list(published.values())),
        TorrentArchive.qb_retirement.is_not(None), TorrentArchive.api_present.is_(True),
        TorrentArchive.superseded.is_(False),
    )).all()
    handled = set()
    pending = False
    for row in rows:
        proof = getattr(row, "qb_retirement", None)
        if not isinstance(proof, dict) or published.get(row.torrent_id) != row.info_hash:
            continue
        if proof.get("phase") not in {"returning", "manual", "resumed"}:
            continue
        handled.add(row.info_hash)
        if proof["phase"] != "returning":
            continue
        try:
            _resume_version(db, row, published, job_id)
        except _DecisionRequired as exc:
            phase, notice = "manual", f"Требуется решение. {exc}"
        except RetirementPending as exc:
            pending = True
            phase, notice = "returning", f"Возврат отложен. {exc}"
        else:
            phase, notice = "resumed", None
        row.qb_retirement = {**row.qb_retirement, "phase": phase, "notice": notice}
        db.commit()
        log(f"Релиз {release_id}, {row.info_hash}. {notice or 'Возобновление подтверждено'}",
            "warning" if notice else "info")
    return handled, pending
