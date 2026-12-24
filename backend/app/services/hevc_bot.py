"""Выборки и HTML-форматирование для второго Telegram-бота."""

from __future__ import annotations

import html
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Literal, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Release, ReleaseMember, TorrentArchive, TorrentFile, TorrentPipeline
from app.services.hevc_pairing import (
    HEVC_SLA_HOURS,
    UnpairedAvc,
    archive_is_newer_than_hevc,
    batch_start_key,
    classify_archive_codec,
    find_unpaired_avc,
    hevc_covers_avc_episodes,
    load_file_keys_by_archive_id,
    overdue_hours_past_sla,
    rip_family_key,
)
from app.services.job_runner import (
    STATUS_CANCELLED, STATUS_FAILED, STATUS_PARTIAL, STATUS_PENDING, STATUS_RUNNING,
    STATUS_STOPPING, STATUS_SUCCESS, latest_hash_jobs,
)
from app.services.pipeline import resolve_files_stage_statuses
from app.services.torrent_qb_meta import build_release_torrents_url
from app.utils.datetime_fmt import utcnow

TELEGRAM_TEXT_LIMIT = 4096
HEVC_ROLE_LABEL = "Кодирование HEVC"
HEVC_STATUS_LIST_MAX_AGE_HOURS = 30 * 24
HEVC_LIST_AGE_NOTE = (
    f"Через {HEVC_STATUS_LIST_MAX_AGE_HOURS // 24} дней ожидания HEVC "
    "просрочки считаются неактуальными и не отображаются."
)

ListKind = Literal["overdue", "waiting", "error"]


@dataclass(frozen=True)
class StickyChange:
    relative_path: str
    basename: str
    status: Literal["new", "changed", "ok"]


@dataclass
class HevcReleaseStatus:
    release_id: int
    alias: str
    title: str
    original_title: str | None
    executors: list[str]
    items: list[UnpairedAvc] = field(default_factory=list)
    changes: list[StickyChange] = field(default_factory=list)
    changes_checking: bool = False
    offsite: bool = False

    @property
    def max_age_hours(self) -> float:
        return max((item.age_hours or 0.0 for item in self.items), default=0.0)

    @property
    def max_overdue_hours(self) -> float:
        values = [
            overdue_hours_past_sla(item.age_hours)
            for item in self.items
            if item.status == "overdue"
        ]
        return max((value for value in values if value is not None), default=0.0)


def _sla_sort_key(row: HevcReleaseStatus) -> tuple[bool, float, str, int]:
    # Сначала ожидание от свежего к давнему, затем просрочки по возрастанию.
    # Старый missing не увеличивает просрочку другого AVC в том же релизе.
    overdue = any(item.overdue for item in row.items)
    hours = row.max_overdue_hours if overdue else row.max_age_hours
    return overdue, hours, (row.title or row.alias).casefold(), row.release_id


def telegram_text_length(value: str) -> int:
    """Длина в UTF-16 code units — именно так Telegram считает лимиты."""
    return len(value.encode("utf-16-le")) // 2


def truncate_telegram_text(value: str, max_len: int, *, suffix: str = "…") -> str:
    """Обрезает plain text, не разрывая surrogate pair."""
    if max_len <= 0:
        return ""
    if telegram_text_length(value) <= max_len:
        return value
    suffix_value = suffix if telegram_text_length(suffix) <= max_len else ""
    budget = max_len - telegram_text_length(suffix_value)
    result: list[str] = []
    used = 0
    for char in value:
        char_len = telegram_text_length(char)
        if used + char_len > budget:
            break
        result.append(char)
        used += char_len
    return "".join(result) + suffix_value


def rounded_hours(value: float | None) -> int:
    """Единое округление длительности вверх до полного часа."""
    return max(0, int(math.ceil(value or 0.0)))


def format_msk(value: datetime | None) -> str:
    if value is None:
        return "—"
    source = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    # MSK фиксированно UTC+3; без зависимости от TZ контейнера.
    shown = source.astimezone(timezone.utc) + timedelta(hours=3)
    return shown.strftime("%d.%m.%Y %H:%M MSK")


