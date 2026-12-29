"""Whole-instance backup and restore: accounts, libraries, spaces, originals.

The recovery unit is the instance, not one catalogue (see the migration and
recovery contract): the account registry and session secret, every private
library, every shared space and the original bytes, captured together.

A snapshot is a plain directory tree, readable without Iris::

    <dest>/iris-backup-20260923T140000Z/
        manifest.json          when, by which Iris, and the sha256 of the list below
        files.jsonl.gz         every file: root, path, size, mtime, sha256
        data/...               the data/ root
        media/...              the media/ root, when there is one
    <dest>/iris-db-pages/      databases of a disk without reflink (below)

``python3 -m core.library.instance_backup databases`` writes those databases into a
copy of the tree.

The list is gzip over one JSON object per line, so ``zcat`` and ``grep`` or
``jq`` read it, and it is whole in every snapshot: no backup needs another's
list. Until format 3 it was the ``files`` array of manifest.json, as text;
those snapshots stay readable.

SQLite files are copied with the online backup API, and a run whose
databases changed meanwhile (SQLite's ``data_version``) is taken again. On a
disk that can reflink (btrfs, XFS), a database identical to the previous
snapshot's copy is then hard-linked to it, and a changed one shares the
blocks it did not change. Elsewhere (ext4, NTFS, exFAT) the databases are
kept beside the snapshots, in ``iris-db-pages/``, as a full copy plus the
pages each later snapshot changed (see :mod:`core.catalog.page_delta` and
:func:`_keep_as_pages`); a manifest lists the chain each one needs and the
retention never deletes a link a kept snapshot lists. Either way a daily
backup does not store the whole catalogue again. Catalogued originals, trash and
copied bytes are checked before publication; files linked because nothing
about them changed are re-read a slice per day (see ``_RECHECK_DAYS``), not
all every time: that would read the whole library on every backup. Everything Iris can rebuild
(FAISS indexes, vector sidecars, thumbnails, half-received uploads) is left
out: it would double the size and be stale on restore anyway.

Snapshots are incremental the way ``rsync --link-dest`` is: a file whose size,
mtime, ctime and inode match the previous snapshot is hard-linked instead of copied,
so each snapshot is complete and browsable while an unchanged photo occupies
the destination disk once. Content is reused, not only paths: a file at a new
path (moved into an account, a renamed folder) or duplicating another is
hashed and, when the destination already holds those bytes, linked to them.
Only files whose size matches something already backed up are hashed first. Backup files are made read-only because a hard
link shared by several snapshots must never be edited in place.

A snapshot is written under a temporary name and renamed only when complete;
a crash leaves an ``.incomplete-*`` directory that is never used as a base.

Restore never overwrites: it rebuilds each root beside the live one (a
database kept as pages is rebuilt from its chain), verifies every hash, then
swaps directories and keeps the previous state as
``<root>.before-restore-<stamp>``. It needs the server stopped.

Every manifest records the Iris version and commit that wrote it, and how it
may be retired: ``policy`` snapshots are subject to :func:`prune`, ``pinned``
ones are kept forever. A manifest without that field predates the retention
policy and is never pruned either.

Standard library only, so restore can run on the host without Iris'
dependencies: ``python3 -m core.library.instance_backup --help``.
"""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import itertools
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Collection, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from pathlib import Path

from core.catalog import catalog_table, page_delta
from core.library.file_digest import FileDigest

# The entries in FILE_LIST, compressed, and manifest.json with the rest: what
# is written now. An older Iris reads manifest.json first and refuses the
# snapshot by its format.
FORMAT_VERSION = 3
# Read only: the entries inside manifest.json, without (1) and with (2)
# databases kept as pages.
_INLINE_FORMATS = (1, 2)
_READABLE_FORMATS = (*_INLINE_FORMATS, FORMAT_VERSION)
MANIFEST = "manifest.json"
FILE_LIST = "files.jsonl.gz"
# Most of the list is hashes, which do not compress: a higher level takes
# twice the time for a list 8% smaller.
_LIST_COMPRESSION = 1
_LIST_BATCH = 1000  # entries turned into text, or back, at a time
# Beside the snapshots: the full copies and page deltas of the databases of
# a destination that cannot reflink, shared by every snapshot that needs them.
PAGES_DIR = "iris-db-pages"
SNAPSHOT_PREFIX = "iris-backup-"
INCOMPLETE_PREFIX = ".incomplete-"
PRUNING_PREFIX = ".pruning-"
LOCK_NAME = ".iris-backup.lock"
POLICY = "policy"  # may be pruned by the retention policy
PINNED = "pinned"  # kept until someone deletes it by hand
# What a snapshot takes from the previous one. INCREMENTAL hard-links what did
# not change; FULL_SHARED gives every file its own inode but, on a disk that
# can reflink, shares the unchanged bytes; FULL writes every byte again.
INCREMENTAL = "incremental"
FULL_SHARED = "full-reflink"
FULL = "full"
KINDS = (INCREMENTAL, FULL_SHARED, FULL)
_PROJECT = Path(__file__).resolve().parents[2]
_CHUNK = 1024 * 1024
_SQLITE_HEADER = b"SQLite format 3\x00"

# Rebuildable or transient: never part of the recovery unit.
_EXCLUDED_SUFFIXES = (
    ".faiss", ".vec", ".vec.tmp", ".vec.lock", ".sq8", ".sq8.tmp", ".part", "-wal", "-shm", "-journal",
)
# Iris makes these inside its own data folder. A folder of the same name among the
# person's photos holds originals like any other.
_EXCLUDED_DIRS = {"thumbnails", "incoming", "sync_uploads"}


# Passes looking for files that arrived during the backup before giving up:
# each copies what the previous one found, so a sync that keeps adding files
# faster than they are copied would otherwise never let the backup finish.
_ARRIVAL_PASSES = 5


# Unchanged files are linked without reading them. To still notice a copy that
# rots on the backup disk, each day re-reads the slice of them due that day, so
# daily backups go through the whole library once in this many days.
_RECHECK_DAYS = 30


class BackupError(RuntimeError):
    """The backup or restore cannot proceed safely."""


@dataclass
class Entry:
    root: str
    path: str
    size: int
    mtime_ns: int
    sha256: str
    kind: str  # "sqlite" | "file"
    source_ctime_ns: int | None = None
    source_inode: int | None = None
    source_device: int | None = None
    # A database kept in PAGES_DIR, not in the snapshot's tree: a full copy
    # then the page deltas over it, oldest first (see core.catalog.page_delta).
    pages: list[str] | None = None


