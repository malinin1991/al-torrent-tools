"""Трекинг файлов торрента: upsert torrent_files, BLAKE3, diff A/B/C, TG."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import timedelta
from app.utils.datetime_fmt import utcnow
from pathlib import Path
from typing import Any

import qbittorrentapi
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import (
    DiskFileHash,
    FileChangeEvent,
    JobLog,
    QbClient,
    TorrentArchive,
    TorrentFile,
    TrackedRelease,
)
from app.services.file_hasher import clamp_hash_workers, hash_file_against_torrent, hash_paths_parallel
from app.services.file_relocations import (
    KIND_RELOCATED,
    FileRelocation,
    is_relocated_change,
    load_relocations,
    match_relocations,
)
from app.services.hevc_pairing import classify_archive_codec, rip_family_key
from app.services.torrent_archive import TorrentArchiveService
from app.services.torrent_files_meta import (
    QB_INCOMPLETE_SUFFIX,
    complete_path_for,
    extract_qb_content_path,
    extract_qb_file_priorities,
    extract_qb_file_progress,
    extract_qb_save_path,
    is_fuse_hidden_file,
    is_incomplete_path,
    is_junk_file,
    is_partial_only,
    is_under_media_root,
    normalize_rel_path,
    parse_torrent_file_list,
    path_exists_including_incomplete,
    resolve_full_path,
    resolve_media_root,
)
from app.services.runtime_settings import get_setting_value, resolve_anilibria_settings

logger = logging.getLogger(__name__)

# Догон TG только для свежих unnotified (не архивная история лет).
_UNNOTIFIED_EVENT_WINDOW = timedelta(days=30)

KIND_ADDED = "added"
KIND_REMOVED = "removed"
KIND_MODIFIED = "modified"
KIND_MISSING = "missing"
KIND_ORPHAN = "orphan"

EVENT_KINDS = frozenset({KIND_ADDED, KIND_REMOVED, KIND_MODIFIED, KIND_MISSING, KIND_ORPHAN, KIND_RELOCATED})

# Sticky UI-статусы на torrent_files (привязаны к торренту, не к диску).
UI_STATUS_NEW = "new"
UI_STATUS_OK = "ok"
UI_STATUS_CHANGED = "changed"
UI_STATUS_REMOVED = "removed"
UI_STATUS_CHECKING = "checking"

_STICKY_FINAL = frozenset({UI_STATUS_NEW, UI_STATUS_CHANGED})


@dataclass
class FileChange:
    kind: str
    relative_path: str | None = None
    full_path: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class UiStatusTransition:
    """Один переход sticky ui_status (для audit trail /pipeline/{id})."""

    relative_path: str
    from_status: str
    to_status: str
    phase: str  # sync_composition | hash_settle
    reason: str = ""
    content_hash_short: str | None = None


@dataclass
class TrackTorrentResult:
    files_upserted: int = 0
    hashed: int = 0
    gated: int = 0
    errors: int = 0
    changes: list[FileChange] = field(default_factory=list)
    skipped_reason: str | None = None
    ui_transitions: list[UiStatusTransition] = field(default_factory=list)
    # Только hash_settle (для hash_done); sync уже в отдельных ui_status events.
    hash_ui_transitions: list[UiStatusTransition] = field(default_factory=list)
    has_prior_version: bool = False
    prior_info_hash: str | None = None
    prior_archive_id: int | None = None
    unverified: dict[str, str] = field(default_factory=dict)


@dataclass
class _PreparedTrack:
    normalized_hash: str
    torrent_bytes: bytes
    archive: TorrentArchive | None
    skipped_reason: str | None = None


@dataclass
class _CompositionSync:
    result: TrackTorrentResult
    events: list[FileChangeEvent]
    # Есть ли предыдущая версия этого torrent_id (для сравнения new/ok/changed).
    has_prior_version: bool
    save_path: str | None
    content_path: str | None
    # Пути, которых не было в предыдущей версии → sticky «новый».
    first_seen_paths: set[str] = field(default_factory=set)
    # До sync в составе уже были ok/changed — mixed baseline (не partial backfill).
    baseline_had_known: bool = False
    prior_info_hash: str | None = None
    prior_archive_id: int | None = None
    ui_transitions: list[UiStatusTransition] = field(default_factory=list)
    relocations: dict[str, FileRelocation] = field(default_factory=dict)
    progress_by_index: dict[int, float] = field(default_factory=dict)


class FileTrackerService:
    def __init__(self, db: Session, job_id: int | None = None) -> None:
        self._db = db
        self._job_id = job_id

    def _log(self, message: str, level: str = "info") -> None:
        if self._job_id is None:
            logger.log(logging.INFO if level == "info" else logging.WARNING, message)
            return
        self._db.add(JobLog(job_id=self._job_id, level=level, message=message))
        self._db.commit()

    def _apply_hash_checking_overlay(
        self, rows: list[TorrentFile], *, active: bool, progress: dict[int, float] | None = None,
    ) -> None:
        """На время хеширования is_checking=True, затем учитываем .!qB и progress master.

        Sticky ui_status не трогаем. При снятии overlay обновляем media_present с диска.
        """
        now = utcnow()
        media_root = resolve_media_root()
        for row in rows:
            owner = self._job_id or 0
            if not active and getattr(row, "checking_job_id", None) not in (None, owner):
                continue
            row.checking_job_id = owner if active else None
            wanted = active or checking_flag_from_sources(
                getattr(row, "full_path", None),
                qb_progress=progress.get(row.file_index) if progress else None,
                selected=bool(getattr(row, "selected", True)),
            )
            dirty = apply_checking_flag(row, wanted)
            if not active:
                if apply_media_present(
                    row,
                    media_present_from_path(
                        getattr(row, "full_path", None), media_root=media_root
                    ),
                ):
                    dirty = True
            if dirty:
                row.updated_at = now
        self._db.commit()

    def sync_torrent_composition(
        self,
        *,
        info_hash: str,
        torrent_id: int,
        release_id: int,
        torrent_bytes: bytes | None = None,
        notify: bool = True,
    ) -> TrackTorrentResult:
        """Только состав: upsert torrent_files (без BLAKE3).

        На master_added вызывается с notify=False: UI видит «новый», но
        file_change_events НЕ пишем — иначе hash_torrent не найдёт новых
        added и Telegram молчит. Events + TG — в track_torrent / hash_torrent.
        """
        prepared = self._prepare_track(info_hash=info_hash, torrent_id=torrent_id, torrent_bytes=torrent_bytes)
        if prepared.skipped_reason:
            return TrackTorrentResult(skipped_reason=prepared.skipped_reason)
        # notify=False (early sync) → только строки torrent_files, без events.
        synced = self._sync_composition(
            normalized_hash=prepared.normalized_hash,
            torrent_id=torrent_id,
            release_id=release_id,
            torrent_bytes=prepared.torrent_bytes,
            persist_events=notify,
        )
        result = synced.result
        result.has_prior_version = bool(getattr(synced, "has_prior_version", False))
        result.prior_info_hash = getattr(synced, "prior_info_hash", None)
        result.prior_archive_id = getattr(synced, "prior_archive_id", None)
        result.ui_transitions = list(getattr(synced, "ui_transitions", None) or [])
        self._emit_ui_status_pipeline_event(
            info_hash=prepared.normalized_hash,
            torrent_id=torrent_id,
            phase="sync_composition",
            transitions=result.ui_transitions,
            has_prior_version=result.has_prior_version,
            prior_info_hash=result.prior_info_hash,
            prior_archive_id=result.prior_archive_id,
        )
        if synced.events and notify:
            self._maybe_notify_telegram(
                release_id=release_id,
                torrent_id=torrent_id,
                events=synced.events,
                archive=prepared.archive,
                baseline=not result.has_prior_version
                and not bool(getattr(synced, "baseline_had_known", False)),
            )
        return result

    def track_torrent(
        self,
        *,
        info_hash: str,
        torrent_id: int,
        release_id: int,
        torrent_bytes: bytes | None = None,
        hash_selected_only: bool = True,
        notify: bool = True,
    ) -> TrackTorrentResult:
        """Upsert состава, хеш выбранных файлов, запись событий изменений."""
        try:
            return self._track_torrent(
                info_hash=info_hash, torrent_id=torrent_id, release_id=release_id,
                torrent_bytes=torrent_bytes, hash_selected_only=hash_selected_only, notify=notify,
            )
        except Exception:
            self._db.rollback()
            try:
                from app.services.qb_inventory import recover_hash_checks
                recover_hash_checks(self._db, finished_job=self._job_id or 0, info_hash=info_hash)
            except Exception:
                self._db.rollback()
                logger.exception("Восстановление проверки %s отложено", info_hash)
            raise

    def _track_torrent(
        self,
        *,
        info_hash: str,
        torrent_id: int,
        release_id: int,
        torrent_bytes: bytes | None = None,
        hash_selected_only: bool = True,
        notify: bool = True,
    ) -> TrackTorrentResult:
        """Upsert состава, хеш выбранных файлов, запись событий изменений."""
        prepared = self._prepare_track(info_hash=info_hash, torrent_id=torrent_id, torrent_bytes=torrent_bytes)
        if prepared.skipped_reason:
            return TrackTorrentResult(skipped_reason=prepared.skipped_reason)

        synced = self._sync_composition(
            normalized_hash=prepared.normalized_hash,
            torrent_id=torrent_id,
            release_id=release_id,
            torrent_bytes=prepared.torrent_bytes,
        )
        result = synced.result
        result.has_prior_version = bool(getattr(synced, "has_prior_version", False))
        result.prior_info_hash = getattr(synced, "prior_info_hash", None)
        result.prior_archive_id = getattr(synced, "prior_archive_id", None)
        result.ui_transitions = list(getattr(synced, "ui_transitions", None) or [])
        self._emit_ui_status_pipeline_event(
            info_hash=prepared.normalized_hash,
            torrent_id=torrent_id,
            phase="sync_composition",
            transitions=result.ui_transitions,
            has_prior_version=result.has_prior_version,
            prior_info_hash=result.prior_info_hash,
            prior_archive_id=result.prior_archive_id,
        )
        save_path = synced.save_path
        content_path = synced.content_path
        first_seen_paths = set(getattr(synced, "first_seen_paths", None) or set())
        has_prior_version = result.has_prior_version
        relocations = dict(getattr(synced, "relocations", None) or {})
        relocation_changes: list[FileChange] = []
        relocation_events: list[FileChangeEvent] = []

        media_root = resolve_media_root()
        hash_phase_changes: list[FileChange] = []
        hash_transitions: list[UiStatusTransition] = []

        # Diff B/C: хеш и missing для выбранных
        rows = list(
            self._db.scalars(
                select(TorrentFile).where(TorrentFile.info_hash == prepared.normalized_hash)
            ).all()
        )
        rows_by_rel = {row.relative_path: row for row in rows}
        current_paths = set(rows_by_rel)
        current_full_paths = {row.relative_path: row.full_path for row in rows}
        # Пока идёт hash_torrent — overlay «проверка» в БД (UI/HEVC без обхода диска).
        self._apply_hash_checking_overlay(rows, active=True)

        # Хеши предыдущей версии этого torrent_id (rel → content_hash) до перезаписи диска.
        prior_hash = result.prior_info_hash or self._prior_version_hash(
            torrent_id=torrent_id,
            current_hash=prepared.normalized_hash,
            release_id=release_id,
        )
        prior_hash_by_rel = self._prior_version_hashes(prior_hash=prior_hash or "")
        prior_files = self._prior_version_files(prior_hash=prior_hash) if prior_hash else {}
        relocation_hash_by_rel = prior_hash_by_rel
        new_fulls = {
            self._canonical_full_path(full) for full in current_full_paths.values() if full
        }
        if any(
            rel not in current_paths and full and self._canonical_full_path(full) in new_fulls
            for rel, full in prior_files.items()
        ):
            from app.services.relocation_prior import load_prior_content_hashes

            # При том же absolute path legacy cache мог уже описывать новую
            # версию; перенос доказывает только сохранённый version snapshot.
            relocation_hash_by_rel = load_prior_content_hashes(
                self._db, prior_hash=prior_hash or "", prior_files=prior_files,
                exclude_disk_paths=new_fulls,
            )
        is_baseline = not has_prior_version
        settled_rels: set[str] = set()
        progress = dict(getattr(synced, "progress_by_index", {}))
        from app.services.job_runner import JobStopRequested

        try:
            path_to_rel, verified_neighbors = self._hash_selected_files(
                rows, result, prepared=prepared, media_root=media_root,
                selected_only=hash_selected_only, progress=progress, full_paths=current_full_paths,
            )
            for rel, reason in result.unverified.items():
                if reason == "missing":
                    hash_phase_changes.append(FileChange(
                        kind=KIND_MISSING, relative_path=rel, full_path=current_full_paths[rel],
                    ))
            hashed_rows = {
                rel: self._db.scalar(
                    select(DiskFileHash).where(DiskFileHash.full_path == full).limit(1)
                )
                for full, rel in path_to_rel.items()
            }
            # После ошибки чтения в disk_file_hashes может остаться хеш старого файла.
            current_hashes = {}
            for full, rel in path_to_rel.items():
                content = self._verified_content_hash(
                    hashed_rows[rel], full, rows_by_rel[rel], verified_neighbors.get(rel),
                )
                if content:
                    current_hashes[rel] = content
                else:
                    result.unverified[rel] = "stale_or_missing_hash"
            confirmed: dict[str, FileRelocation] = {}
            if prior_hash:
                confirmed = match_relocations(
                    prior_info_hash=prior_hash,
                    prior_files=prior_files,
                    prior_hashes=relocation_hash_by_rel,
                    current_paths=current_paths,
                    current_hashes=current_hashes,
                    current_full_paths=current_full_paths,
                )
            elif current_hashes:
                from app.services.relocation_prior import find_relocation_prior

                prior_archive, confirmed = find_relocation_prior(
                    self._db,
                    torrent_id=torrent_id,
                    current_hash=prepared.normalized_hash,
                    release_id=release_id,
                    current_paths=current_paths,
                    current_hashes=current_hashes,
                    current_full_paths=current_full_paths,
                )
                if prior_archive is not None:
                    prior_hash = prior_archive.info_hash.strip().lower()
                    has_prior_version = result.has_prior_version = True
                    result.prior_info_hash = prior_hash
                    result.prior_archive_id = prior_archive.id
                    is_baseline = False
                    prior_files = self._prior_version_files(prior_hash=prior_hash)
                    # Не читаем legacy disk hash после перезаписи текущего пути.
                    from app.services.relocation_prior import load_prior_content_hashes

                    prior_hash_by_rel = load_prior_content_hashes(
                        self._db, prior_hash=prior_hash, prior_files=prior_files,
                        exclude_disk_paths={full for full in current_full_paths.values() if full},
                    )
                    first_seen_paths = current_paths - set(prior_files)
                    for old_rel in set(prior_files) - current_paths:
                        hash_phase_changes.append(FileChange(
                            kind=KIND_REMOVED, relative_path=old_rel,
                            full_path=prior_files[old_rel],
                        ))
            for rel, proof in confirmed.items():
                if rel not in relocations:
                    relocation_changes.append(FileChange(
                        kind=KIND_RELOCATED, relative_path=rel,
                        full_path=proof.full_path, details=proof.details,
                    ))
                    relocations[rel] = proof
            first_seen_paths.difference_update(relocations)
            for rel, proof in relocations.items():
                prior_hash_by_rel[rel] = proof.content_hash

            for rel, new_content in current_hashes.items():
                full = current_full_paths[rel]
                new_row = hashed_rows[rel]
                file_row = rows_by_rel[rel]
                # ok/changed только vs хеш prior-версии. Без prior — не сравниваем с диском.
                prior_content = (
                    (prior_hash_by_rel.get(rel) or "") if has_prior_version else ""
                )
                first_seen = rel in first_seen_paths
                # Путь достоверно был в prior только при непустом составе и не first_seen.
                path_in_prior = has_prior_version and not first_seen
                mismatch = bool(prior_content and new_content and new_content != prior_content)
                matched = bool(prior_content and new_content and new_content == prior_content)
                if mismatch:
                    hash_phase_changes.append(
                        FileChange(
                            kind=KIND_MODIFIED,
                            relative_path=rel,
                            full_path=full,
                            details={"old_hash": prior_content, "new_hash": new_content},
                        )
                    )
                before = (file_row.ui_status or "").strip().lower()
                self._settle_ui_status(
                    file_row,
                    first_seen=first_seen,
                    mismatch=mismatch,
                    matched=matched,
                    is_baseline=is_baseline,
                    path_in_prior=path_in_prior,
                )
                after = (file_row.ui_status or "").strip().lower()
                reason = (
                    "folder_relocated"
                    if rel in confirmed and matched
                    else "hash_mismatch"
                    if mismatch
                    else "hash_match"
                    if matched
                    else "first_seen"
                    if first_seen
                    else "hash_settle"
                )
                tr = self._note_ui_transition(
                    relative_path=rel,
                    from_status=before,
                    to_status=after,
                    phase="hash_settle",
                    reason=reason,
                    content_hash=new_content,
                )
                if tr is not None:
                    hash_transitions.append(tr)
                from app.services.automatic_encoder import record_readiness
                record_readiness(self._db, file_row, new_row, job_id=self._job_id,
                                 prior_info_hash=prior_hash,
                                 confirmed=bool(is_baseline or first_seen or mismatch or matched))
                settled_rels.add(rel)
            if relocation_changes:
                # Доказательство и new→ok сохраняются в одной транзакции.
                relocation_events = self._persist_events(
                    release_id=release_id, torrent_id=torrent_id,
                    info_hash=prepared.normalized_hash,
                    changes=self._filter_duplicate_changes(
                        torrent_id=torrent_id, info_hash=prepared.normalized_hash,
                        changes=relocation_changes,
                    ),
                )
        except JobStopRequested:
            self._apply_hash_checking_overlay(rows, active=False, progress=progress)
            raise

        # Первый торрент: после hash-settle добавления остаются new (финальный статус версии).
        # Unselected / без пути / missing: settle без mismatch не трогает sticky new.
        # .!qB не трогаем: provisional уже выставлен.
        if is_baseline:
            for row in rows:
                if row.relative_path in settled_rels:
                    continue
                if row.full_path and is_incomplete_path(Path(row.full_path)):
                    continue
                before = (row.ui_status or "").strip().lower()
                self._settle_ui_status(
                    row,
                    first_seen=False,
                    mismatch=False,
                    matched=False,
                    is_baseline=True,
                )
                after = (row.ui_status or "").strip().lower()
                tr = self._note_ui_transition(
                    relative_path=row.relative_path or "",
                    from_status=before,
                    to_status=after,
                    phase="hash_settle",
                    reason="baseline_settle",
                )
                if tr is not None:
                    hash_transitions.append(tr)
            self._db.commit()
        elif path_to_rel:
            self._db.commit()

        # После settle оставляем overlay для неполных файлов и progress < 1.
        self._apply_hash_checking_overlay(rows, active=False, progress=progress)

        result.hash_ui_transitions = list(hash_transitions)
        if hash_transitions:
            self._emit_ui_status_pipeline_event(
                info_hash=prepared.normalized_hash,
                torrent_id=torrent_id,
                phase="hash_settle",
                transitions=hash_transitions,
                has_prior_version=has_prior_version,
                prior_info_hash=result.prior_info_hash,
                prior_archive_id=result.prior_archive_id,
            )

        # Orphan только под корнем контента торрента (не общий save_path года).
        # Пути других активных торрентов того же release_id — siblings, не orphan.
        known_paths = {r.full_path for r in rows if r.full_path}
        known_paths.update(
            self._canonical_full_path(proof.prior_full_path)
            for proof in relocations.values() if proof.prior_full_path
        )
        known_paths |= self._sibling_full_paths(
            release_id=release_id,
            current_hash=prepared.normalized_hash,
        )
        orphan_root = resolve_orphan_scan_root(
            save_path=save_path,
            content_path=content_path,
            known_full_paths=known_paths,
            media_root=media_root,
        )
        if orphan_root is not None:
            hash_phase_changes.extend(
                self._find_orphans_under_root(
                    root=orphan_root,
                    known_full_paths=known_paths,
                    media_root=media_root,
                )
            )

        hash_phase_changes = [change for change in hash_phase_changes if not is_relocated_change(change, relocations)]
        result.changes = [change for change in result.changes if not is_relocated_change(change, relocations)]
        result.changes.extend(relocation_changes)
        result.changes.extend(hash_phase_changes)
        filtered_changes = self._filter_duplicate_changes(
            torrent_id=torrent_id,
            info_hash=prepared.normalized_hash,
            changes=hash_phase_changes,
        )
        hash_events = self._persist_events(
            release_id=release_id,
            torrent_id=torrent_id,
            info_hash=prepared.normalized_hash,
            changes=filtered_changes,
        )
        # Одно уведомление на прогон:
        # - чистый baseline (нет prior и не mixed) → сводка «файлы в базе»
        # - prior или mixed (уже были ok/changed) → «изменения файлов» (➕ новый эпизод)
        all_events = list(synced.events) + list(hash_events) + list(relocation_events)
        # Early sync и неполные проходы уже могли записать изменения без отправки.
        pending = self._unnotified_events(
            torrent_id=torrent_id,
            info_hash=prepared.normalized_hash,
            kinds={KIND_ADDED, KIND_REMOVED, KIND_MODIFIED},
        )
        seen_ids = {ev.id for ev in all_events if getattr(ev, "id", None) is not None}
        for ev in pending:
            if ev.id not in seen_ids:
                all_events.append(ev)
                seen_ids.add(ev.id)
        all_events = [
            event for event in all_events
            if event.kind != KIND_RELOCATED and not is_relocated_change(event, relocations)
        ]
        if notify and all_events and not result.unverified:
            self._maybe_notify_telegram(
                release_id=release_id,
                torrent_id=torrent_id,
                events=all_events,
                archive=prepared.archive,
                baseline=not has_prior_version
                and not bool(getattr(synced, "baseline_had_known", False)),
            )
        return result

    def _hash_selected_files(
        self, rows: list[TorrentFile], result: TrackTorrentResult, *,
        prepared: _PreparedTrack, media_root: Path, selected_only: bool, progress: dict[int, float],
        full_paths: dict[str, str | None],
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Дожидаемся только отставших файлов, не повторяя sync и не теряя prior."""
        from app.services.job_runner import JobStopRequested, is_stop_requested
        from app.services.qb_inventory import fetch_master_file_progress

        def stopped() -> bool:
            return self._job_id is not None and is_stop_requested(self._db, self._job_id)

        workers = clamp_hash_workers(
            get_setting_value(self._db, "file_hash_workers", str(settings.file_hash_workers))
        )
        pending = [row for row in rows if not selected_only or row.selected]
        total = len(pending)
        skipped = [
            row.relative_path for row in rows
            if selected_only and not row.selected and row.relative_path not in result.unverified
        ]
        if skipped:
            self._log(f"hash_torrent: не выбраны на master={len(skipped)} {skipped[:10]!r}")
        checked: dict[str, str] = {}
        # Пока читаем большие MKV, qB может закончить переименование других файлов.
        # Более долгие задержки обрабатывает waiting_slave_retry.
        for attempt in (1, 2):
            if not pending:
                break
            if stopped():
                raise JobStopRequested()
            if attempt == 2 and "progress" in result.unverified.values():
                progress.update(fetch_master_file_progress(self._db, prepared.normalized_hash) or {})

            batch: dict[str, str] = {}
            deferred = []
            for row in pending:
                rel = row.relative_path
                full, reason = self._hash_path(row, media_root, progress)
                if full is None:
                    result.unverified[rel] = reason
                    if reason in {"missing", "partial", "qb_neighbor", "size", "progress", "stat_error"}:
                        deferred.append(row)
                    continue
                if full in checked or full in batch:
                    result.unverified[rel] = "duplicate_path"
                    continue
                result.unverified.pop(rel, None)
                batch[full] = rel
            pending = deferred
            if result.unverified:
                self._log(
                    f"hash_torrent: проход {attempt}, отложено={len(result.unverified)} "
                    f"{list(result.unverified.items())[:10]!r}", "warning",
                )
            if not batch:
                continue
            self._log(f"hash_torrent: хеширование files={len(batch)}, workers={workers}", "debug")
            stats = hash_paths_parallel(
                self._db, [Path(full) for full in batch], workers=workers,
                log_fn=lambda msg: self._log(msg, "info"), should_stop=stopped,
                progress_total=total, progress_start=result.hashed + result.gated,
            )
            result.hashed += stats["hashed"]
            result.gated += stats["gated"]
            result.errors += stats.get("errors", 0)
            if stats.get("stopped"):
                raise JobStopRequested()
            checked.update(batch)

        # После второго прохода рядом с MKV может оставаться чужой .!qB.
        # Даже при progress=1 обычный файл может быть от предыдущей версии.
        verified_neighbors: dict[str, str] = {}
        neighbors = [rel for rel, reason in result.unverified.items() if reason == "qb_neighbor"]
        for rel in neighbors:
            if stopped():
                raise JobStopRequested()
            if full_paths[rel] in checked:
                result.unverified[rel] = "duplicate_path"
                continue
            try:
                proof = hash_file_against_torrent(
                    self._db, torrent_bytes=prepared.torrent_bytes, info_hash=prepared.normalized_hash,
                    relative_path=rel, full_paths=full_paths, media_root=media_root,
                )
            except (OSError, ValueError) as exc:
                self._log(f"hash_torrent: не удалось проверить куски {rel}: {exc}", "warning")
                continue
            if proof is not None:
                checked[proof.full_path] = rel
                verified_neighbors[rel] = proof.content_hash
                result.hashed += 1
                result.unverified.pop(rel)
                self._log(f"hash_torrent: {rel} совпадает с .torrent при соседнем .!qB")
        return checked, verified_neighbors

    @staticmethod
    def _hash_path(
        row: TorrentFile, media_root: Path, progress: dict[int, float],
    ) -> tuple[str | None, str]:
        if not row.full_path:
            return None, "no_path"
        if progress and progress.get(row.file_index, 1.0) < 1:
            return None, "progress"
        try:
            path = Path(row.full_path).resolve()
            if not is_under_media_root(path, media_root=media_root):
                return None, "outside_root"
            if not path_exists_including_incomplete(path):
                return None, "missing"
            if not path.is_file() or path.name.endswith(QB_INCOMPLETE_SUFFIX):
                return None, "partial"
            size = getattr(row, "size", None)
            if size is not None and path.stat().st_size != size:
                return None, "size"
            if is_incomplete_path(path):
                return None, "qb_neighbor"
            return str(path), ""
        except OSError:
            return None, "stat_error"

    @staticmethod
    def _verified_content_hash(
        disk: Any, full_path: str, file: TorrentFile, verified_neighbor: str | None = None,
    ) -> str:
        """Для сравнения версий и переноса нужен актуальный BLAKE3 готового файла."""
        if disk is None or getattr(disk, "hash_algo", None) != "blake3":
            return ""
        content = getattr(disk, "content_hash", None)
        if not isinstance(content, str) or not content:
            return ""
        path = Path(full_path)
        try:
            if not path.is_file() or path.name.endswith(QB_INCOMPLETE_SUFFIX):
                return ""
            if verified_neighbor is not None and content != verified_neighbor:
                return ""
            if verified_neighbor is None and is_incomplete_path(path):
                return ""
            stat = path.stat()
            if disk.size != stat.st_size or disk.mtime != stat.st_mtime:
                return ""
            if getattr(file, "size", None) is not None and file.size != stat.st_size:
                return ""
        except OSError:
            return ""
        return content.strip().lower()

    @staticmethod
    def _settle_ui_status(
        row: TorrentFile,
        *,
        first_seen: bool,
        mismatch: bool,
        matched: bool,
        is_baseline: bool = False,
        path_in_prior: bool | None = None,
    ) -> None:
        """Sticky ui_status относительно ПРЕДЫДУЩЕЙ версии торрента.

        - new — файл добавлен ЭТОЙ версией (не было в prior) → финальный
        - changed — хеш разошёлся с прошлой версией → финальный
        - ok — файл был в прошлой версии и хеш совпал
        - первый торрент (нет prior): все — new; после hash остаются new

        Ложный sticky new (путь был в непустом prior) можно исправить в ok/changed.
        Пустой/неизвестный состав prior → не лечим new (path_in_prior=False).
        """
        current = (row.ui_status or "").strip().lower()
        # path_in_prior: путь достоверно был в непустом составе prior.
        # None → выводим из first_seen=False (legacy callers / тесты с известным prior).
        in_prior = (not first_seen) if path_in_prior is None else bool(path_in_prior)
        if is_baseline:
            # Нет prior: все добавления этой версии — new. Disk≠prior → не «changed».
            if current == UI_STATUS_NEW:
                return
            if current != UI_STATUS_CHANGED:
                row.ui_status = UI_STATUS_OK
            return
        # changed относительно prior — финальный, не понижаем.
        if current == UI_STATUS_CHANGED:
            return
        # Подлинный new (файла не было в prior / состав prior неизвестен) — финальный.
        if current == UI_STATUS_NEW and first_seen:
            return
        if first_seen:
            row.ui_status = UI_STATUS_NEW
            return
        if mismatch and in_prior:
            row.ui_status = UI_STATUS_CHANGED
            return
        if matched and in_prior:
            row.ui_status = UI_STATUS_OK
            return
        # Нет hash-данных: ложный sticky new только если путь реально был в prior.
        if current == UI_STATUS_NEW and in_prior:
            row.ui_status = UI_STATUS_OK
            return
        # Иначе оставляем текущий статус как есть (в т.ч. new при пустом prior).

    def _prior_version_archive(
        self,
        *,
        torrent_id: int,
        current_hash: str,
        release_id: int | None = None,
        current_paths: set[str] | None = None,
    ) -> TorrentArchive | None:
        """Предыдущая версия для sticky: сначала тот же torrent_id, иначе release.

        1) Самая свежая другая версия того же torrent_id с непустым составом.
        2) Если AniLibria выдал новый torrent_id на republish — на том же
           release_id ищем архив той же codec/rip family с пересечением
           exact relative_path (не sibling AVC↔HEVC).
        """
        normalized = (current_hash or "").strip().lower()
        by_torrent = self._prior_archive_same_torrent_id(
            torrent_id=torrent_id, release_id=release_id, normalized_current=normalized
        )
        if by_torrent is not None:
            return by_torrent
        if release_id is None or not current_paths:
            return None
        return self._prior_archive_same_release(
            release_id=release_id,
            normalized_current=normalized,
            current_paths={normalize_rel_path(p) for p in current_paths if p},
        )

    @staticmethod
    def _earlier_archives(candidates, normalized_current):
        # ID архива задаёт порядок локальных версий (как в relocation_prior).
        # До первого сохранения текущего архива доступны только прежние строки.
        current = next((a for a in candidates if (getattr(a, "info_hash", "") or "").strip().lower() == normalized_current), None)
        if current is None:
            return candidates
        codec, family = FileTrackerService._sticky_rip_identity(current)
        return [
            a for a in candidates if a.id < current.id
            and FileTrackerService._same_sticky_rip_family(
                current_codec=codec, current_family=family, candidate=a,
            )
        ]

    def _prior_archive_same_torrent_id(
        self, *, torrent_id: int, release_id: int | None, normalized_current: str
    ) -> TorrentArchive | None:
        stmt = select(TorrentArchive).where(TorrentArchive.torrent_id == torrent_id)
        if release_id is not None:
            stmt = stmt.where(TorrentArchive.release_id == release_id)
        candidates = self._db.scalars(stmt.order_by(TorrentArchive.id.desc())).all()
        return self._pick_prior_archive_with_files(
            self._earlier_archives(candidates, normalized_current), normalized_current=normalized_current
        )

    @staticmethod
    def _sticky_rip_identity(
        archive: Any,
    ) -> tuple[str | None, str]:
        """(codec family, rip_family_key) для фильтра sticky prior."""
        qj = getattr(archive, "quality_json", None)
        quality_json = qj if isinstance(qj, dict) else None
        torrent_type = getattr(archive, "torrent_type", None)
        if torrent_type is not None and not isinstance(torrent_type, str):
            torrent_type = None
        codec = classify_archive_codec(quality_json=quality_json, torrent_type=torrent_type)
        family = rip_family_key(quality_json=quality_json, torrent_type=torrent_type)
        return codec, family

    @staticmethod
    def _same_sticky_rip_family(
        *,
        current_codec: str | None,
        current_family: str,
        candidate: Any,
    ) -> bool:
        """True если кандидат — та же codec/rip family (не opposite-codec sibling).

        Fail closed both ways: известный codec с одной стороны и неизвестный с
        другой → не same family (иначе AVC/HEVC мог бы ошибочно сматчиться).
        Оба неизвестны — решают family-ключи.
        """
        cand_codec, cand_family = FileTrackerService._sticky_rip_identity(candidate)
        if current_codec is None:
            if cand_codec is not None:
                return False
        elif cand_codec is None:
            return False
        elif current_codec != cand_codec:
            return False
        if current_family and cand_family and current_family != cand_family:
            return False
        return True

    @staticmethod
    def _release_prior_rank(
        archive: Any,
        *,
        overlap: int,
        current_family: str,
    ) -> tuple[int, int, int, int]:
        """Ключ сортировки release-prior: больше = лучше.

        1) совпадение rip_family (если известно)
        2) историческая/superseded версия важнее активного parallel torrent_id
        3) больше exact path overlap
        4) более свежий archive.id (уже учтён порядком обхода при tie)
        """
        _codec, cand_family = FileTrackerService._sticky_rip_identity(archive)
        family_match = (
            1
            if (not current_family or not cand_family or current_family == cand_family)
            else 0
        )
        superseded = bool(getattr(archive, "superseded", False))
        api_present = bool(getattr(archive, "api_present", True))
        # Активный другой torrent_id (не superseded) — хуже, чем история той же линии.
        historical = 1 if superseded or not api_present else 0
        return (family_match, historical, overlap, int(getattr(archive, "id", 0) or 0))

    def _prior_archive_same_release(
        self,
        *,
        release_id: int,
        normalized_current: str,
        current_paths: set[str],
    ) -> TorrentArchive | None:
        if not current_paths:
            return None
        candidates = list(
            self._db.scalars(
                select(TorrentArchive)
                .where(TorrentArchive.release_id == release_id)
                .order_by(TorrentArchive.id.desc())
            ).all()
        )
        current_family = ""
        for row in candidates:
            h = getattr(row, "info_hash", None)
            if not isinstance(h, str):
                continue
            if h.strip().lower() == normalized_current:
                _, current_family = self._sticky_rip_identity(row)
                break

        normalized_by_hash: dict[str, TorrentArchive] = {}
        ordered_hashes: list[str] = []
        for row in self._earlier_archives(candidates, normalized_current):
            h = getattr(row, "info_hash", None)
            if not isinstance(h, str):
                continue
            h = h.strip().lower()
            if not h or h == normalized_current or h in normalized_by_hash:
                continue
            normalized_by_hash[h] = row
            ordered_hashes.append(h)
        if not ordered_hashes:
            return None
        files_by_hash: dict[str, set[str]] = {h: set() for h in ordered_hashes}
        for row in self._db.scalars(
            select(TorrentFile).where(TorrentFile.info_hash.in_(ordered_hashes))
        ).all():
            h = (getattr(row, "info_hash", None) or "").strip().lower()
            rel = getattr(row, "relative_path", None)
            if h in files_by_hash and rel:
                files_by_hash[h].add(normalize_rel_path(rel))
        best: TorrentArchive | None = None
        best_rank: tuple[int, int, int, int] | None = None
        for prior_hash in ordered_hashes:
            paths = files_by_hash.get(prior_hash) or set()
            if not paths:
                continue
            overlap = len(paths & current_paths)
            if overlap <= 0:
                continue
            archive = normalized_by_hash[prior_hash]
            rank = self._release_prior_rank(
                archive, overlap=overlap, current_family=current_family
            )
            if best_rank is None or rank > best_rank:
                best_rank = rank
                best = archive
        # Нужно реальное пересечение путей — иначе это другой рип/папка.
        return best

    def _pick_prior_archive_with_files(
        self,
        candidates: list[TorrentArchive],
        *,
        normalized_current: str,
    ) -> TorrentArchive | None:
        """Свежий prior с составом; пустой состав пропускаем; иначе самый свежий."""
        normalized_by_hash: dict[str, TorrentArchive] = {}
        ordered_hashes: list[str] = []
        for row in candidates:
            h = getattr(row, "info_hash", None)
            if not isinstance(h, str):
                continue
            h = h.strip().lower()
            if not h or h == normalized_current or h in normalized_by_hash:
                continue
            normalized_by_hash[h] = row
            ordered_hashes.append(h)
        if not ordered_hashes:
            return None
        with_files = {
            (row or "").strip().lower()
            for row in self._db.scalars(
                select(TorrentFile.info_hash)
                .where(TorrentFile.info_hash.in_(ordered_hashes))
                .distinct()
            ).all()
            if isinstance(row, str) and row
        }
        for prior_hash in ordered_hashes:
            if prior_hash in with_files:
                return normalized_by_hash[prior_hash]
        # Состава ни у кого нет — всё равно вернём самый свежий
        # (has_prior=True, paths пустые → не лечим sticky new).
        return normalized_by_hash[ordered_hashes[0]]

    def _prior_version_hash(
        self,
        *,
        torrent_id: int,
        current_hash: str,
        release_id: int | None = None,
        current_paths: set[str] | None = None,
    ) -> str | None:
        """info_hash предыдущей версии (тот же torrent_id или release fallback)."""
        prior = self._prior_version_archive(
            torrent_id=torrent_id,
            current_hash=current_hash,
            release_id=release_id,
            current_paths=current_paths,
        )
        if prior is None:
            return None
        return (prior.info_hash or "").strip().lower() or None

    def _sibling_full_paths(self, *, release_id: int, current_hash: str) -> set[str]:
        """full_path состава других активных торрентов того же release_id."""
        current = (current_hash or "").strip().lower()
        rows = list(
            self._db.scalars(
                select(TorrentArchive).where(
                    TorrentArchive.release_id == release_id,
                    TorrentArchive.api_present.is_(True),
                    TorrentArchive.superseded.is_(False),
                )
            ).all()
        )
        # Тестовые MagicMock side_effect могут отдать «чужие» строки без info_hash.
        if rows and not hasattr(rows[0], "info_hash"):
            return set()
        sibling_hashes = [
            key
            for row in rows
            if (key := (getattr(row, "info_hash", None) or "").strip().lower())
            and key != current
        ]
        if not sibling_hashes:
            return set()
        paths: set[str] = set()
        for full in self._db.scalars(
            select(TorrentFile.full_path).where(
                TorrentFile.info_hash.in_(sibling_hashes),
                TorrentFile.full_path.is_not(None),
            )
        ).all():
            if isinstance(full, str) and full:
                paths.add(full)
        return paths

    @staticmethod
    def _note_ui_transition(
        *,
        relative_path: str,
        from_status: str,
        to_status: str,
        phase: str,
        reason: str = "",
        content_hash: str | None = None,
    ) -> UiStatusTransition | None:
        fr = (from_status or "").strip().lower()
        to = (to_status or "").strip().lower()
        if not relative_path or fr == to:
            return None
        # (create)→status — нужен audit на /pipeline/{id} (ранний sync / master_add).
        short = None
        if content_hash:
            short = (content_hash or "").strip().lower()[:12] or None
        return UiStatusTransition(
            relative_path=relative_path,
            from_status=fr or "(empty)",
            to_status=to or "(empty)",
            phase=phase,
            reason=reason,
            content_hash_short=short,
        )

    def _emit_ui_status_pipeline_event(
        self,
        *,
        info_hash: str,
        torrent_id: int,
        phase: str,
        transitions: list[UiStatusTransition],
        has_prior_version: bool,
        prior_info_hash: str | None,
        prior_archive_id: int | None,
    ) -> None:
        """Пишет audit trail ui_status на /pipeline/{id} (если пайплайн найден)."""
        if not transitions:
            return
        normalized = (info_hash or "").strip().lower()
        if not normalized:
            return
        try:
            from app.services.pipeline import TorrentPipelineService, record_pipeline_event

            # Как get_latest_by_hash / _latest_pipeline_by_hash: не failed/cancelled.
            pipeline = TorrentPipelineService(self._db, job_id=self._job_id).get_latest_by_hash(
                normalized
            )
            pipeline_id = getattr(pipeline, "id", None) if pipeline is not None else None
            if not isinstance(pipeline_id, int):
                return
            counts: dict[str, int] = {}
            for tr in transitions:
                key = f"{tr.from_status}->{tr.to_status}"
                counts[key] = counts.get(key, 0) + 1
            sample = [
                {
                    "relative_path": tr.relative_path,
                    "from": tr.from_status,
                    "to": tr.to_status,
                    "reason": tr.reason,
                    "content_hash": tr.content_hash_short,
                }
                for tr in transitions[:40]
            ]
            msg = (
                f"ui_status {phase}: transitions={len(transitions)}, "
                f"prior={'yes:' + (prior_info_hash or '')[:12] + '…' if has_prior_version else 'no'}"
            )
            record_pipeline_event(
                self._db,
                pipeline_id,
                event_type="ui_status",
                message=msg,
                job_id=self._job_id,
                details={
                    "actor": "job" if self._job_id is not None else "pipeline",
                    "phase": phase,
                    "info_hash": normalized,
                    "torrent_id": torrent_id,
                    "has_prior": has_prior_version,
                    "prior_info_hash": prior_info_hash,
                    "prior_archive_id": prior_archive_id,
                    "transition_counts": counts,
                    "transitions": sample,
                    "transitions_total": len(transitions),
                },
            )
        except Exception as exc:
            self._log(f"ui_status pipeline event: {exc}", "warning")

    def _prior_version_paths(self, *, prior_hash: str) -> set[str]:
        """relative_path состава предыдущей версии (для определения «новый»)."""
        return set(self._prior_version_files(prior_hash=prior_hash).keys())

    def _prior_version_files(self, *, prior_hash: str) -> dict[str, str | None]:
        """relative_path → full_path состава предыдущей версии."""
        if not prior_hash:
            return {}
        result: dict[str, str | None] = {}
        for row in self._db.scalars(
            select(TorrentFile).where(TorrentFile.info_hash == prior_hash)
        ).all():
            if not row.relative_path:
                continue
            result[normalize_rel_path(row.relative_path)] = row.full_path
        return result

    def prior_version_composition(
        self,
        *,
        torrent_id: int,
        info_hash: str,
        release_id: int | None = None,
        current_paths: set[str] | None = None,
    ) -> tuple[bool, set[str]]:
        """(есть_прошлая_версия, состав_прошлой_версии) для расчёта first_seen вне track."""
        relocations = load_relocations(self._db, info_hash)
        relocation_priors = {proof.prior_info_hash for proof in relocations.values()}
        if len(relocation_priors) == 1:
            prior_hash = next(iter(relocation_priors))
        else:
            prior_hash = self._prior_version_hash(
                torrent_id=torrent_id,
                current_hash=info_hash,
                release_id=release_id,
                current_paths=current_paths,
            )
        if prior_hash is None:
            return False, set()
        paths = self._prior_version_paths(prior_hash=prior_hash)
        paths.update(rel for rel, proof in relocations.items() if proof.prior_info_hash == prior_hash)
        return True, paths

    @staticmethod
    def first_seen_for_path(
        *, has_prior_version: bool, prior_version_paths: set[str], relative_path: str
    ) -> bool:
        """«Новый» = состава prior нет или файла там не было.

        Нет прошлой версии вовсе → не first_seen по составу: provisional статус
        считает _baseline_provisional_status (диск + хэш в БД без .!qB).
        Прошлая версия есть, но состав неизвестен (пустой) → держим new,
        не лечим в ok, пока состав prior не появится.
        """
        if not has_prior_version:
            return False
        if not prior_version_paths:
            return True
        return normalize_rel_path(relative_path) not in prior_version_paths

    @staticmethod
    def _canonical_full_path(full_path: str) -> str:
        return str(complete_path_for(full_path))

    def _load_hashed_canonical_paths(self, full_paths: list[str]) -> set[str]:
        """full_path (без .!qB), для которых уже есть content_hash в disk_file_hashes."""
        canonicals = {self._canonical_full_path(p) for p in full_paths if p}
        if not canonicals:
            return set()
        return {
            row
            for row in self._db.scalars(
                select(DiskFileHash.full_path).where(
                    DiskFileHash.full_path.in_(list(canonicals)),
                    DiskFileHash.content_hash.is_not(None),
                )
            ).all()
            if isinstance(row, str) and row
        }

    @staticmethod
    def _ui_status_is_known(ui_status: str | None) -> bool:
        return (ui_status or "").strip().lower() in {UI_STATUS_OK, UI_STATUS_CHANGED}

    @classmethod
    def _baseline_has_known_among(
        cls,
        rows: object,
        *,
        exclude_rel: str | None = None,
        hashed_paths: set[str] | None = None,
    ) -> bool:
        """Есть ли среди строк ok/changed с реальным content_hash (не provisional early ok).

        hashed_paths — canonical full_path с хэшем в disk_file_hashes.
        Без хэша provisional ok с диска не считается mixed (иначе после early sync
        hash_torrent залипает в sticky new).
        """
        exclude = normalize_rel_path(exclude_rel) if exclude_rel else None
        for row in rows:
            if exclude is not None:
                rel = normalize_rel_path(getattr(row, "relative_path", "") or "")
                if rel == exclude:
                    continue
            if not cls._ui_status_is_known(getattr(row, "ui_status", None)):
                continue
            if hashed_paths is None:
                return True
            full = getattr(row, "full_path", None) or ""
            if not full:
                continue
            if cls._canonical_full_path(full) in hashed_paths:
                return True
        return False

    def _baseline_provisional_status(
        self,
        full_path: str | None,
        *,
        hashed_paths: set[str],
        mixed: bool = False,
    ) -> str:
        """Первый торрент torrent_id: provisional ui_status до hash-settle.

        Чистый baseline (нет prior / ещё не было ok|changed с хэшем):
        - все файлы → new (добавления ЭТОЙ версии; «ok» только vs prior)

        Mixed baseline (уже были известные ok/changed с хэшем):
        - есть хэш → ok
        - без хэша → new
        """
        if not mixed:
            return UI_STATUS_NEW
        if not full_path:
            return UI_STATUS_NEW
        canonical = self._canonical_full_path(full_path)
        if canonical in hashed_paths:
            return UI_STATUS_OK
        return UI_STATUS_NEW

    def _prior_version_hashes(self, *, prior_hash: str) -> dict[str, str]:
        """Хеши prior: версионный snapshot, иначе legacy disk_file_hashes."""
        if not prior_hash:
            return {}
        from app.services.relocation_prior import load_prior_content_hashes

        return load_prior_content_hashes(
            self._db,
            prior_hash=prior_hash,
            prior_files=self._prior_version_files(prior_hash=prior_hash),
        )

    def _prepare_track(
        self,
        *,
        info_hash: str,
        torrent_id: int,
        torrent_bytes: bytes | None,
    ) -> _PreparedTrack:
        normalized_hash = (info_hash or "").strip().lower()
        if not normalized_hash:
            return _PreparedTrack(
                normalized_hash="",
                torrent_bytes=b"",
                archive=None,
                skipped_reason="пустой info_hash",
            )

        # Строго эта версия по info_hash; fallback — активная запись torrent_id.
        archive = self._db.scalar(
            select(TorrentArchive)
            .where(TorrentArchive.info_hash == normalized_hash)
            .order_by(TorrentArchive.superseded.asc(), TorrentArchive.id.desc())
            .limit(1)
        )
        if archive is None:
            archive = self._db.scalar(
                select(TorrentArchive)
                .where(
                    TorrentArchive.torrent_id == torrent_id,
                    TorrentArchive.superseded.is_(False),
                )
                .order_by(TorrentArchive.id.desc())
                .limit(1)
            )
        if archive is not None and (
            not archive.api_present or archive.superseded
            or archive.torrent_id != torrent_id or archive.info_hash.lower() != normalized_hash
        ):
            self._log(f"hash_torrent: пропуск {normalized_hash[:12]}… — версия больше не актуальна", "debug")
            return _PreparedTrack(
                normalized_hash=normalized_hash,
                torrent_bytes=b"",
                archive=archive,
                skipped_reason="торрент не api_present (архивный)",
            )

        if torrent_bytes is None:
            torrent_bytes = self._load_torrent_bytes(archive, torrent_id=torrent_id, info_hash=normalized_hash)
        if torrent_bytes is None:
            self._log(f"hash_torrent: нет файла для {normalized_hash[:12]}…", "warning")
            return _PreparedTrack(
                normalized_hash=normalized_hash,
                torrent_bytes=b"",
                archive=archive,
                skipped_reason="нет .torrent в архиве",
            )
        return _PreparedTrack(
            normalized_hash=normalized_hash,
            torrent_bytes=torrent_bytes,
            archive=archive,
        )

    def _sync_composition(
        self,
        *,
        normalized_hash: str,
        torrent_id: int,
        release_id: int,
        torrent_bytes: bytes,
        persist_events: bool = True,
    ) -> _CompositionSync:
        """Upsert torrent_files; опционально пишет added/removed (heal, если events потеряны)."""
        result = TrackTorrentResult()

        previous = {
            normalize_rel_path(row.relative_path): row
            for row in self._db.scalars(
                select(TorrentFile).where(TorrentFile.info_hash == normalized_hash)
            ).all()
        }
        previous_paths = set(previous.keys())
        file_metas = parse_torrent_file_list(torrent_bytes)
        current_paths_preview = {
            normalize_rel_path(m.relative_path) for m in file_metas if m.relative_path
        }
        relocations = {
            rel: proof for rel, proof in load_relocations(self._db, normalized_hash).items()
            if rel in current_paths_preview
        }
        relocation_priors = {proof.prior_info_hash for proof in relocations.values()}
        # Prior: тот же torrent_id, иначе same-codec/rip family на release + path overlap.
        if len(relocation_priors) == 1:
            prior_hash = next(iter(relocation_priors))
        else:
            prior_hash = self._prior_version_hash(
                torrent_id=torrent_id,
                current_hash=normalized_hash,
                release_id=release_id,
                current_paths=current_paths_preview,
            )
        prior_archive_id: int | None = None
        if prior_hash:
            prior_row = self._db.scalar(
                select(TorrentArchive)
                .where(TorrentArchive.info_hash == prior_hash)
                .order_by(TorrentArchive.id.desc())
                .limit(1)
            )
            raw_id = getattr(prior_row, "id", None) if prior_row is not None else None
            if isinstance(raw_id, int):
                prior_archive_id = raw_id
        has_prior_version = prior_hash is not None
        prior_files = self._prior_version_files(prior_hash=prior_hash) if prior_hash else {}
        prior_version_paths = set(prior_files.keys())
        relocations = {rel: proof for rel, proof in relocations.items() if proof.prior_info_hash == prior_hash}
        prior_version_paths.update(relocations)
        current_paths: set[str] = set()
        now = utcnow()
        media_root = resolve_media_root()
        composition_changes: list[FileChange] = []
        first_seen_paths: set[str] = set()
        ui_transitions: list[UiStatusTransition] = []
        status_new = 0
        status_ok = 0

        # Сначала резолвим пути — для baseline нужен batched lookup хэшей без .!qB.
        prepared_metas: list[tuple[Any, str, bool, str | None, bool]] = []
        resolved_for_hash_lookup: list[str] = []
        qb_layout = self._qb_paths_and_priorities(normalized_hash)
        save_path, content_path, priorities = qb_layout[0], qb_layout[1], qb_layout[2]
        progress_by_index: dict[int, float] = qb_layout[3] if len(qb_layout) > 3 else {}
        for meta in file_metas:
            rel_norm = normalize_rel_path(meta.relative_path)
            current_paths.add(rel_norm)
            first_seen = self.first_seen_for_path(
                has_prior_version=has_prior_version,
                prior_version_paths=prior_version_paths,
                relative_path=rel_norm,
            )
            selected = True
            if priorities is None or (priorities and meta.file_index not in priorities):
                # Неполный ответ qB не доказывает priority=0.
                selected = False
                result.unverified[rel_norm] = "unknown_priority"
            elif priorities:
                selected = priorities[meta.file_index] > 0
            full_path: str | None = None
            if save_path or content_path:
                resolved = resolve_full_path(
                    save_path or content_path or "",
                    meta.relative_path,
                    content_path=content_path,
                    media_root=media_root,
                )
                if resolved is not None:
                    full_path = str(resolved)
                    resolved_for_hash_lookup.append(full_path)
            prepared_metas.append((meta, rel_norm, first_seen, full_path, selected))

        hashed_paths = (
            set()
            if has_prior_version
            else self._load_hashed_canonical_paths(resolved_for_hash_lookup)
        )
        # Mixed: до sync уже были ok/changed С хэшем. Provisional ok без hash
        # (early sync) не считается — иначе sticky new после первого hash_torrent.
        baseline_had_known = self._baseline_has_known_among(
            previous.values(), hashed_paths=hashed_paths
        )

        for meta, rel_norm, first_seen, full_path, selected in prepared_metas:
            if has_prior_version:
                initial_status = UI_STATUS_NEW if first_seen else UI_STATUS_OK
            else:
                initial_status = self._baseline_provisional_status(
                    full_path,
                    hashed_paths=hashed_paths,
                    mixed=baseline_had_known,
                )
                if baseline_had_known:
                    first_seen = initial_status == UI_STATUS_NEW
                else:
                    # Чистый baseline: все файлы — added этой версии; после hash остаются new.
                    first_seen = True

            if initial_status == UI_STATUS_NEW:
                status_new += 1
            else:
                status_ok += 1

            row = previous.get(meta.relative_path) or previous.get(rel_norm)
            if row is None:
                # Новый файл vs прошлая версия → «новый»; иначе provisional по диску/хэшу.
                row = TorrentFile(
                    torrent_id=torrent_id,
                    info_hash=normalized_hash,
                    release_id=release_id,
                    relative_path=rel_norm,
                    size=meta.size,
                    file_index=meta.file_index,
                    selected=selected,
                    full_path=full_path,
                    ui_status=initial_status,
                    media_present=media_present_from_path(full_path, media_root=media_root),
                    created_at=now,
                    updated_at=now,
                )
                self._db.add(row)
                tr = self._note_ui_transition(
                    relative_path=rel_norm,
                    from_status="(create)",
                    to_status=initial_status,
                    phase="sync_composition",
                    reason="first_seen" if first_seen else (
                        "prior_path" if has_prior_version else "baseline"
                    ),
                )
                if tr is not None:
                    ui_transitions.append(tr)
                if first_seen:
                    first_seen_paths.add(rel_norm)
                    composition_changes.append(
                        FileChange(
                            kind=KIND_ADDED, relative_path=rel_norm, full_path=full_path
                        )
                    )
            else:
                row.torrent_id = torrent_id
                row.release_id = release_id
                row.size = meta.size
                row.file_index = meta.file_index
                row.selected = selected
                row.full_path = full_path
                row.relative_path = rel_norm
                row.updated_at = now
                before = (row.ui_status or "").strip().lower()
                if first_seen:
                    first_seen_paths.add(rel_norm)
                    cur = before
                    if has_prior_version:
                        # Incremental: файла не было в prior → sticky new.
                        if cur not in _STICKY_FINAL:
                            row.ui_status = UI_STATUS_NEW
                    elif baseline_had_known:
                        # Mixed: sticky new среди уже известных (с хэшем).
                        if cur not in _STICKY_FINAL:
                            siblings_known = self._baseline_has_known_among(
                                previous.values(),
                                exclude_rel=rel_norm,
                                hashed_paths=hashed_paths,
                            )
                            if cur != UI_STATUS_OK or siblings_known:
                                row.ui_status = UI_STATUS_NEW
                    else:
                        # Чистый baseline: sticky new/changed не затираем.
                        if cur not in _STICKY_FINAL:
                            row.ui_status = UI_STATUS_NEW
                    # Heal: inventory/stop успели записать строку без события added.
                    if not self._has_prior_event(
                        torrent_id=torrent_id,
                        info_hash=normalized_hash,
                        kind=KIND_ADDED,
                        relative_path=rel_norm,
                        full_path=full_path,
                    ):
                        composition_changes.append(
                            FileChange(
                                kind=KIND_ADDED,
                                relative_path=rel_norm,
                                full_path=full_path,
                            )
                        )
                elif has_prior_version and prior_version_paths:
                    # Путь был в непустом prior: provisional ok. Лечим ложный sticky new
                    # от inventory/early-sync без prior (иначе hash settle не понижает new).
                    # Пустой состав prior — не лечим (first_seen=True, ветка выше).
                    cur = before
                    if cur != UI_STATUS_CHANGED and cur != UI_STATUS_OK:
                        row.ui_status = UI_STATUS_OK
                elif not has_prior_version:
                    # Re-sync baseline: sticky new/changed; provisional только если пусто.
                    cur = before
                    if cur not in _STICKY_FINAL:
                        row.ui_status = initial_status
                after = (row.ui_status or "").strip().lower()
                reason = (
                    "first_seen"
                    if first_seen
                    else "heal_prior_path"
                    if has_prior_version and prior_version_paths and before != after
                    else "prior_path"
                    if has_prior_version
                    else "baseline_resync"
                )
                tr = self._note_ui_transition(
                    relative_path=rel_norm,
                    from_status=before or "(empty)",
                    to_status=after,
                    phase="sync_composition",
                    reason=reason,
                )
                if tr is not None:
                    ui_transitions.append(tr)
            apply_checking_flag(
                row,
                checking_flag_from_sources(
                    full_path,
                    qb_progress=progress_by_index.get(meta.file_index),
                    selected=selected,
                ),
            )
            apply_media_present(
                row,
                media_present_from_path(full_path, media_root=media_root),
            )
            result.files_upserted += 1

        self._log(
            f"sync_composition hash={normalized_hash[:12]}… torrent_id={torrent_id}: "
            f"prior={'yes:' + (prior_hash or '')[:12] + '…' if has_prior_version else 'no'} "
            f"prior_archive_id={prior_archive_id} prior_paths={len(prior_version_paths)} "
            f"files={len(file_metas)} ui_new={status_new} ui_ok={status_ok} "
            f"first_seen={len(first_seen_paths)} transitions={len(ui_transitions)} "
            f"hashed_known={len(hashed_paths)} baseline_had_known={baseline_had_known} "
            f"sample_prior={sorted(prior_version_paths)[:3]!r} "
            f"sample_cur={sorted(current_paths)[:3]!r}",
            "info",
        )

        removed_paths = previous_paths - current_paths
        for rel in removed_paths:
            old = previous[rel]
            composition_changes.append(
                FileChange(
                    kind=KIND_REMOVED,
                    relative_path=rel,
                    full_path=old.full_path,
                )
            )
            self._db.delete(old)

        # Смена версии: путь был в immediate prior, в новом составе нет → removed
        # только у ЭТОЙ версии (info_hash). Следующая версия сравнивает уже с ней —
        # старое удаление не повторяется. Пример: file__1 ушёл на v2, на v3 его нет в UI.
        if has_prior_version:
            for rel in sorted(set(prior_files) - current_paths - removed_paths):
                if self._has_prior_event(
                    torrent_id=torrent_id,
                    info_hash=normalized_hash,
                    kind=KIND_REMOVED,
                    relative_path=rel,
                    full_path=prior_files.get(rel),
                ):
                    continue
                composition_changes.append(
                    FileChange(
                        kind=KIND_REMOVED,
                        relative_path=rel,
                        full_path=prior_files.get(rel),
                    )
                )

        composition_changes = [
            change for change in composition_changes
            if not is_relocated_change(change, relocations)
        ]
        self._db.commit()
        result.changes.extend(composition_changes)
        result.has_prior_version = has_prior_version
        result.prior_info_hash = prior_hash
        result.prior_archive_id = prior_archive_id
        result.ui_transitions = list(ui_transitions)
        events: list[FileChangeEvent] = []
        if persist_events:
            events = self._persist_events(
                release_id=release_id,
                torrent_id=torrent_id,
                info_hash=normalized_hash,
                changes=composition_changes,
            )
        return _CompositionSync(
            result=result,
            events=events,
            has_prior_version=has_prior_version,
            save_path=save_path,
            content_path=content_path,
            first_seen_paths=first_seen_paths,
            baseline_had_known=baseline_had_known,
            prior_info_hash=prior_hash,
            prior_archive_id=prior_archive_id,
            ui_transitions=ui_transitions,
            relocations=relocations,
            progress_by_index=progress_by_index,
        )

    def _find_orphans_under_root(
        self,
        *,
        root: Path,
        known_full_paths: set[str | None],
        media_root: Path,
    ) -> list[FileChange]:
        try:
            base = root.resolve()
        except OSError:
            return []
        if not is_under_media_root(base, media_root=media_root):
            return []
        if not base.is_dir():
            return []
        known = {Path(p).resolve() for p in known_full_paths if p}
        changes: list[FileChange] = []
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            if path.name.endswith(".!qB"):
                continue
            if is_fuse_hidden_file(path) or is_junk_file(path):
                continue
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved in known:
                continue
            if not is_under_media_root(resolved, media_root=media_root):
                continue
            try:
                resolved.relative_to(base)
            except ValueError:
                continue
            changes.append(
                FileChange(kind=KIND_ORPHAN, relative_path=None, full_path=str(resolved))
            )
        return changes

    def _filter_duplicate_changes(
        self,
        *,
        torrent_id: int,
        info_hash: str,
        changes: list[FileChange],
    ) -> list[FileChange]:
        """Не дублировать повторные missing/modified/removed/orphan для того же пути."""
        dedup_kinds = {KIND_MISSING, KIND_MODIFIED, KIND_REMOVED, KIND_ORPHAN, KIND_RELOCATED}
        filtered: list[FileChange] = []
        for change in changes:
            if change.kind not in dedup_kinds:
                filtered.append(change)
                continue
            if not self._has_prior_event(
                torrent_id=torrent_id,
                info_hash=info_hash,
                kind=change.kind,
                relative_path=change.relative_path,
                full_path=change.full_path,
            ):
                filtered.append(change)
        return filtered

    def _has_prior_event(
        self,
        *,
        torrent_id: int,
        info_hash: str | None = None,
        kind: str,
        relative_path: str | None,
        full_path: str | None,
    ) -> bool:
        stmt = select(FileChangeEvent).where(
            FileChangeEvent.torrent_id == torrent_id,
            FileChangeEvent.kind == kind,
        )
        normalized = (info_hash or "").strip().lower()
        if normalized:
            # Строго эта версия: legacy NULL не смешиваем с новым info_hash.
            stmt = stmt.where(FileChangeEvent.info_hash == normalized)
        else:
            stmt = stmt.where(FileChangeEvent.info_hash.is_(None))
        if relative_path:
            stmt = stmt.where(FileChangeEvent.relative_path == relative_path)
        elif full_path:
            stmt = stmt.where(FileChangeEvent.full_path == full_path)
        else:
            return False
        return self._db.scalar(stmt.order_by(FileChangeEvent.id.desc()).limit(1)) is not None

    def _unnotified_events(
        self,
        *,
        torrent_id: int,
        info_hash: str,
        kinds: set[str],
    ) -> list[FileChangeEvent]:
        """Свежие события этой версии торрента, ещё не уходившие в Telegram."""
        normalized = (info_hash or "").strip().lower()
        if not normalized or not kinds:
            return []
        since = utcnow() - _UNNOTIFIED_EVENT_WINDOW
        return list(
            self._db.scalars(
                select(FileChangeEvent)
                .where(
                    FileChangeEvent.torrent_id == torrent_id,
                    FileChangeEvent.info_hash == normalized,
                    FileChangeEvent.kind.in_(sorted(kinds)),
                    FileChangeEvent.notified_at.is_(None),
                    FileChangeEvent.created_at >= since,
                )
                .order_by(FileChangeEvent.id.asc())
            ).all()
        )

    def _persist_events(
        self,
        *,
        release_id: int,
        torrent_id: int,
        changes: list[FileChange],
        info_hash: str | None = None,
    ) -> list[FileChangeEvent]:
        if not changes:
            return []
        now = utcnow()
        normalized_hash = (info_hash or "").strip().lower() or None
        events: list[FileChangeEvent] = []
        for change in changes:
            if change.kind not in EVENT_KINDS:
                continue
            event = FileChangeEvent(
                release_id=release_id,
                torrent_id=torrent_id,
                info_hash=normalized_hash,
                kind=change.kind,
                relative_path=change.relative_path,
                full_path=change.full_path,
                details_json=change.details or {},
                created_at=now,
            )
            self._db.add(event)
            events.append(event)
        self._db.commit()
        for event in events:
            self._db.refresh(event)
        return events

    def _maybe_notify_telegram(
        self,
        *,
        release_id: int,
        torrent_id: int,
        events: list[FileChangeEvent],
        archive: TorrentArchive | None,
        baseline: bool = False,
    ) -> None:
        from app.services.telegram_notify import enqueue_file_changes_notification

        tracked = self._db.get(TrackedRelease, release_id)
        if tracked is None or not tracked.enabled:
            return
        if baseline:
            # Первый проход отслеживаемого торрента: сводка «файлы в базе», без missing/orphan шума.
            relevant = [e for e in events if e.kind == KIND_ADDED]
        else:
            notify_kinds = {KIND_ADDED, KIND_REMOVED, KIND_MODIFIED, KIND_MISSING}
            relevant = [e for e in events if e.kind in notify_kinds]
        if not relevant:
            return
        enqueue_file_changes_notification(
            self._db,
            release_id=release_id,
            torrent_id=torrent_id,
            events=relevant,
            archive=archive,
            baseline=baseline,
        )

    def _load_torrent_bytes(
        self,
        archive: TorrentArchive | None,
        *,
        torrent_id: int,
        info_hash: str,
    ) -> bytes | None:
        normalized = (info_hash or "").strip().lower()
        # Всегда предпочитаем .torrent именно этой версии (info_hash), не активный другой hash.
        by_hash = self._db.scalar(
            select(TorrentArchive)
            .where(TorrentArchive.info_hash == normalized)
            .order_by(TorrentArchive.superseded.asc(), TorrentArchive.id.desc())
            .limit(1)
        )
        if by_hash is not None:
            archive = by_hash
        elif archive is None:
            archive = self._db.scalar(
                select(TorrentArchive)
                .where(
                    TorrentArchive.torrent_id == torrent_id,
                    TorrentArchive.superseded.is_(False),
                )
                .order_by(TorrentArchive.id.desc())
                .limit(1)
            )
        if archive is None:
            return None
        # Если archive от другого hash — не подставляем чужой файл.
        if (archive.info_hash or "").strip().lower() != normalized:
            return None
        path = TorrentArchiveService(self._db).resolve_file_path(archive)
        if not path.exists():
            return None
        passkey = resolve_anilibria_settings(self._db).passkey
        from app.services.torrent_policy import prepare_archive_bytes
        return prepare_archive_bytes(archive, path.read_bytes(), passkey)

    def _qb_paths_and_priorities(
        self, info_hash: str
    ) -> tuple[str | None, str | None, dict[int, int] | None, dict[int, float]]:
        master = self._db.scalar(
            select(QbClient).where(QbClient.role == "master", QbClient.enabled.is_(True)).limit(1)
        )
        if master is None:
            self._log("hash_torrent: master qB не настроен — пути без priority", "warning")
            return None, None, {}, {}
        try:
            qb = qbittorrentapi.Client(
                host=master.host,
                port=master.port,
                username=master.username,
                password=master.password_encrypted,
            )
            qb.auth_log_in()
            torrents = qb.torrents_info(hashes=info_hash)
            if not torrents:
                self._log(f"hash_torrent: торрент {info_hash[:12]}… нет на master", "warning")
                return None, None, {}, {}
            save_path = extract_qb_save_path(torrents[0])
            content_path = extract_qb_content_path(torrents[0])
            qb_files = qb.torrents_files(torrent_hash=info_hash)
            priorities = extract_qb_file_priorities(qb_files)
            progress = extract_qb_file_progress(qb_files)
            # Путь получен, но клиент не подтвердил выбор ни одного файла.
            return save_path, content_path, priorities or None, progress
        except Exception as exc:
            self._log(f"hash_torrent: ошибка qB master: {exc}", "warning")
            return None, None, {}, {}