def aggregate_sticky_changes(files: Sequence[object]) -> list[StickyChange]:
    """Sticky-статус по exact relative_path с приоритетом new > changed > ok."""
    priorities = {"ok": 1, "changed": 2, "new": 3}
    strongest: dict[str, Literal["new", "changed", "ok"]] = {}
    for row in files:
        path = str(getattr(row, "relative_path", "") or "")
        status = str(
            getattr(row, "status", None) or getattr(row, "ui_status", "") or ""
        )
        if not path or status not in priorities:
            continue
        previous = strongest.get(path)
        if previous is None or priorities[status] > priorities[previous]:
            strongest[path] = status  # type: ignore[assignment]
    return [
        StickyChange(
            relative_path=path,
            basename=PurePosixPath(path.replace("\\", "/")).name,
            status=status,
        )
        for path, status in sorted(
            strongest.items(), key=lambda item: item[0].casefold()
        )
    ]


def _load_release_rows(
    db: Session, release_id: int | None = None,
) -> tuple[list[TorrentArchive], dict[int, Release]]:
    query = select(TorrentArchive)
    if release_id is not None:
        query = query.where(TorrentArchive.release_id == release_id)
    archives = list(db.scalars(query).all())
    release_ids = sorted({int(row.release_id) for row in archives})
    if not release_ids:
        return archives, {}
    releases = list(
        db.scalars(select(Release).where(Release.release_id.in_(release_ids))).all()
    )
    return archives, {int(row.release_id): row for row in releases}


def _executors_by_release(
    db: Session, release_ids: Sequence[int]
) -> dict[int, list[str]]:
    if not release_ids:
        return {}
    rows = list(
        db.scalars(
            select(ReleaseMember)
            .where(
                ReleaseMember.release_id.in_(release_ids),
                ReleaseMember.role_label == HEVC_ROLE_LABEL,
            )
            .order_by(
                ReleaseMember.release_id, ReleaseMember.sort_order, ReleaseMember.id
            )
        ).all()
    )
    result: dict[int, list[str]] = {}
    for row in rows:
        nickname = (row.nickname or "").strip()
        if nickname and nickname not in result.setdefault(int(row.release_id), []):
            result[int(row.release_id)].append(nickname)
    return result


def _archive_sequence_key(row: object) -> tuple[int, datetime, int]:
    """Порядок версий AniLibria: torrent_id, затем время и archive id."""
    # Как в pairing: системный created_at — tie-break для одинакового torrent_id;
    # api_created_at участвует только в grace парной загрузки HEVC→AVC.
    created = getattr(row, "created_at", None) or getattr(row, "api_created_at", None)
    if not isinstance(created, datetime):
        created = datetime.min
    elif created.tzinfo is not None:
        created = created.astimezone(timezone.utc).replace(tzinfo=None)
    return (
        int(getattr(row, "torrent_id", 0) or 0),
        created,
        int(getattr(row, "id", 0) or 0),
    )


def _archive_file_key(row: object) -> tuple[int, int, str]:
    return (
        int(getattr(row, "release_id", 0) or 0),
        int(getattr(row, "torrent_id", 0) or 0),
        str(getattr(row, "info_hash", "") or "").strip().lower(),
    )