@dataclass
class Manifest:
    format: int
    created_at: str
    roots: dict[str, str]
    files: list[Entry] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Catalogue entries whose original existed nowhere when the snapshot was
    # taken, as "users/<id>/iris.db:<path>": reported, not fatal (see
    # _preflight_originals), and accepted by verify for this snapshot only.
    missing_originals: list[str] = field(default_factory=list)
    iris_version: str | None = None
    iris_commit: str | None = None
    # None: written before the retention policy existed, so never pruned.
    retention: str | None = None
    # One of KINDS; None: written before full backups existed.
    kind: str | None = None

    def dump(self, snapshot: Path) -> None:
        """Write the file list, then the manifest.json that vouches for it.

        Both reach the disk before this returns, so a snapshot renamed into
        place after it cannot turn up with half a list. The text goes out in
        batches: a large library's list is never whole in memory.
        """
        listing = snapshot / FILE_LIST
        encode = json.JSONEncoder(separators=(",", ":")).encode
        with listing.open("wb") as raw:
            # No name or time in the header: equal entries give equal bytes.
            with gzip.GzipFile(
                filename="", mode="wb", compresslevel=_LIST_COMPRESSION, fileobj=raw, mtime=0
            ) as packed:
                for start in range(0, len(self.files), _LIST_BATCH):
                    packed.write("".join([
                        encode({k: v for k, v in vars(entry).items() if v is not None}) + "\n"
                        for entry in self.files[start:start + _LIST_BATCH]
                    ]).encode("ascii"))
            raw.flush()
            os.fsync(raw.fileno())
        payload = {
            key: value for key, value in vars(self).items() if key != "files"
        } | {"files": {FILE_LIST: _sha256(listing)}}
        with (snapshot / MANIFEST).open("w", encoding="utf-8") as writer:
            writer.write(json.dumps(payload, indent=1, sort_keys=True) + "\n")
            writer.flush()
            os.fsync(writer.fileno())

    @classmethod
    def load(cls, snapshot: Path) -> Manifest:
        payload = json.loads((snapshot / MANIFEST).read_text(encoding="utf-8"))
        if payload.get("format") not in _READABLE_FORMATS:
            raise BackupError(f"formato de backup desconhecido: {payload.get('format')}")
        if payload["format"] in _INLINE_FORMATS:
            payload["files"] = [Entry(**item) for item in payload["files"]]
        else:
            listing = snapshot / FILE_LIST
            if _sha256(listing) != payload["files"][FILE_LIST]:
                raise BackupError(f"lista de arquivos alterada ou incompleta: {FILE_LIST}")
            payload["files"] = []
            with gzip.open(listing, "rb") as lines:
                while batch := list(itertools.islice(lines, _LIST_BATCH)):
                    payload["files"] += [
                        Entry(**item) for item in json.loads(b"[" + b",".join(batch) + b"]")
                    ]
        known = {name for name in cls.__dataclass_fields__}
        return cls(**{key: value for key, value in payload.items() if key in known})


@dataclass(frozen=True)
class Summary:
    snapshot: Path
    files: int
    bytes_total: int
    copied: int
    linked: int
    warnings: list[str]


# -- walking the live instance ------------------------------------------------


def _excluded(root_name: str, relative: Path) -> bool:
    folders = relative.parts[:-1]
    if "__pycache__" in folders:
        return True
    if root_name == "data" and folders:
        # data/thumbnails, data/users/1/thumbnails, data/spaces/1/incoming
        own = folders[2:3] if folders[0] in ("users", "spaces") else folders[:1]
        if _EXCLUDED_DIRS.intersection(own):
            return True
    name = relative.name
    return name.startswith(".probe-") or name.endswith(_EXCLUDED_SUFFIXES)


def _walk(root_name: str, root: Path) -> Iterator[Path]:
    """Regular files under ``root``, sorted, without following symlinks."""
    for directory, subdirs, files in os.walk(root):
        subdirs.sort()
        for name in sorted(files):
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(root)
            if not _excluded(root_name, relative):
                yield relative


def _is_sqlite(path: Path) -> bool:
    """Whether the file is an SQLite database.

    A ``.db`` is asked of SQLite, not opened here: the backup also runs inside
    the server, and closing any descriptor of a file drops every POSIX lock
    the process holds on it, SQLite's included. Another process closing the
    database would then remove the WAL the server is still writing to.
    """
    if path.suffix.lower() == ".db":
        try:
            if path.stat().st_size == 0:
                return False
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
                connection.execute("PRAGMA schema_version").fetchone()
        except OSError:
            return False
        except sqlite3.DatabaseError as exc:
            # Any other error is of a database: its capture reports it.
            return exc.sqlite_errorcode != sqlite3.SQLITE_NOTADB
        return True
    try:
        with path.open("rb") as handle:
            return handle.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except OSError:
        return False


def _recheck_due(sha256: str, day: int) -> bool:
    return int(sha256[:8], 16) % _RECHECK_DAYS == day % _RECHECK_DAYS


def _sha256(path: Path) -> str:
    return FileDigest.sha256(path, _CHUNK)


def _copy_hashing(source: Path, destination: Path) -> str:
    digest = hashlib.sha256()
    with source.open("rb") as reader, destination.open("wb") as writer:
        while chunk := reader.read(_CHUNK):
            digest.update(chunk)
            writer.write(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    return digest.hexdigest()


# linux/fs.h FICLONE: make a file share another's blocks (btrfs, XFS reflink).
_FICLONE = 0x40049409
# Granularity of the comparison with the previous copy of a database: the
# filesystem block, so an unchanged block stays shared.
_BLOCK = 4096


def _clone(source: Path, destination: Path) -> bool:
    """Write ``destination`` as a reflink of ``source``; False where the disk has none."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        with source.open("rb") as reader, destination.open("wb") as writer:
            fcntl.ioctl(writer.fileno(), _FICLONE, reader.fileno())
    except OSError:
        destination.unlink(missing_ok=True)
        return False
    return True


def _share_blocks(earlier: Path, fresh: Path) -> bool:
    """Rewrite ``fresh`` as a reflink of ``earlier`` with only the differing blocks written.

    The bytes stay exactly ``fresh``'s; on a copy-on-write disk the blocks a
    database did not change since the previous snapshot are stored once.
    """
    patched = fresh.with_name(fresh.name + ".shared")
    if not _clone(earlier, patched):
        return False
    try:
        with fresh.open("rb") as reader, patched.open("r+b") as writer:
            offset = 0
            while chunk := reader.read(_CHUNK):
                old = writer.read(len(chunk))
                if old != chunk:
                    for start in range(0, len(chunk), _BLOCK):
                        block = chunk[start:start + _BLOCK]
                        if old[start:start + _BLOCK] != block:
                            writer.seek(offset + start)
                            writer.write(block)
                offset += len(chunk)
                writer.seek(offset)
            writer.truncate(offset)
            writer.flush()
            os.fsync(writer.fileno())
        os.replace(patched, fresh)
    except BaseException:
        patched.unlink(missing_ok=True)
        raise
    return True


def _keep_what_changed(
    target: Path, entry: Entry, previous: tuple[Path, Manifest] | None, kind: str = INCREMENTAL
) -> bool:
    """Store a database copy as little as the previous snapshot allows; True if linked.

    An identical copy becomes a hard link to the previous one (incremental
    snapshots only), a changed one shares its unchanged blocks where the disk
    can reflink (not in a FULL snapshot), and otherwise the fresh copy stays.
    """
    if previous is None or kind == FULL:
        return False
    snapshot = previous[0]
    known = _previous_entry(entry, previous)
    if known is None or known.pages:
        return False
    earlier = snapshot / known.root / known.path
    if not earlier.is_file():
        return False
    if kind == INCREMENTAL and (known.sha256, known.size) == (entry.sha256, entry.size):
        staged = target.with_name(target.name + ".link")
        if _link(earlier, staged):
            os.replace(staged, target)
            return True
    _share_blocks(earlier, target)
    return False


# A chain of page deltas is cut, and the database stored whole again, after
# this many deltas, when one delta would hold more than this share of the
# pages (the idle rewrite of a catalogue, core.catalog.catalog_layout, moves almost
# all of them), or when the deltas together would outgrow the database: a
# restore then never reads more than about twice the database.
_DELTA_LIMIT = 14
_DELTA_SHARE = 0.5


def _page_name(stamp: str, entry: Entry) -> str:
    """A page-store file name: unique per snapshot and database, legible, valid on exFAT."""
    tag = hashlib.sha1(f"{entry.root}/{entry.path}".encode()).hexdigest()[:8]
    return f"{stamp}-{tag}-{Path(entry.path).name}"


def _can_reflink(directory: Path) -> bool:
    """Whether files in ``directory`` can share blocks (see :func:`_clone`)."""
    probe = directory / ".probe-reflink"
    clone = directory / ".probe-reflink-clone"
    try:
        probe.write_bytes(b"\0" * _BLOCK)
        return _clone(probe, clone)
    finally:
        probe.unlink(missing_ok=True)
        clone.unlink(missing_ok=True)


def _previous_entry(entry: Entry, previous: tuple[Path, Manifest] | None) -> Entry | None:
    if previous is None:
        return None
    return next(
        (e for e in previous[1].files
         if e.root == entry.root and e.path == entry.path and e.kind == "sqlite"),
        None,
    )


def _keep_as_pages(
    target: Path, entry: Entry, previous: tuple[Path, Manifest] | None, kind: str,
    store: Path, name: str, written: list[Path],
) -> tuple[bool, Path, bool]:
    """Keep a database in the page store, on a destination that cannot reflink.

    An unchanged database reuses the previous chain, a changed one adds a
    delta of the pages it changed, and a new chain starts with the fresh copy
    itself (moved, not written again) on a full backup, when the previous
    chain is unusable or when it is due (see ``_DELTA_LIMIT``). Sets
    ``entry.pages``; returns whether nothing was written, a readable copy of
    the database for the checks and whether the chain was already proven to
    hash to the entry.
    """
    # Holds account databases, password hashes included: private like a snapshot.
    store.mkdir(mode=0o700, exist_ok=True)
    known = _previous_entry(entry, previous)
    chain = list(known.pages) if known is not None and known.pages else None
    if kind == INCREMENTAL and chain:
        try:
            older = page_delta.Chain([store / layer for layer in chain])
            if (known.sha256, known.size) == (entry.sha256, entry.size):
                if older.digest() == (entry.sha256, entry.size):
                    entry.pages = chain
                    return True, target, True
                diff = None
            else:
                diff = page_delta.changed_pages(older, target)
        except page_delta.PageDeltaError:
            diff = None  # a damaged chain: start a new one rather than build on it
        if diff is not None and diff[1] == known.sha256:
            changed, _ = diff
            pages = entry.size // older.page_size
            if (len(chain) - 1 < _DELTA_LIMIT and len(changed) <= _DELTA_SHARE * pages
                    and older.delta_pages + len(changed) <= pages):
                layer = store / f"{name}.delta"
                if layer.exists():
                    raise BackupError(f"{layer} já existe")
                written.append(layer)
                page_delta.write_delta(target, changed, layer, base=chain[-1],
                                       result_sha256=entry.sha256)
                os.chmod(layer, 0o444)
                entry.pages = [*chain, layer.name]
                return False, target, False
    full = store / name
    if full.exists():
        raise BackupError(f"{full} já existe")
    written.append(full)
    os.replace(target, full)
    os.chmod(full, 0o444)
    entry.pages = [full.name]
    return False, full, False


def _sqlite_copy(source: Path, destination: Path) -> None:
    # Read-only URI: the backup must never create or migrate anything.
    reader = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        writer = sqlite3.connect(destination)
        try:
            reader.backup(writer)
        finally:
            writer.close()
    finally:
        reader.close()


def _identity(path: Path) -> tuple[int, int, int, int, int] | None:
    """A cheap change detector for a source file, including same-size rewrites."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _snapshot_file(
    source: Path, manifest: Manifest, snapshot: Path, *, resolve_source: bool = True
) -> Path | None:
    """Map an original to snapshot bytes; offline verify never reads the old host."""
    absolute = source if source.is_absolute() else Path.cwd() / source
    resolved = absolute.resolve() if resolve_source else Path(os.path.normpath(absolute))
    for name, original_root in sorted(manifest.roots.items(), key=lambda pair: -len(pair[1])):
        try:
            relative = resolved.relative_to(Path(original_root))
        except ValueError:
            continue
        return snapshot / name / relative
    return None