def resolve_orphan_scan_root(
    *,
    save_path: str | None,
    content_path: str | None,
    known_full_paths: set[str | None] | set[str],
    media_root: Path,
) -> Path | None:
    """Корень для orphan-скана: папка контента торрента, не общий save_path категории.

    qB часто ставит save_path=/anilibria/2012 на все раздачи года — обход этого каталога
    помечал бы чужие тайтлы как orphan текущего торрента.
    """
    try:
        media = media_root.resolve()
    except OSError:
        media = media_root

    save_resolved: Path | None = None
    if save_path and save_path.strip():
        try:
            save_resolved = Path(save_path).resolve()
        except OSError:
            save_resolved = Path(save_path)

    known_files: list[Path] = []
    for raw in known_full_paths:
        if not raw:
            continue
        try:
            known_files.append(Path(raw).resolve())
        except OSError:
            known_files.append(Path(raw))
    known_strs = {str(p) for p in known_files}

    if content_path and content_path.strip():
        try:
            content = Path(content_path).resolve()
        except OSError:
            content = Path(content_path)
        content_is_file = False
        try:
            if content.exists():
                content_is_file = content.is_file()
            else:
                # Медиа может быть не смонтировано (UI): файл = путь из known.
                content_is_file = str(content) in known_strs
        except OSError:
            content_is_file = str(content) in known_strs
        if content_is_file:
            return None
        if is_under_media_root(content, media_root=media) and content != media:
            return content

    if not known_files:
        return None

    try:
        common = Path(os.path.commonpath([str(p) for p in known_files]))
    except ValueError:
        return None

    # commonpath одного файла = сам файл; нескольких под Show/ = каталог Show
    # (без exists(): на UI диск может быть недоступен).
    root = common.parent if str(common) in known_strs else common
    try:
        root = root.resolve()
    except OSError:
        pass
    if not is_under_media_root(root, media_root=media) or root == media:
        return None

    # Корень совпал с общим save_path категории (год) — слишком широко, кроме случая
    # когда qB save_path уже = папка этого торрента (content_path совпадает).
    if save_resolved is not None and root == save_resolved:
        content_ok = False
        if content_path and content_path.strip():
            try:
                content_ok = Path(content_path).resolve() == root
            except OSError:
                content_ok = Path(content_path) == root
        if not content_ok:
            return None
    return root