def _changes_for_item(
    archives: Sequence[TorrentArchive],
    files_by_version: dict[tuple[int, int, str], list[TorrentFile]],
    item: UnpairedAvc,
) -> list[StickyChange]:
    """Текущий AVC относительно AVC-состояния, покрытого парным HEVC."""
    archives_by_id = {int(row.id): row for row in archives}
    current_avc = archives_by_id.get(item.archive_id)
    hevc = (
        archives_by_id.get(item.paired_hevc_archive_id)
        if item.paired_hevc_archive_id is not None
        else None
    )
    if current_avc is None or hevc is None:
        return []

    current_qj = (
        current_avc.quality_json if isinstance(current_avc.quality_json, dict) else None
    )
    current_family = rip_family_key(
        quality_json=current_qj,
        torrent_type=current_avc.torrent_type,
    )
    current_start = batch_start_key(current_avc.torrent_description)
    if not current_family or current_start is None:
        return []

    lineage: list[TorrentArchive] = []
    for row in archives:
        if int(row.release_id) != item.release_id:
            continue
        qj = row.quality_json if isinstance(row.quality_json, dict) else None
        if (
            classify_archive_codec(quality_json=qj, torrent_type=row.torrent_type)
            != "AVC"
        ):
            continue
        if (
            rip_family_key(quality_json=qj, torrent_type=row.torrent_type)
            != current_family
            or batch_start_key(row.torrent_description) != current_start
        ):
            continue
        lineage.append(row)

    # Grace из pairing важен здесь: AVC, загруженный сразу после HEVC как часть
    # одной публикации, считается покрытым этим HEVC и может стать baseline.
    # При расширении батча под старым ID или в окне парной загрузки
    # одного порядка публикаций мало: HEVC 1-10 не покрывает AVC 1-11.
    current_key = _archive_sequence_key(current_avc)
    baseline_candidates = [
        row for row in lineage
        if _archive_sequence_key(row) < current_key
        and hevc_covers_avc_episodes(hevc.torrent_description, row.torrent_description)
        and not archive_is_newer_than_hevc(row, hevc)
    ]
    if not baseline_candidates:
        return []
    baseline = max(baseline_candidates, key=_archive_sequence_key)

    baseline_key = _archive_sequence_key(baseline)
    chain = sorted(
        (
            row
            for row in lineage
            if baseline_key <= _archive_sequence_key(row) <= current_key
        ),
        key=_archive_sequence_key,
    )

    baseline_paths = {
        str(row.relative_path)
        for row in files_by_version.get(_archive_file_key(baseline), [])
        if str(row.relative_path or "")
    }
    if not baseline_paths:
        # Без состава опорной версии нельзя объявлять весь текущий AVC новым.
        return []
    current_files = files_by_version.get(_archive_file_key(current_avc), [])
    statuses_by_path: dict[str, set[str]] = {}
    for version in chain[1:]:
        for row in files_by_version.get(_archive_file_key(version), []):
            path = str(row.relative_path or "")
            status = str(row.ui_status or "")
            if path and status in {"new", "changed", "ok"}:
                statuses_by_path.setdefault(path, set()).add(status)

    result: list[StickyChange] = []
    seen: set[str] = set()
    for row in current_files:
        path = str(row.relative_path or "")
        if not path or path in seen:
            continue
        seen.add(path)
        chain_statuses = statuses_by_path.get(path, set())
        if path not in baseline_paths or "new" in chain_statuses:
            status: Literal["new", "changed", "ok"] = "new"
        elif "changed" in chain_statuses:
            status = "changed"
        else:
            status = "ok"
        result.append(
            StickyChange(
                relative_path=path,
                basename=PurePosixPath(path.replace("\\", "/")).name,
                status=status,
            )
        )
    return sorted(result, key=lambda row: row.relative_path.casefold())


def _aggregate_file_state(
    archives: Sequence[TorrentArchive],
    files: Sequence[TorrentFile],
    items: Sequence[UnpairedAvc],
    *,
    active_hashes: set[str],
) -> tuple[dict[int, list[StickyChange]], set[int]]:
    files_by_version: dict[tuple[int, int, str], list[TorrentFile]] = {}
    for row in files:
        files_by_version.setdefault(_archive_file_key(row), []).append(row)

    grouped: dict[int, list[StickyChange]] = {}
    checking_release_ids: set[int] = set()
    by_id = {int(row.id): row for row in archives}
    for item in items:
        grouped.setdefault(item.release_id, []).extend(
            _changes_for_item(archives, files_by_version, item)
        )
        current = by_id.get(item.archive_id)
        if current is None:
            continue
        key = _archive_file_key(current)
        current_files = files_by_version.get(key, [])
        # До проверки всей выбранной части даже new может оказаться переносом.
        # История, HEVC и явный priority=0 не блокируют текущий AVC.
        if (
            key[2] in active_hashes
            or (item.paired_hevc_archive_id is not None and not current_files)
            or any(
                getattr(f, "selected", True) is not False and getattr(f, "is_checking", False)
                for f in current_files
            )
        ):
            checking_release_ids.add(item.release_id)
    return (
        {
            release_id: aggregate_sticky_changes(rows)
            for release_id, rows in grouped.items()
        },
        checking_release_ids,
    )


def _changes_by_release(
    db: Session,
    release_ids: Sequence[int],
    archives: Sequence[TorrentArchive],
    items: Sequence[UnpairedAvc],
) -> dict[int, list[StickyChange]]:
    if not release_ids:
        return {}
    files = list(
        db.scalars(
            select(TorrentFile).where(TorrentFile.release_id.in_(release_ids))
        ).all()
    )
    changes, _ = _aggregate_file_state(archives, files, items, active_hashes=set())
    return changes


