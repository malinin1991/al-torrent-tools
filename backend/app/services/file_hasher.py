"""BLAKE3-хеширование файлов с gate size+mtime."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from app.utils.datetime_fmt import utcnow
from pathlib import Path
from queue import Empty, Queue
from typing import Callable

import blake3
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import DiskFileHash

logger = logging.getLogger(__name__)

HASH_ALGO = "blake3"
# Лимит для Unraid/массива: не разгонять I/O сверх разумного.
HASH_WORKERS_MIN = 1
HASH_WORKERS_MAX = 8


@dataclass
class HashResult:
    full_path: str
    size: int
    mtime: float
    content_hash: str
    hashed: bool  # True если файл реально читали
    skipped_gate: bool


def clamp_hash_workers(value: int | str | None, *, default: int | None = None) -> int:
    """1..8; default из settings.file_hash_workers."""
    fallback = settings.file_hash_workers if default is None else default
    try:
        n = int(fallback if value is None else value)
    except (TypeError, ValueError):
        try:
            n = int(fallback)
        except (TypeError, ValueError):
            n = 3
    return max(HASH_WORKERS_MIN, min(HASH_WORKERS_MAX, n))


def normalize_file_hash_workers_setting(value: str | int | None) -> str:
    """Значение для хранения в Setting / ответа API."""
    return str(clamp_hash_workers(value))


def hash_file_blake3(
    path: Path,
    *,
    chunk_size: int | None = None,
    open_fn: Callable[..., object] | None = None,
) -> str:
    """Стриминг BLAKE3. open_fn — для тестов (mock)."""
    size = chunk_size if chunk_size is not None else settings.file_hash_chunk_size
    opener = open_fn or open
    hasher = blake3.blake3()
    with opener(path, "rb") as handle:  # type: ignore[arg-type]
        while True:
            chunk = handle.read(size)  # type: ignore[union-attr]
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _apply_hash_row(
    db: Session,
    *,
    full_path: str,
    size: int,
    mtime: float,
    content_hash: str,
    hashed: bool,
) -> HashResult:
    now = utcnow()
    row = db.scalar(select(DiskFileHash).where(DiskFileHash.full_path == full_path).limit(1))
    if not hashed and row is not None:
        row.last_checked_at = now
        return HashResult(
            full_path=full_path,
            size=size,
            mtime=mtime,
            content_hash=row.content_hash,
            hashed=False,
            skipped_gate=True,
        )

    if row is None:
        row = DiskFileHash(
            full_path=full_path,
            size=size,
            mtime=mtime,
            content_hash=content_hash,
            hash_algo=HASH_ALGO,
            last_checked_at=now,
            last_hashed_at=now,
        )
        db.add(row)
    else:
        row.size = size
        row.mtime = mtime
        row.content_hash = content_hash
        row.hash_algo = HASH_ALGO
        row.last_checked_at = now
        row.last_hashed_at = now
    return HashResult(
        full_path=full_path,
        size=size,
        mtime=mtime,
        content_hash=content_hash,
        hashed=True,
        skipped_gate=False,
    )


def upsert_disk_hash(
    db: Session,
    path: Path,
    *,
    log_fn: Callable[[str], None] | None = None,
    open_fn: Callable[..., object] | None = None,
) -> HashResult:
    """Хеширует файл или обновляет last_checked_at при совпадении size+mtime."""
    resolved = path.resolve()
    full_path = str(resolved)
    stat = resolved.stat()
    size = int(stat.st_size)
    mtime = float(stat.st_mtime)

    row = db.scalar(select(DiskFileHash).where(DiskFileHash.full_path == full_path).limit(1))
    if row is not None and int(row.size) == size and float(row.mtime) == mtime and row.content_hash:
        result = _apply_hash_row(
            db,
            full_path=full_path,
            size=size,
            mtime=mtime,
            content_hash=row.content_hash,
            hashed=False,
        )
        db.commit()
        db.refresh(row)
        return result

    message = f"[1] [1/1] хеширую `{full_path}` ({format_file_size(size)})"
    if log_fn:
        log_fn(message)
    else:
        logger.info(message)

    content_hash = hash_file_blake3(resolved, open_fn=open_fn)
    result = _apply_hash_row(
        db,
        full_path=full_path,
        size=size,
        mtime=mtime,
        content_hash=content_hash,
        hashed=True,
    )
    db.commit()
    row = db.scalar(select(DiskFileHash).where(DiskFileHash.full_path == full_path).limit(1))
    if row is not None:
        db.refresh(row)
    return result


def hash_file_against_torrent(
    db: Session, *, torrent_bytes: bytes, info_hash: str, relative_path: str,
    full_paths: dict[str, str | None], media_root: Path,
) -> HashResult | None:
    """MKV и .!qB сосуществуют. Проверяем обычный файл по всем его кускам v1.

    На границах нужны байты соседних файлов в порядке списка info.files.
    BLAKE3 считаем за то же чтение, только по байтам целевого файла.
    Непроверенные данные не должны перезаписывать сохранённый хеш.
    """
    from app.services.qbittorrent import _decode_bencode, torrent_info_hash
    from app.services.torrent_files_meta import (
        QB_INCOMPLETE_SUFFIX, is_under_media_root, normalize_rel_path, parse_torrent_file_list,
    )

    if torrent_info_hash(torrent_bytes) != info_hash:
        return None
    root, _ = _decode_bencode(torrent_bytes)
    info = root[b"info"]
    length, pieces = info.get(b"piece length"), info.get(b"pieces")
    if not isinstance(length, int) or length <= 0 or not isinstance(pieces, bytes):
        return None
    files = parse_torrent_file_list(torrent_bytes)
    entries = info.get(b"files", [info])
    if not isinstance(entries, list) or len(files) != len(entries) or any(f.size < 0 for f in files):
        return None
    total = sum(f.size for f in files)
    if len(pieces) != 20 * ((total + length - 1) // length):
        return None
    targets = [f for f in files if normalize_rel_path(f.relative_path) == relative_path]
    if len(targets) != 1 or not targets[0].size:
        return None
    target = targets[0]
    start = sum(f.size for f in files[:target.file_index])
    piece = start // length
    pos = piece * length
    end = min(total, ((start + target.size + length - 1) // length) * length)
    digest, chunk_hash = blake3.blake3(), hashlib.sha1()
    offset = 0
    target_path = target_stat = None
    for entry in files:
        if pos >= end:
            break
        begin = offset
        offset += entry.size
        if offset <= pos:
            continue
        full = full_paths.get(normalize_rel_path(entry.relative_path))
        if not full:
            return None
        path = Path(full).resolve()
        if path.name.endswith(QB_INCOMPLETE_SUFFIX) or not is_under_media_root(path, media_root=media_root):
            return None
        if not path.is_file() or path.stat().st_size != entry.size:
            return None
        with path.open("rb") as stream:
            if entry == target:
                target_path, target_stat = path, os.fstat(stream.fileno())
            stream.seek(pos - begin)
            while pos < min(offset, end):
                boundary = min((piece + 1) * length, end)
                data = stream.read(min(1024 * 1024, min(offset, boundary) - pos))
                if not data:
                    return None
                chunk_hash.update(data)
                if entry == target:
                    digest.update(data)
                pos += len(data)
                if pos == boundary:
                    if chunk_hash.digest() != pieces[20 * piece:20 * (piece + 1)]:
                        return None
                    piece += 1
                    chunk_hash = hashlib.sha1()
    if pos != end or target_path is None or target_stat is None:
        return None
    stat = target_path.stat()
    if (
        not os.path.samestat(stat, target_stat)
        or stat.st_mtime_ns != target_stat.st_mtime_ns
        or stat.st_size != target.size
    ):
        return None
    result = _apply_hash_row(
        db, full_path=str(target_path), size=stat.st_size, mtime=stat.st_mtime,
        content_hash=digest.hexdigest(), hashed=True,
    )
    db.commit()
    return result


def format_file_size(size: int) -> str:
    """Размер для логов: МБ по умолчанию; ≥1024 МБ — в ГБ. Округление до 2 знаков."""
    mb_bytes = 1024 * 1024
    gb_bytes = mb_bytes * 1024
    if size >= gb_bytes:
        return f"{size / gb_bytes:.2f} GB"
    return f"{size / mb_bytes:.2f} MB"


def _format_hash_log(
    *,
    worker_id: int,
    index: int,
    total: int,
    full_path: str,
    size: int,
) -> str:
    return (
        f"[{worker_id}] [{index}/{total}] хеширую `{full_path}` "
        f"({format_file_size(size)})"
    )


def hash_paths_parallel(
    db: Session,
    paths: list[Path],
    *,
    workers: int = 1,
    log_fn: Callable[[str], None] | None = None,
    open_fn: Callable[..., object] | None = None,
    progress_total: int | None = None,
    progress_start: int = 0,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, int]:
    """Gate на вызывающем потоке; BLAKE3 в ThreadPoolExecutor; upsert в БД последовательно.

    Ошибка одного файла не валит весь проход (errors++).
    Лог в начале хеша: ``[worker] [index/total] хеширую `path` (N.NN MB|GB)``.
    index считает gate+hash (сквозной прогресс по файлам).

    should_stop: кооперативная остановка — текущие файлы в потоках дожимаются,
    новые не стартуют. Уже записанные хеши остаются в БД (progress_index / gated / hashed).
    """
    worker_count = clamp_hash_workers(workers)
    hashed = 0
    gated = 0
    errors = 0
    stopped = 0
    if not paths:
        return {
            "hashed": 0,
            "gated": 0,
            "errors": 0,
            "progress_index": progress_start,
            "stopped": 0,
        }

    unique: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        try:
            key = str(path.resolve())
        except OSError:
            errors += 1
            continue
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)

    progress_lock = threading.Lock()
    progress_index = progress_start
    # Логи из воркеров — в очередь; JobLog/Session только на вызывающем потоке.
    pending_logs: Queue[str] = Queue()

    def _flush_logs() -> None:
        while True:
            try:
                message = pending_logs.get_nowait()
            except Empty:
                break
            if log_fn:
                log_fn(message)
            else:
                logger.info(message)

    def _emit(message: str) -> None:
        # При workers>1 и log_fn (JobLog/Session) — только через очередь на main.
        if worker_count <= 1 or log_fn is None:
            if log_fn:
                log_fn(message)
            else:
                logger.info(message)
        else:
            pending_logs.put(message)

    def _stop_requested() -> bool:
        return bool(should_stop and should_stop())

    need_hash: list[tuple[str, int, float]] = []
    for path_i, path in enumerate(unique):
        if path_i > 0 and path_i % 50 == 0 and _stop_requested():
            stopped = 1
            break
        try:
            resolved = path.resolve()
            full_path = str(resolved)
            stat = resolved.stat()
        except OSError as exc:
            errors += 1
            message = f"хеш пропуск `{path}`: {exc}"
            if log_fn:
                log_fn(message)
            else:
                logger.warning(message)
            continue
        size = int(stat.st_size)
        mtime = float(stat.st_mtime)
        row = db.scalar(select(DiskFileHash).where(DiskFileHash.full_path == full_path).limit(1))
        if row is not None and int(row.size) == size and float(row.mtime) == mtime and row.content_hash:
            _apply_hash_row(
                db,
                full_path=full_path,
                size=size,
                mtime=mtime,
                content_hash=row.content_hash,
                hashed=False,
            )
            gated += 1
            progress_index += 1
            continue
        need_hash.append((full_path, size, mtime))

    if gated:
        db.commit()

    if stopped:
        return {
            "hashed": hashed,
            "gated": gated,
            "errors": errors,
            "progress_index": progress_index,
            "stopped": 1,
        }

    batch_files = gated + len(need_hash)
    display_total = progress_total if progress_total and progress_total > 0 else (progress_start + batch_files)
    if display_total < 1:
        display_total = 1

    def _log_start(worker_id: int, full_path: str, size: int) -> None:
        nonlocal progress_index
        with progress_lock:
            progress_index += 1
            index = progress_index
            message = _format_hash_log(
                worker_id=worker_id,
                index=index,
                total=display_total,
                full_path=full_path,
                size=size,
            )
        _emit(message)

    def _worker(item: tuple[str, int, float], worker_id: int) -> tuple[int, str, int, float, str]:
        full_path, size, mtime = item
        _log_start(worker_id, full_path, size)
        digest = hash_file_blake3(Path(full_path), open_fn=open_fn)
        return worker_id, full_path, size, mtime, digest

    def _stats() -> dict[str, int]:
        return {
            "hashed": hashed,
            "gated": gated,
            "errors": errors,
            "progress_index": progress_index,
            "stopped": stopped,
        }

    def _record_success(full_path: str, size: int, mtime: float, digest: str) -> None:
        nonlocal hashed
        _flush_logs()
        _apply_hash_row(
            db,
            full_path=full_path,
            size=size,
            mtime=mtime,
            content_hash=digest,
            hashed=True,
        )
        hashed += 1
        if hashed % 25 == 0:
            db.commit()

    def _record_error(full_path: str, exc: BaseException) -> None:
        nonlocal errors
        errors += 1
        _flush_logs()
        message = f"хеш ошибка `{full_path}`: {exc}"
        if log_fn:
            log_fn(message)
        else:
            logger.warning(message)

    if not need_hash:
        return _stats()

    if worker_count <= 1:
        for item in need_hash:
            if _stop_requested():
                stopped = 1
                break
            full_path, size, mtime = item
            try:
                _, path, size, mtime, digest = _worker(item, 1)
                _record_success(path, size, mtime, digest)
            except Exception as exc:  # noqa: BLE001 — изоляция одного файла
                _record_error(full_path, exc)
        db.commit()
        return _stats()

    slots: Queue[int] = Queue()
    for wid in range(1, worker_count + 1):
        slots.put(wid)

    def _worker_with_slot(item: tuple[str, int, float]) -> tuple[int, str, int, float, str]:
        worker_id = slots.get()
        try:
            return _worker(item, worker_id)
        finally:
            slots.put(worker_id)

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        items_iter = iter(need_hash)
        futures: dict[object, str] = {}

        def _submit_next() -> bool:
            """True если задача поставлена."""
            if _stop_requested():
                return False
            try:
                item = next(items_iter)
            except StopIteration:
                return False
            fut = pool.submit(_worker_with_slot, item)
            futures[fut] = item[0]
            return True

        for _ in range(worker_count):
            if not _submit_next():
                break

        while futures:
            if _stop_requested():
                stopped = 1
            done, _pending = wait(list(futures.keys()), timeout=0.5, return_when=FIRST_COMPLETED)
            _flush_logs()
            for fut in done:
                full_path = futures.pop(fut)
                try:
                    _worker_id, path, size, mtime, digest = fut.result()
                    _record_success(path, size, mtime, digest)
                except Exception as exc:  # noqa: BLE001 — изоляция одного файла
                    _record_error(full_path, exc)
                if stopped or _stop_requested():
                    stopped = 1
                else:
                    _submit_next()
    _flush_logs()
    db.commit()
    return _stats()
