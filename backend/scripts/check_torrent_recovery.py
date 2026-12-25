"""Проверка восстановления отсутствующих .torrent из qB. Только dry-run, JSON Lines в stdout."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from itertools import batched
import json
import logging
from pathlib import Path
import re
import stat
import sys
import time
from urllib.parse import parse_qs, urlsplit

if __name__ == "__main__" and __file__ != "<stdin>":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import qbittorrentapi
from qbittorrentapi import exceptions as qb_exc
from sqlalchemy import func, select, text

from app.core.config import settings
from app.db.models import QbClient, Release, TorrentArchive, TorrentFile
from app.db.session import SessionLocal
from app.logging_filters import setup_redacted_logging
from app.services.qbittorrent import ensure_announce_passkey, torrent_info_hash
from app.services.runtime_settings import get_setting_value
from app.services.torrent_archive import TorrentArchiveService, resolve_torrent_storage_root
from app.services.torrent_files_meta import extract_qb_torrent_hash, parse_torrent_file_list
from app.services.torrent_policy import _decode, raw_torrent_fields, replace_trackers
from app.utils.datetime_fmt import as_utc_iso, utcnow


ROLES = ("master", "slave")
V1 = re.compile(r"[0-9a-f]{40}")
READ_ONLY = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"


def _storage_status(service, root, row, digest):
    if not V1.fullmatch(digest):
        return "unsupported_hash"
    path = service.resolve_file_path(row)
    if path.name != f"{digest}.torrent" or path.parent != root:
        return "unsafe_path"
    try:
        meta = path.lstat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "storage_error"
    # Не разыменовываем ссылки и не считаем пустой файл отсутствующим.
    return "existing" if stat.S_ISREG(meta.st_mode) and meta.st_size else "storage_error"


def _snapshot(db, args):
    """Снимок без удержания транзакции на время сетевого обхода."""
    db.execute(text(READ_ONLY))
    root = resolve_torrent_storage_root()
    if not stat.S_ISDIR(root.stat().st_mode):
        raise NotADirectoryError
    service = TorrentArchiveService(db, storage_root=root)
    scope = (TorrentArchive.id.in_(args.ids) if args.ids
             else TorrentArchive.id.between(*args.id_range))
    query = select(
        TorrentArchive.id, TorrentArchive.release_id, TorrentArchive.torrent_id,
        TorrentArchive.info_hash, TorrentArchive.file_path, TorrentArchive.file_size,
        TorrentArchive.api_present, TorrentArchive.superseded, TorrentArchive.backoffice_trackers,
        Release.source,
    ).outerjoin(Release, Release.release_id == TorrentArchive.release_id).where(scope)
    rows = {}
    hashes = set()
    for row in db.execute(query.order_by(TorrentArchive.id)):
        digest = row.info_hash.lower()
        status = _storage_status(service, root, row, digest)
        rows[row.id] = dict(
            archive_id=row.id, release_id=row.release_id, torrent_id=row.torrent_id,
            info_hash=digest if V1.fullmatch(digest) else None, expected_size=row.file_size,
            api_present=row.api_present, superseded=row.superseded,
            tracker_policy="backoffice" if row.backoffice_trackers or row.source == "backoffice" else "site",
            status=status,
        )
        if status == "missing":
            hashes.add(digest)
    for archive_id in args.ids or ():
        rows.setdefault(archive_id, dict(archive_id=archive_id, status="no_record"))

    files = defaultdict(list)
    configs = defaultdict(list)
    key = ""
    if hashes:
        # Состав всех файлов версии, в том числе не выбранных в qB и снятых с публикации.
        h = func.lower(TorrentFile.info_hash)
        for digest, path, size in db.execute(
            select(h, TorrentFile.relative_path, TorrentFile.size).where(h.in_(hashes))
        ):
            files[digest].append((path, size))
        for client in db.scalars(select(QbClient).where(
            QbClient.enabled.is_(True), QbClient.role.in_(ROLES)
        )):
            configs[client.role].append(dict(
                host=client.host, port=client.port, username=client.username,
                password=client.password_encrypted,
            ))
        key = get_setting_value(db, "anilibria_passkey", settings.anilibria_passkey).strip()
    return rows, hashes, files, configs, key


def _tracker_check(data, fields, policy, key):
    """Моделируем подготовку оболочки в памяти. URL и ключи не попадают в отчёт."""
    if not key:
        return "missing_passkey"
    if policy == "backoffice":
        prepared = replace_trackers(data, key)
    else:
        prepared = ensure_announce_passkey(data, key)
    after = raw_torrent_fields(prepared)
    if after[b"info"] != fields[b"info"]:
        return "info_changed"
    if policy == "site":
        urls = []
        if b"announce" in after:
            urls.append(_decode(after[b"announce"])[0])
        if b"announce-list" in after:
            tiers = _decode(after[b"announce-list"])[0]
            urls.extend(url for tier in tiers for url in tier)
        matched = False
        for url in urls:
            parsed = urlsplit(url.decode("utf-8"))
            params = parse_qs(parsed.query, keep_blank_values=True)
            if parsed.hostname == "tr.libria.fun":
                if params.get("pk") != [key]:
                    return "check_passkey"
                matched = True
            elif "pk" in params or "passkey" in params:
                return "check_passkey"
        if not matched:
            return "check_trackers"
    return "ok" if prepared == data else "would_update"


def _valid_v1(info, files):
    """Парсер состава терпит неполные записи. Здесь они не доказывают пригодность копии."""
    entries = info.get(b"files", [info])
    if not files or not isinstance(entries, list) or len(files) != len(entries):
        return False
    if (b"length" in info) == (b"files" in info):
        return False
    parts = [info[b"name"]]
    for entry in entries:
        if not isinstance(entry[b"length"], int) or entry[b"length"] < 0:
            return False
        if b"files" in info:
            if not isinstance(entry[b"path"], list) or not entry[b"path"]:
                return False
            parts.extend(entry[b"path"])
    if any(not isinstance(p, bytes) or p in (b"", b".", b"..")
           or any(c in p for c in (b"/", b"\\", b"\x00")) for p in parts):
        return False
    if len({f.relative_path for f in files}) != len(files):
        return False
    length, pieces = info[b"piece length"], info[b"pieces"]
    total = sum(f.size for f in files)
    return (isinstance(length, int) and length > 0 and isinstance(pieces, bytes)
            and len(pieces) == 20 * ((total + length - 1) // length))


def _check_export(data, row, history, key):
    if not isinstance(data, bytes) or not data:
        return {"status": "invalid_torrent"}
    try:
        # Хеш именно исходных байтов info, без повторного кодирования словаря.
        if torrent_info_hash(data) != row["info_hash"]:
            return {"status": "hash_mismatch"}
        fields = raw_torrent_fields(data)
        info, _ = _decode(fields[b"info"])
        files = parse_torrent_file_list(data)
        if not _valid_v1(info, files):
            return {"status": "invalid_torrent"}
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        return {"status": "invalid_torrent"}
    total = sum(f.size for f in files)
    size_ok = None if row["expected_size"] is None else row["expected_size"] == total
    files_ok = None if not history else Counter(history) == Counter((f.relative_path, f.size) for f in files)
    try:
        trackers = _tracker_check(data, fields, row["tracker_policy"], key)
    except (ValueError, TypeError, AttributeError, IndexError):
        trackers = "check_trackers"
    if size_ok is False:
        status = "size_mismatch"
    elif files_ok is False:
        status = "files_mismatch"
    elif trackers == "info_changed":
        status = "info_changed"
    elif size_ok is None or files_ok is None or trackers not in ("ok", "would_update"):
        status = "review"
    else:
        status = "verified"
    return dict(status=status, files=len(files), size=total, size_ok=size_ok,
                files_ok=files_ok, trackers=trackers)


def _qb_error(exc):
    if isinstance(exc, (qb_exc.LoginFailed, qb_exc.HTTP401Error, qb_exc.HTTP403Error)):
        return "auth_error"
    if isinstance(exc, (NotImplementedError, qb_exc.UnsupportedQbittorrentVersion)):
        return "unsupported"
    if isinstance(exc, qb_exc.HTTP404Error):
        return "http_404"
    if isinstance(exc, qb_exc.HTTP409Error):
        return "http_409"
    return "unavailable"


@dataclass
class Source:
    client: qbittorrentapi.Client | None = field(default=None, repr=False)
    hashes: set[str] = field(default_factory=set)
    error: str | None = None
    failures: int = 0

    def close(self):
        if self.client is not None:
            with suppress(Exception):
                self.client.auth_log_out()

    def check(self, row, history, key, *, skip, delay):
        digest = row["info_hash"]
        if self.error:
            return {"status": self.error}
        if digest not in self.hashes:
            return {"status": "absent"}
        if skip:
            return {"status": "present_unchecked"}
        try:
            data = self.client.torrents_export(torrent_hash=digest)
        except Exception as exc:
            error = _qb_error(exc)
            self.failures = self.failures + 1 if error == "unavailable" else 0
            if error in ("auth_error", "unsupported"):
                self.error = error
            elif self.failures >= 3:
                # Не умножаем таймаут отключившегося клиента на весь диапазон.
                self.error = "interrupted"
            return {"status": error}
        finally:
            time.sleep(delay)
        self.failures = 0
        return _check_export(data, row, history, key)


def _connect(configs, hashes, stack):
    if len(configs) != 1:
        return Source(error="ambiguous" if configs else "not_configured")
    source = Source()
    try:
        client = qbittorrentapi.Client(
            **configs[0], REQUESTS_ARGS={"timeout": (5, 20)}, FORCE_SCHEME_FROM_HOST=True,
            RAISE_NOTIMPLEMENTEDERROR_FOR_UNIMPLEMENTED_API_ENDPOINTS=True,
            DISABLE_LOGGING_DEBUG_OUTPUT=True,
        )
        client.auth_log_in()
        source.client = client
        stack.callback(source.close)
        for batch in batched(sorted(hashes), 100):
            torrents = client.torrents_info(torrent_hashes=list(batch))
            if not isinstance(torrents, Sequence) or isinstance(torrents, (str, bytes)):
                return Source(error="inventory_error")
            for item in torrents:
                digest = extract_qb_torrent_hash(item)
                if not digest or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", digest):
                    return Source(error="inventory_error")
                if digest in hashes:
                    source.hashes.add(digest)
    except Exception as exc:
        source.error = _qb_error(exc)
    return source


def _probe(row, sources, history, key, args):
    row["history_files"] = len(history)
    for role, source in sources.items():
        skip = role == "slave" and not args.both and row["master"]["status"] == "verified"
        row[role] = source.check(row, history, key, skip=skip, delay=args.delay_ms / 1000)
    for outcome in ("verified", "review"):
        for role in ROLES:
            if row[role]["status"] == outcome:
                row.update(status=outcome, source=role)
                return
    results = {row[role]["status"] for role in ROLES}
    if results == {"absent"}:
        row["status"] = "not_found"
    elif results <= {"absent", "hash_mismatch", "size_mismatch", "files_mismatch",
                     "invalid_torrent", "info_changed"}:
        row["status"] = "rejected"
    else:
        row["status"] = "incomplete"


def _emit(kind, **fields):
    print(json.dumps(dict(kind=kind, dry_run=True, **fields), ensure_ascii=False), flush=True)


def main(argv=None, *, session_factory=SessionLocal):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--ids", nargs="+", type=int, help="ID записей torrent_archive через пробел")
    scope.add_argument("--range", dest="id_range", type=int, nargs=2, metavar=("FIRST", "LAST"),
                       help="Диапазон ID архива включительно")
    parser.add_argument("--both", action="store_true", help="Проверять экспорт slave и при успехе master")
    parser.add_argument("--delay-ms", type=int, default=200, help="Пауза после экспорта в мс (200)")
    args = parser.parse_args(argv)
    if min(args.ids or args.id_range) <= 0 or (args.id_range and args.id_range[0] > args.id_range[1]):
        parser.error("Нужны положительные ID и непустой диапазон по возрастанию")
    if not 0 <= args.delay_ms <= 60000:
        parser.error("Допустимая задержка 0–60000 мс")

    started = as_utc_iso(utcnow())
    try:
        with session_factory() as db:
            try:
                rows, hashes, files, configs, key = _snapshot(db, args)
            finally:
                db.rollback()
    except OSError:
        _emit("error", status="storage_unavailable")
        return 2
    except Exception:
        _emit("error", status="snapshot_failed")
        return 2
    if not rows:
        _emit("error", status="empty_selection")
        return 2

    counts = Counter()
    by_role = {role: Counter() for role in ROLES}
    selected = Counter()
    with ExitStack() as stack:
        sources = {r: _connect(configs[r], hashes, stack) for r in ROLES} if hashes else {}
        for archive_id in sorted(rows):
            row = rows[archive_id]
            if row["status"] == "missing":
                _probe(row, sources, files[row["info_hash"]], key, args)
                for role in ROLES:
                    by_role[role][row[role]["status"]] += 1
                if row["status"] == "verified":
                    selected[row["source"]] += 1
            counts[row["status"]] += 1
            _emit("archive", **row)
    _emit("summary", started_at=started, finished_at=as_utc_iso(utcnow()), total=len(rows),
          both=args.both, counts=counts, by_role=by_role, verified_sources=selected)
    role_errors = any(set(results) - {"absent", "present_unchecked", "verified"}
                      for results in by_role.values())
    return int(role_errors or bool(set(counts) - {"verified", "existing"}))


if __name__ == "__main__":
    setup_redacted_logging(level=logging.WARNING)
    raise SystemExit(main())