def _file_state_by_release(
    db: Session,
    release_ids: Sequence[int],
    archives: Sequence[TorrentArchive],
    items: Sequence[UnpairedAvc],
) -> tuple[dict[int, list[StickyChange]], set[int]]:
    if not release_ids:
        return {}, set()
    current_archive_ids = {item.archive_id for item in items}
    current = {
        int(row.id): _archive_file_key(row)
        for row in archives if int(row.id) in current_archive_ids
    }
    hashes = {key[2] for key in current.values() if key[2]}
    jobs = latest_hash_jobs(
        db, hashes=hashes,
        statuses=(STATUS_PENDING, STATUS_RUNNING, STATUS_STOPPING,
                  STATUS_PARTIAL, STATUS_FAILED, STATUS_CANCELLED, STATUS_SUCCESS),
    ) if hashes else []
    by_hash = {
        str(job.params_json.get("info_hash") or "").strip().lower(): job
        for job in jobs if isinstance(job.params_json, dict)
    }
    checking: set[int] = set()
    # sync_composition может уже выставить предварительный ok, когда
    # hash_torrent ещё даже не поставлен. Старые jobs удаляются cleanup,
    # поэтому принимаем также подтверждение hash_settle из аудита pipeline.
    unverified = set()
    for item in items:
        if item.archive_id not in current or item.release_id in checking:
            continue
        rid, tid, info_hash = current[item.archive_id]
        job = by_hash.get(info_hash)
        if job is not None and job.params_json.get("torrent_id") in (None, tid):
            if job.status != STATUS_SUCCESS:
                checking.add(rid)
        elif item.paired_hevc_archive_id is not None:
            unverified.add((rid, tid, info_hash))
    if unverified:
        pipelines = db.scalars(select(TorrentPipeline).where(
            TorrentPipeline.info_hash.in_({key[2] for key in unverified})
        ).order_by(TorrentPipeline.id)).all()
        latest = {_archive_file_key(p): p for p in pipelines if _archive_file_key(p) in unverified}
        stages = resolve_files_stage_statuses(db, list(latest.values()))
        checking.update(p.release_id for p in latest.values() if stages[p.id] != "success")
    # Сначала проверяем завершение задания, затем читаем его результат.
    # Иначе между запросами могут успеть записаться changed и success.
    files = db.scalars(
        select(TorrentFile).where(TorrentFile.release_id.in_(release_ids))
    ).all()
    changes, checking_files = _aggregate_file_state(
        archives, files, items, active_hashes={
            key for key, job in by_hash.items()
            if job.status in {STATUS_PENDING, STATUS_RUNNING, STATUS_STOPPING}
        },
    )
    return changes, checking | checking_files


def query_hevc_statuses(
    db: Session,
    *,
    kind: ListKind,
    nickname: str | None = None,
    release_id: int | None = None,
    now: datetime | None = None,
) -> list[HevcReleaseStatus]:
    """Общий список ожидания HEVC включает просрочки. Расхождения типов идут в /error."""
    current = now or utcnow()
    archives, releases = _load_release_rows(db)
    file_keys = load_file_keys_by_archive_id(db, archives)
    actual = find_unpaired_avc(
        archives, now=current, file_keys_by_archive_id=file_keys
    )
    # Отрицательный SLA раскрывает catch-up, который ещё не просрочен.
    all_pending = find_unpaired_avc(
        archives, now=current, sla_hours=-1, file_keys_by_archive_id=file_keys
    )
    actual_by_archive = {item.archive_id: item for item in actual}

    selected: list[UnpairedAvc] = []
    if kind == "overdue":
        selected = [item for item in actual if item.status == "overdue"]
    elif kind == "error":
        selected = [item for item in all_pending if item.type_mismatch]
    else:
        for item in all_pending:
            # Только основной расчёт SLA может подтвердить просрочку.
            pending_item = actual_by_archive.get(item.archive_id) or replace(item, overdue=False)
            if pending_item.type_mismatch:
                continue
            selected.append(pending_item)

    if release_id is not None:
        selected = [item for item in selected if item.release_id == int(release_id)]
    elif kind in ("waiting", "overdue"):
        # Учитываем первые 24 ч SLA. Отсекаем старые AVC до группировки и поиска по нику.
        selected = [
            item for item in selected
            if item.age_hours is None or item.age_hours < HEVC_STATUS_LIST_MAX_AGE_HOURS
        ]

    release_ids = sorted({item.release_id for item in selected})
    executors = _executors_by_release(db, release_ids)
    nickname_folded = (nickname or "").strip().casefold()
    if nickname_folded:
        release_ids = [
            rid
            for rid in release_ids
            if any(
                name.casefold() == nickname_folded for name in executors.get(rid, [])
            )
        ]

    grouped: dict[int, list[UnpairedAvc]] = {}
    for item in selected:
        if item.release_id in release_ids:
            grouped.setdefault(item.release_id, []).append(item)
    changes, checking_release_ids = _file_state_by_release(
        db,
        release_ids,
        archives,
        [item for rows in grouped.values() for item in rows],
    )

    result: list[HevcReleaseStatus] = []
    for rid in release_ids:
        release = releases.get(rid)
        archive = next((row for row in archives if int(row.release_id) == rid), None)
        alias = (
            (release.release_alias if release is not None else None)
            or (archive.release_alias if archive is not None else None)
            or str(rid)
        )
        title = (release.title if release is not None else None) or ""
        result.append(
            HevcReleaseStatus(
                release_id=rid,
                alias=str(alias),
                title=str(title),
                original_title=release.original_title if release is not None else None,
                executors=executors.get(rid, []),
                items=grouped.get(rid, []),
                changes=changes.get(rid, []),
                changes_checking=rid in checking_release_ids,
                offsite=release is not None and getattr(release, "source", None) == "backoffice",
            )
        )
    if kind in ("waiting", "overdue"):
        result.sort(key=_sla_sort_key)
    else:
        result.sort(key=lambda row: (row.title or row.alias).casefold())
    return result


