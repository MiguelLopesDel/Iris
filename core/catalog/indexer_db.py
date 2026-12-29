"""Database schema — init, migrations, collections, libraries, media table."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import core.catalog.catalog_changes as catalog_changes
import core.catalog.catalog_table as catalog_table
import core.search.text_index as text_index
from core.catalog.media_vectors import copy_out_of_media, pending_split
from core.catalog.media_vectors import create_table as create_media_vectors_table
from core.features.concepts import create_concept_tables
from core.features.faces import create_face_tables
from core.features.web_enrichment import create_web_enrichment_tables
from core.indexing.import_review import ensure_tables as ensure_import_review_tables
from core.indexing.media_dates import (
    repair_device_upload_dates_once,
    repair_metadata_capture_dates_once,
    repair_naive_capture_local_time_once,
)
from core.library.nocow import create_database_file
from core.search.search_types import (
    AUDIO_FINGERPRINT_INDEX,
    COLD_INDEX,
    COLD_INDEX_COLUMNS,
    INFORMATIVE_DESCRIPTION,
    LOCATION_LABEL_SQL,
)


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Before SQLite writes to it: the attribute only takes on an empty file.
    create_database_file(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA cache_size=-65536")
    conn.execute("PRAGMA temp_store=MEMORY")
    # Before anything creates the table under its new name, which would leave
    # the items behind in the old one and the library empty.
    catalog_table.rename_legacy(conn)
    create_media_table(conn)
    create_collections_table(conn)
    create_media_collections_table(conn)
    create_media_libraries_table(conn)
    create_concept_tables(conn)
    create_face_tables(conn)
    create_web_enrichment_tables(conn)
    ensure_import_review_tables(conn)
    create_media_vectors_table(conn)
    # Order matters: normalise the table structure first (the rebuild drops the
    # legacy UNIQUE, moves the vectors out and drops any extra columns), THEN add
    # missing columns, THEN index. Doing migrate before rebuild would let the
    # rebuild strip freshly-added columns, leaving a brand-new DB without them.
    rebuild_media_if_outdated(conn)
    migrate_schema(conn)
    ensure_media_indexes(conn)
    catalog_changes.ensure(conn)
    catalog_changes.ensure_origins(conn)
    text_index.ensure(conn)
    heal_library_roots(conn, db_path.parent / "library")
    repair_device_upload_dates_once(conn)
    repair_metadata_capture_dates_once(conn)
    repair_naive_capture_local_time_once(conn)
    conn.commit()
    return conn


def heal_library_roots(conn: sqlite3.Connection, library_base: Path) -> int:
    """Re-point library roots whose stored absolute path no longer exists.

    ``media_libraries.root_path`` keeps the absolute path baked in at import time. When the
    project is moved/renamed that path breaks, so every media that resolves via
    ``library_id`` + ``storage_path`` shows up as "arquivo indisponível" even though the
    files are still under ``data/library/<name>``. If a matching ``<library_base>/<name>``
    (or ``<library_base>`` itself) directory exists locally, rewrite the root to that
    absolute path. Idempotent and non-destructive — only UPDATEs the path, never touches
    media, and leaves valid roots (including custom ones outside the project) untouched.
    """
    exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='media_libraries'"
    ).fetchone()
    if not exists:
        return 0
    healed = 0
    for lib_id, name, root in conn.execute("SELECT id, name, root_path FROM media_libraries").fetchall():
        if root and Path(root).exists():
            continue
        candidates = [library_base / (name or ""), library_base]
        target = next((c for c in candidates if c.is_dir()), None)
        if target is None:
            continue
        new_root = str(target.resolve())
        if new_root != root:
            conn.execute("UPDATE media_libraries SET root_path = ? WHERE id = ?", (new_root, lib_id))
            healed += 1
    if healed:
        print(f"[iris] biblioteca(s) reapontada(s) para o local atual: {healed}")
    return healed


def create_collections_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS collections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    ensure_collection_cover_column(conn)


def ensure_collection_cover_column(conn: sqlite3.Connection) -> None:
    """The cover a person chose for an album (NULL: the newest item is the cover)."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(collections)")}
    if cols and "cover_meme_id" not in cols:
        _add_column(conn, "collections", "cover_meme_id INTEGER DEFAULT NULL")


