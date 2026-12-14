"""Schema regression tests + an opt-in end-to-end dedup pipeline test.

The schema tests are fast (no models) and guard the two fixed bugs:
- create/rebuild/migrate must agree on the canonical `media` columns (single source
  of truth) so a fresh DB is never missing columns the INSERT writes;
- the legacy UNIQUE(arquivo) rebuild must preserve data and reach the same schema.

``test_dedup_pipeline_*`` runs the real indexer (CLIP/RapidOCR on GPU) and is skipped
unless IRIS_INTEGRATION=1, since it loads several GB of models.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from core.catalog.indexer_db import _MEDIA_COLUMNS, heal_library_roots, init_db
from core.indexing import import_review

CANONICAL = {name for name, _ in _MEDIA_COLUMNS} | {"id"}
# Columns the indexer's INSERT writes — all must exist on a fresh DB.
INSERT_COLUMNS = {
    "arquivo", "caminho", "relative_path", "storage_path", "source_path", "library_id",
    "imported_at", "file_size", "file_mtime", "texto_extraido", "descricao_ia", "tags",
    "content_hash", "ocr_normalized", "visual_json", "objects", "style", "source_work",
    "humor", "context", "error_message", "model_name", "embedding_dim", "schema_version",
    "audio_fingerprint", "perceptual_hash",
    "metadata_json", "thumb_hash",
}


def _columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(media)")}


def _media_sql(conn: sqlite3.Connection) -> str:
    return conn.execute("SELECT sql FROM sqlite_master WHERE name='media'").fetchone()[0]


def test_fresh_db_matches_canonical_schema(tmp_path):
    conn = init_db(tmp_path / "fresh.db")
    cols = _columns(conn)
    assert cols == CANONICAL  # no missing, no extra
    assert INSERT_COLUMNS <= cols  # every INSERT target exists
    assert "UNIQUE" not in _media_sql(conn)  # arquivo is not unique


def _media_collections_cols(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(media_collections)")}


def test_fresh_db_allows_adding_to_collection(tmp_path):
    # Regression: media_collections must carry `added_at` (every insert site writes it),
    # otherwise adding records to a collection fails on a brand-new DB.
    conn = init_db(tmp_path / "fresh.db")
    assert "added_at" in _media_collections_cols(conn)
    conn.execute("INSERT INTO collections (name, description, created_at) VALUES ('c', '', 'now')")
    conn.execute("INSERT INTO media (arquivo) VALUES ('a.png')")
    conn.execute(
        "INSERT INTO media_collections (meme_id, collection_id, added_at) VALUES (1, 1, 'now')"
    )  # must not raise
    conn.commit()


def test_media_collections_added_at_backfilled(tmp_path):
    db = tmp_path / "old.db"
    legacy = sqlite3.connect(db)
    legacy.execute(
        "CREATE TABLE media_collections (meme_id INTEGER, collection_id INTEGER, "
        "PRIMARY KEY (meme_id, collection_id))"
    )
    legacy.commit()
    legacy.close()
    conn = init_db(db)
    assert "added_at" in _media_collections_cols(conn)


def test_legacy_unique_db_migrates_and_preserves_data(tmp_path):
    db = tmp_path / "legacy.db"
    legacy = sqlite3.connect(db)
    legacy.execute(
        "CREATE TABLE media (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "arquivo TEXT UNIQUE, caminho TEXT, content_hash TEXT)"
    )
    legacy.execute(
        "INSERT INTO media (arquivo, caminho, content_hash) VALUES ('a.png', '/a.png', 'HASH')"
    )
    legacy.commit()
    legacy.close()

    conn = init_db(db)
    assert CANONICAL <= _columns(conn)  # gained every canonical column
    assert "UNIQUE" not in _media_sql(conn)  # legacy constraint dropped
    row = conn.execute("SELECT arquivo, content_hash FROM media").fetchone()
    assert tuple(row) == ("a.png", "HASH")  # data survived the rebuild


def test_create_and_rebuild_share_one_definition(tmp_path):
    # Fresh (via create) and rebuilt (via legacy path) DBs must end identical.
    fresh = _columns(init_db(tmp_path / "a.db"))

    db = tmp_path / "b.db"
    legacy = sqlite3.connect(db)
    legacy.execute("CREATE TABLE media (id INTEGER PRIMARY KEY AUTOINCREMENT, arquivo TEXT UNIQUE)")
    legacy.commit()
    legacy.close()
    rebuilt = _columns(init_db(db))

    assert fresh == rebuilt == CANONICAL


def _register_library(conn: sqlite3.Connection, root: str) -> None:
    conn.execute(
        "INSERT INTO media_libraries (id, name, root_path, created_at) VALUES (1, 'default', ?, 'now')",
        (root,),
    )
    conn.commit()


def test_file_ext_matches_splitext_and_follows_renames(tmp_path):
    db = tmp_path / "ext.db"
    init_db(db)
    names = ["IMG_0001.JPG", "clip.final.MP4", "song.mp3", "noext", "archive.", "a.b.c.Webp"]
    with sqlite3.connect(db) as conn:
        conn.executemany("INSERT INTO media (arquivo) VALUES (?)", [(n,) for n in names])
        got = dict(conn.execute("SELECT arquivo, file_ext FROM media"))
        assert got == {n: os.path.splitext(n)[1].lower() for n in names}
        conn.execute("UPDATE media SET arquivo = 'IMG_0001.png' WHERE arquivo = 'IMG_0001.JPG'")
        assert conn.execute(
            "SELECT file_ext FROM media WHERE arquivo = 'IMG_0001.png'"
        ).fetchone() == (".png",)


def test_file_ext_is_added_to_an_older_db_once(tmp_path):
    db = tmp_path / "old.db"
    init_db(db)
    with sqlite3.connect(db) as conn:
        conn.execute("DROP INDEX idx_media_ext_id")
        conn.execute("ALTER TABLE media DROP COLUMN file_ext")
        conn.execute("INSERT INTO media (arquivo) VALUES ('IMG_0001.gif')")
    init_db(db)
    init_db(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT file_ext FROM media").fetchone() == (".gif",)


@pytest.mark.parametrize(
    ("order", "index"),
    [
        ("file_mtime DESC, id DESC", "idx_media_mtime_id"),
        ("file_size, id", "idx_media_size_id"),
        ("arquivo COLLATE NOCASE, id", "idx_media_name_id"),
        ("file_ext DESC, id DESC", "idx_media_ext_id"),
    ],
)
def test_gallery_orders_read_a_page_from_an_index(tmp_path, order, index):
    db = tmp_path / "plan.db"
    init_db(db)
    with sqlite3.connect(db) as conn:
        plan = " ".join(
            row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN SELECT id FROM media ORDER BY {order} LIMIT 50")
        )
    assert index in plan and "TEMP B-TREE" not in plan


def test_heal_relinks_missing_library_root(tmp_path):
    # A moved project leaves media_libraries.root_path pointing at a dead absolute path;
    # heal must re-point it to the local data/library/<name> so media resolves again.
    conn = init_db(tmp_path / "cat.db")
    _register_library(conn, "/gone/old/data/library/default")
    lib = tmp_path / "library" / "default"
    lib.mkdir(parents=True)
    (lib / "a.jpg").write_bytes(b"x")

    assert heal_library_roots(conn, tmp_path / "library") == 1
    conn.commit()
    root = conn.execute("SELECT root_path FROM media_libraries WHERE id=1").fetchone()[0]
    assert Path(root) == (tmp_path / "library" / "default").resolve()
    # Idempotent once the root is valid.
    assert heal_library_roots(conn, tmp_path / "library") == 0


def test_heal_leaves_valid_root_untouched(tmp_path):
    # A custom root that still exists (even outside the project) must not be rewritten.
    conn = init_db(tmp_path / "cat.db")
    good = tmp_path / "custom_lib"
    good.mkdir()
    _register_library(conn, str(good.resolve()))

    assert heal_library_roots(conn, tmp_path / "library") == 0
    root = conn.execute("SELECT root_path FROM media_libraries WHERE id=1").fetchone()[0]
    assert Path(root) == good.resolve()


# ── Opt-in end-to-end pipeline (real models) ────────────────────────────────────


@pytest.mark.skipif(
    os.environ.get("IRIS_INTEGRATION") != "1",
    reason="carrega modelos (CLIP/RapidOCR); rode com IRIS_INTEGRATION=1",
)
def test_dedup_pipeline_quarantines_duplicates(tmp_path):
    from PIL import Image, ImageDraw

    from core.indexing.indexer import IndexerConfig, process_images, resolve_device

    def make_image(path: Path, seed: int) -> None:
        # Rich, seed-distinct content so different seeds are far apart in phash/CLIP.
        img = Image.new("RGB", (256, 256), (seed * 7 % 255, seed * 13 % 255, seed * 29 % 255))
        d = ImageDraw.Draw(img)
        for i in range(0, 256, 16):
            d.line([(i, 0), (255, i)], fill=(seed * 3 % 255, 200, i % 255), width=3)
        d.ellipse([40, 40, 200, 200], outline=(255, 255, 255), width=5)
        d.text((50, 110), f"PATTERN-{seed}", fill=(255, 255, 0))
        img.save(path)

    def cfg(media_dir: Path, db: Path) -> IndexerConfig:
        # batch_size=2 → the first incoming batch [alpha_copy, alpha_reenc] is entirely
        # duplicates (empty batch_images), exercising the commit-flush-on-dupe-batch path.
        return IndexerConfig(
            media_dir=media_dir, db_path=db,
            model_name="sentence-transformers/clip-ViT-L-14", batch_size=2,
            device=resolve_device("auto"), recursive=False, limit=None,
            rebuild_faiss_only=False, caption_model="none", whisper_model="tiny",
            sample_manifest=None, library_name="default",
            library_root=tmp_path / "lib", copy_to_library=True,
        )

    db = tmp_path / "e2e.db"
    orig = tmp_path / "orig"
    incoming = tmp_path / "incoming"
    orig.mkdir()
    incoming.mkdir()

    make_image(orig / "alpha.png", 1)
    make_image(orig / "gamma.png", 99)
    r1 = process_images(cfg(orig, db))
    assert r1["imported"] == 2 and r1["quarantined"] == 0

    import shutil
    shutil.copy2(orig / "alpha.png", incoming / "alpha_copy.png")           # exact hash
    Image.open(orig / "alpha.png").convert("RGB").save(
        incoming / "alpha_reenc.jpg", quality=92                            # near-dup (phash)
    )
    make_image(incoming / "delta.png", 250)                                 # genuinely new
    r2 = process_images(cfg(incoming, db))

    conn = sqlite3.connect(db)
    counts = import_review.counts_by_detection(conn)
    arquivos = {row[0] for row in conn.execute("SELECT arquivo FROM media")}
    conn.close()

    assert counts.get("exact_hash", 0) == 1   # alpha_copy quarantined
    assert counts.get("perceptual", 0) == 1   # alpha_reenc quarantined
    assert r2["imported"] == 1                 # only delta indexed
    assert "delta.png" in arquivos and "alpha_copy.png" not in arquivos

    # Re-importing the same folder must be near-instant for already-handled files.
    # delta was imported on the previous pass; the fast ledger recognises it by a
    # single stat() and skips it, so it is neither re-hashed nor re-quarantined.
    r3 = process_images(cfg(incoming, db))
    assert r3["skipped"] >= 1   # delta short-circuited by the ledger
    assert r3["imported"] == 0
    conn = sqlite3.connect(db)
    counts_after = import_review.counts_by_detection(conn)
    conn.close()
    assert counts_after == counts  # no new quarantine rows on the second pass


@pytest.mark.skipif(
    os.environ.get("IRIS_INTEGRATION") != "1",
    reason="carrega modelos (CLIP/RapidOCR); rode com IRIS_INTEGRATION=1",
)
def test_an_indexed_photo_is_dated_by_when_it_was_taken(tmp_path, monkeypatch):
    import time
    from datetime import UTC, datetime

    from PIL import Image

    from core.indexing.indexer import IndexerConfig, process_images, resolve_device

    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    media = tmp_path / "media"
    media.mkdir()
    exif = Image.Exif()
    exif.get_ifd(0x8769)[0x9003] = "2021:06:15 10:30:00"  # DateTimeOriginal
    Image.new("RGB", (256, 256), (40, 120, 200)).save(media / "IMG_0001.jpg", exif=exif)
    # Copied today: the file's own time is the copy day.

    db = tmp_path / "dates.db"
    process_images(IndexerConfig(
        media_dir=media, db_path=db,
        model_name="sentence-transformers/clip-ViT-L-14", batch_size=2,
        device=resolve_device("auto"), recursive=False, limit=None,
        rebuild_faiss_only=False, caption_model="none", whisper_model="tiny",
        sample_manifest=None, library_name="default",
        library_root=tmp_path / "lib", copy_to_library=True,
    ))

    stored = sqlite3.connect(db).execute("SELECT file_mtime FROM media").fetchone()[0]
    assert stored == datetime(2021, 6, 15, 10, 30, tzinfo=UTC).timestamp()


def _catalogue_with_vectors_in_media(db: Path) -> None:
    """A catalogue as Iris wrote them before ``media_vectors``."""
    old = sqlite3.connect(db)
    old.executescript(
        """
        CREATE TABLE media (id INTEGER PRIMARY KEY AUTOINCREMENT, arquivo TEXT, caminho TEXT,
            content_hash TEXT, embedding BLOB, desc_embedding BLOB, audio_embedding BLOB);
        CREATE INDEX idx_media_content_hash ON media(content_hash);
        CREATE TRIGGER media_vectors_insert AFTER INSERT ON media
            WHEN NEW.embedding IS NOT NULL BEGIN SELECT 1; END;
        CREATE TABLE media_collections (meme_id INTEGER NOT NULL, collection_id INTEGER NOT NULL,
            added_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (meme_id, collection_id),
            FOREIGN KEY (meme_id) REFERENCES media(id) ON DELETE CASCADE);
        """
    )
    rows = [
        ("IMG_0001.jpg", b"\1" * 8, b"\2" * 8, None),
        ("IMG_0002.jpg", None, None, None),
        ("song.mp3", b"\3" * 8, None, b"\4" * 8),
        ("IMG_0004.jpg", b"\5" * 8, b"\6" * 8, None),
    ]
    old.executemany(
        "INSERT INTO media (arquivo, caminho, content_hash, embedding, desc_embedding, audio_embedding)"
        " VALUES (?, '/' || ?, 'h-' || ?, ?, ?, ?)",
        [(name, name, name, *vectors) for name, *vectors in rows],
    )
    # The newest item was deleted: its id must not be handed out again.
    old.execute("DELETE FROM media WHERE id = 4")
    old.execute("INSERT INTO media_collections (meme_id, collection_id) VALUES (1, 7)")
    old.commit()
    old.close()


def test_an_older_catalogue_moves_its_vectors_out_of_media(tmp_path):
    from core.catalog.indexer_db import needs_rebuild

    db = tmp_path / "old.db"
    _catalogue_with_vectors_in_media(db)
    assert needs_rebuild(db)

    conn = init_db(db)
    assert not needs_rebuild(db)
    assert _columns(conn) == CANONICAL
    assert [tuple(r) for r in conn.execute("SELECT id, arquivo, content_hash FROM media ORDER BY id")] == [
        (1, "IMG_0001.jpg", "h-IMG_0001.jpg"), (2, "IMG_0002.jpg", "h-IMG_0002.jpg"), (3, "song.mp3", "h-song.mp3"),
    ]
    # Only items with some vector get a row; each keeps its own vectors.
    assert [tuple(r) for r in conn.execute("SELECT * FROM media_vectors ORDER BY media_id")] == [
        (1, b"\1" * 8, b"\2" * 8, None), (3, b"\3" * 8, None, b"\4" * 8),
    ]
    assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'media'").fetchone()[0] == 4
    assert [tuple(r) for r in conn.execute("SELECT meme_id, collection_id FROM media_collections")] == [(1, 7)]
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE tbl_name = 'media'")}
    assert "idx_media_content_hash" in names and "media_vectors_insert" not in names
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    # A new item gets a new id, and deleting an item takes its vectors along.
    conn.execute("INSERT INTO media (arquivo) VALUES ('IMG_0005.jpg')")
    assert conn.execute("SELECT max(id) FROM media").fetchone()[0] == 5
    conn.execute("DELETE FROM media WHERE id = 1")
    assert [r[0] for r in conn.execute("SELECT media_id FROM media_vectors")] == [3]
    conn.commit()
    conn.close()

    # Opening it again changes nothing.
    again = init_db(db)
    assert again.execute("SELECT COUNT(*) FROM media_vectors").fetchone()[0] == 1
    again.close()


def test_an_upgraded_catalogue_stamps_each_change_on_its_item(tmp_path):
    """Moving the vectors leaves a catalogue that says what changed, not only that something did."""
    from core.catalog import catalog_changes

    db = tmp_path / "old.db"
    _catalogue_with_vectors_in_media(db)
    conn = init_db(db)
    start = catalog_changes.current(conn)
    assert start is not None
    # The previous scheme (one random version of all the vectors) is gone.
    assert conn.execute("SELECT value FROM catalog_state WHERE key = 'vectors'").fetchone() is None
    conn.execute("UPDATE media_vectors SET embedding = ? WHERE media_id = 1", (b"\7" * 8,))
    conn.commit()
    changes = catalog_changes.since(conn, start)
    assert changes is not None and changes.changed == [1] and changes.removed == []
    conn.close()