def query_release_detail(
    db: Session,
    release_id: int,
    *,
    now: datetime | None = None,
    avc_info_hash: str | None = None,
) -> HevcReleaseStatus | None:
    """Полная карточка либо один конкретный AVC для уведомления о переходе."""
    current = now or utcnow()
    archives, releases = _load_release_rows(db, int(release_id))
    if not archives:
        return None
    file_keys = load_file_keys_by_archive_id(db, archives)
    actual = find_unpaired_avc(
        archives, now=current, file_keys_by_archive_id=file_keys
    )
    all_pending = find_unpaired_avc(
        archives, now=current, sla_hours=-1, file_keys_by_archive_id=file_keys
    )
    actual_by_id = {item.archive_id: item for item in actual}
    items = [
        actual_by_id.get(item.archive_id) or replace(item, overdue=False)
        for item in all_pending
        if item.release_id == int(release_id)
    ]
    if avc_info_hash is not None:
        matching = {
            row.id for row in archives
            if row.info_hash.strip().lower() == avc_info_hash.strip().lower()
        }
        items = [item for item in items if item.archive_id in matching]
        if not items:
            return None
    release = releases.get(int(release_id))
    archive = archives[0]
    alias = (
        (release.release_alias if release is not None else None)
        or archive.release_alias
        or str(release_id)
    )
    title = (release.title if release is not None else None) or ""
    executors = _executors_by_release(db, [int(release_id)])
    changes, checking_release_ids = _file_state_by_release(
        db, [int(release_id)], archives, items
    )
    return HevcReleaseStatus(
        release_id=int(release_id),
        alias=str(alias),
        title=str(title),
        original_title=release.original_title if release is not None else None,
        executors=executors.get(int(release_id), []),
        items=items,
        changes=changes.get(int(release_id), []),
        changes_checking=int(release_id) in checking_release_ids,
        offsite=release is not None and getattr(release, "source", None) == "backoffice",
    )


def _html_or_dash(value: str | None) -> str:
    text = (value or "").strip()
    return html.escape(text) if text else "—"


def _release_link(row: HevcReleaseStatus) -> str:
    title = html.escape((row.title or "").strip() or row.alias)
    if row.offsite:
        return title + " · Нет на сайте"
    url = build_release_torrents_url(row.alias)
    return f'<a href="{html.escape(url, quote=True)}">{title}</a>' if url else title


def format_release_list_item(row: HevcReleaseStatus, *, kind: ListKind) -> str:
    executors_plain = ", ".join(row.executors) or "неизвестно"
    executors = html.escape(truncate_telegram_text(executors_plain, 1024))
    if kind == "overdue" or (kind == "waiting" and any(item.overdue for item in row.items)):
        state = f"просрочка {rounded_hours(row.max_overdue_hours)} ч"
    elif kind == "error":
        state = "расхождение типов AVC/HEVC"
    else:
        missing = any(item.missing for item in row.items)
        max_age = row.max_age_hours
        if missing and max_age > HEVC_SLA_HOURS:
            state = f"HEVC отсутствует уже {rounded_hours(max_age)} ч"
        elif missing:
            state = f"HEVC отсутствует {rounded_hours(max_age)} ч"
        else:
            remaining = max(0.0, HEVC_SLA_HOURS - max_age)
            state = f"ожидание, до SLA {rounded_hours(remaining)} ч"
    return f"• {_release_link(row)}\n  {html.escape(state)} · {executors}"