_ORIGINAL_COLUMNS = ("caminho", "relative_path", "storage_path", "library_id")


def _catalogue_originals(
    database: Path, media_root: Path, sqlite_options: str, label: str | None = None
) -> Iterator[tuple[str, list[Path], str | None]]:
    """Each catalogued item of ``database`` as (key, candidate paths, recorded path).

    The candidates are where the server looks for the original, in its order:
    the library root plus storage path, the account media plus relative path,
    then the recorded absolute path and its file name under the account media.
    """
    label = label or f"users/{database.parent.name}/iris.db"
    with sqlite3.connect(database.resolve().as_uri() + f"?{sqlite_options}", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        # A snapshot an older Iris took keeps the items under their old name.
        catalog_table.read_legacy(connection)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(media)")}
        selected = [name for name in _ORIGINAL_COLUMNS if name in columns]
        if not selected:
            return
        roots: dict[int, Path] = {}
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_libraries'"
        ).fetchone():
            roots = {
                int(lib_id): Path(root)
                for lib_id, root in connection.execute("SELECT id, root_path FROM media_libraries")
                if root
            }
        for row in connection.execute(f"SELECT {', '.join(selected)} FROM media").fetchall():
            candidates: list[Path] = []
            if "storage_path" in columns and "library_id" in columns and row["storage_path"] and row["library_id"] in roots:
                candidates.append(roots[row["library_id"]] / row["storage_path"])
            if "relative_path" in columns and row["relative_path"]:
                candidates.append(media_root / row["relative_path"])
            caminho = row["caminho"] if "caminho" in columns else None
            if caminho:
                path = Path(caminho)
                candidates.append(path if path.is_absolute() else Path.cwd() / path)
                candidates.append(media_root / path.name)
            recorded = caminho or (row["relative_path"] if "relative_path" in columns else None) or (
                row["storage_path"] if "storage_path" in columns else None
            )
            yield f"{label}:{recorded}", candidates, caminho


def _account_media_roots(users_db: Path, sqlite_options: str) -> dict[int, Path]:
    if not users_db.is_file():
        return {}
    with sqlite3.connect(users_db.resolve().as_uri() + f"?{sqlite_options}", uri=True) as connection:
        return {int(uid): Path(root) for uid, root in connection.execute("SELECT id, media_root FROM users")}


ACCEPTED_MISSING_FILE = "backup_accepted_missing.json"


def _accepted_missing(data: Path) -> set[str]:
    try:
        payload = json.loads((data / ACCEPTED_MISSING_FILE).read_text())
        return {str(key) for key in payload.get("accepted", [])}
    except (FileNotFoundError, ValueError, AttributeError):
        return set()


def _record_accepted_missing(data: Path, keys: set[str]) -> None:
    path = data / ACCEPTED_MISSING_FILE
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(
        {"accepted": sorted(keys), "updated_at": datetime.now(UTC).isoformat()}, indent=1
    ))
    os.replace(temporary, path)


def _preflight_originals(
    roots: dict[str, Path], previous: tuple[Path, Manifest] | None, *, accept_missing: bool = False
) -> list[str]:
    """Check the live catalogues before copying anything; return the accepted absent originals.

    A missing original is never accepted silently: a disk that mounted only in
    part, or files deleted before the first backup, look exactly like items
    whose file never existed. The administrator accepts the current absences
    once (``accept_missing``, recorded in ``data/`` and so in the backup);
    accepted ones are then reported, and any new absence fails again, as does
    an original the previous snapshot held. Everything is decided before a
    single byte is copied.
    """
    data = roots["data"]
    media_roots = _account_media_roots(data / "users.db", "mode=ro")
    recorded = _accepted_missing(data)
    accepted = recorded | (set(previous[1].missing_originals) if previous else set())
    previously_held = {entry.root + "/" + entry.path for entry in previous[1].files} if previous else set()

    def held_before(candidate: Path) -> bool:
        if previous is None:
            return False
        copied = _snapshot_file(candidate, previous[1], previous[0], resolve_source=False)
        return copied is not None and copied.relative_to(previous[0]).as_posix() in previously_held

    missing: list[str] = []
    unaccepted: list[tuple[str, object, bool]] = []  # key, example, held by the previous snapshot
    unmounted: list[str] = []
    for database in sorted(data.glob("users/*/iris.db")):
        try:
            user_id = int(database.parent.name)
        except ValueError:
            continue
        media_root = media_roots.get(user_id, data / "users" / str(user_id) / "media")
        total = absent = 0
        for key, candidates, caminho in _catalogue_originals(database, media_root, "mode=ro"):
            total += 1
            if any(candidate.is_file() for candidate in candidates):
                continue
            absent += 1
            if key in accepted:
                missing.append(key)
            else:
                unaccepted.append((key, caminho or candidates, any(held_before(c) for c in candidates)))
        if total and absent == total:
            unmounted.append(f"{database.relative_to(data)} ({total} itens)")

    if unaccepted and not accept_missing:
        example = unaccepted[0][1]
        vanished = [item for item in unaccepted if item[2]]
        if vanished:
            reason = (f"{len(vanished)} originais que estavam no backup anterior sumiram "
                      f"(por exemplo {vanished[0][1]}); restaure-os desse backup")
        elif unmounted:
            reason = (f"nenhum original de {', '.join(unmounted)} foi encontrado (por exemplo {example}): "
                      "o disco de mídia está montado?")
        else:
            reason = (f"{len(unaccepted)} originais do catálogo não foram encontrados em lugar nenhum "
                      f"(por exemplo {example})")
        raise BackupError(
            f"{reason}. Se esses arquivos já estavam perdidos e você aceita backups sem eles, rode "
            "./scripts/server.sh backup --accept-missing (vale só para os ausentes de agora)."
        )
    if unaccepted:
        _record_accepted_missing(data, recorded | {key for key, _, _ in unaccepted})
        missing.extend(key for key, _, _ in unaccepted)
    return missing