def create_media_collections_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS media_collections (
            meme_id INTEGER NOT NULL,
            collection_id INTEGER NOT NULL,
            added_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (meme_id, collection_id),
            FOREIGN KEY (meme_id) REFERENCES media(id) ON DELETE CASCADE,
            FOREIGN KEY (collection_id) REFERENCES collections(id) ON DELETE CASCADE
        )
        """
    )
    # Older fresh DBs created the table without `added_at`, yet every insert site
    # (UI add, indexer album assignment) writes it. Add it if missing so those paths
    # don't fail with "no column named added_at".
    cols = {row[1] for row in conn.execute("PRAGMA table_info(media_collections)")}
    if "added_at" not in cols:
        _add_column(conn, "media_collections", "added_at TEXT NOT NULL DEFAULT ''")


def find_or_create_collection(conn: sqlite3.Connection, name: str) -> int:
    row = conn.execute("SELECT id FROM collections WHERE name = ?", (name,)).fetchone()
    if row:
        return int(row[0])
    cursor = conn.execute(
        "INSERT INTO collections (name, description, created_at) VALUES (?, '', ?)",
        (name, now_iso()),
    )
    conn.commit()
    return int(cursor.lastrowid)


def create_media_libraries_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS media_libraries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE,
            root_path TEXT,
            created_at TEXT
        )
        """
    )


# ── Canonical `media` schema (single source of truth) ──────────────────────────
# create_media_table, the legacy rebuild, and migrate_schema all derive the column
# set from this list, so they can never drift apart. Order mirrors production DBs.
# `arquivo` is intentionally NOT UNIQUE (same filename may live in different folders
# / libraries) — the legacy rebuild exists only to drop that old constraint.
_MEDIA_COLUMNS: list[tuple[str, str]] = [
    ("arquivo", "TEXT"),
    ("caminho", "TEXT"),
    ("relative_path", "TEXT"),
    ("storage_path", "TEXT"),
    ("source_path", "TEXT"),
    ("library_id", "INTEGER"),
    ("imported_at", "TEXT DEFAULT ''"),
    ("file_size", "INTEGER DEFAULT 0"),
    ("file_mtime", "REAL DEFAULT 0"),
    ("texto_extraido", "TEXT DEFAULT ''"),
    ("descricao_ia", "TEXT DEFAULT ''"),
    ("tags", "TEXT DEFAULT ''"),
    ("content_hash", "TEXT"),
    ("ocr_normalized", "TEXT DEFAULT ''"),
    ("visual_json", "TEXT DEFAULT ''"),
    ("objects", "TEXT DEFAULT ''"),
    ("style", "TEXT DEFAULT ''"),
    ("source_work", "TEXT DEFAULT ''"),
    ("humor", "TEXT DEFAULT ''"),
    ("context", "TEXT DEFAULT ''"),
    ("error_message", "TEXT DEFAULT ''"),
    ("model_name", "TEXT DEFAULT ''"),
    ("embedding_dim", "INTEGER DEFAULT 0"),
    ("schema_version", "INTEGER DEFAULT 0"),
    ("width", "INTEGER DEFAULT 0"),
    ("height", "INTEGER DEFAULT 0"),
    ("created_at", "TEXT DEFAULT ''"),
    ("audio_fingerprint", "TEXT DEFAULT NULL"),
    ("perceptual_hash", "TEXT DEFAULT NULL"),
    ("metadata_json", "TEXT DEFAULT ''"),
    ("thumb_hash", "TEXT DEFAULT ''"),
    # The number of the item's last change (see core/catalog_changes).
    ("changed_seq", "INTEGER NOT NULL DEFAULT 0"),
]
_MEDIA_FK = "FOREIGN KEY (library_id) REFERENCES media_libraries(id) ON DELETE SET NULL"


# The lower-cased extension with its dot, as os.path.splitext gives it, computed
# by SQLite from `arquivo`: everything after the last dot. It is a virtual
# generated column, so an insert or a rename can never leave it stale, and it
# is indexed for the type filter, the albums by extension and the sort by type.
FILE_EXT_SQL = (
    "CASE WHEN instr(arquivo, '.') = 0 THEN '' ELSE '.' || lower(substr(arquivo,"
    " length(rtrim(arquivo, replace(arquivo, '.', ''))) + 1)) END"
)


def _media_create_sql(table: str) -> str:
    cols = ",\n            ".join(f"{name} {decl}" for name, decl in _MEDIA_COLUMNS)
    return (
        f"CREATE TABLE IF NOT EXISTS {table} (\n"
        f"            id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
        f"            {cols},\n"
        f"            file_ext TEXT GENERATED ALWAYS AS ({FILE_EXT_SQL}) VIRTUAL,\n"
        f"            {_MEDIA_FK}\n"
        f"        )"
    )