def split_release_list(
    rows: Sequence[HevcReleaseStatus],
    *,
    kind: ListKind,
    max_len: int = TELEGRAM_TEXT_LIMIT,
) -> list[tuple[str, list[HevcReleaseStatus]]]:
    heading = {
        "overdue": "⏰ <b>Просроченные AVC</b>",
        "waiting": "🕓 <b>Ожидают HEVC</b>",
        "error": "<b>Ошибки:</b>",
    }[kind]
    if kind in ("waiting", "overdue"):
        heading += f"\n<i>{HEVC_LIST_AGE_NOTE}</i>"
    if not rows:
        empty_text = (
            "Расхождений типов AVC/HEVC нет."
            if kind == "error"
            else "Список пуст."
        )
        return [(heading + f"\n\n{empty_text}", [])]
    chunks: list[tuple[str, list[HevcReleaseStatus]]] = []
    current = heading
    current_rows: list[HevcReleaseStatus] = []
    for row in rows:
        block = "\n\n" + format_release_list_item(row, kind=kind)
        if current_rows and telegram_text_length(current + block) > max_len:
            chunks.append((current, current_rows))
            current = heading + block
            current_rows = [row]
        else:
            current += block
            current_rows.append(row)
    chunks.append((current, current_rows))
    return chunks


def release_detail_header(row: HevcReleaseStatus) -> list[str]:
    lines = [
        f"🎬 <b>{_release_link(row)}</b>",
        f"Оригинальное название: {_html_or_dash(row.original_title)}",
        f"За HEVC отвечает: {html.escape(', '.join(row.executors) or '—')}",
    ]
    if not row.items:
        lines.extend(["", "Нет AVC, требующих HEVC"])
    for item in sorted(row.items, key=lambda value: value.torrent_id):
        if item.ignore_hevc:
            state = "игнор HEVC"
        elif item.type_mismatch:
            state = "⚠️ расхождение типов"
        elif item.status == "overdue":
            state = f"⏰ просрочка {rounded_hours(overdue_hours_past_sla(item.age_hours))} ч"
        elif item.missing:
            state = f"HEVC отсутствует уже {rounded_hours(item.age_hours)} ч"
        else:
            state = f"ожидание HEVC {rounded_hours(item.age_hours)} ч"
        lines.extend(
            [
                "",
                f"<b>AVC #{item.torrent_id}</b> · {html.escape(item.rip_family or '—')}",
                f"Серии: {html.escape(item.episodes or '—')}",
                state,
                f"Загружен: {format_msk(item.upload_created_at or item.created_at)}",
            ]
        )
    return lines


def format_release_detail(
    row: HevcReleaseStatus,
    *,
    max_len: int = TELEGRAM_TEXT_LIMIT,
    header: list[str] | None = None,
) -> str:
    lines = header.copy() if header is not None else release_detail_header(row)
    visible_changes = [item for item in row.changes if item.status in {"new", "changed"}]
    if row.changes_checking:
        lines.append("")
        if header is not None:
            lines.append(f"На момент просрочки проверка файлов ещё шла. Актуальная сводка — /status {row.release_id}")
        else:
            lines.append("Изменения файлов после HEVC (sticky) появятся позже, так как новые файлы ещё не проверены.")
    elif visible_changes:
        lines.extend(["", "<b>Изменения файлов после HEVC (sticky):</b>"])
        icon = {"new": "➕", "changed": "✏️"}
        lines.extend(
            f"{icon[item.status]} {html.escape(item.basename)} — {item.status}"
            for item in visible_changes
        )
    elif row.changes:
        lines.extend(["", "Изменений файлов после HEVC нет."])
    elif any(item.paired_hevc_archive_id is not None for item in row.items):
        lines.extend(["", "Недостаточно данных об архивных версиях AVC для сравнения файлов после HEVC."])
    result: list[str] = []
    used = 0
    for line in lines:
        separator_len = 1 if result else 0
        extra = telegram_text_length(line) + separator_len
        if used + extra > max_len:
            ellipsis_extra = telegram_text_length("…") + separator_len
            if used + ellipsis_extra <= max_len:
                result.append("…")
            break
        result.append(line)
        used += extra
    return "\n".join(result)