def update_api_present_for_release(
    db: Session,
    release_id: int,
    present_torrent_ids: set[int],
    *,
    published: dict[int, str | None] | None = None,
) -> dict[str, int]:
    """Актуальные torrent_id → api_present=True; остальные по релизу → False.

    superseded-версии (заменённый info_hash) всегда остаются api_present=False.
    """
    present = {int(x) for x in present_torrent_ids if x is not None}
    rows = list(db.scalars(select(TorrentArchive).where(TorrentArchive.release_id == release_id)).all())
    marked_true = 0
    marked_false = 0
    for row in rows:
        if bool(getattr(row, "superseded", False)):
            if row.api_present:
                row.api_present = False
                marked_false += 1
            continue
        expected = published.get(row.torrent_id) if published else None
        should_present = row.torrent_id in present and (not expected or row.info_hash.lower() == expected)
        if bool(row.api_present) == should_present:
            continue
        if published is not None:
            from app.services.qb_retirement import note_publication_change
            note_publication_change(row, published)
        row.api_present = should_present
        if should_present:
            marked_true += 1
        else:
            marked_false += 1
    db.commit()
    return {"true": marked_true, "false": marked_false, "total": len(rows)}


def mark_missing_api_present_false(
    db: Session, archive_ids: set[int], *, release_id: int | None = None,
    preserve_release_ids: set[int] | None = None,
) -> int:
    """Only the starting snapshot of one release confirmed absent under its lock."""
    from app.db.models import Release

    if not archive_ids or release_id is None or release_id in (preserve_release_ids or ()):
        return 0
    result = db.execute(
        update(TorrentArchive).where(
            TorrentArchive.release_id == release_id,
            TorrentArchive.id.in_(archive_ids),
            TorrentArchive.api_present.is_(True),
            TorrentArchive.superseded.is_(False),
            ~select(Release.release_id).where(
                Release.release_id == release_id, Release.source == "backoffice",
            ).exists(),
        ).values(api_present=False).execution_options(synchronize_session="fetch")
    )
    db.commit()
    return int(result.rowcount or 0)