def create_media_table(conn: sqlite3.Connection) -> None:
    conn.execute(_media_create_sql("media"))


def _legacy_unique(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='media'").fetchone()
    return bool(row and row[0] and "UNIQUE" in row[0])


def needs_rebuild(db_path: Path) -> bool:
    """Whether opening this catalogue will rename or rewrite its item table.

    Read-only, so the server can take a backup first: after the rename (the
    table was ``memes``) or the rewrite (which moves the vectors out) an older
    Iris no longer reads the catalogue.
    """
    if not Path(db_path).is_file():
        return False
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        if catalog_table.has_legacy_name(conn):
            return True
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='media'").fetchone():
            return False
        return _legacy_unique(conn) or pending_split(conn)
    finally:
        conn.close()


def rebuild_media_if_outdated(conn: sqlite3.Connection) -> None:
    """Rewrite an older ``media`` into the canonical schema, in one transaction.

    Two things call for it: the legacy UNIQUE(arquivo) constraint, and the
    vectors, which older catalogues kept in the row (see core/media_vectors).
    These are copied to their table first. SQLite cannot drop a constraint, and
    dropping the three vector columns one by one would rewrite the table three
    times, so the table is rebuilt once: canonical copy, drop, rename. Ids, the
    id sequence, indexes and triggers come across; no-op for a current table.
    """
    if not (_legacy_unique(conn) or pending_split(conn)):
        return
    if conn.in_transaction:
        conn.commit()
    # With foreign keys on, DROP TABLE deletes the rows first and that delete
    # cascades into faces, albums and the vectors just copied out.
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Another process may have done it while this one waited for the lock.
        if not (_legacy_unique(conn) or pending_split(conn)):
            conn.rollback()
            return
        copy_out_of_media(conn)
        kept = [
            sql for name, sql in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE tbl_name = 'media'"
                " AND type IN ('index', 'trigger') AND sql IS NOT NULL"
            )
            # The vector-version triggers watched the columns that are leaving.
            if not name.startswith("media_vectors_")
        ]
        sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'media'").fetchone()
        conn.execute("DROP TABLE IF EXISTS media_new")
        conn.execute(_media_create_sql("media_new"))
        old_columns = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
        new_columns = [row[1] for row in conn.execute("PRAGMA table_info(media_new)")]
        common = [c for c in new_columns if c in old_columns and c != "id"]
        # rowid is the id where the table declares one, and the only stable
        # identity of a row where a very old table does not.
        conn.execute(
            f"INSERT INTO media_new (id, {', '.join(common)})"  # noqa: S608
            f" SELECT rowid, {', '.join(common)} FROM media"
        )
        conn.execute("DROP TABLE media")
        conn.execute("ALTER TABLE media_new RENAME TO media")
        if sequence is not None:
            # Ids are never handed out twice, deleted ones included: trash
            # entries and sidecars refer to items by id.
            conn.execute(
                "UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'media'", (sequence[0],)
            )
        for sql in kept:
            try:
                conn.execute(sql)
            except sqlite3.OperationalError:
                # On a column the canonical schema no longer has; the indexes
                # that matter are created again by ensure_media_indexes.
                pass
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _add_column(conn: sqlite3.Connection, table: str, declaration: str) -> None:
    """Add a column, which another connection opening the library may have just added."""
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {declaration}")
    except sqlite3.OperationalError as exc:
        if "duplicate column name" not in str(exc):
            raise


def migrate_schema(conn: sqlite3.Connection) -> None:
    # Add any canonical column missing from an older DB (idempotent).
    existing = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
    for name, decl in _MEDIA_COLUMNS:
        if name not in existing:
            _add_column(conn, "media", f"{name} {decl}")
    # Generated columns only show up in table_xinfo.
    if "file_ext" not in {row[1] for row in conn.execute("PRAGMA table_xinfo(media)")}:
        _add_column(conn, "media", f"file_ext TEXT GENERATED ALWAYS AS ({FILE_EXT_SQL}) VIRTUAL")

    conn.execute(
        "CREATE TABLE IF NOT EXISTS media_libraries (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, root_path TEXT, created_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS collections (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, description TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS media_collections (meme_id INTEGER NOT NULL, collection_id INTEGER NOT NULL, added_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (meme_id, collection_id), FOREIGN KEY (meme_id) REFERENCES media(id) ON DELETE CASCADE, FOREIGN KEY (collection_id) REFERENCES collections(id) ON DELETE CASCADE)"
    )
    create_concept_tables(conn)
    create_face_tables(conn)
    create_web_enrichment_tables(conn)