# A database is captured together with the others in a window of seconds,
# then captured again to prove nothing wrote to it meanwhile. A write in
# that window (a phone renewing its session, say) retries the databases only.
_DB_CAPTURE_ATTEMPTS = 5
_DB_CAPTURE_RETRY_SECONDS = 2.0


def _watch(source: Path) -> sqlite3.Connection:
    return sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)


def _data_version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA data_version").fetchone()[0])


def _capture_databases(
    databases: list[tuple[str, Path, Path, Path]], manifest: Manifest,
) -> list[tuple[Path, Entry]]:
    """Copy every SQLite database with the online backup API, all within one short window.

    They are taken after the other files, so the copy of a catalogue never
    misses a file it references, and they are taken together, so the
    accounts' databases agree with each other. Returns each fresh copy and
    its entry, already in the manifest; :func:`_create` then keeps only what
    changed since the previous snapshot.
    """
    changed: Path | None = None
    for attempt in range(_DB_CAPTURE_ATTEMPTS):
        if attempt:
            time.sleep(_DB_CAPTURE_RETRY_SECONDS)
        entries: list[Entry] = []
        # SQLite's data_version moves when another connection commits: watching
        # each database from before its copy to after the last one tells whether
        # any changed in the window, without copying them all a second time.
        watchers = [_watch(source) for _, _, source, _ in databases]
        try:
            versions = [_data_version(watcher) for watcher in watchers]
            for name, relative, source, target in databases:
                target.unlink(missing_ok=True)
                stat = source.stat()
                _sqlite_copy(source, target)
                entries.append(Entry(name, relative.as_posix(), target.stat().st_size,
                                     stat.st_mtime_ns, _sha256(target), "sqlite"))
            changed = next(
                (source for (_, _, source, _), watcher, version
                 in zip(databases, watchers, versions, strict=True)
                 if _data_version(watcher) != version),
                None,
            )
        finally:
            for watcher in watchers:
                watcher.close()
        if changed is None:
            manifest.files.extend(entries)
            return [(target, entry) for (_, _, _, target), entry in zip(databases, entries, strict=True)]
    raise BackupError(f"banco mudou durante o backup: {changed}")


def _check_references(
    manifest: Manifest, snapshot: Path, *, check_source: bool = True,
    databases: dict[str, Path] | None = None,
) -> None:
    """Refuse a snapshot whose copied catalogues cannot find their originals.

    ``databases`` maps "root/path" to a readable copy of a database that is
    not in the snapshot's tree (one kept as pages).
    """
    data_root = snapshot / "data"
    sqlite_options = "mode=ro" if check_source else "mode=ro&immutable=1"
    registered = {entry.root + "/" + entry.path for entry in manifest.files}
    databases = databases or {}

    def found(*pattern: str) -> list[tuple[str, Path]]:
        """The snapshot's databases data/<pattern>, by path relative to data/."""
        paths = {p.relative_to(data_root).as_posix(): p for p in data_root.glob("/".join(pattern))}
        for key, path in databases.items():
            parts = key.split("/")
            if len(parts) == len(pattern) + 1 and parts[0] == "data" and all(
                want in ("*", got) for want, got in zip(pattern, parts[1:], strict=True)
            ):
                paths[key.removeprefix("data/")] = path
        return sorted(paths.items())

    users_db = databases.get("data/users.db", data_root / "users.db")
    media_roots: dict[int, Path] = {}
    if users_db.is_file():
        with sqlite3.connect(users_db.resolve().as_uri() + f"?{sqlite_options}", uri=True) as connection:
            if connection.execute("SELECT 1 FROM users LIMIT 1").fetchone() and (
                "data/secret_key" not in registered
            ):
                raise BackupError("secret_key ausente no backup")
            for user_id, db_path, root in connection.execute(
                "SELECT id, db_path, media_root FROM users"
            ):
                media_roots[int(user_id)] = Path(root)
                for label, source in (("banco", Path(db_path)), ("mídia", Path(root))):
                    if check_source and label == "banco" and not source.exists():
                        # An account may have been created without opening its catalogue yet.
                        continue
                    copied = _snapshot_file(source, manifest, snapshot, resolve_source=check_source)
                    if copied is None:
                        raise BackupError(f"{label} da conta {user_id} fora do backup: {source}")
                    if label == "banco" and source.exists() and (
                        copied.relative_to(snapshot).as_posix() not in registered
                    ):
                        raise BackupError(f"{label} da conta {user_id} ausente no backup: {source}")

    accepted_missing = set(manifest.missing_originals)
    for relative, database in found("users", "*", "iris.db"):
        try:
            user_id = int(Path(relative).parent.name)
        except ValueError:
            continue
        media_root = media_roots.get(user_id, Path(manifest.roots["data"]) / "users" / str(user_id) / "media")
        for key, candidates, caminho in _catalogue_originals(
            database, media_root, sqlite_options, relative
        ):
            source = next(
                (
                    candidate for candidate in candidates
                    if (candidate.is_file() if check_source else (
                        (copied := _snapshot_file(
                            candidate, manifest, snapshot, resolve_source=False
                        )) is not None
                        and copied.relative_to(snapshot).as_posix() in registered
                    ))
                ),
                None,
            )
            if source is None:
                if key in accepted_missing:
                    continue  # absent before this snapshot; recorded in the manifest
                raise BackupError(f"original indisponível em {relative}: {caminho or candidates}")
            copied = _snapshot_file(source, manifest, snapshot, resolve_source=check_source)
            if (copied is None or not copied.is_file()
                    or copied.relative_to(snapshot).as_posix() not in registered):
                raise BackupError(f"original fora do backup em {relative}: {source}")

        with sqlite3.connect(database.resolve().as_uri() + f"?{sqlite_options}", uri=True) as connection:
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='library_trash'"
            ).fetchone():
                for (held_path,) in connection.execute(
                    "SELECT trash_path FROM library_trash WHERE trash_path IS NOT NULL"
                ):
                    held = Path(held_path)
                    copied = _snapshot_file(held, manifest, snapshot, resolve_source=check_source)
                    if (check_source and not held.is_file()) or copied is None or (
                        copied.relative_to(snapshot).as_posix() not in registered
                    ):
                        raise BackupError(f"original na lixeira ausente no backup: {held}")

    for space, database in found("spaces", "*", "space.db"):
        with sqlite3.connect(database.resolve().as_uri() + f"?{sqlite_options}", uri=True) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(items)")}
            if not columns:
                continue
            active = "WHERE purged_at IS NULL" if "purged_at" in columns else ""
            for (name,) in connection.execute(f"SELECT storage_name FROM items {active}"):
                relative = Path(space).parent / "media" / name
                if f"data/{relative.as_posix()}" not in registered:
                    raise BackupError(f"original do espaço ausente no backup: {relative}")


