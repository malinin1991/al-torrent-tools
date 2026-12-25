from datetime import timedelta
from app.utils.datetime_fmt import utcnow
from typing import Any, Literal

import qbittorrentapi
from app.core.config import settings
from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.db.models import ExtraUrl, Job, JobLog, PipelineEvent, QbClient, TorrentArchive, TorrentPipeline
from app.providers.anilibria.sources import SourceCheckDeferred
from app.services.torrent_policy import MissingPasskey
from app.services.release_source import DeliveryPolicy
from app.services.qb_retirement import RetirementPending, ensure_retired
from app.services.release_lock import ReleaseBusy, release_lock
from app.services.qbittorrent import (
    torrent_info_hash,
    MASTER_UI_LABELS,
    SLAVE_UI_LABELS,
    is_qb_wait_error_text,
    map_qb_torrent_ui_state,
    qb_add_torrent,
    qb_client_wait_message,
    should_wait_for_qb,
)
from app.services.runtime_settings import get_setting_value, resolve_anilibria_settings
from app.services.torrent_archive import TorrentArchiveService
from app.services.torrent_qb_meta import (
    build_qb_torrent_name_from_archive,
    first_release_torrents_url,
    genres_from_quality_json,
    resolve_anilibria_site_url,
)

MasterTorrentState = Literal["complete", "in_progress", "missing"]
SlaveTorrentState = Literal["complete", "in_progress", "missing"]
CiStageState = Literal["pending", "running", "success", "failed", "cancelled", "skipped"]

# created | status_change | master_add | slave_add | hash_enqueued | hash_progress |
# hash_done | hash_fail | tg_queued | tg_sent | cancelled | failed | ui_status |
# hevc_status
PipelineActor = Literal["job", "webhook", "poll", "manual"]

# Горизонтальный путь (master напрямую связан со slave).
_CI_MAIN_DEFS: tuple[tuple[str, str], ...] = (
    ("discover", "discover"),
    ("master", "master"),
    ("slave", "slave"),
    ("done", "done"),
)

_CI_RUNNING_STAGE: dict[str, int | None] = {
    "discovered": 0,
    "waiting_master": 0,
    "master_added": 1,
    "master_complete": 2,
    "waiting_slave": 2,
    "slave_added": 2,
    "done": None,
}

_CI_SUCCESS_BEFORE: dict[str, int] = {
    "discovered": 0,
    "waiting_master": 0,
    "master_added": 1,
    "master_complete": 2,
    "waiting_slave": 2,
    "slave_added": 2,
    "done": 4,
}

_SLAVE_STAGE_INDEX = 2
_HASH_EVENT_TYPES = frozenset({"hash_enqueued", "hash_progress", "hash_done", "hash_fail"})
_CHECK_EVENT_TYPES = _HASH_EVENT_TYPES | frozenset({"ui_status"})


def _ci_tg_state(tg_status: str | None, *, tracked: bool) -> CiStageState:
    if not tracked:
        return "skipped"
    raw = (tg_status or "skipped").strip().lower()
    if raw == "sent":
        return "success"
    if raw in {"pending", "queued"}:
        return "running"
    if raw == "failed":
        return "failed"
    if raw == "cancelled":
        return "cancelled"
    if raw == "skipped":
        return "skipped"
    return "pending"


def _ci_check_state(files_status: str | None) -> CiStageState:
    """Стадия check = hash_torrent (не ранний sync_composition)."""
    raw = (files_status or "pending").strip().lower()
    if raw == "success":
        return "success"
    if raw in {"running", "queued", "pending_job"}:
        return "running"
    if raw in {"failed", "fail"}:
        return "failed"
    # synced / pending — ещё ждём hash
    return "pending"


def _ci_fail_stage_index(
    *,
    master_added_at: Any,
    slave_added_at: Any,
    error: str | None,
) -> int:
    """Индекс main-стадии с ошибкой: discover(0) / master(1) / slave(2)."""
    err = (error or "").lower()
    if slave_added_at is not None:
        return _SLAVE_STAGE_INDEX
    if master_added_at is not None:
        if any(token in err for token in ("slave", "waiting_slave", "на slave")):
            return _SLAVE_STAGE_INDEX
        return 1
    return 0


def _side_tg_state(
    *,
    pipeline_status: str,
    tg_status: str | None,
    tracked: bool,
) -> CiStageState:
    base = _ci_tg_state(tg_status, tracked=tracked)
    if base == "skipped":
        return "skipped"
    raw = pipeline_status
    if raw == "discovered":
        return "pending"
    if raw == "waiting_master":
        return base if base != "pending" else "pending"
    return base


def _side_delta_tg_state(
    *,
    tracked: bool,
    files_status: str | None,
    check_state: CiStageState,
) -> CiStageState:
    """Δtg только после hash_done (success), не после раннего sync_composition."""
    if not tracked:
        return "skipped"
    raw = (files_status or "pending").strip().lower()
    if raw == "success":
        return "success"
    if raw == "failed" or check_state == "failed":
        return "failed"
    return "pending"


def pipeline_ci_stages(
    status: str,
    *,
    master_added_at: Any = None,
    slave_added_at: Any = None,
    tg_status: str | None = None,
    files_status: str | None = None,
    tracked: bool = False,
    error: str | None = None,
) -> dict[str, Any]:
    """CI graph-дерево.

    main:        discover → master → slave → done
    tg_fork:     от ребра discover——master ↓ tg
    check_fork:  от ребра master——slave ↘ check → Δtg
    """
    raw = (status or "").strip().lower()
    n = len(_CI_MAIN_DEFS)
    main_states: list[CiStageState] = ["pending"] * n

    if raw == "done":
        main_states = ["success"] * n
    elif raw in {"failed", "cancelled"}:
        terminal: CiStageState = "failed" if raw == "failed" else "cancelled"
        fail_idx = _ci_fail_stage_index(
            master_added_at=master_added_at,
            slave_added_at=slave_added_at,
            error=error,
        )
        for i in range(fail_idx):
            main_states[i] = "success"
        main_states[fail_idx] = terminal
    elif raw in _CI_RUNNING_STAGE:
        running_idx = _CI_RUNNING_STAGE[raw]
        success_before = _CI_SUCCESS_BEFORE.get(raw, 0)
        for i in range(success_before):
            main_states[i] = "success"
        if running_idx is not None:
            main_states[running_idx] = "running"

    main = [
        {"id": stage_id, "label": label, "state": main_states[i]}
        for i, (stage_id, label) in enumerate(_CI_MAIN_DEFS)
    ]

    check_state = _ci_check_state(files_status)
    # tg: после discover / на пути к master (в т.ч. waiting_master)
    show_tg_fork = raw != "discovered" or master_added_at is not None
    # check/Δtg всегда видны (иначе на master running кажется, что проверки не будет)
    show_check_fork = True

    tg_state = _side_tg_state(
        pipeline_status=raw, tg_status=tg_status, tracked=tracked
    )
    if not show_tg_fork:
        tg_state = "skipped" if not tracked else "pending"
    delta_tg = _side_delta_tg_state(
        tracked=tracked, files_status=files_status, check_state=check_state
    )

    return {
        "main": main,
        "tg_fork": {
            "show": show_tg_fork,
            "tg": {"id": "tg", "label": "tg", "state": tg_state},
        },
        "check_fork": {
            "show": show_check_fork,
            "check": {"id": "check", "label": "check", "state": check_state},
            "delta_tg": {"id": "files", "label": "Δtg", "state": delta_tg},
        },
    }


def resolve_tracked_release_ids(db: Session, release_ids: list[int]) -> set[int]:
    """release_id с enabled tracked_releases."""
    ids = sorted({int(r) for r in release_ids if r is not None})
    if not ids:
        return set()
    from app.db.models import TrackedRelease

    rows = db.scalars(
        select(TrackedRelease.release_id).where(
            TrackedRelease.release_id.in_(ids),
            TrackedRelease.enabled.is_(True),
        )
    ).all()
    return {int(r) for r in rows}


