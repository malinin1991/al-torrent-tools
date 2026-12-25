import asyncio
import logging
import threading
import uuid
import zlib
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import datetime, timedelta
from app.utils.datetime_fmt import utcnow
from typing import Any

from sqlalchemy import case, func, or_, select, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import Job, JobLog
from app.db.session import SessionLocal, engine
from app.services.sync_outcomes import JobPartialFailure

JobHandler = Callable[[Session, int, dict[str, Any]], Awaitable[None]]

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_STOPPING = "stopping"
STATUS_SUCCESS = "success"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

# После Ctrl+C / рестарта остаются в БД и блокируют новые джобы того же типа.
_STALE_STATUSES = (STATUS_RUNNING, STATUS_PENDING, STATUS_STOPPING)
# Слоты, при которых нельзя создать второй джоб того же типа.
_ACTIVE_STATUSES = (STATUS_PENDING, STATUS_RUNNING, STATUS_STOPPING)

# Session-level advisory lock namespace: живой процесс держит lock на job_id.
# После kill соединение рвётся → lock свободен → orphan reclaim сразу отменяет джоб.
_JOB_RUN_LOCK_CLASS = 8721

# Типы, допускающие несколько pending/running; уникальность — по ключу в params.
_CONCURRENT_UNIQUE_PARAM: dict[str, str] = {
    "hash_torrent": "info_hash",
    "force_release_sync": "release_scope",
}

# Чтобы background tasks не собрал GC до завершения.
_background_tasks: set[asyncio.Task[Any]] = set()
# Process-owned, bounded by ThreadPoolExecutor's default worker limit. A parent
# job's private asyncio.run() must not wait for nested jobs when its loop closes.
_job_executor = ThreadPoolExecutor(thread_name_prefix="altt-job")
_active_job_ids: set[int] = set()
_active_lock = threading.Lock()


# Only queued work has a lease. A running job keeps the existing PostgreSQL
# advisory lock. No pool connection or parent event loop is pinned by a queue.
_DISPATCH_LEASE = timedelta(seconds=120)
_dispatch_lock = threading.Lock()
_queued_tokens: set[str] = set()
_heartbeat_thread: threading.Thread | None = None


def _reserve_dispatch(job_id: int) -> str | None:
    token = uuid.uuid4().hex
    now = utcnow()
    with SessionLocal() as db:
        claimed = db.scalar(
            update(Job).where(
                Job.id == job_id, Job.status == STATUS_PENDING,
                or_(Job.dispatch_until.is_(None), Job.dispatch_until <= now),
            ).values(dispatch_token=token, dispatch_until=now + _DISPATCH_LEASE)
            .returning(Job.id)
        )
        db.commit()
    return token if claimed is not None else None


def _renew_dispatches(tokens: tuple[str, ...]) -> None:
    with SessionLocal() as db:
        db.execute(update(Job).where(
            Job.status == STATUS_PENDING, Job.dispatch_token.in_(tokens),
        ).values(dispatch_until=utcnow() + _DISPATCH_LEASE))
        db.commit()


def _dispatch_heartbeat() -> None:
    global _heartbeat_thread
    while True:
        threading.Event().wait(30)
        with _dispatch_lock:
            if not _queued_tokens:
                _heartbeat_thread = None
                return
            tokens = tuple(_queued_tokens)
        try:
            _renew_dispatches(tokens)
        except Exception:
            logger.exception("Не удалось продлить ожидание заданий в пуле")


def _watch_dispatch(token: str) -> None:
    global _heartbeat_thread
    with _dispatch_lock:
        _queued_tokens.add(token)
        if _heartbeat_thread is None:
            _heartbeat_thread = threading.Thread(target=_dispatch_heartbeat, daemon=True, name="altt-dispatch")
            _heartbeat_thread.start()


def _forget_dispatch(token: str | None) -> None:
    if token:
        with _dispatch_lock:
            _queued_tokens.discard(token)


class JobAlreadyRunningError(Exception):
    """Уже есть running-джоб того же типа — второй не создаём."""

    def __init__(self, job_type: str, running_job_id: int) -> None:
        self.job_type = job_type
        self.running_job_id = running_job_id
        super().__init__(f"Джоб типа {job_type} уже выполняется (id={running_job_id})")


