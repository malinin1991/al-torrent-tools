"""Select a historical torrent version using verified folder relocations."""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.db.models import DiskFileHash, EncoderFileReadiness, FileChangeEvent, TorrentArchive, TorrentFile
from app.services.file_relocations import KIND_RELOCATED, FileRelocation, match_relocations, parse_relocation
from app.services.torrent_files_meta import complete_path_for, normalize_rel_path


def _content_hash(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _load_content_hashes_by_version(
    db: Session,
    *,
    files_by_version: dict[str, dict[str, str | None]],
    exclude_disk_paths: set[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Batch per-version snapshots before consulting legacy disk hashes."""
    result: dict[str, dict[str, str]] = {info_hash: {} for info_hash in files_by_version}
    if not files_by_version:
        return result
    for snapshot in db.scalars(
        select(EncoderFileReadiness).where(
            EncoderFileReadiness.info_hash.in_(list(files_by_version)),
            EncoderFileReadiness.hash_algo == "blake3",
        )
    ).all():
        version = _content_hash(snapshot.info_hash)
        relative = normalize_rel_path(snapshot.relative_path)
        content = _content_hash(snapshot.content_hash)
        if version in files_by_version and relative in files_by_version[version] and content:
            result[version][relative] = content

    # These rows predate per-version readiness snapshots. An old file need not
    # still exist: its last BLAKE3 digest is the evidence being compared.
    excluded = {str(complete_path_for(path)) for path in exclude_disk_paths or () if path}
    sources_by_full: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for version, files in files_by_version.items():
        for relative, full in files.items():
            if relative in result[version] or not full:
                continue
            if str(complete_path_for(full)) in excluded:
                continue
            sources_by_full[str(full)].add((version, relative))
            sources_by_full[str(complete_path_for(full))].add((version, relative))
    if sources_by_full:
        for disk in db.scalars(
            select(DiskFileHash).where(
                DiskFileHash.full_path.in_(list(sources_by_full)),
                DiskFileHash.hash_algo == "blake3",
            )
        ).all():
            content = _content_hash(disk.content_hash)
            if not content:
                continue
            for version, relative in sources_by_full.get(disk.full_path, ()):
                result[version].setdefault(relative, content)
    return result


def load_prior_content_hashes(
    db: Session,
    *,
    prior_hash: str,
    prior_files: dict[str, str | None],
    exclude_disk_paths: set[str] | None = None,
) -> dict[str, str]:
    """Read snapshots first; optionally exclude mutable post-hash disk paths."""
    normalized = _content_hash(prior_hash)
    if not normalized or not prior_files:
        return {}
    files = {normalize_rel_path(path): full for path, full in prior_files.items() if path}
    return _load_content_hashes_by_version(
        db, files_by_version={normalized: files}, exclude_disk_paths=exclude_disk_paths
    )[normalized]


def find_relocation_prior(
    db: Session,
    *,
    torrent_id: int,
    current_hash: str,
    release_id: int,
    current_paths: set[str],
    current_hashes: dict[str, str],
    current_full_paths: dict[str, str | None],
) -> tuple[TorrentArchive | None, dict[str, FileRelocation]]:
    """Find a prior only after current hashes confirm a directory relocation.

    This supplements the ordinary same-torrent/exact-path selection. Active
    parallel torrents, newer archives and uncertain codec/rip families cannot
    establish a new lineage merely because some filenames coincide.
    """
    normalized = _content_hash(current_hash)
    if not normalized or not current_paths or not current_hashes:
        return None, {}
    current = db.scalar(
        select(TorrentArchive)
        .where(
            TorrentArchive.info_hash == normalized,
            TorrentArchive.torrent_id == torrent_id,
            TorrentArchive.release_id == release_id,
        )
        .order_by(TorrentArchive.id.desc())
        .limit(1)
    )
    if current is None:
        return None, {}

    # Local import avoids a cycle when file_tracker calls this fallback.
    from app.services.file_tracker import FileTrackerService

    current_codec, current_family = FileTrackerService._sticky_rip_identity(current)
    if not current_codec or not current_family:
        return None, {}
    candidates = db.scalars(
        select(TorrentArchive)
        .where(
            TorrentArchive.release_id == release_id,
            TorrentArchive.id < current.id,
            TorrentArchive.info_hash != normalized,
            or_(TorrentArchive.superseded.is_(True), TorrentArchive.api_present.is_(False)),
        )
        .order_by(TorrentArchive.id.desc())
    ).all()
    by_hash: dict[str, TorrentArchive] = {}
    for candidate in candidates:
        candidate_hash = _content_hash(candidate.info_hash)
        _candidate_codec, candidate_family = FileTrackerService._sticky_rip_identity(candidate)
        if (
            candidate_hash
            and candidate_hash != normalized
            and candidate_family == current_family
            and FileTrackerService._same_sticky_rip_family(
                current_codec=current_codec,
                current_family=current_family,
                candidate=candidate,
            )
        ):
            by_hash.setdefault(candidate_hash, candidate)
    if not by_hash:
        return None, {}
    # A proven newer version replaces its ancestors as the comparison point,
    # even if an ancestor contains more of the currently returning files. Using
    # that larger overlap would erase additions after an intermediate deletion.
    ancestors: set[str] = set()
    if len(by_hash) > 1:
        for event in db.scalars(
            select(FileChangeEvent).where(
                FileChangeEvent.release_id == release_id,
                FileChangeEvent.info_hash.in_(list(by_hash)),
                FileChangeEvent.kind == KIND_RELOCATED,
            )
        ).all():
            child = by_hash.get(_content_hash(event.info_hash))
            proof = parse_relocation(event)
            parent = by_hash.get(proof.prior_info_hash) if proof is not None else None
            if child is not None and parent is not None and child.id > parent.id:
                ancestors.add(proof.prior_info_hash)
    by_hash = {version: candidate for version, candidate in by_hash.items() if version not in ancestors}
    files_by_version: dict[str, dict[str, str | None]] = {version: {} for version in by_hash}
    for file in db.scalars(
        select(TorrentFile).where(TorrentFile.info_hash.in_(list(by_hash)))
    ).all():
        version = _content_hash(file.info_hash)
        if version in files_by_version and file.relative_path:
            files_by_version[version][normalize_rel_path(file.relative_path)] = file.full_path
    hashes_by_version = _load_content_hashes_by_version(
        db,
        files_by_version=files_by_version,
        exclude_disk_paths={full for full in current_full_paths.values() if full},
    )
    matches: list[tuple[TorrentArchive, dict[str, FileRelocation]]] = []
    for version, candidate in by_hash.items():
        relocations = match_relocations(
            prior_info_hash=version,
            prior_files=files_by_version[version],
            prior_hashes=hashes_by_version[version],
            current_paths=current_paths,
            current_hashes=current_hashes,
            current_full_paths=current_full_paths,
        )
        if relocations:
            matches.append((candidate, relocations))
    if not matches:
        return None, {}
    best_overlap = max(len(relocations) for _candidate, relocations in matches)
    strongest = [(candidate, relocations) for candidate, relocations in matches
                 if len(relocations) == best_overlap]
    # Sequential republish can move A -> B -> C while changing torrent_id each
    # time. Equal confirmed current content belongs to one observable line;
    # equal-sized but different subsets remain ambiguous.
    signatures = {
        tuple(sorted((path, proof.content_hash)
                     for path, proof in relocations.items()))
        for _candidate, relocations in strongest
    }
    if len(signatures) != 1:
        return None, {}
    return max(strongest, key=lambda item: item[0].id)
