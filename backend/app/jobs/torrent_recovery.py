"""Ручная проверка архива. Сохраняются только результат джоба и строки отчёта."""

from collections import Counter
import re
from time import monotonic

from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from app.db.models import Job, JobRecoveryRow
from app.db.session import SessionLocal
from app.services.job_runner import JobStopRequested, STATUS_RUNNING, STATUS_STOPPING
from app.services.sync_outcomes import JobPartialFailure
from app.utils.datetime_fmt import utcnow
from scripts import check_torrent_recovery as audit

JOB_TYPE = "torrent_recovery"
MAX_ROWS = 10_000
MAX_ID = 2**31 - 1
CATEGORIES = {
    "existing": "Файл существует",
    "both": "Доступен на обоих",
    "master": "Только master",
    "slave": "Только slave",
    "unavailable": "Недоступен",
    "error": "Ошибка проверки",
}
_ERRORS = {
    "empty_selection": "В этом диапазоне нет записей архива.",
    "storage_unavailable": "Хранилище .torrent недоступно. Проверьте монтирование и TORRENT_STORAGE_DIR.",
    "snapshot_failed": "Не удалось прочитать данные архива.",
}


def validate_params(params: dict) -> dict:
    """Единая проверка для формы, REST и входа в обработчик."""
    if set(params) - {"ids", "id_range", "target_role", "dry_run"} or params.get("dry_run", True) is not True:
        raise ValueError("Разрешена только проверка dry-run без записи.")
    role = params.get("target_role", "both")
    if role not in ("both", *audit.ROLES):
        raise ValueError("Выберите master, slave или оба клиента.")
    if ("ids" in params) == ("id_range" in params):
        raise ValueError("Укажите один диапазон или список ID архива.")
    key = "ids" if "ids" in params else "id_range"
    values = params[key]
    if (not isinstance(values, list) or not values
            or any(type(i) is not int or not 1 <= i <= MAX_ID for i in values)):
        raise ValueError("Нужны целые положительные ID архива до 2147483647.")
    if key == "id_range":
        if len(values) != 2 or values[0] > values[1]:
            raise ValueError("Укажите начало и конец диапазона по возрастанию.")
        size = values[1] - values[0] + 1
    else:
        values = sorted(set(values))
        size = len(values)
    if size > MAX_ROWS:
        raise ValueError("За один запуск можно проверить до 10 000 ID.")
    return {key: values, "target_role": role, "dry_run": True}


def form_params(scope: str, role: str) -> dict:
    scope = scope.strip()
    bounds = re.fullmatch(r"([0-9]{1,10})\s*[-–—]\s*([0-9]{1,10})", scope)
    if bounds:
        return validate_params({"id_range": list(map(int, bounds.groups())), "target_role": role})
    if not re.fullmatch(r"[0-9]{1,10}(?:(?:\s*[,;]\s*|\s+)[0-9]{1,10})*", scope):
        raise ValueError("Введите диапазон 214–3278 или отдельные ID через запятую или пробел.")
    return validate_params({"ids": list(map(int, re.split(r"[\s,;]+", scope))), "target_role": role})


def category(row: dict) -> str:
    if row["status"] == "existing":
        return "existing"
    if row["status"] == "not_found":
        return "unavailable"
    verified = [r for r in audit.ROLES if row.get(r, {}).get("status") == "verified"]
    if len(verified) == 2:
        return "both"
    return verified[0] if verified else "error"


class _Progress:
    def __init__(self, db: Session, job_id: int, roles: tuple[str, ...]):
        self.db = db
        self.job_id = job_id
        self.report = audit.AuditReport(roles)
        self.categories = Counter()
        self.pending = []
        self.last_id = None
        self.next_save = self.next_poll = 0.0
        self.warnings = 0

    def check_stop(self):
        # Не держим транзакцию джоба между сетевыми запросами.
        if monotonic() < self.next_poll:
            return
        status = self.db.scalar(select(Job.status).where(Job.id == self.job_id))
        self.db.rollback()
        if status != STATUS_RUNNING:
            raise audit.AuditStopped()
        self.next_poll = monotonic() + 0.15

    def record(self, row):
        group = category(row)
        self.categories[group] += 1
        if row["status"] == "verified" and any(
            row[role]["status"] not in ("verified", "absent") for role in self.report.by_role
        ):
            self.warnings += 1
        self.last_id = row["archive_id"]
        self.pending.append(dict(job_id=self.job_id, archive_id=self.last_id, payload={**row, "category": group}))
        if len(self.pending) >= 100 or monotonic() >= self.next_save:
            self.save("checking")

    def save(self, phase):
        # Публикуем строки и соответствующие счётчики одной транзакцией.
        result = dict(self.report.summary(), phase=phase, dry_run=True, scan_complete=phase == "complete",
                      processed=self.categories.total(), last_archive_id=self.last_id,
                      categories=dict(self.categories), warnings=self.warnings)
        status = self.db.scalar(
            update(Job)
            .where(Job.id == self.job_id, Job.type == JOB_TYPE, Job.status.in_((STATUS_RUNNING, STATUS_STOPPING)))
            .values(result_json=result, result_updated_at=utcnow())
            .returning(Job.status).execution_options(synchronize_session=False)
        )
        if status is None:
            self.db.rollback()
            raise audit.AuditStopped()
        if self.pending:
            self.db.execute(insert(JobRecoveryRow), self.pending)
        self.db.commit()
        self.pending.clear()
        self.next_save = monotonic() + 1.5
        if status == STATUS_STOPPING and phase != "stopped":
            raise audit.AuditStopped()


async def run_torrent_recovery(db: Session, job_id: int, params: dict) -> None:
    params = validate_params(params)
    role = params["target_role"]
    roles = audit.ROLES if role == "both" else (role,)
    options = audit.AuditOptions(ids=params.get("ids"), id_range=params.get("id_range"), roles=roles)
    progress = _Progress(db, job_id, roles)
    try:
        try:
            progress.save("snapshot")
            audit.scan(options, progress.report, session_factory=SessionLocal, on_row=progress.record,
                       on_phase=progress.save, check_stop=progress.check_stop)
            progress.save("complete")
        except audit.AuditStopped:
            progress.save("stopped")
            raise
    except audit.AuditStopped:
        raise JobStopRequested() from None
    except audit.SnapshotError as exc:
        raise RuntimeError(_ERRORS[str(exc)]) from None
    except Exception:
        # JobRunner сохраняет str(exc). Тела ответов qB и SQL-параметры не публикуем.
        raise RuntimeError("Проверка прервана. Доступны только ранее сохранённые результаты.") from None
    if progress.categories["error"] or progress.warnings:
        raise JobPartialFailure("Есть ошибки или непроверенные копии. Подробности в отчёте.")
