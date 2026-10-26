"""Hash-confirmed folder moves between versions of one torrent.

Exact paths keep their existing version identity. Only the remaining files can
be paired, using the same filename and BLAKE3 digest, with one unique candidate
on each side. Persisted proofs let composition sync and UI retain that decision
without changing or deleting the original file-change history.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import FileChangeEvent
from app.services.torrent_files_meta import complete_path_for

KIND_RELOCATED = "relocated"


@dataclass(frozen=True)
class FileRelocation:
    relative_path: str
    full_path: str | None
    prior_info_hash: str
    prior_relative_path: str
    prior_full_path: str | None
    content_hash: str

    @property
    def details(self) -> dict[str, Any]:
        return {
            "prior_info_hash": self.prior_info_hash,
            "prior_relative_path": self.prior_relative_path,
            "prior_full_path": self.prior_full_path,
            "content_hash": self.content_hash,
            "hash_algo": "blake3",
        }


def _value(item: Any, key: str) -> Any:
    return item.get(key) if isinstance(item, dict) else getattr(item, key, None)


def _relative_path(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    normalized = value.replace("\\", "/")
    path = PurePosixPath(normalized)
    if not normalized or path.is_absolute() or ".." in path.parts or str(path) == ".":
        return ""
    return str(path)


def _hash(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _full_path(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _same_full_path(left: str | None, right: str | None) -> bool:
    return bool(left and right and complete_path_for(left) == complete_path_for(right))


def _different_folder(old: str, new: str) -> bool:
    before, after = PurePosixPath(old), PurePosixPath(new)
    return before.name == after.name and before.parent != after.parent


def parse_relocation(event: Any) -> FileRelocation | None:
    """Read a complete persisted proof; malformed legacy data proves nothing."""
    if _value(event, "kind") != KIND_RELOCATED:
        return None
    details = _value(event, "details_json")
    if not isinstance(details, dict):
        details = _value(event, "details")
    if not isinstance(details, dict) or details.get("hash_algo") != "blake3":
        return None
    current = _relative_path(_value(event, "relative_path"))
    prior = _relative_path(details.get("prior_relative_path"))
    prior_hash = _hash(details.get("prior_info_hash"))
    content = _hash(details.get("content_hash"))
    current_hash = _hash(_value(event, "info_hash"))
    if (
        not current or not prior or not prior_hash or not content
        or current_hash == prior_hash or not _different_folder(prior, current)
    ):
        return None
    return FileRelocation(
        relative_path=current,
        full_path=_full_path(_value(event, "full_path")),
        prior_info_hash=prior_hash,
        prior_relative_path=prior,
        prior_full_path=_full_path(details.get("prior_full_path")),
        content_hash=content,
    )


def load_relocations(db: Session, info_hash: str) -> dict[str, FileRelocation]:
    """Return durable proofs for this exact version, without an age cutoff."""
    normalized_hash = _hash(info_hash)
    if not normalized_hash:
        return {}
    rows = db.scalars(
        select(FileChangeEvent)
        .where(
            FileChangeEvent.info_hash == normalized_hash,
            FileChangeEvent.kind == KIND_RELOCATED,
        )
        .order_by(FileChangeEvent.id.desc())
    ).all()
    result: dict[str, FileRelocation] = {}
    for event in rows:
        relocation = parse_relocation(event)
        if relocation is not None:
            result.setdefault(relocation.relative_path, relocation)
    return result


def is_relocated_change(change_or_event: Any, relocations: dict[str, FileRelocation]) -> bool:
    """Suppress the add/remove overlay that an established folder move replaces."""
    kind = _value(change_or_event, "kind")
    relative = _relative_path(_value(change_or_event, "relative_path"))
    full = _full_path(_value(change_or_event, "full_path"))
    if kind == "added":
        return bool(relative and relative in relocations)
    if kind == "removed":
        return any(
            (relative and relative == proof.prior_relative_path)
            or _same_full_path(full, proof.prior_full_path)
            for proof in relocations.values()
        )
    if kind == "orphan":
        return any(_same_full_path(full, proof.prior_full_path) for proof in relocations.values())
    return False


def match_relocations(
    *,
    prior_info_hash: str,
    prior_files: dict[str, str | None],
    prior_hashes: dict[str, str],
    current_paths: set[str],
    current_hashes: dict[str, str],
    current_full_paths: dict[str, str | None],
) -> dict[str, FileRelocation]:
    """Match unique unmatched filename/digest pairs across different folders."""
    prior_version = _hash(prior_info_hash)
    if not prior_version:
        return {}
    old_files = {rel: full for path, full in prior_files.items() if (rel := _relative_path(path))}
    new_paths = {rel for path in current_paths if (rel := _relative_path(path))}
    old_hashes = {_relative_path(path): _hash(content) for path, content in prior_hashes.items()}
    new_hashes = {_relative_path(path): _hash(content) for path, content in current_hashes.items()}
    new_fulls = {_relative_path(path): full for path, full in current_full_paths.items()}
    old_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    new_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    # Reserve exact paths even if their content changed or no hash is available.
    for path in old_files.keys() - new_paths:
        if content := old_hashes.get(path):
            old_groups[(PurePosixPath(path).name, content)].append(path)
    for path in new_paths - old_files.keys():
        if content := new_hashes.get(path):
            new_groups[(PurePosixPath(path).name, content)].append(path)
    result: dict[str, FileRelocation] = {}
    for key, old_paths in old_groups.items():
        new_matches = new_groups.get(key, [])
        if len(old_paths) != 1 or len(new_matches) != 1:
            continue
        old, new = old_paths[0], new_matches[0]
        if not _different_folder(old, new):
            continue
        result[new] = FileRelocation(
            relative_path=new,
            full_path=_full_path(new_fulls.get(new)),
            prior_info_hash=prior_version,
            prior_relative_path=old,
            prior_full_path=_full_path(old_files[old]),
            content_hash=key[1],
        )
    return result