def resolve_files_stage_statuses(
    db: Session,
    pipelines: list[TorrentPipeline],
) -> dict[int, str]:
    """pipeline_id → pending|running|success|failed для стадии check.

    Только hash_* / hash_settle. sync_composition на check не влияет (sticky UI).
    """
    if not pipelines:
        return {}
    by_id = {p.id: "pending" for p in pipelines}
    ready_ids = [
        p.id
        for p in pipelines
        if (p.status or "") != "discovered" or p.master_added_at is not None
    ]
    if not ready_ids:
        return by_id

    rows = db.execute(
        select(
            PipelineEvent.pipeline_id,
            PipelineEvent.event_type,
            PipelineEvent.message,
            PipelineEvent.details_json,
            PipelineEvent.id,
        )
        .where(
            PipelineEvent.pipeline_id.in_(ready_ids),
            PipelineEvent.event_type.in_(sorted(_CHECK_EVENT_TYPES)),
        )
        .order_by(PipelineEvent.id.desc())
    ).all()

    decided: set[int] = set()
    for pipeline_id, event_type, message, details_json, _eid in rows:
        if pipeline_id in decided:
            continue
        et = (event_type or "").strip().lower()
        if et == "hash_fail":
            by_id[pipeline_id] = "failed"
            decided.add(pipeline_id)
        elif et == "hash_done":
            by_id[pipeline_id] = "success"
            decided.add(pipeline_id)
        elif et in {"hash_enqueued", "hash_progress"}:
            by_id[pipeline_id] = "running"
            decided.add(pipeline_id)
        elif et == "ui_status":
            details = details_json if isinstance(details_json, dict) else {}
            phase = str(details.get("phase") or "").strip().lower()
            if phase == "hash_settle":
                by_id[pipeline_id] = "success"
                decided.add(pipeline_id)
            # sync_composition — игнор (не check success и не глушит hash_progress)
    return by_id


def _qb_torrent_complete_state(state: str) -> bool:
    """100% бывает и при проверке, докачке или переносе. Ждём состояния раздачи."""
    return state.strip().lower() in {
        "uploading",
        "stalledup",
        "queuedup",
        "forcedup",
        "pausedup",
        "stoppedup",
    }


def record_pipeline_event(
    db: Session,
    pipeline_id: int,
    *,
    event_type: str,
    message: str,
    job_id: int | None = None,
    from_status: str | None = None,
    to_status: str | None = None,
    details: dict[str, Any] | None = None,
    commit: bool = True,
) -> PipelineEvent:
    """Записать событие audit trail (можно вызывать вне TorrentPipelineService)."""
    event = PipelineEvent(
        pipeline_id=pipeline_id,
        job_id=job_id,
        event_type=event_type,
        from_status=from_status,
        to_status=to_status,
        message=message,
        details_json=dict(details or {}),
    )
    db.add(event)
    if commit:
        db.commit()
        db.refresh(event)
    else:
        db.flush()
    return event


def is_qb_missing_cancel_reason(error: str | None) -> bool:
    """Отмена из‑за отсутствия торрента в qB (не «нет в AniLibria API»)."""
    text = (error or "").casefold()
    if not text or "anilibria api" in text:
        return False
    return "отсутствует на master" in text or "отсутствует на slave" in text


# После resume не cancel'ить по missing, пока qB может ещё «не видеть» торрент.
RESUME_CANCEL_GRACE_MIN = 15