def apply_checking_flag(row: Any, is_checking: bool) -> bool:
    """Пишет torrent_files.is_checking, не трогает sticky ui_status."""
    wanted = bool(is_checking) or isinstance(getattr(row, "checking_job_id", None), int)
    current_raw = getattr(row, "is_checking", None)
    if current_raw is not None and bool(current_raw) is wanted:
        return False
    row.is_checking = wanted
    return True


def apply_media_present(row: Any, media_present: bool) -> bool:
    """Пишет torrent_files.media_present, не трогает sticky ui_status."""
    wanted = bool(media_present)
    current_raw = getattr(row, "media_present", None)
    if current_raw is not None and bool(current_raw) is wanted:
        return False
    row.media_present = wanted
    return True


def media_present_from_path(
    full_path: str | None, *, media_root: Path | None = None
) -> bool:
    """Complete-файл под media root есть на диске."""
    if not full_path:
        return False
    root = (media_root or resolve_media_root()).resolve()
    try:
        resolved = complete_path_for(full_path).resolve()
    except OSError:
        return False
    if not is_under_media_root(resolved, media_root=root):
        return False
    try:
        return resolved.is_file()
    except OSError:
        return False


def checking_flag_from_path(full_path: str | None) -> bool:
    """Worker/inventory: .!qB без complete-файла → checking overlay."""
    if not full_path:
        return False
    try:
        return bool(is_partial_only(full_path))
    except OSError:
        return False