class JobStopRequested(Exception):
    """Кооперативная остановка (stopping / cancelled)."""


class UnknownJobTypeError(Exception):
    """Тип джоба не зарегистрирован в JobRunner."""

    def __init__(self, job_type: str) -> None:
        self.job_type = job_type
        super().__init__(f"Неизвестный тип джоба: {job_type}")


class JobStopError(Exception):
    """Нельзя запросить остановку (неверный статус / нет джоба)."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


def _advisory_lock_key(job_type: str) -> int:
    """Стабильный 31-bit ключ для pg_advisory_xact_lock."""
    return zlib.crc32(job_type.encode("utf-8")) & 0x7FFFFFFF


def get_active_job_ids() -> list[int]:
    with _active_lock:
        return list(_active_job_ids)


def latest_hash_jobs(
    db: Session, *, hashes: set[str] | None = None, statuses: tuple[str, ...],
) -> list[Job]:
    """Статус фильтруем после выбора последнего запуска каждой версии.

    Успешная перепроверка закрывает partial, а отмена запрещает его автоповтор.
    """
    key = func.lower(func.trim(Job.params_json["info_hash"].as_string()))
    latest = select(func.max(Job.id)).where(Job.type == "hash_torrent")
    if hashes is not None:
        latest = latest.where(key.in_(hashes))
    return list(db.scalars(
        select(Job).where(Job.status.in_(statuses), Job.id.in_(latest.group_by(key)))
        .order_by(Job.id)
    ).all())


def _cancel_active_jobs(
    db: Session, *, reason: str, now: datetime, job_ids: list[int] | None = None,
    reclaim: bool = False,
) -> list[int]:
    """CAS отмены: устаревшая identity map не может затереть terminal-результат."""
    stmt = update(Job).where(Job.status.in_(_STALE_STATUSES))
    if job_ids is not None:
        stmt = stmt.where(Job.id.in_(job_ids))
    if reclaim:
        # Recheck the lease in SQL, including registrations after candidate selection.
        stmt = stmt.where(or_(Job.status != STATUS_PENDING, Job.dispatch_until.is_(None), Job.dispatch_until <= now))
    changed = sorted(
        db.scalars(
            stmt.values(
                status=STATUS_CANCELLED, dispatch_token=None, dispatch_until=None,
                error=reason,
                finished_at=func.coalesce(Job.finished_at, now),
            )
            .returning(Job.id)
            .execution_options(synchronize_session=False)
        ).all()
    )
    for job_id in changed:
        db.add(JobLog(job_id=job_id, level="warning", message=f"Джоб переведён в cancelled: {reason}"))
    if changed:
        db.commit()
        db.expire_all()
    return changed


def cancel_stale_jobs(
    db: Session,
    *,
    reason: str = "Процесс остановлен (Ctrl+C / рестарт), джоб помечен как cancelled",
) -> list[int]:
    """Пометить все pending/running как cancelled (явный сброс, без порога возраста)."""
    return _cancel_active_jobs(db, reason=reason, now=utcnow())


def cancel_jobs_by_ids(
    db: Session,
    job_ids: list[int],
    *,
    reason: str = "Процесс остановлен, джоб помечен как cancelled",
) -> list[int]:
    """Отменить конкретные джобы (graceful shutdown текущего процесса)."""
    if not job_ids:
        return []
    return _cancel_active_jobs(db, reason=reason, now=utcnow(), job_ids=job_ids)


def _job_last_activity_at(db: Session, job: Job) -> datetime | None:
    """Якорь «живости»: для running/stopping — последний лог, иначе started_at/created_at."""
    if job.status in (STATUS_RUNNING, STATUS_STOPPING):
        last_log_at = db.scalar(select(func.max(JobLog.created_at)).where(JobLog.job_id == job.id))
        if last_log_at is not None:
            return last_log_at
        return job.started_at or job.created_at
    return job.created_at or job.started_at


def is_stop_requested(db: Session, job_id: int) -> bool:
    """True, если UI запросил Stop или слот уже cancelled (reclaim/shutdown)."""
    job = db.get(Job, job_id)
    if job is None:
        return False
    db.refresh(job)
    return job.status in (STATUS_STOPPING, STATUS_CANCELLED)


def request_stop(db: Session, job_id: int) -> Job:
    """Перевести running → stopping. Иначе JobStopError."""
    changed = db.scalar(
        update(Job)
        .where(Job.id == job_id, Job.status == STATUS_RUNNING)
        .values(status=STATUS_STOPPING)
        .returning(Job.id)
        .execution_options(synchronize_session=False)
    )
    job = db.get(Job, job_id, populate_existing=True)
    if changed is None:
        if job is None:
            raise JobStopError(f"Джоб {job_id} не найден")
        raise JobStopError(f"Остановка возможна только для running (сейчас {job.status})")
    db.add(
        JobLog(
            job_id=job.id,
            level="warning",
            message="Запрошена остановка джоба (stopping)",
        )
    )
    db.commit()
    db.refresh(job)
    return job


def request_stop_latest_running(db: Session, job_type: str) -> Job:
    """Остановить последний running-джоб данного типа."""
    job = db.scalar(
        select(Job)
        .where(Job.type == job_type, Job.status == STATUS_RUNNING)
        .order_by(Job.id.desc())
        .limit(1)
    )
    if job is None:
        raise JobStopError(f"Нет running-джоба типа {job_type}")
    return request_stop(db, job.id)


def _hold_run_lock(job_id: int) -> Connection | None:
    """Неблокирующий session advisory lock на отдельном raw-соединении.

    Нельзя держать lock на ORM Session джоба: reconnect / pool_pre_ping
    меняет соединение → lock пропадает → reclaim ложно помечает сиротой.
    """
    conn = engine.connect()
    try:
        acquired = conn.execute(
            text("SELECT pg_try_advisory_lock(:cls, :oid)"),
            {"cls": _JOB_RUN_LOCK_CLASS, "oid": job_id},
        ).scalar()
        # Session-level lock переживает commit; не оставляем idle-in-transaction.
        conn.commit()
        if not acquired:
            conn.close()
            return None
        return conn
    except Exception:
        # Session-lock нельзя вернуть в pool даже при ошибке commit/unlock.
        conn.invalidate()
        conn.close()
        raise


def _release_run_lock(conn: Connection | None, job_id: int) -> None:
    """Снять run-lock и закрыть выделенное соединение."""
    if conn is None or conn.closed:
        return
    try:
        conn.execute(
            text("SELECT pg_advisory_unlock(:cls, :oid)"),
            {"cls": _JOB_RUN_LOCK_CLASS, "oid": job_id},
        )
        conn.commit()
    except Exception:
        conn.invalidate()
        raise
    finally:
        conn.close()


def reclaim_orphan_jobs(
    db: Session,
    *,
    reason: str = "Джоб-сирота (процесс умер) помечен как cancelled",
    pending_grace_sec: int = 60,
) -> list[int]:
    """Отменить pending/running, которые больше никто не держит.

    running: session advisory lock свободен → runner мёртв (kill/crash).
    pending: старше grace — create без старта (падение между create и run).
    Живые джобы другого контейнера lock держат — не трогаем.
    """
    candidates = list(
        db.scalars(select(Job.id).where(Job.status.in_(_STALE_STATUSES)).order_by(Job.id.asc())).all()
    )
    if not candidates:
        return []

    now = utcnow()
    pending_threshold = now - timedelta(seconds=max(0, pending_grace_sec))
    cancelled_ids: list[int] = []
    for job_id in candidates:
        # Pending тоже может стартовать между выборкой кандидатов и проверкой.
        lock_conn = _hold_run_lock(job_id)
        if lock_conn is None:
            continue
        try:
            job = db.get(Job, job_id, populate_existing=True)
            if job is None or job.status not in _STALE_STATUSES:
                continue
            if job.status == STATUS_PENDING and (job.created_at or now) > pending_threshold:
                continue
            cancelled_ids.extend(_cancel_active_jobs(db, reason=reason, now=now, job_ids=[job_id], reclaim=True))
        except Exception:
            db.rollback()
            raise
        finally:
            _release_run_lock(lock_conn, job_id)
    return cancelled_ids


def reclaim_stale_jobs(
    db: Session,
    *,
    max_age_minutes: int | None = None,
    reason: str | None = None,
) -> list[int]:
    """Отменить orphan-задачи без активности дольше порога, сохраняя run-lock."""
    age = max_age_minutes if max_age_minutes is not None else settings.job_stale_minutes
    if age <= 0:
        return []
    threshold = utcnow() - timedelta(minutes=age)
    msg = reason or (
        f"Джоб без активности дольше {age} мин (pending/running) и помечен как cancelled"
    )
    candidates = list(
        db.scalars(select(Job.id).where(Job.status.in_(_STALE_STATUSES)).order_by(Job.id.asc())).all()
    )
    cancelled_ids: list[int] = []
    now = utcnow()
    for job_id in candidates:
        lock_conn = _hold_run_lock(job_id)
        if lock_conn is None:
            continue
        try:
            job = db.get(Job, job_id, populate_existing=True)
            if job is None or job.status not in _STALE_STATUSES:
                continue
            anchor = _job_last_activity_at(db, job)
            if anchor is None or anchor > threshold:
                continue
            cancelled_ids.extend(_cancel_active_jobs(db, reason=msg, now=now, job_ids=[job_id], reclaim=True))
        except Exception:
            db.rollback()
            raise
        finally:
            _release_run_lock(lock_conn, job_id)
    return cancelled_ids


def shutdown_cancel_active_jobs(
    *,
    reason: str = "Процесс остановлен, джоб помечен как cancelled",
) -> list[int]:
    """Graceful shutdown: отменить джобы, которые крутит этот процесс."""
    job_ids = get_active_job_ids()
    if not job_ids:
        return []
    with SessionLocal() as db:
        return cancel_jobs_by_ids(db, job_ids, reason=reason)


def _finalize_job(db: Session, job_id: int, status: str, error: str | None) -> None:
    """Финализировать активного владельца, не перезаписывая отмену/terminal."""
    row = db.execute(
        update(Job)
        .where(Job.id == job_id, Job.status.in_((STATUS_RUNNING, STATUS_STOPPING)))
        .values(
            status=case((Job.status == STATUS_STOPPING, STATUS_CANCELLED), else_=status),
            error=case((Job.status == STATUS_STOPPING, "Остановлено пользователем"), else_=error),
            finished_at=func.coalesce(Job.finished_at, utcnow()),
        )
        .returning(Job.status, Job.error)
        .execution_options(synchronize_session=False)
    ).first()
    if row is not None:
        final_status, final_error = row
        if final_status == STATUS_SUCCESS:
            message, level = "Джоб завершен успешно", "info"
        elif final_status == STATUS_PARTIAL:
            message, level = final_error or "Джоб завершён с ошибками", "warning"
        elif final_status == STATUS_CANCELLED:
            message, level = final_error or "Джоб отменён", "warning"
        else:
            message, level = f"Ошибка выполнения: {final_error}", "error"
        db.add(JobLog(job_id=job_id, level=level, message=message))
    db.commit()
    db.expire_all()


class JobRunner:
    def __init__(self) -> None:
        self._handlers: dict[str, JobHandler] = {}

    def register(self, job_type: str, handler: JobHandler) -> None:
        self._handlers[job_type] = handler

    def known_types(self) -> frozenset[str]:
        return frozenset(self._handlers)

    def create_job(self, db: Session, job_type: str, params: dict[str, Any] | None = None) -> Job:
        if job_type not in self._handlers:
            raise UnknownJobTypeError(job_type)

        params = params or {}
        # Сериализует create одного типа между api/worker (PostgreSQL).
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _advisory_lock_key(job_type)})

        unique_param = _CONCURRENT_UNIQUE_PARAM.get(job_type)
        if unique_param is not None:
            unique_value = str(params.get(unique_param) or "").strip().lower()
            active = list(
                db.scalars(
                    select(Job).where(Job.type == job_type, Job.status.in_(_ACTIVE_STATUSES))
                ).all()
            )
            for existing in active:
                existing_params = existing.params_json or {}
                existing_value = str(existing_params.get(unique_param) or "").strip().lower()
                if unique_value and existing_value == unique_value:
                    raise JobAlreadyRunningError(job_type, existing.id)
        else:
            running = db.scalar(
                select(Job)
                .where(Job.type == job_type, Job.status.in_(_ACTIVE_STATUSES))
                .limit(1)
            )
            if running is not None:
                raise JobAlreadyRunningError(job_type, running.id)

        job = Job(type=job_type, status=STATUS_PENDING, params_json=params)
        db.add(job)
        db.commit()
        db.refresh(job)
        return job

    def add_log(self, db: Session, job_id: int, message: str, level: str = "info") -> None:
        db.add(JobLog(job_id=job_id, level=level, message=message))
        db.commit()

    async def run_job(self, db: Session, job_id: int, *, dispatch_token: str | None = None) -> Job:
        job = db.get(Job, job_id)
        if job is None:
            raise ValueError(f"Джоб {job_id} не найден")
        if job.type not in self._handlers:
            raise ValueError(f"Тип джоба {job.type} не зарегистрирован")

        # Только владелец успешного claim входит в local active set.
        lock_conn: Connection | None = None
        owns_active_slot = False
        try:
            lock_conn = _hold_run_lock(job_id)
            while lock_conn is None:
                db.refresh(job)
                if not dispatch_token or job.status != STATUS_PENDING or job.dispatch_token != dispatch_token:
                    return job
                # A reclaimer can briefly hold the lock of a live pending job.
                db.rollback()
                await asyncio.sleep(0.1)
                lock_conn = _hold_run_lock(job_id)
            claimed = db.scalar(
                update(Job)
                .where(Job.id == job_id, Job.status == STATUS_PENDING, Job.dispatch_token == dispatch_token)
                .values(status=STATUS_RUNNING, started_at=utcnow(), error=None, finished_at=None,
                        dispatch_token=None, dispatch_until=None)
                .returning(Job.id)
                .execution_options(synchronize_session=False)
            )
            if claimed is None:
                db.refresh(job)
                return job
            db.refresh(job)
            db.add(JobLog(job_id=job_id, level="info", message=f"Старт джоба {job.type}"))
            # Shutdown должен видеть владельца уже в момент публикации running.
            with _active_lock:
                _active_job_ids.add(job_id)
                owns_active_slot = True
            db.commit()
            _forget_dispatch(dispatch_token)

            final_status = STATUS_SUCCESS
            final_error: str | None = None
            try:
                db.refresh(job)
                if job.status in (STATUS_STOPPING, STATUS_CANCELLED):
                    raise JobStopRequested()
                await self._handlers[job.type](db, job.id, job.params_json or {})
            except JobStopRequested:
                db.rollback()
                final_status = STATUS_CANCELLED
                final_error = "Остановлено пользователем"
            except asyncio.CancelledError:
                db.rollback()
                final_status = STATUS_CANCELLED
                final_error = "Прервано (Ctrl+C / shutdown)"
                raise
            except JobPartialFailure as exc:
                db.rollback()
                final_status = STATUS_PARTIAL
                final_error = str(exc)
            except Exception as exc:
                # После SQLAlchemy flush/commit ошибки Session требует rollback.
                db.rollback()
                final_status = STATUS_FAILED
                final_error = str(exc)
            finally:
                _finalize_job(db, job_id, final_status, final_error)
                db.refresh(job)
        except BaseException:
            db.rollback()
            raise
        finally:
            if owns_active_slot:
                with _active_lock:
                    _active_job_ids.discard(job_id)
            try:
                _release_run_lock(lock_conn, job_id)
            except Exception:
                logger.exception("Не удалось снять run-lock для job_id=%s", job_id)
        return job

    def schedule_job(self, job_id: int) -> asyncio.Task[Any]:
        """Запустить джоб в фоне в отдельном потоке (sync qB не блокирует UI)."""

        loop = asyncio.get_running_loop()
        token = _reserve_dispatch(job_id)

        def _thread_main() -> None:
            try:
                with SessionLocal() as db:
                    asyncio.run(self.run_job(db, job_id, dispatch_token=token))
            except Exception:
                logger.exception("Фоновый джоб id=%s завершился с ошибкой", job_id)
            finally:
                _forget_dispatch(token)

        # Submit до первого await: закрытие временного loop родительского
        # джоба не должно потерять вложенные hash jobs, оставив их pending.
        future = None
        if token:
            _watch_dispatch(token)
            try:
                future = loop.run_in_executor(_job_executor, copy_context().run, _thread_main)
            except BaseException:
                _forget_dispatch(token)
                raise

        async def _runner() -> None:
            if future is not None:
                # Отмена wrapper не отменяет ещё ожидающую в executor работу.
                await asyncio.shield(future)

        task = asyncio.create_task(_runner(), name=f"job-{job_id}")
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        return task