class TorrentPipelineService:
    STATUS_DISCOVERED = "discovered"
    STATUS_WAITING_MASTER = "waiting_master"
    STATUS_MASTER_ADDED = "master_added"
    STATUS_MASTER_COMPLETE = "master_complete"
    STATUS_WAITING_SLAVE = "waiting_slave"
    STATUS_SLAVE_ADDED = "slave_added"
    STATUS_DONE = "done"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"

    # Успешный terminal: slave закончил и на раздаче.
    _TERMINAL_OK = frozenset({STATUS_DONE})
    # Досылка на slave уже состоялась (ещё качает / уже done).
    _SLAVE_REACHED = frozenset({STATUS_SLAVE_ADDED, STATUS_DONE})
    _AWAITING_SLAVE = frozenset({STATUS_MASTER_ADDED, STATUS_MASTER_COMPLETE})
    _EXCLUDED_FROM_LATEST = frozenset({STATUS_FAILED, STATUS_CANCELLED})

    def __init__(
        self,
        db: Session,
        job_id: int | None = None,
        *,
        actor: str | None = None,
    ) -> None:
        self._db = db
        self._job_id = job_id
        # job | webhook | poll | manual — пишется в details_json.actor
        if actor:
            self._actor = actor
        elif job_id is not None:
            self._actor = "job"
        else:
            self._actor = None
        self._master_client: qbittorrentapi.Client | None = None
        self._master_observations: dict[int, dict[str, Any]] = {}

    def _add_log(self, message: str, level: str = "info") -> None:
        if self._job_id is None:
            return
        self._db.add(JobLog(job_id=self._job_id, level=level, message=message))
        self._db.commit()

    def _record_event(
        self,
        pipeline: TorrentPipeline,
        *,
        event_type: str,
        message: str,
        from_status: str | None = None,
        to_status: str | None = None,
        details: dict[str, Any] | None = None,
        log_level: str = "info",
    ) -> None:
        """Всегда пишет pipeline_events; job_logs — только если есть job_id."""
        details_json = dict(details or {})
        if "actor" not in details_json and self._actor:
            details_json["actor"] = self._actor
        record_pipeline_event(
            self._db,
            pipeline.id,
            event_type=event_type,
            message=message,
            job_id=self._job_id,
            from_status=from_status,
            to_status=to_status,
            details=details_json,
            commit=False,
        )
        if self._job_id is not None:
            self._db.add(JobLog(job_id=self._job_id, level=log_level, message=message))
        self._db.commit()

    def create_discovered(self, info_hash: str, release_id: int, torrent_id: int) -> TorrentPipeline:
        pipeline = TorrentPipeline(
            info_hash=info_hash.lower(),
            release_id=release_id,
            torrent_id=torrent_id,
            status=self.STATUS_DISCOVERED,
        )
        self._db.add(pipeline)
        self._db.commit()
        self._db.refresh(pipeline)
        message = (
            f"Pipeline {pipeline.id} создан: release_id={release_id}, "
            f"torrent_id={torrent_id}, status={pipeline.status}"
        )
        self._record_event(
            pipeline,
            event_type="created",
            message=message,
            to_status=self.STATUS_DISCOVERED,
            details={"release_id": release_id, "torrent_id": torrent_id, "info_hash": pipeline.info_hash},
            log_level="debug",
        )
        return pipeline

    def get_latest_by_hash(self, info_hash: str) -> TorrentPipeline | None:
        """Последняя запись по hash. Failed/cancelled не перекрывают активные статусы."""
        normalized_hash = info_hash.strip().lower()
        active = self._db.scalar(
            select(TorrentPipeline)
            .where(
                TorrentPipeline.info_hash == normalized_hash,
                TorrentPipeline.status.not_in(self._EXCLUDED_FROM_LATEST),
            )
            .order_by(TorrentPipeline.id.desc())
            .limit(1)
        )
        if active is not None:
            return active
        return self._db.scalar(
            select(TorrentPipeline)
            .where(TorrentPipeline.info_hash == normalized_hash)
            .order_by(TorrentPipeline.id.desc())
            .limit(1)
        )

    def mark_waiting_master(
        self,
        pipeline: TorrentPipeline,
        reason: str | None = None,
        *,
        details: dict[str, Any] | None = None,
    ) -> TorrentPipeline:
        # Уже waiting_master: не спамим PipelineEvent на каждом retry.
        if pipeline.status == self.STATUS_WAITING_MASTER:
            if reason is not None and reason != pipeline.error:
                pipeline.error = reason
                self._db.commit()
                self._db.refresh(pipeline)
            return pipeline
        from_status = pipeline.status
        pipeline.status = self.STATUS_WAITING_MASTER
        pipeline.error = reason
        self._db.commit()
        self._db.refresh(pipeline)
        suffix = f": {reason}" if reason else ""
        event_details = dict(details or {})
        if reason:
            event_details["reason"] = reason
        self._record_event(
            pipeline,
            event_type="status_change",
            message=f"Pipeline {pipeline.id} переведен в status={pipeline.status}{suffix}",
            from_status=from_status,
            to_status=pipeline.status,
            details=event_details,
            log_level="warning",
        )
        return pipeline

    def mark_master_added(
        self,
        pipeline: TorrentPipeline,
        *,
        details: dict[str, Any] | None = None,
    ) -> TorrentPipeline:
        from_status = pipeline.status
        pipeline.status = self.STATUS_MASTER_ADDED
        pipeline.master_added_at = utcnow()
        pipeline.error = None
        self._db.commit()
        self._db.refresh(pipeline)
        self._record_event(
            pipeline,
            event_type="master_add",
            message=f"Pipeline {pipeline.id} переведен в status={pipeline.status}",
            from_status=from_status,
            to_status=pipeline.status,
            details=details,
            log_level="debug",
        )
        self._sync_composition_best_effort(pipeline)
        return pipeline

    def _sync_composition_best_effort(self, pipeline: TorrentPipeline) -> None:
        """Ранний sync состава на master_added — UI видит «новый» до hash_torrent."""
        from app.services.file_tracker import FileTrackerService

        try:
            torrent_bytes = self.load_torrent_bytes_from_archive(pipeline)
            if torrent_bytes is None:
                self._add_log(
                    f"Pipeline {pipeline.id}: sync состава пропуск — нет .torrent в архиве",
                    "warning",
                )
                return
            result = FileTrackerService(self._db).sync_torrent_composition(
                info_hash=pipeline.info_hash,
                torrent_id=pipeline.torrent_id,
                release_id=pipeline.release_id,
                torrent_bytes=torrent_bytes,
                # TG: events + уведомление — после hash_torrent, не во время закачки.
                notify=False,
            )
            if result.skipped_reason:
                self._add_log(
                    f"Pipeline {pipeline.id}: sync состава пропуск — {result.skipped_reason}",
                    "warning",
                )
                return
            added = sum(1 for c in result.changes if c.kind == "added")
            removed = sum(1 for c in result.changes if c.kind == "removed")
            self._add_log(
                f"Pipeline {pipeline.id}: sync состава files={result.files_upserted}, "
                f"added={added}, removed={removed} "
                f"(детали prior/ui_status — в логе sync_composition)",
                "info",
            )
        except Exception as exc:
            self._add_log(
                f"Pipeline {pipeline.id}: sync состава не удался: {exc}",
                "warning",
            )

    def mark_master_complete(
        self,
        pipeline: TorrentPipeline,
        *,
        details: dict[str, Any] | None = None,
    ) -> TorrentPipeline:
        from_status = pipeline.status
        pipeline.status = self.STATUS_MASTER_COMPLETE
        pipeline.error = None
        self._db.commit()
        self._db.refresh(pipeline)
        self._record_event(
            pipeline,
            event_type="status_change",
            message=f"Pipeline {pipeline.id} переведен в status={pipeline.status}",
            from_status=from_status,
            to_status=pipeline.status,
            details=details,
            log_level="debug",
        )
        return pipeline

    def mark_waiting_slave(
        self,
        pipeline: TorrentPipeline,
        reason: str | None = None,
        *,
        details: dict[str, Any] | None = None,
    ) -> TorrentPipeline:
        # Уже waiting_slave: не спамим PipelineEvent на каждом retry.
        if pipeline.status == self.STATUS_WAITING_SLAVE:
            if reason is not None and reason != pipeline.error:
                pipeline.error = reason
                self._db.commit()
                self._db.refresh(pipeline)
            return pipeline
        from_status = pipeline.status
        pipeline.status = self.STATUS_WAITING_SLAVE
        pipeline.error = reason
        self._db.commit()
        self._db.refresh(pipeline)
        suffix = f": {reason}" if reason else ""
        event_details = dict(details or {})
        if reason:
            event_details["reason"] = reason
        self._record_event(
            pipeline,
            event_type="status_change",
            message=f"Pipeline {pipeline.id} переведен в status={pipeline.status}{suffix}",
            from_status=from_status,
            to_status=pipeline.status,
            details=event_details,
            log_level="warning",
        )
        return pipeline

    def mark_slave_added(
        self,
        pipeline: TorrentPipeline,
        *,
        details: dict[str, Any] | None = None,
    ) -> TorrentPipeline:
        from_status = pipeline.status
        pipeline.status = self.STATUS_SLAVE_ADDED
        pipeline.slave_added_at = utcnow()
        pipeline.error = None
        self._db.commit()
        self._db.refresh(pipeline)
        self._record_event(
            pipeline,
            event_type="slave_add",
            message=f"Pipeline {pipeline.id} переведен в status={pipeline.status}",
            from_status=from_status,
            to_status=pipeline.status,
            details=details,
            log_level="debug",
        )
        return pipeline

    def mark_done(
        self,
        pipeline: TorrentPipeline,
        *,
        details: dict[str, Any] | None = None,
    ) -> TorrentPipeline:
        # Webhook мог ждать qB, пока sync отменял версию. Статус и событие
        # фиксируются одним commit в _record_event, только победителем перехода.
        try:
            with release_lock(self._db, pipeline.release_id):
                changed = self._db.scalar(
                    update(TorrentPipeline)
                    .where(TorrentPipeline.id == pipeline.id, TorrentPipeline.status == self.STATUS_SLAVE_ADDED)
                    .values(status=self.STATUS_DONE, slave_completed_at=utcnow(), error=None)
                    .returning(TorrentPipeline.id)
                    .execution_options(synchronize_session=False)
                )
                if changed is not None:
                    self._record_event(
                        pipeline, event_type="status_change",
                        message=f"Pipeline {pipeline.id} переведен в status={self.STATUS_DONE}",
                        from_status=self.STATUS_SLAVE_ADDED, to_status=self.STATUS_DONE,
                        details=details, log_level="debug",
                    )
        except ReleaseBusy:
            pass  # Повторный webhook или poll увидит результат текущего владельца.
        self._db.refresh(pipeline)
        return pipeline

    def mark_failed(self, pipeline: TorrentPipeline, error: str) -> TorrentPipeline:
        from_status = pipeline.status
        pipeline.status = self.STATUS_FAILED
        pipeline.error = error
        self._db.commit()
        self._db.refresh(pipeline)
        self._record_event(
            pipeline,
            event_type="failed",
            message=f"Pipeline {pipeline.id} завершился ошибкой: {error}",
            from_status=from_status,
            to_status=pipeline.status,
            details={"error": error},
            log_level="error",
        )
        return pipeline

    def cancel_retired(self, release_id: int, hashes: set[str]) -> None:
        """После подтверждения stop убираем из polling только незавершённые доставки."""
        pending = (
            self.STATUS_DISCOVERED, self.STATUS_WAITING_MASTER, self.STATUS_MASTER_ADDED,
            self.STATUS_MASTER_COMPLETE, self.STATUS_WAITING_SLAVE, self.STATUS_SLAVE_ADDED,
        )
        pipelines = self._db.scalars(
            select(TorrentPipeline).where(
                TorrentPipeline.release_id == release_id, TorrentPipeline.info_hash.in_(hashes),
                TorrentPipeline.status.in_(pending),
            ).with_for_update().execution_options(populate_existing=True)
        ).all()
        reason = "Версия снята с публикации или заменена"
        for pipeline in pipelines:
            before = pipeline.status
            pipeline.status, pipeline.error = self.STATUS_CANCELLED, reason
            record_pipeline_event(
                self._db, pipeline.id, job_id=self._job_id, event_type="cancelled",
                message=f"Pipeline {pipeline.id} отменён. {reason}",
                from_status=before, to_status=self.STATUS_CANCELLED,
                details={"actor": self._actor, "reason": reason, "info_hash": pipeline.info_hash,
                         "retired": True},
                commit=False,
            )
        self._db.commit()

    def mark_cancelled(self, pipeline: TorrentPipeline, reason: str) -> TorrentPipeline:
        from_status = pipeline.status
        if from_status == self.STATUS_DONE:
            return pipeline
        changed = self._db.scalar(
            update(TorrentPipeline)
            .where(TorrentPipeline.id == pipeline.id, TorrentPipeline.status == from_status)
            .values(status=self.STATUS_CANCELLED, error=reason)
            .returning(TorrentPipeline.id)
            .execution_options(synchronize_session=False)
        )
        self._db.refresh(pipeline)
        if changed is None:
            return pipeline
        self._record_event(
            pipeline,
            event_type="cancelled",
            message=f"Pipeline {pipeline.id} отменён: {reason}",
            from_status=from_status,
            to_status=pipeline.status,
            details={"reason": reason},
            log_level="warning",
        )
        return pipeline

    def get_waiting_slave_pipelines(self) -> list[TorrentPipeline]:
        rows = self._db.scalars(
            select(TorrentPipeline)
            .where(TorrentPipeline.status == self.STATUS_WAITING_SLAVE)
            .order_by(TorrentPipeline.id.asc())
        ).all()
        return list(rows)

    def get_waiting_master_pipelines(self) -> list[TorrentPipeline]:
        rows = self._db.scalars(
            select(TorrentPipeline)
            .where(TorrentPipeline.status == self.STATUS_WAITING_MASTER)
            .order_by(TorrentPipeline.id.asc())
        ).all()
        return list(rows)

    def get_failed_qb_wait_pipelines(self) -> list[TorrentPipeline]:
        """failed с connection/auth-подобной ошибкой — кандидаты на recovery."""
        rows = self._db.scalars(
            select(TorrentPipeline)
            .where(TorrentPipeline.status == self.STATUS_FAILED)
            .order_by(TorrentPipeline.id.asc())
        ).all()
        return [row for row in rows if is_qb_wait_error_text(row.error)]

    def get_master_added_older_than(self, minutes: int) -> list[TorrentPipeline]:
        threshold = utcnow() - timedelta(minutes=minutes)
        rows = self._db.scalars(
            select(TorrentPipeline).where(
                TorrentPipeline.status == self.STATUS_MASTER_ADDED,
                TorrentPipeline.master_added_at.is_not(None),
                TorrentPipeline.master_added_at <= threshold,
            )
        ).all()
        return list(rows)

    def get_slave_added_older_than(self, minutes: int) -> list[TorrentPipeline]:
        """Aged slave_added — fallback poll, пока slave не на раздаче."""
        threshold = utcnow() - timedelta(minutes=minutes)
        rows = self._db.scalars(
            select(TorrentPipeline).where(
                TorrentPipeline.status == self.STATUS_SLAVE_ADDED,
                TorrentPipeline.slave_added_at.is_not(None),
                TorrentPipeline.slave_added_at <= threshold,
            )
        ).all()
        return list(rows)

    def get_pipelines_awaiting_slave(self) -> list[TorrentPipeline]:
        """Pipeline, которых ещё нет на slave (ожидают callback / досылку)."""
        rows = self._db.scalars(
            select(TorrentPipeline)
            .where(TorrentPipeline.status.in_(self._AWAITING_SLAVE))
            .order_by(TorrentPipeline.id.asc())
        ).all()
        return list(rows)

    def _claim_master_complete(self, pipeline_id: int) -> TorrentPipeline | None:
        """Атомарный переход master_added → master_complete. None если статус уже другой."""
        observation = self._master_observations.pop(pipeline_id, None)
        claimed = self._db.scalar(
            update(TorrentPipeline)
            .where(
                TorrentPipeline.id == pipeline_id,
                TorrentPipeline.status == self.STATUS_MASTER_ADDED,
            )
            .values(status=self.STATUS_MASTER_COMPLETE, error=None)
            .returning(TorrentPipeline)
        )
        self._db.commit()
        if claimed is not None:
            self._record_event(
                claimed,
                event_type="status_change",
                message=f"Pipeline {claimed.id} переведен в status={claimed.status}",
                from_status=self.STATUS_MASTER_ADDED,
                to_status=self.STATUS_MASTER_COMPLETE,
                details=observation,
                log_level="debug",
            )
        return claimed

    def process_completion(self, pipeline: TorrentPipeline, torrent_bytes: bytes) -> TorrentPipeline:
        """Идемпотентное завершение: master_added → slave; waiting_slave / master_complete — досылка.

        Останавливается на slave_added (done — отдельно через process_slave_completion).
        """
        try:
            with release_lock(self._db, pipeline.release_id):
                return self._complete_locked(pipeline, torrent_bytes)
        except ReleaseBusy:
            # Статус не перезаписываем поверх другого webhook. Poll/retry повторит доставку.
            self._db.refresh(pipeline)
            return pipeline

    def _complete_locked(self, pipeline: TorrentPipeline, torrent_bytes: bytes) -> TorrentPipeline:
        self._db.refresh(pipeline)
        if pipeline.status == self.STATUS_CANCELLED:
            return pipeline
        if pipeline.status in self._SLAVE_REACHED:
            self._record_event(
                pipeline,
                event_type="status_change",
                message=f"Pipeline {pipeline.id}: process_completion no-op, status={pipeline.status}",
                from_status=pipeline.status,
                to_status=pipeline.status,
                details={"noop": True},
                log_level="debug",
            )
            if pipeline.status == self.STATUS_SLAVE_ADDED:
                self._enqueue_hash_torrent(pipeline)
                return self._maybe_promote_slave_complete(pipeline)
            return pipeline
        if pipeline.status in {self.STATUS_MASTER_COMPLETE, self.STATUS_WAITING_SLAVE}:
            return self._retry_slave_locked(pipeline, torrent_bytes)
        if pipeline.status != self.STATUS_MASTER_ADDED:
            raise RuntimeError(
                f"Pipeline {pipeline.id} нельзя завершить из status={pipeline.status}"
            )

        claimed = self._claim_master_complete(pipeline.id)
        if claimed is None:
            self._db.refresh(pipeline)
            if pipeline.status in self._SLAVE_REACHED:
                self._record_event(
                    pipeline,
                    event_type="status_change",
                    message=f"Pipeline {pipeline.id}: пропуск race/повтор, status={pipeline.status}",
                    from_status=pipeline.status,
                    to_status=pipeline.status,
                    details={"race": True},
                    log_level="debug",
                )
                # Даже на race: убедимся, что hash_torrent поставлен.
                self._enqueue_hash_torrent(pipeline)
                return self._maybe_promote_slave_complete(pipeline)
            if pipeline.status in {self.STATUS_MASTER_COMPLETE, self.STATUS_WAITING_SLAVE}:
                return self._retry_slave_locked(pipeline, torrent_bytes)
            raise RuntimeError(
                f"Pipeline {pipeline.id} нельзя завершить из status={pipeline.status}"
            )

        pipeline = claimed
        result = self._add_to_slave(pipeline, torrent_bytes)
        return self._after_slave_add(result)

    def _retry_slave_locked(self, pipeline: TorrentPipeline, torrent_bytes: bytes) -> TorrentPipeline:
        # Старый master_complete недостаточен после паузы или потери claim.
        state = self.classify_master_torrent(pipeline)
        if state == "in_progress":
            return self.mark_waiting_slave(pipeline, "Master занят загрузкой или проверкой")
        if state == "missing":
            if self.recently_resumed_from_cancelled(pipeline):
                return self.mark_waiting_slave(pipeline, "Ожидаем master после возобновления")
            return self.mark_cancelled(pipeline, "Торрент отсутствует на master — pipeline cancelled")
        return self._after_slave_add(self._add_to_slave(pipeline, torrent_bytes))

    def _after_slave_add(self, pipeline: TorrentPipeline) -> TorrentPipeline:
        """После add: hash сразу; done только если slave уже complete (не cancel на lag)."""
        if pipeline.status != self.STATUS_CANCELLED:
            self._enqueue_hash_torrent(pipeline)
        return self._maybe_promote_slave_complete(pipeline)

    def _maybe_promote_slave_complete(self, pipeline: TorrentPipeline) -> TorrentPipeline:
        """slave_added + complete → done. missing/in_progress не трогаем (ждём poll/webhook)."""
        if pipeline.status != self.STATUS_SLAVE_ADDED:
            return pipeline
        try:
            state = self.classify_slave_torrent(pipeline)
        except Exception:
            return pipeline
        if state == "complete":
            return self.mark_done(pipeline, details={"qb_role": "slave", "slave_state": state})
        return pipeline

    def process_slave_completion(self, pipeline: TorrentPipeline) -> TorrentPipeline:
        """slave_added + slave complete/seeding → done; missing → cancelled (aged poll)."""
        try:
            with release_lock(self._db, pipeline.release_id):
                return self._complete_slave_locked(pipeline)
        except ReleaseBusy:
            self._db.refresh(pipeline)
            return pipeline

    def _complete_slave_locked(self, pipeline: TorrentPipeline) -> TorrentPipeline:
        self._db.refresh(pipeline)
        if pipeline.status == self.STATUS_DONE:
            self._record_event(
                pipeline,
                event_type="status_change",
                message=f"Pipeline {pipeline.id}: process_slave_completion no-op, status=done",
                from_status=pipeline.status,
                to_status=pipeline.status,
                details={"noop": True},
                log_level="debug",
            )
            return pipeline
        if pipeline.status != self.STATUS_SLAVE_ADDED:
            self._record_event(
                pipeline,
                event_type="status_change",
                message=(
                    f"Pipeline {pipeline.id}: process_slave_completion no-op, "
                    f"status={pipeline.status}"
                ),
                from_status=pipeline.status,
                to_status=pipeline.status,
                details={"noop": True},
                log_level="debug",
            )
            return pipeline

        state = self.classify_slave_torrent(pipeline)
        if state == "in_progress":
            return pipeline
        if state == "missing":
            if self.recently_resumed_from_cancelled(pipeline):
                self._record_event(
                    pipeline,
                    event_type="status_change",
                    message=(
                        f"Pipeline {pipeline.id}: slave missing после resume — "
                        f"grace {RESUME_CANCEL_GRACE_MIN} мин, не cancelled"
                    ),
                    from_status=pipeline.status,
                    to_status=pipeline.status,
                    details={"resume_grace": True, "qb_role": "slave"},
                    log_level="warning",
                )
                return pipeline
            return self.mark_cancelled(
                pipeline,
                "Торрент отсутствует на slave (удалён) — pipeline cancelled",
            )
        return self.mark_done(pipeline, details={"qb_role": "slave", "slave_state": state})

    def _hash_torrent_already_done_or_queued(self, info_hash: str, *, torrent_id: int | None = None) -> bool:
        """Не дублировать hash_torrent.

        pending/running — уже в работе. partial повторяет waiting_slave_retry
        с сохранением счётчика, повторный webhook не начинает серию заново.
        success — идемпотентность после успешного прохода (мягкий skip api_present тоже success).
        failed/cancelled — можно поставить снова (например не было .torrent в архиве).
        """
        from app.services.job_runner import (
            STATUS_PARTIAL, STATUS_PENDING, STATUS_RUNNING, STATUS_STOPPING, STATUS_SUCCESS, latest_hash_jobs,
        )

        normalized = (info_hash or "").strip().lower()
        if not normalized:
            return False
        jobs = latest_hash_jobs(
            self._db, hashes={normalized},
            statuses=(STATUS_PENDING, STATUS_RUNNING, STATUS_STOPPING, STATUS_SUCCESS, STATUS_PARTIAL),
        )
        if not jobs:
            return False
        # Предыдущий ID с тем же хешем не блокирует проверку переиздания.
        # Его partial нельзя повторить через retry_partial_hash для нового ID.
        if torrent_id is not None and jobs[0].status in {STATUS_SUCCESS, STATUS_PARTIAL}:
            return jobs[0].params_json.get("torrent_id") in (None, torrent_id)
        return True

    def retry_partial_hash(self, job: Job) -> None:
        """Повтор только для активной версии после успешной передачи на slave."""
        params = job.params_json or {}
        attempt = params.get("hash_retry", 0)
        if not isinstance(attempt, int) or not 0 <= attempt < 3:
            return
        info_hash = str(params.get("info_hash") or "").strip().lower()
        pipeline = self.get_latest_by_hash(info_hash)
        if (
            pipeline is None or pipeline.status not in self._SLAVE_REACHED
            or pipeline.torrent_id != params.get("torrent_id")
            or pipeline.release_id != params.get("release_id")
        ):
            return
        active = self._db.scalar(select(TorrentArchive.id).where(
            TorrentArchive.info_hash == info_hash,
            TorrentArchive.torrent_id == pipeline.torrent_id,
            TorrentArchive.release_id == pipeline.release_id,
            TorrentArchive.api_present.is_(True),
            TorrentArchive.superseded.is_(False),
        ).limit(1))
        if active is not None:
            self._enqueue_hash_torrent(pipeline, retry_of=job)

    def _enqueue_hash_torrent(self, pipeline: TorrentPipeline, *, retry_of: Job | None = None) -> None:
        """Фоновый hash_torrent; не дублирует pending/running/success (failed — можно снова)."""
        from app.api.rest import job_runner
        from app.services.job_runner import (
            JobAlreadyRunningError, STATUS_PARTIAL, UnknownJobTypeError, latest_hash_jobs,
        )

        if self._version_retired(pipeline):
            # Не пишем PipelineEvent — job не поставлен; иначе spam на каждый retry.
            self._add_log(
                f"Pipeline {pipeline.id}: hash_torrent пропуск (api_present=false)",
                "debug",
            )
            return
        if retry_of is not None:
            latest = latest_hash_jobs(self._db, hashes={pipeline.info_hash}, statuses=(STATUS_PARTIAL,))
            if not latest or latest[0].id != retry_of.id:
                return
        elif self._hash_torrent_already_done_or_queued(pipeline.info_hash, torrent_id=pipeline.torrent_id):
            # Не пишем PipelineEvent — job не поставлен; иначе spam на каждый retry.
            self._add_log(
                f"Pipeline {pipeline.id}: hash_torrent уже был/в очереди — пропуск",
                "debug",
            )
            return
        job = None
        try:
            job = job_runner.create_job(
                self._db,
                "hash_torrent",
                {
                    "info_hash": pipeline.info_hash,
                    "torrent_id": pipeline.torrent_id,
                    "release_id": pipeline.release_id,
                    **({"hash_retry": retry_of.params_json.get("hash_retry", 0) + 1} if retry_of else {}),
                },
            )
            try:
                job_runner.schedule_job(job.id)
            except Exception as schedule_exc:
                # Иначе pending навсегда блокирует повторный enqueue для info_hash.
                self._mark_hash_job_schedule_failed(job.id, schedule_exc)
                raise
            self._record_event(
                pipeline,
                event_type="hash_enqueued",
                message=f"Pipeline {pipeline.id}: поставлен hash_torrent job_id={job.id}",
                details={"hash_job_id": job.id},
                log_level="debug",
            )
        except JobAlreadyRunningError as exc:
            # Не пишем PipelineEvent — job уже в очереди, повторный enqueue не состоялся.
            self._add_log(
                (
                    f"Pipeline {pipeline.id}: hash_torrent уже в очереди "
                    f"(job_id={exc.running_job_id})"
                ),
                "debug",
            )
        except UnknownJobTypeError:
            self._record_event(
                pipeline,
                event_type="hash_enqueued",
                message=f"Pipeline {pipeline.id}: hash_torrent не зарегистрирован",
                details={"error": "unknown_job_type"},
                log_level="warning",
            )
        except Exception as exc:
            self._record_event(
                pipeline,
                event_type="hash_enqueued",
                message=f"Pipeline {pipeline.id}: не удалось поставить hash_torrent: {exc}",
                details={"error": str(exc)},
                log_level="warning",
            )

    def _mark_hash_job_schedule_failed(self, job_id: int, schedule_exc: Exception) -> None:
        """Пометить pending hash_torrent как failed; при сбое commit — retry после rollback."""
        from app.services.job_runner import STATUS_FAILED, STATUS_RUNNING

        error_text = f"не удалось запланировать выполнение: {schedule_exc}"[:500]

        def _apply(row: Job) -> None:
            if row.status == STATUS_RUNNING:
                return
            row.status = STATUS_FAILED
            row.error = error_text
            if row.finished_at is None:
                row.finished_at = utcnow()

        for attempt in (1, 2):
            try:
                if attempt == 2:
                    try:
                        self._db.rollback()
                    except Exception:
                        pass
                row = self._db.get(Job, job_id)
                if row is not None:
                    _apply(row)
                    self._db.commit()
                return
            except Exception as mark_exc:
                if attempt == 1:
                    self._add_log(
                        f"hash_torrent job_id={job_id}: не удалось пометить failed ({mark_exc}), retry",
                        "warning",
                    )
                    continue
                self._add_log(
                    f"hash_torrent job_id={job_id}: повторная пометка failed не удалась: {mark_exc}",
                    "error",
                )

    def _version_retired(self, pipeline: TorrentPipeline) -> bool:
        # Архив может отсутствовать у старого pipeline. Если версия известна,
        # нужна действующая запись с точным совпадением ID и хеша.
        related = select(TorrentArchive.id).where(
            TorrentArchive.release_id == pipeline.release_id,
            or_(TorrentArchive.torrent_id == pipeline.torrent_id, TorrentArchive.info_hash == pipeline.info_hash),
        )
        current = related.where(
            TorrentArchive.torrent_id == pipeline.torrent_id, TorrentArchive.info_hash == pipeline.info_hash,
            TorrentArchive.api_present.is_(True), TorrentArchive.superseded.is_(False),
        )
        return self._db.scalar(select(and_(related.exists(), ~current.exists()))) is True

    def delivery_allowed(self, pipeline: TorrentPipeline, torrent_bytes: bytes) -> bool:
        """Под release_lock проверяем версию ещё раз прямо перед отложенным add."""
        if self._version_retired(pipeline):
            self.mark_cancelled(pipeline, "Версия снята с публикации или заменена")
            return False
        if len(pipeline.info_hash) == 40 and torrent_info_hash(torrent_bytes) != pipeline.info_hash.lower():
            raise RuntimeError("Файл .torrent относится к другой версии")
        ensure_retired(self._db, pipeline.release_id)
        return True

    def _add_to_slave(self, pipeline: TorrentPipeline, torrent_bytes: bytes) -> TorrentPipeline:
        try:
            if not self.delivery_allowed(pipeline, torrent_bytes):
                return pipeline
            slave = self._get_qb_client("slave")
            if slave is None:
                return self.mark_waiting_slave(pipeline, qb_client_wait_message("slave", missing=True))
            qb = qbittorrentapi.Client(
                host=slave.host,
                port=slave.port,
                username=slave.username,
                password=slave.password_encrypted,
            )
            qb.auth_log_in()

            passkey = resolve_anilibria_settings(self._db).passkey
            rename, comment, category, tags = self._resolve_qb_meta(pipeline)
            policy = DeliveryPolicy.for_pipeline(self._db, pipeline, tags)
            prepared = policy.prepare(torrent_bytes, passkey)

            added_new, comment_ok, tags_ok = qb_add_torrent(
                qb,
                prepared,
                rename=rename,
                comment=comment,
                category=category,
                tags=tags,
                managed_tags=policy.managed,
            )
            policy.reconcile(qb, pipeline.info_hash, passkey)
            if comment and not comment_ok:
                self._add_log(
                    f"Pipeline {pipeline.id}: comment не установлен на slave "
                    f"(torrent_id={pipeline.torrent_id})",
                    "warning",
                )
            if tags and not tags_ok:
                self._add_log(
                    f"Pipeline {pipeline.id}: tags не установлены на slave "
                    f"(torrent_id={pipeline.torrent_id}, tags={tags})",
                    "warning",
                )
            if added_new:
                self._add_log(
                    f"Pipeline {pipeline.id}: torrent_id={pipeline.torrent_id} добавлен в slave",
                    "debug",
                )
            else:
                self._add_log(
                    f"Pipeline {pipeline.id}: torrent_id={pipeline.torrent_id} уже есть в slave (Conflict)",
                    "debug",
                )
            slave_details = {"added_new": added_new, "qb_role": "slave"}
            # Имя раздачи (meta), не метка QbClient.
            if rename:
                slave_details["qb_name"] = rename
            return self.mark_slave_added(pipeline, details=slave_details)
        except (RetirementPending, MissingPasskey) as exc:
            return self.mark_waiting_slave(pipeline, str(exc))
        except Exception as exc:
            if should_wait_for_qb(exc):
                return self.mark_waiting_slave(pipeline, qb_client_wait_message("slave", exc))
            self._db.refresh(pipeline)
            raise

    def _resolve_qb_meta(
        self, pipeline: TorrentPipeline
    ) -> tuple[str | None, str | None, str | None, list[str]]:
        archive = self._db.scalar(
            select(TorrentArchive)
            .where(
                (TorrentArchive.info_hash == pipeline.info_hash)
                | (TorrentArchive.torrent_id == pipeline.torrent_id)
            )
            .order_by((TorrentArchive.info_hash == pipeline.info_hash).desc(), TorrentArchive.id.desc())
            .limit(1)
        )
        rename: str | None = None
        category: str | None = None
        tags: list[str] = []
        alias_candidates: list[str | None] = []

        if archive is not None:
            rename = build_qb_torrent_name_from_archive(
                anime_name=archive.anime_name,
                torrent_description=archive.torrent_description,
                torrent_type=archive.torrent_type,
                quality_json=archive.quality_json if isinstance(archive.quality_json, dict) else None,
            )
            category = archive.category
            alias_candidates.append(archive.release_alias)
            tags = genres_from_quality_json(
                archive.quality_json if isinstance(archive.quality_json, dict) else None
            )

        sibling_alias = self._db.scalar(
            select(TorrentArchive.release_alias)
            .where(
                TorrentArchive.release_id == pipeline.release_id,
                TorrentArchive.release_alias.isnot(None),
                TorrentArchive.release_alias != "",
            )
            .limit(1)
        )
        if isinstance(sibling_alias, str):
            alias_candidates.append(sibling_alias)

        if not tags:
            sibling = self._db.scalar(
                select(TorrentArchive)
                .where(
                    TorrentArchive.release_id == pipeline.release_id,
                    TorrentArchive.quality_json.isnot(None),
                )
                .order_by(TorrentArchive.id.desc())
                .limit(1)
            )
            if sibling is not None:
                tags = genres_from_quality_json(
                    sibling.quality_json if isinstance(sibling.quality_json, dict) else None
                )

        extra_alias = self._db.scalar(
            select(ExtraUrl.release_alias)
            .where(
                ExtraUrl.release_id == pipeline.release_id,
                ExtraUrl.enabled.is_(True),
            )
            .limit(1)
        )
        if isinstance(extra_alias, str):
            alias_candidates.append(extra_alias)

        comment = first_release_torrents_url(
            *alias_candidates,
            site_url=resolve_anilibria_site_url(),
        )
        from app.services.release_source import tags_for_release, release_is_offsite
        source_known = archive is not None and (
            getattr(archive, "backoffice_trackers", False) is True or
            isinstance(archive.quality_json, dict) and archive.quality_json.get("_source") in {"site", "backoffice"}
        )
        if source_known:
            tags = list(dict.fromkeys(tags + tags_for_release(self._db, pipeline.release_id)))
        if source_known and release_is_offsite(self._db, pipeline.release_id):
            from app.services.torrent_qb_meta import build_release_admin_url
            comment = build_release_admin_url(pipeline.release_id, get_setting_value(
                self._db, "anilibria_admin_url_template", settings.anilibria_admin_url_template))
        if comment is None:
            self._add_log(
                f"Pipeline {pipeline.id}: нет alias для comment "
                f"(release_id={pipeline.release_id}, torrent_id={pipeline.torrent_id})",
                "warning",
            )
        return rename, comment, category, tags

    def load_torrent_bytes_from_archive(self, pipeline: TorrentPipeline) -> bytes | None:
        """Берёт .torrent из локального архива (предпочтительно для slave)."""
        archive = self._db.scalar(
            select(TorrentArchive)
            .where(
                TorrentArchive.release_id == pipeline.release_id,
                TorrentArchive.torrent_id == pipeline.torrent_id,
                TorrentArchive.info_hash == pipeline.info_hash,
            )
            .order_by(TorrentArchive.id.desc()).limit(1)
        )
        if archive is None:
            return None
        path = TorrentArchiveService(self._db).resolve_file_path(archive)
        if not path.exists():
            return None
        passkey = resolve_anilibria_settings(self._db).passkey
        from app.services.release_source import release_is_offsite
        if release_is_offsite(self._db, pipeline.release_id):
            # Retry может первым обнаружить переход на админку до планового обхода.
            archive.backoffice_trackers = True
        from app.services.torrent_policy import prepare_archive_bytes
        return prepare_archive_bytes(archive, path.read_bytes(), passkey)

    def _get_master_api(self) -> qbittorrentapi.Client:
        if self._master_client is not None:
            return self._master_client
        master = self._get_qb_client("master")
        if master is None:
            raise RuntimeError("Не найден активный qBittorrent клиент с ролью master")
        qb = qbittorrentapi.Client(
            host=master.host,
            port=master.port,
            username=master.username,
            password=master.password_encrypted,
        )
        qb.auth_log_in()
        self._master_client = qb
        return qb

    def _get_slave_api(self) -> qbittorrentapi.Client:
        slave = self._get_qb_client("slave")
        if slave is None:
            raise RuntimeError("Не найден активный qBittorrent клиент с ролью slave")
        qb = qbittorrentapi.Client(
            host=slave.host,
            port=slave.port,
            username=slave.username,
            password=slave.password_encrypted,
        )
        qb.auth_log_in()
        return qb

    def classify_master_torrent(self, pipeline: TorrentPipeline) -> MasterTorrentState:
        """Статус торрента на master: complete / in_progress / missing."""
        self._master_observations.pop(pipeline.id, None)
        qb = self._get_master_api()
        torrents = qb.torrents_info(hashes=pipeline.info_hash)
        if not torrents:
            return "missing"
        torrent = torrents[0]
        state = str(getattr(torrent, "state", "") or "")
        if _qb_torrent_complete_state(state):
            self._master_observations[pipeline.id] = {
                "qb_state": state, "qb_progress": getattr(torrent, "progress", None),
            }
            return "complete"
        return "in_progress"

    def classify_slave_torrent(self, pipeline: TorrentPipeline) -> SlaveTorrentState:
        """Статус торрента на slave: complete / in_progress / missing."""
        qb = self._get_slave_api()
        torrents = qb.torrents_info(hashes=pipeline.info_hash)
        if not torrents:
            return "missing"
        torrent = torrents[0]
        state = str(getattr(torrent, "state", "") or "")
        if _qb_torrent_complete_state(state):
            return "complete"
        return "in_progress"

    def is_master_torrent_complete(self, pipeline: TorrentPipeline) -> bool:
        return self.classify_master_torrent(pipeline) == "complete"

    def get_master_ui_states(self, info_hashes: list[str]) -> dict[str, dict[str, Any]]:
        """Пакетный опрос master: hash → {key, label, progress, raw_state}."""
        return self._get_qb_ui_states(info_hashes, role="master")

    def get_slave_ui_states(self, info_hashes: list[str]) -> dict[str, dict[str, Any]]:
        """Пакетный опрос slave: hash → {key, label, progress, raw_state}."""
        return self._get_qb_ui_states(info_hashes, role="slave")

    def _get_qb_ui_states(
        self, info_hashes: list[str], *, role: Literal["master", "slave"]
    ) -> dict[str, dict[str, Any]]:
        labels = MASTER_UI_LABELS if role == "master" else SLAVE_UI_LABELS
        normalized = sorted({(h or "").strip().lower() for h in info_hashes if (h or "").strip()})
        if not normalized:
            return {}

        unavailable = {
            "key": "unavailable",
            "label": labels["unavailable"],
            "progress": None,
            "raw_state": None,
        }
        try:
            qb = self._get_master_api() if role == "master" else self._get_slave_api()
            torrents = qb.torrents_info(hashes="|".join(normalized))
        except Exception:
            return {h: dict(unavailable) for h in normalized}

        by_hash: dict[str, Any] = {}
        for torrent in torrents or []:
            raw_hash = str(getattr(torrent, "hash", "") or "").strip().lower()
            if not raw_hash:
                continue
            progress = float(getattr(torrent, "progress", 0.0) or 0.0)
            raw_state = str(getattr(torrent, "state", "") or "")
            key = map_qb_torrent_ui_state(raw_state, progress)
            by_hash[raw_hash] = {
                "key": key,
                "label": labels.get(key, key),
                "progress": progress,
                "raw_state": raw_state,
            }

        missing = {
            "key": "missing",
            "label": labels["missing"],
            "progress": None,
            "raw_state": None,
        }
        return {h: by_hash.get(h, missing) for h in normalized}

    def reconcile_with_master(
        self,
        *,
        load_torrent_bytes,
        verified_recovery: set[int] | None = None,
    ) -> dict[str, Any]:
        """Сверка pipeline без slave с master (пропущенный webhook).

        - complete → досылка на slave
        - in_progress → ждём callback
        - missing → cancelled
        - failed (connection-like) + торрент на master → recovery в master_added / slave
        """
        stats: dict[str, Any] = {
            "checked": 0,
            "sent_to_slave": 0,
            "waiting": 0,
            "cancelled": 0,
            "recovered": 0,
            "errors": 0,
            "details": [],
        }
        candidates = self.get_pipelines_awaiting_slave()
        failed_recoverable = self.get_failed_qb_wait_pipelines()
        for pipeline in failed_recoverable:
            stats["checked"] += 1
            if verified_recovery is not None and pipeline.id not in verified_recovery:
                stats["waiting"] += 1
                continue
            try:
                state = self.classify_master_torrent(pipeline)
                if state == "missing":
                    # Ещё нет на master — waiting_master_retry дошлёт add.
                    stats["waiting"] += 1
                    stats["details"].append(
                        {
                            "id": pipeline.id,
                            "hash": pipeline.info_hash,
                            "action": "failed_await_master_retry",
                        }
                    )
                    continue
                self.mark_master_added(pipeline)
                stats["recovered"] += 1
                if state == "in_progress":
                    stats["waiting"] += 1
                    stats["details"].append(
                        {
                            "id": pipeline.id,
                            "hash": pipeline.info_hash,
                            "action": "recovered_master_added",
                        }
                    )
                    continue
                candidates = [*candidates, pipeline]
            except Exception as exc:
                if should_wait_for_qb(exc):
                    stats["waiting"] += 1
                    stats["details"].append(
                        {
                            "id": pipeline.id,
                            "hash": pipeline.info_hash,
                            "action": "waiting_qb",
                            "error": str(exc),
                        }
                    )
                    continue
                stats["errors"] += 1
                stats["details"].append(
                    {
                        "id": pipeline.id,
                        "hash": pipeline.info_hash,
                        "action": "error",
                        "error": str(exc),
                    }
                )

        for pipeline in candidates:
            stats["checked"] += 1
            try:
                state = self.classify_master_torrent(pipeline)
                if state == "in_progress":
                    stats["waiting"] += 1
                    stats["details"].append(
                        {"id": pipeline.id, "hash": pipeline.info_hash, "action": "waiting"}
                    )
                    continue
                if state == "missing":
                    if self.recently_resumed_from_cancelled(pipeline):
                        stats["waiting"] += 1
                        stats["details"].append(
                            {
                                "id": pipeline.id,
                                "hash": pipeline.info_hash,
                                "action": "resume_grace",
                            }
                        )
                        continue
                    reason = "Торрент отсутствует на master (удалён) — pipeline cancelled"
                    self.mark_cancelled(pipeline, reason)
                    stats["cancelled"] += 1
                    stats["details"].append(
                        {"id": pipeline.id, "hash": pipeline.info_hash, "action": "cancelled"}
                    )
                    continue

                torrent_bytes = load_torrent_bytes(pipeline)
                if torrent_bytes is None:
                    raise RuntimeError("Нет .torrent в архиве и не удалось загрузить файл")
                updated = self.process_completion(pipeline, torrent_bytes)
                if updated.status == self.STATUS_CANCELLED:
                    stats["cancelled"] += 1
                    stats["details"].append(
                        {"id": pipeline.id, "hash": pipeline.info_hash, "action": "cancelled"}
                    )
                elif updated.status not in self._SLAVE_REACHED:
                    stats["waiting"] += 1
                    stats["details"].append(
                        {"id": pipeline.id, "hash": pipeline.info_hash, "action": "waiting_slave"}
                    )
                else:
                    stats["sent_to_slave"] += 1
                    stats["details"].append(
                        {"id": pipeline.id, "hash": pipeline.info_hash, "action": "sent_to_slave"}
                    )
            except (SourceCheckDeferred, MissingPasskey):
                stats["waiting"] += 1
            except Exception as exc:
                if should_wait_for_qb(exc):
                    stats["waiting"] += 1
                    stats["details"].append(
                        {
                            "id": pipeline.id,
                            "hash": pipeline.info_hash,
                            "action": "waiting_qb",
                            "error": str(exc),
                        }
                    )
                    continue
                stats["errors"] += 1
                stats["details"].append(
                    {
                        "id": pipeline.id,
                        "hash": pipeline.info_hash,
                        "action": "error",
                        "error": str(exc),
                    }
                )
                try:
                    self.mark_failed(pipeline, f"Reconcile: {exc}")
                except Exception:
                    self._db.rollback()
        return stats

    def get_cancelled_resume_candidates(
        self, pipeline_id: int | None = None
    ) -> list[TorrentPipeline]:
        """cancelled из‑за missing в qB; один кандидат на info_hash (последний id)."""
        if pipeline_id is not None:
            row = self._db.get(TorrentPipeline, pipeline_id)
            if (
                row is not None
                and row.status == self.STATUS_CANCELLED
                and is_qb_missing_cancel_reason(row.error)
            ):
                return [row]
            return []

        rows = list(
            self._db.scalars(
                select(TorrentPipeline)
                .where(
                    and_(
                        TorrentPipeline.status == self.STATUS_CANCELLED,
                        TorrentPipeline.error.is_not(None),
                        or_(
                            TorrentPipeline.error.ilike("%отсутствует на master%"),
                            TorrentPipeline.error.ilike("%отсутствует на slave%"),
                        ),
                        ~TorrentPipeline.error.ilike("%anilibria api%"),
                    )
                )
                .order_by(TorrentPipeline.id.asc())
            ).all()
        )
        by_hash: dict[str, TorrentPipeline] = {}
        for row in rows:
            if not is_qb_missing_cancel_reason(row.error):
                continue
            key = (row.info_hash or "").strip().lower() or f"id:{row.id}"
            by_hash[key] = row
        return sorted(by_hash.values(), key=lambda r: r.id)

    def recently_resumed_from_cancelled(
        self,
        pipeline: TorrentPipeline,
        *,
        within_minutes: int | None = None,
    ) -> bool:
        """True если недавний mark_* с details.resume_cancelled (grace против ложного cancel)."""
        minutes = RESUME_CANCEL_GRACE_MIN if within_minutes is None else within_minutes
        if minutes <= 0:
            return False
        threshold = utcnow() - timedelta(minutes=minutes)
        rows = self._db.scalars(
            select(PipelineEvent)
            .where(
                PipelineEvent.pipeline_id == pipeline.id,
                PipelineEvent.event_type.in_(("master_add", "slave_add", "status_change")),
                PipelineEvent.created_at >= threshold,
            )
            .order_by(PipelineEvent.id.desc())
            .limit(30)
        ).all()
        for event in rows:
            details = event.details_json if isinstance(event.details_json, dict) else {}
            if details.get("resume_cancelled"):
                return True
        return False

    def resume_cancelled_from_qb(
        self,
        *,
        load_torrent_bytes,
        pipeline_id: int | None = None,
    ) -> dict[str, Any]:
        """Вернуть cancelled (нет в qB) в работу, если торрент снова есть на master/slave."""
        stats: dict[str, Any] = {
            "checked": 0,
            "resumed": 0,
            "sent_to_slave": 0,
            "done": 0,
            "waiting": 0,
            "skipped": 0,
            "errors": 0,
            "details": [],
        }
        if pipeline_id is not None:
            pipeline = self._db.get(TorrentPipeline, pipeline_id)
            if pipeline is None:
                stats["errors"] += 1
                stats["details"].append(
                    {"id": pipeline_id, "action": "error", "error": "pipeline не найден"}
                )
                return stats
            if pipeline.status != self.STATUS_CANCELLED:
                stats["skipped"] += 1
                stats["details"].append(
                    {
                        "id": pipeline.id,
                        "hash": pipeline.info_hash,
                        "action": "skipped_not_cancelled",
                        "status": pipeline.status,
                    }
                )
                return stats
            if not is_qb_missing_cancel_reason(pipeline.error):
                stats["skipped"] += 1
                stats["details"].append(
                    {
                        "id": pipeline.id,
                        "hash": pipeline.info_hash,
                        "action": "skipped_not_qb_missing",
                    }
                )
                return stats
            candidates = [pipeline]
        else:
            candidates = self.get_cancelled_resume_candidates()

        claimed_hashes: set[str] = set()
        for pipeline in candidates:
            stats["checked"] += 1
            hash_key = (pipeline.info_hash or "").strip().lower()
            if hash_key and hash_key in claimed_hashes:
                stats["skipped"] += 1
                stats["details"].append(
                    {
                        "id": pipeline.id,
                        "hash": pipeline.info_hash,
                        "action": "skipped_duplicate_hash",
                    }
                )
                continue
            try:
                action = self._resume_one_cancelled(pipeline, load_torrent_bytes)
                stats["details"].append(
                    {"id": pipeline.id, "hash": pipeline.info_hash, "action": action}
                )
                if action in {
                    "recovered_master_added",
                    "sent_to_slave",
                    "waiting_slave",
                    "resumed_slave",
                    "done",
                }:
                    stats["resumed"] += 1
                    if hash_key:
                        claimed_hashes.add(hash_key)
                if action == "sent_to_slave":
                    stats["sent_to_slave"] += 1
                elif action == "done":
                    stats["done"] += 1
                if action in {
                    "waiting_slave",
                    "recovered_master_added",
                    "resumed_slave",
                    "waiting_qb",
                }:
                    stats["waiting"] += 1
                elif action.startswith("skipped_") or action == "still_missing":
                    stats["skipped"] += 1
            except Exception as exc:
                if should_wait_for_qb(exc):
                    stats["waiting"] += 1
                    stats["details"].append(
                        {
                            "id": pipeline.id,
                            "hash": pipeline.info_hash,
                            "action": "waiting_qb",
                            "error": str(exc),
                        }
                    )
                    continue
                stats["errors"] += 1
                stats["details"].append(
                    {
                        "id": pipeline.id,
                        "hash": pipeline.info_hash,
                        "action": "error",
                        "error": str(exc),
                    }
                )
                try:
                    self._db.refresh(pipeline)
                    self._record_event(
                        pipeline,
                        event_type="status_change",
                        message=f"Pipeline {pipeline.id}: resume cancelled не удался: {exc}",
                        from_status=pipeline.status,
                        to_status=pipeline.status,
                        details={"resume_cancelled": True, "error": str(exc)},
                        log_level="error",
                    )
                except Exception:
                    self._db.rollback()
        return stats

    def _other_active_pipeline(self, pipeline: TorrentPipeline) -> TorrentPipeline | None:
        normalized = (pipeline.info_hash or "").strip().lower()
        if not normalized:
            return None
        return self._db.scalar(
            select(TorrentPipeline)
            .where(
                TorrentPipeline.info_hash == normalized,
                TorrentPipeline.id != pipeline.id,
                TorrentPipeline.status.not_in(self._EXCLUDED_FROM_LATEST),
            )
            .order_by(TorrentPipeline.id.desc())
            .limit(1)
        )

    def _resume_one_cancelled(self, pipeline: TorrentPipeline, load_torrent_bytes) -> str:
        other = self._other_active_pipeline(pipeline)
        if other is not None:
            return "skipped_active_exists"

        slave_state: SlaveTorrentState = "missing"
        try:
            slave_state = self.classify_slave_torrent(pipeline)
        except Exception:
            slave_state = "missing"

        if slave_state in {"complete", "in_progress"}:
            self.mark_slave_added(
                pipeline,
                details={
                    "resume_cancelled": True,
                    "qb_role": "slave",
                    "slave_state": slave_state,
                },
            )
            self._enqueue_hash_torrent(pipeline)
            if slave_state == "complete":
                self.mark_done(
                    pipeline,
                    details={
                        "resume_cancelled": True,
                        "qb_role": "slave",
                        "slave_state": slave_state,
                    },
                )
                return "done"
            return "resumed_slave"

        master_state = self.classify_master_torrent(pipeline)
        if master_state == "missing":
            return "still_missing"

        self.mark_master_added(
            pipeline,
            details={"resume_cancelled": True, "qb_role": "master", "master_state": master_state},
        )
        if master_state == "in_progress":
            return "recovered_master_added"

        torrent_bytes = load_torrent_bytes(pipeline)
        if torrent_bytes is None:
            raise RuntimeError("Нет .torrent в архиве и не удалось загрузить файл")
        updated = self.process_completion(pipeline, torrent_bytes)
        if updated.status == self.STATUS_CANCELLED:
            return "still_missing"
        if updated.status not in self._SLAVE_REACHED:
            return "waiting_slave"
        if updated.status == self.STATUS_DONE:
            return "done"
        return "sent_to_slave"

    def _get_qb_client(self, role: str) -> QbClient | None:
        return self._db.scalar(select(QbClient).where(QbClient.role == role, QbClient.enabled.is_(True)).limit(1))