def checking_flag_from_sources(
    full_path: str | None,
    *,
    qb_progress: float | None = None,
    selected: bool = True,
) -> bool:
    """Overlay «проверка»: .!qB без complete, либо выбранный файл на master с progress < 1.

    Sticky ui_status не трогаем: ok/changed остаются в БД, UI показывает «проверка»,
    пока qB ещё качает или проверяет куски.
    """
    if checking_flag_from_path(full_path):
        return True
    if not selected:
        return False
    if qb_progress is None:
        return False
    try:
        return float(qb_progress) < 1.0
    except (TypeError, ValueError):
        return False


def file_status_for_ui(
    *,
    relative_path: str,
    full_path: str | None,
    latest_kind: str | None = None,
    disk_hash: Any | None = None,
    hash_job_active: bool = False,
    in_torrent: bool = True,
    ui_status: str | None = None,
    incomplete: bool | None = None,
    is_checking: bool = False,
) -> str:
    """Бейдж для UI: sticky-статус торрента + временный «проверка».

    Финальные (не меняются после работы над торрентом):
    - new — файл добавлен в состав этого торрента
    - removed — файл убран из состава (событие removed)
    - changed — хеш разошёлся с предыдущей версией
    - ok — хеш совпал с предыдущей версией / baseline (первый торрент) после settle

    Временный:
    - checking — колонка is_checking (в т.ч. progress<1 на master), либо
      job hash_torrent, либо (если caller не передал incomplete) известный
      файл снова в .!qB на диске
    """
    del relative_path  # только для сигнатуры/логов вызывающего
    if not in_torrent or latest_kind == KIND_REMOVED:
        return UI_STATUS_REMOVED

    stored = (ui_status or "").strip().lower()
    if stored not in {UI_STATUS_NEW, UI_STATUS_OK, UI_STATUS_CHANGED}:
        if latest_kind == KIND_ADDED:
            stored = UI_STATUS_NEW
        elif latest_kind == KIND_MODIFIED:
            stored = UI_STATUS_CHANGED
        else:
            stored = UI_STATUS_OK

    is_inc = bool(is_checking)
    if incomplete is not None:
        is_inc = is_inc or bool(incomplete)
    elif not is_inc and full_path:
        try:
            is_inc = is_partial_only(full_path)
        except OSError:
            is_inc = False
    # Известный контент временно снова .!qB → «проверка», не ok (sticky в БД не трогаем).
    if is_inc and stored in {UI_STATUS_OK, UI_STATUS_CHANGED}:
        return UI_STATUS_CHECKING

    if hash_job_active and stored != UI_STATUS_NEW:
        return UI_STATUS_CHECKING
    if hash_job_active and stored == UI_STATUS_NEW and _has_stored_content_hash(disk_hash):
        # Перекачка уже учтённого «нового» — кратко «проверка».
        return UI_STATUS_CHECKING
    return stored


def _has_stored_content_hash(disk_hash: Any | None) -> bool:
    if disk_hash is None:
        return False
    return bool(getattr(disk_hash, "content_hash", None) or "")