def ensure_media_indexes(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_content_hash ON media(content_hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_library_id ON media(library_id)")
    # Before an upload claims a library file name, sync checks that no catalog
    # row points to it, by absolute or relative path. The usual answer is "none",
    # which without these indexes meant reading the whole table for every photo.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_caminho ON media(caminho)")
    # An import asks per file whether its path is already in the catalogue.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_relative_path ON media(relative_path)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_storage_path ON media(storage_path)")
    # The gallery reads one page at a time in SQL: each order it offers pairs
    # its column with the id, so a page is a range scan, ties included.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_mtime_id ON media(file_mtime, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_size_id ON media(file_size, id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_media_name_id ON media(arquivo COLLATE NOCASE, id)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_ext_id ON media(file_ext, id)")
    # Opening a library and working out its source albums read a few short
    # columns of every item. From the table that is all its text too: over a
    # hundred megabytes for tens of thousands of items, seconds on a hard disk.
    # These hold just those columns (IrisEngine._row_sql, core/smart_albums).
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_media_loaded ON media("
        f"id, changed_seq, arquivo, file_size, file_mtime, library_id, ({INFORMATIVE_DESCRIPTION}))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_media_source_path ON media(source_path)"
        " WHERE COALESCE(source_path, '') != ''"
    )
    # A page of items reads their paths and hashes: short, but from the table
    # each comes with its row's text, about ten times as much, page by page on
    # a hard disk. The audio fingerprint can be long and only audio has one, so
    # it is read from the table, for those items alone (record_catalog.ColdStore).
    present = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
    if set(COLD_INDEX_COLUMNS) <= present:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS {COLD_INDEX} ON media(id, {', '.join(COLD_INDEX_COLUMNS)})"
        )
    if "audio_fingerprint" in present:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS {AUDIO_FINGERPRINT_INDEX} ON media(id)"
            " WHERE COALESCE(audio_fingerprint, '') != ''"
        )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_model_name ON media(model_name)")
    # The search filter's places: listing them and narrowing to one read this
    # index instead of parsing every item's metadata (core/search_filters).
    if "metadata_json" in {row[1] for row in conn.execute("PRAGMA table_info(media)")}:
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_media_location ON media({LOCATION_LABEL_SQL})")
    # Collections: filter-by-collection queries need collection_id as leading column
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_collections_collection_id ON media_collections(collection_id)")
    # Listing albums counts each one's items and finds its newest: from this
    # index alone, instead of one read of the table per item of every album.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_media_collections_members"
        " ON media_collections(collection_id, meme_id)"
    )
    # Concepts: get_references(concept_id) and get_media_concepts(meme_id) need indexes
    conn.execute("CREATE INDEX IF NOT EXISTS idx_concept_references_concept_id ON concept_references(concept_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_concept_media_meme_id ON concept_media(meme_id)")


def now_iso() -> str:
    import datetime as _dt
    return _dt.datetime.now().isoformat()


def get_or_create_library(conn: sqlite3.Connection, name: str, root_path: Path) -> int:
    row = conn.execute(
        "SELECT id FROM media_libraries WHERE name = ?", (name,)
    ).fetchone()
    if row:
        return int(row[0])
    cursor = conn.execute(
        "INSERT INTO media_libraries (name, root_path, created_at) VALUES (?, ?, ?)",
        (name, str(root_path.resolve()), now_iso()),
    )
    conn.commit()
    return int(cursor.lastrowid)


def ensure_unique_destination(
    library_root: Path,
    relative_path: str,
    content_hash: str = "",
) -> Path:
    """Return a unique destination path under library_root for the given relative_path.

    Creates the parent directory. If a file already exists with identical content
    (same SHA-256), returns the existing path so no copy is needed. Otherwise
    appends a numeric counter to find a free slot.
    """
    import hashlib as _hl

    dest = library_root / relative_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        return dest
    # Same content already in library — reuse path, caller skips the copy.
    if content_hash:
        try:
            h = _hl.sha256()
            with open(dest, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    h.update(chunk)
            if h.hexdigest() == content_hash:
                return dest
        except Exception:
            pass
    # Different content — find a unique name.
    ext = dest.suffix
    stem = dest.stem
    for i in range(1, 200):
        candidate = dest.parent / f"{stem}_{i}{ext}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"Não foi possível definir destino único para {relative_path}")