# -- version --------------------------------------------------------------------


def iris_version() -> str | None:
    try:
        with (_PROJECT / "pyproject.toml").open("rb") as handle:
            return str(tomllib.load(handle)["project"]["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return None


def iris_commit() -> str | None:
    """The commit this code came from: from the environment inside a container
    (the image carries no .git), from git on a checkout."""
    commit = os.environ.get("IRIS_COMMIT", "").strip()
    if commit:
        return commit
    try:
        result = subprocess.run(
            ["git", "-C", str(_PROJECT), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


@contextmanager
def _exclusive(dest: Path) -> Iterator[None]:
    """One backup or prune at a time per destination, across processes."""
    with (dest / LOCK_NAME).open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError("já existe um backup em andamento neste destino") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


# -- create ---------------------------------------------------------------------


def _link(existing: Path, target: Path) -> bool:
    """Reuse the previous snapshot's copy; False means copy instead.

    exFAT/FAT external disks have no hard links, and a previous snapshot may
    have been pruned by hand: both are reasons to copy, not to fail.
    """
    try:
        os.link(existing, target)
        return True
    except OSError:
        return False


def _latest(dest: Path) -> tuple[Path, Manifest] | None:
    snapshots = sorted(p for p in dest.glob(f"{SNAPSHOT_PREFIX}*") if p.is_dir())
    for snapshot in reversed(snapshots):
        try:
            return snapshot, Manifest.load(snapshot)
        except (OSError, ValueError, KeyError, TypeError, BackupError):
            continue
    return None


def _check_roots(roots: dict[str, Path], dest: Path) -> None:
    if "data" not in roots:
        raise BackupError("a raiz 'data' é obrigatória")
    if not (roots["data"] / "users.db").is_file():
        raise BackupError(f"{roots['data']} não parece uma instalação Iris (falta users.db)")
    for name, root in roots.items():
        if not root.is_dir():
            raise BackupError(f"raiz '{name}' ausente: {root}")
    resolved_dest = dest.resolve()
    for name, root in roots.items():
        resolved = root.resolve()
        if resolved_dest == resolved or resolved_dest.is_relative_to(resolved):
            raise BackupError(f"o destino não pode ficar dentro da raiz '{name}' ({root})")


def create(
    roots: dict[str, Path],
    dest: Path,
    *,
    now: datetime | None = None,
    retention: str = POLICY,
    accept_missing: bool = False,
    kind: str = INCREMENTAL,
) -> Summary:
    """Write one complete snapshot of ``roots`` under ``dest``.

    ``accept_missing`` accepts the catalogued originals absent right now
    (see :func:`_preflight_originals`); later backups keep accepting those only.
    ``kind`` says how much the snapshot may reuse from the previous one (KINDS).
    """
    if retention not in (POLICY, PINNED):
        raise BackupError(f"retenção desconhecida: {retention}")
    if kind not in KINDS:
        raise BackupError(f"tipo de backup desconhecido: {kind}")
    dest.mkdir(parents=True, exist_ok=True)
    _check_roots(roots, dest)
    with _exclusive(dest):
        return _create(roots, dest, now, retention, accept_missing, kind)


def _create(
    roots: dict[str, Path], dest: Path, now: datetime | None, retention: str,
    accept_missing: bool = False, kind: str = INCREMENTAL,
) -> Summary:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    # Two backups in the same second (a manual one right after the scheduled
    # one) must not collide.
    suffix = 0
    while (dest / f"{SNAPSHOT_PREFIX}{stamp}{f'-{suffix}' if suffix else ''}").exists():
        suffix += 1
    if suffix:
        stamp = f"{stamp}-{suffix}"
    final = dest / f"{SNAPSHOT_PREFIX}{stamp}"
    work = dest / f"{INCOMPLETE_PREFIX}{stamp}"
    # The tree contains originals and possibly the effective session secret.
    work.mkdir(mode=0o700)
    written: list[Path] = []  # page-store files of this run, removed if it fails
    try:
        previous = _latest(dest)
        # A first snapshot copies every byte whatever was asked.
        kind = FULL if previous is None else kind
        from_previous = {INCREMENTAL: _link, FULL_SHARED: _clone}.get(kind)

        def reuse(existing: Path, target: Path) -> bool:
            # Identical files within this snapshot are stored once whatever the kind.
            if existing.is_relative_to(work):
                return _link(existing, target)
            return from_previous is not None and from_previous(existing, target)

        def healthy(stored: Path, sha256: str, size: int, *, read: bool) -> bool:
            """Whether a copy in the destination can stand for the original again.

            One that rotted, or that the disk no longer reads, is replaced from
            the original: linked once more, it would be in every later backup.
            """
            if from_previous is None or stored.is_relative_to(work):
                return True  # not reused, or written and verified by this run
            if stored in damaged:
                return False
            try:
                intact = stored.stat().st_size == size and (not read or _sha256(stored) == sha256)
            except FileNotFoundError:
                return True  # pruned by hand: nothing to link, so it is copied
            except OSError:
                intact = False
            if not intact:
                damaged.add(stored)
            return intact

        base: dict[tuple[str, str], Entry] = (
            {(e.root, e.path): e for e in previous[1].files} if previous else {}
        )
        manifest = Manifest(
            format=FORMAT_VERSION,
            created_at=(now or datetime.now(UTC)).isoformat(),
            roots={name: str(root.resolve()) for name, root in roots.items()},
            iris_version=iris_version(),
            iris_commit=iris_commit(),
            retention=retention,
            kind=kind,
        )
        # Before copying anything: a vanished original or an unmounted media disk
        # should fail in seconds, not after the whole library was copied.
        manifest.missing_originals = _preflight_originals(roots, previous, accept_missing=accept_missing)
        if manifest.missing_originals:
            manifest.warnings.append(
                f"{len(manifest.missing_originals)} itens do catálogo sem o arquivo original, aceitos "
                "pelo administrador (listados em missing_originals no manifesto)"
            )
        copied = linked = 0
        damaged: set[Path] = set()  # stored copies found bad, and copied again
        # Content already in the destination, by (sha256, size): the previous
        # snapshot's files and this run's copies. A file that moved (a library
        # attached to an account, a folder renamed) or that duplicates another is
        # linked to that copy instead of being written again.
        by_content: dict[tuple[str, int], Path] = {}
        if previous is not None:
            for item in previous[1].files:
                if item.kind == "file":
                    by_content.setdefault((item.sha256, item.size), previous[0] / item.root / item.path)
        known_sizes = {size for _, size in by_content}
        observed: dict[Path, tuple[int, int, int, int, int]] = {}
        databases: list[tuple[str, Path, Path, Path]] = []
        scanned: set[Path] = set()
        # Linked from the previous snapshot: not due for a re-read today, or
        # already read before it was linked.
        unread: set[tuple[str, str]] = set()
        today = (now or datetime.now(UTC)).toordinal()

        def capture(name: str, root: Path, relative: Path) -> None:
            nonlocal copied, linked
            source = root / relative
            scanned.add(source)
            target = work / name / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            before = _identity(source)
            if before is None:
                raise BackupError(f"arquivo mudou durante o backup: {source}")
            stat = source.stat()
            known = base.get((name, relative.as_posix()))
            unchanged = (
                previous is not None and known is not None and known.kind == "file"
                and known.size == stat.st_size and known.mtime_ns == stat.st_mtime_ns
                and known.source_ctime_ns == stat.st_ctime_ns
                and known.source_inode == stat.st_ino
                and known.source_device == stat.st_dev
            )
            # An unchanged file is still not a database: no need to open it.
            if not unchanged and _is_sqlite(source):
                # Captured after every other file, together (see below).
                databases.append((name, relative, source, target))
                return
            else:
                stored = previous[0] / name / relative if unchanged else None
                if (
                    stored is not None
                    and healthy(
                        stored, known.sha256, known.size, read=_recheck_due(known.sha256, today)
                    )
                    and reuse(stored, target)
                ):
                    entry = known
                    linked += 1
                    unread.add((name, known.path))
                else:
                    # Hashing first costs a read; only worth it when some copy
                    # already in the destination has this size.
                    reused = None
                    if stat.st_size in known_sizes:
                        digest = _sha256(source)
                        existing = by_content.get((digest, stat.st_size))
                        if (
                            existing is not None
                            and healthy(existing, digest, stat.st_size, read=True)
                            and reuse(existing, target)
                        ):
                            reused = digest
                    if reused is None:
                        digest = _copy_hashing(source, target)
                        if stored in damaged and digest != known.sha256:
                            # The date says it is the same file; its bytes do not.
                            manifest.warnings.append(
                                f"original alterado sem mudar de data: {name}/{relative.as_posix()}"
                            )
                        if by_content.get((digest, stat.st_size)) in damaged:
                            by_content[(digest, stat.st_size)] = target
                        else:
                            by_content.setdefault((digest, stat.st_size), target)
                        known_sizes.add(stat.st_size)
                        copied += 1
                    else:
                        linked += 1
                    entry = Entry(name, relative.as_posix(), stat.st_size,
                                  stat.st_mtime_ns, digest, "file", stat.st_ctime_ns,
                                  stat.st_ino, stat.st_dev)
                state = _identity(source)
                if state != before:
                    raise BackupError(f"arquivo mudou durante o backup: {source}")
                observed[source] = state
            os.chmod(target, 0o444)
            manifest.files.append(entry)

        for name, root in sorted(roots.items()):
            for relative in _walk(name, root):
                capture(name, root, relative)

        def capture_arrivals() -> None:
            """Copies the files that arrived since they were last looked for.

            A phone syncing during the backup adds files to the media roots.
            """
            for _ in range(_ARRIVAL_PASSES):
                found = [
                    (name, root, relative)
                    for name, root in sorted(roots.items())
                    for relative in _walk(name, root)
                    if root / relative not in scanned
                ]
                if not found:
                    return
                for item in found:
                    capture(*item)
            raise BackupError("arquivos continuam chegando durante o backup")

        # Before the catalogues: a database that appeared is captured with the rest.
        capture_arrivals()

        configured_secret = os.environ.get("IRIS_SECRET_KEY")
        if configured_secret:
            # The environment takes precedence over data/secret_key at startup.
            # Capture the effective secret, detaching a previously linked file.
            secret_target = work / "data" / "secret_key"
            secret_target.unlink(missing_ok=True)
            unread.discard(("data", "secret_key"))
            secret_target.write_text(configured_secret)
            os.chmod(secret_target, 0o400)
            manifest.files = [
                entry for entry in manifest.files
                if not (entry.root == "data" and entry.path == "secret_key")
            ]
            manifest.files.append(Entry(
                "data", "secret_key", secret_target.stat().st_size, 0,
                _sha256(secret_target), "file",
            ))
        databases_before = len(databases)
        captured = _capture_databases(databases, manifest)
        # Files written while the catalogues were copied may be in them. One
        # that arrives after this pass is not in them, so this snapshot is
        # complete without it and the next backup takes it.
        capture_arrivals()
        if len(databases) != databases_before:
            raise BackupError("um banco de dados apareceu durante o backup")
        _check_references(manifest, work)

        # Each copy then keeps only what changed since the previous snapshot:
        # a hard link or shared blocks where the disk allows, else page deltas.
        located: dict[str, Path] = {}  # "root/path" -> a readable copy, for the checks
        proven: set[str] = set()  # page chains already read back this run
        fresh_copies: list[Path] = []  # stand-ins for page-kept databases, dropped once checked
        as_pages = bool(captured) and not _can_reflink(work)
        for target, entry in captured:
            if as_pages:
                key = f"{entry.root}/{entry.path}"
                reused, readable, ok = _keep_as_pages(
                    target, entry, previous, kind, dest / PAGES_DIR, _page_name(stamp, entry), written
                )
                located[key] = readable
                if ok:
                    proven.add(key)
                if readable == target:
                    fresh_copies.append(target)
            else:
                reused = _keep_what_changed(target, entry, previous, kind)
                os.chmod(target, 0o444)
            linked += reused
            copied += not reused
        for source, state in observed.items():
            if _identity(source) != state:
                raise BackupError(f"arquivo mudou durante o backup: {source}")

        if damaged:
            manifest.warnings.append(
                f"{len(damaged)} cópias danificadas no disco de backup, refeitas a partir dos "
                f"originais (os backups anteriores ainda as têm): "
                + ", ".join(sorted(path.relative_to(previous[0]).as_posix() for path in damaged)[:10])
            )
        manifest.dump(work)
        os.chmod(work / FILE_LIST, 0o444)
        os.chmod(work / MANIFEST, 0o444)
        _write_snapshot_summary(work / "summary.json", manifest)
        os.chmod(work / "summary.json", 0o444)
        problems = _verify_tree(work, manifest, unread=unread, located=located, proven=proven)
        if problems:
            raise BackupError("backup incompleto: " + "; ".join(problems[:10]))
        for copy in fresh_copies:
            copy.unlink()
        os.rename(work, final)
        return Summary(
            snapshot=final,
            files=len(manifest.files),
            bytes_total=sum(entry.size for entry in manifest.files),
            copied=copied,
            linked=linked,
            warnings=manifest.warnings,
        )
    except BaseException:
        # A failed run must not consume space or look like a recoverable backup.
        for layer in written:
            layer.unlink(missing_ok=True)
        if work.exists():
            shutil.rmtree(work)
        raise


# -- verify -----------------------------------------------------------------------


def _integrity(path: Path) -> str:
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        try:
            return str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return str(exc)


def _rebuild_pages(entry: Entry, store: Path, destination: Path) -> str | None:
    """Write a page-kept database to ``destination``; a problem, or None if it is the entry's."""
    label = f"{entry.root}/{entry.path}"
    try:
        chain = page_delta.Chain([store / layer for layer in entry.pages or ()])
        destination.parent.mkdir(parents=True, exist_ok=True)
        result = chain.write_to(destination)
    except page_delta.PageDeltaError as exc:
        return f"cadeia de páginas inutilizável: {label}: {exc}"
    if result != (entry.sha256, entry.size) or chain.result_sha256 not in (None, entry.sha256):
        return f"conteúdo alterado: {label} (a cadeia de páginas não reproduz o banco)"
    return None


def _verify_tree(
    snapshot: Path, manifest: Manifest, *, unread: Collection[tuple[str, str]] = (),
    located: dict[str, Path] | None = None, proven: Collection[str] = (),
) -> list[str]:
    """Problems in ``snapshot``; files in ``unread`` (root, path) are checked by size only.

    A database kept as pages is rebuilt from its chain and checked like a
    copy: its hash, then ``integrity_check``. ``located`` gives copies of
    such databases already at hand (the fresh ones while a backup is
    written), whose chains are then only hashed, and not at all for the
    ``proven`` ones.
    """
    problems: list[str] = []
    located = dict(located or {})
    store = snapshot.parent / PAGES_DIR
    if not any(e.root == "data" and e.path == "users.db" for e in manifest.files):
        problems.append("o backup não contém data/users.db")
    with tempfile.TemporaryDirectory(prefix="iris-verify-") as scratch:
        for entry in manifest.files:
            path = snapshot / entry.root / entry.path
            label = f"{entry.root}/{entry.path}"
            if entry.pages is not None:
                readable = located.get(label)
                if readable is None:
                    # Mirrors the tree, so the reference check finds the account's id.
                    readable = Path(scratch) / entry.root / entry.path
                    problem = _rebuild_pages(entry, store, readable)
                    located[label] = readable
                elif label in proven:
                    problem = None
                else:
                    try:
                        digest = page_delta.Chain([store / layer for layer in entry.pages]).digest()
                    except page_delta.PageDeltaError as exc:
                        digest = None
                        problem = f"cadeia de páginas inutilizável: {label}: {exc}"
                    else:
                        problem = None if digest == (entry.sha256, entry.size) else (
                            f"conteúdo alterado: {label} (a cadeia de páginas não reproduz o banco)"
                        )
                if problem is not None:
                    problems.append(problem)
                elif (result := _integrity(readable)) != "ok":
                    problems.append(f"banco corrompido: {label}: {result}")
                continue
            if not path.is_file():
                problems.append(f"faltando: {label}")
            elif path.stat().st_size != entry.size or (
                (entry.root, entry.path) not in unread and _sha256(path) != entry.sha256
            ):
                problems.append(f"conteúdo alterado: {label}")
            elif entry.kind == "sqlite" and (result := _integrity(path)) != "ok":
                problems.append(f"banco corrompido: {label}: {result}")
        if not problems:
            try:
                _check_references(manifest, snapshot, check_source=False, databases=located)
            except (BackupError, sqlite3.Error) as exc:
                problems.append(str(exc))
    return problems


def verify(snapshot: Path) -> list[str]:
    """Every problem found in ``snapshot``; an empty list means it is sound."""
    if snapshot.name.startswith(INCOMPLETE_PREFIX):
        return ["backup incompleto: foi interrompido antes de terminar"]
    try:
        manifest = Manifest.load(snapshot)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"manifesto ilegível: {exc}"]
    except BackupError as exc:
        return [str(exc)]
    return _verify_tree(snapshot, manifest)


# -- listing and retention -------------------------------------------------------


@dataclass(frozen=True)
class SnapshotInfo:
    path: Path
    created_at: datetime
    iris_version: str | None
    iris_commit: str | None
    retention: str | None  # None: from before the retention policy
    files: int
    bytes_total: int
    kind: str | None = None  # None: from before full backups existed

    @property
    def prunable(self) -> bool:
        return self.retention == POLICY


def _write_snapshot_summary(path: Path, manifest: Manifest) -> None:
    """Tiny metadata file beside manifest.json so listing snapshots stays O(1)."""
    payload = {
        "format": manifest.format,
        "created_at": manifest.created_at,
        "iris_version": manifest.iris_version,
        "iris_commit": manifest.iris_commit,
        "retention": manifest.retention,
        "kind": manifest.kind,
        "files": len(manifest.files),
        "bytes_total": sum(entry.size for entry in manifest.files),
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _load_snapshot_info(path: Path) -> SnapshotInfo:
    summary_path = path / "summary.json"
    if summary_path.is_file():
        data = json.loads(summary_path.read_text(encoding="utf-8"))
        if int(data.get("format", 0)) in _READABLE_FORMATS:
            return SnapshotInfo(
                path=path,
                created_at=datetime.fromisoformat(str(data["created_at"])),
                iris_version=data.get("iris_version"),
                iris_commit=data.get("iris_commit"),
                retention=data.get("retention"),
                files=int(data["files"]),
                bytes_total=int(data["bytes_total"]),
                kind=data.get("kind"),
            )
    manifest = Manifest.load(path)
    return SnapshotInfo(
        path=path,
        created_at=datetime.fromisoformat(manifest.created_at),
        iris_version=manifest.iris_version,
        iris_commit=manifest.iris_commit,
        retention=manifest.retention,
        files=len(manifest.files),
        bytes_total=sum(entry.size for entry in manifest.files),
        kind=manifest.kind,
    )


def snapshots(dest: Path) -> list[SnapshotInfo]:
    """Complete snapshots in ``dest``, oldest first; unreadable ones are skipped."""
    found: list[SnapshotInfo] = []
    for path in sorted(dest.glob(f"{SNAPSHOT_PREFIX}*")):
        try:
            found.append(_load_snapshot_info(path))
        except (OSError, ValueError, KeyError, TypeError, BackupError):
            continue
    found.sort(key=lambda info: info.created_at)
    return found


@dataclass(frozen=True)
class RetentionPolicy:
    """How many of the most recent days, weeks and months keep a snapshot.

    Each tier keeps the newest policy snapshot of each of its last N periods;
    a snapshot kept by any tier survives. All three at zero disables pruning.
    """

    daily: int = 7
    weekly: int = 4
    monthly: int = 6

    @property
    def enabled(self) -> bool:
        return self.daily > 0 or self.weekly > 0 or self.monthly > 0


def _keep(managed: list[SnapshotInfo], policy: RetentionPolicy, zone: tzinfo) -> set[Path]:
    newest_first = sorted(managed, key=lambda info: info.created_at, reverse=True)
    kept: set[Path] = {newest_first[0].path} if newest_first else set()
    tiers = (
        (policy.daily, lambda moment: moment.date()),
        (policy.weekly, lambda moment: moment.isocalendar()[:2]),
        (policy.monthly, lambda moment: (moment.year, moment.month)),
    )
    for count, period in tiers:
        seen: set[object] = set()
        for info in newest_first:
            if len(seen) >= count:
                break
            key = period(info.created_at.astimezone(zone))
            if key not in seen:
                seen.add(key)
                kept.add(info.path)
    return kept


def _discard(path: Path) -> None:
    """Rename first, so a half-deleted snapshot never looks like a valid one."""
    doomed = path.with_name(PRUNING_PREFIX + path.name.removeprefix(PRUNING_PREFIX))
    if path != doomed:
        os.rename(path, doomed)
    shutil.rmtree(doomed)


def prune(
    dest: Path,
    policy: RetentionPolicy,
    *,
    zone: tzinfo = UTC,
    dry_run: bool = False,
) -> list[Path]:
    """Delete the policy snapshots the retention policy no longer keeps.

    Pinned snapshots and those written before the policy existed are never
    candidates, and neither is the newest policy snapshot. Deleting a snapshot
    only drops its hard links: bytes still used by a kept snapshot stay.
    """
    if not policy.enabled or not dest.is_dir():
        return []
    with _exclusive(dest):
        managed = [info for info in snapshots(dest) if info.prunable]
        kept = _keep(managed, policy, zone)
        doomed = [info.path for info in managed if info.path not in kept]
        if dry_run:
            return doomed
        for leftover in sorted(dest.glob(f"{PRUNING_PREFIX}*")):
            _discard(leftover)  # finish a deletion a crash interrupted
        for path in doomed:
            _discard(path)
        _collect_pages(dest)
        return doomed


def _collect_pages(dest: Path) -> list[Path]:
    """Delete the page-store files no snapshot left in ``dest`` needs; return them.

    What a snapshot needs is the whole chain its manifest lists, so a kept
    snapshot keeps its full copy and every delta below it whichever
    snapshots wrote them. Any snapshot whose manifest cannot be read might
    need anything: then nothing is deleted. Must run under :func:`_exclusive`.
    """
    store = dest / PAGES_DIR
    if not store.is_dir():
        return []
    needed: set[str] = set()
    for snapshot in dest.glob(f"{SNAPSHOT_PREFIX}*"):
        if not snapshot.is_dir():
            continue
        try:
            manifest = Manifest.load(snapshot)
        except (OSError, ValueError, KeyError, TypeError, BackupError):
            return []
        for entry in manifest.files:
            needed.update(entry.pages or ())
    unused = [path for path in store.iterdir() if path.is_file() and path.name not in needed]
    for path in unused:
        path.unlink()
    return unused


# -- restore ----------------------------------------------------------------------


def restore(snapshot: Path, targets: dict[str, Path], *, now: datetime | None = None) -> dict[str, Path]:
    """Replace each target root with the snapshot's copy; return where the old one went.

    The live roots are renamed, never deleted, and only after the rebuilt
    copy has been verified byte for byte.
    """
    problems = verify(snapshot)
    if problems:
        raise BackupError("backup com problemas, nada foi alterado:\n" + "\n".join(problems[:20]))
    manifest = Manifest.load(snapshot)
    missing = set(manifest.roots) - set(targets)
    if missing:
        raise BackupError(f"informe o destino para as raízes: {', '.join(sorted(missing))}")
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")

    staged: dict[str, Path] = {}
    for name in sorted(manifest.roots):
        target = targets[name]
        staging = target.with_name(f"{target.name}.restoring-{stamp}")
        if staging.exists():
            raise BackupError(f"{staging} já existe")
        staging.mkdir(parents=True)
        os.chmod(staging, 0o700)
        staged[name] = staging

    for entry in manifest.files:
        source = snapshot / entry.root / entry.path
        target = staged[entry.root] / entry.path
        target.parent.mkdir(parents=True, exist_ok=True)
        if entry.pages is not None:
            # Rebuilt from its chain beside the live root, and checked again.
            problem = _rebuild_pages(entry, snapshot.parent / PAGES_DIR, target)
            if problem is not None:
                raise BackupError(f"{problem}; nada foi trocado")
        # A fresh, writable copy: backup files are shared read-only links.
        elif _copy_hashing(source, target) != entry.sha256:
            raise BackupError(f"falha ao copiar {entry.root}/{entry.path}; nada foi trocado")
        os.chmod(target, 0o600)
        if entry.kind == "file":
            os.utime(target, ns=(entry.mtime_ns, entry.mtime_ns))
    for staging in staged.values():
        for directory, _, _ in os.walk(staging):
            os.chmod(directory, 0o700)

    previous: dict[str, Path] = {}
    swapped: list[str] = []
    try:
        for name, staging in staged.items():
            target = targets[name]
            if target.exists():
                kept = target.with_name(f"{target.name}.before-restore-{stamp}")
                os.rename(target, kept)
                previous[name] = kept
            os.rename(staging, target)
            swapped.append(name)
    except OSError as exc:
        # All of the roots or none: a restored catalogue over the media there
        # was (or the reverse) is neither state.
        for name in reversed(swapped):
            os.rename(targets[name], staged[name])
        for name, kept in previous.items():
            os.rename(kept, targets[name])
        raise BackupError(f"não foi possível trocar as pastas; nada foi trocado: {exc}") from exc
    return previous


def write_databases(snapshot: Path, targets: dict[str, Path]) -> list[Path]:
    """Write the snapshot's page-kept databases into copies of its roots.

    For a tree copied by other means (``cp -a`` of a snapshot, as the staging
    refresh does): those databases are not in it. Each is rebuilt from its
    chain and checked against the manifest; returns the files written.
    """
    manifest = Manifest.load(snapshot)
    written: list[Path] = []
    for entry in manifest.files:
        if entry.pages is None or entry.root not in targets:
            continue
        target = targets[entry.root] / entry.path
        staged = target.with_name(target.name + ".rebuilding")
        problem = _rebuild_pages(entry, snapshot.parent / PAGES_DIR, staged)
        if problem is not None:
            staged.unlink(missing_ok=True)
            raise BackupError(problem)
        os.chmod(staged, 0o600)
        os.replace(staged, target)
        written.append(target)
    return written


# -- command line -----------------------------------------------------------------


def _roots(pairs: list[str]) -> dict[str, Path]:
    roots: dict[str, Path] = {}
    for pair in pairs:
        name, _, path = pair.partition("=")
        if not name or not path:
            raise BackupError(f"use nome=caminho, recebido: {pair!r}")
        roots[name] = Path(path)
    return roots


_RETENTION_LABELS = {
    POLICY: "segue a política",
    PINNED: "guardado para sempre",
    None: "anterior à política, nunca apagado",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m core.library.instance_backup")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("create", help="grava um backup completo e consistente")
    make.add_argument("dest", type=Path)
    make.add_argument("--root", action="append", default=[],
                      help="nome=caminho; padrão: data=data e media=media, se existir")
    make.add_argument("--pin", action="store_true",
                      help="guardar para sempre: a política de retenção não apaga")
    check = commands.add_parser("verify", help="confere hashes e bancos de um backup")
    check.add_argument("snapshot", type=Path)
    back = commands.add_parser("restore", help="restaura com o servidor parado")
    back.add_argument("snapshot", type=Path)
    back.add_argument("--target", action="append", default=[],
                      help="nome=caminho; padrão: data=data e media=media")
    rebuild = commands.add_parser(
        "databases", help="grava os bancos guardados em páginas numa cópia da árvore do backup"
    )
    rebuild.add_argument("snapshot", type=Path)
    rebuild.add_argument("--target", action="append", default=[], required=True,
                         help="nome=caminho da cópia da raiz")
    listing = commands.add_parser("list", help="lista os backups de um destino")
    listing.add_argument("dest", type=Path)
    trim = commands.add_parser("prune", help="aplica a política de retenção")
    trim.add_argument("dest", type=Path)
    trim.add_argument("--daily", type=int, default=RetentionPolicy.daily)
    trim.add_argument("--weekly", type=int, default=RetentionPolicy.weekly)
    trim.add_argument("--monthly", type=int, default=RetentionPolicy.monthly)
    trim.add_argument("--timezone", default="UTC", help="fuso dos dias/semanas/meses")
    trim.add_argument("--dry-run", action="store_true", help="só mostra o que sairia")
    args = parser.parse_args(argv)

    try:
        if args.command == "create":
            roots = _roots(args.root) or {"data": Path("data")}
            if not args.root and Path("media").is_dir():
                roots["media"] = Path("media")
            summary = create(roots, args.dest, retention=PINNED if args.pin else POLICY)
            print(f"backup: {summary.snapshot}")
            print(f"{summary.files} arquivos, {summary.bytes_total} bytes "
                  f"({summary.copied} copiados, {summary.linked} reaproveitados)")
            for warning in summary.warnings:
                print(f"aviso: {warning}")
        elif args.command == "verify":
            problems = verify(args.snapshot)
            for problem in problems:
                print(problem)
            print("ok" if not problems else f"{len(problems)} problema(s)")
            return 1 if problems else 0
        elif args.command == "restore":
            targets = _roots(args.target) or {"data": Path("data"), "media": Path("media")}
            kept = restore(args.snapshot, targets)
            print("restaurado.")
            for name, path in kept.items():
                print(f"estado anterior de '{name}' guardado em {path}")
        elif args.command == "databases":
            for path in write_databases(args.snapshot, _roots(args.target)):
                print(f"reconstruído: {path}")
        elif args.command == "list":
            for info in snapshots(args.dest):
                print(f"{info.path.name}  Iris {info.iris_version or '?'}"
                      f" ({info.iris_commit or 'commit ?'})  {info.files} arquivos"
                      f"  {_RETENTION_LABELS[info.retention]}")
            for partial in sorted(args.dest.glob(f"{INCOMPLETE_PREFIX}*")):
                print(f"{partial.name} (incompleto)")
        elif args.command == "prune":
            from zoneinfo import ZoneInfo

            policy = RetentionPolicy(args.daily, args.weekly, args.monthly)
            removed = prune(args.dest, policy, zone=ZoneInfo(args.timezone),
                            dry_run=args.dry_run)
            verb = "sairia" if args.dry_run else "apagado"
            for path in removed:
                print(f"{verb}: {path.name}")
            if not removed:
                print("nada a apagar")
    except BackupError as exc:
        print(f"erro: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
