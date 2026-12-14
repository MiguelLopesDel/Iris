"""An import asks SQLite whether each file is already known, instead of loading the library.

Importing one photo used to read every path and content hash of the catalogue
into sets before looking at the file.
"""

from __future__ import annotations

import sqlite3

from core.catalog.indexer_db import init_db
from core.indexing.indexer import _IndexedLookup, _processed_lookup


def test_lookups_see_the_catalogue_and_the_rows_the_import_writes(tmp_path):
    conn = init_db(tmp_path / "iris.db")
    conn.execute(
        "INSERT INTO media (arquivo, caminho, relative_path, content_hash) VALUES (?, ?, ?, ?)",
        ("IMG_0001.jpg", "/library/a/IMG_0001.jpg", "a/IMG_0001.jpg", "abc"),
    )
    processed = _processed_lookup(conn)
    hashes = _IndexedLookup(conn, "SELECT 1 FROM media WHERE content_hash = ? LIMIT 1")

    assert "a/IMG_0001.jpg" in processed and "b/IMG_0001.jpg" not in processed
    assert "abc" in hashes and "def" not in hashes and "" not in hashes

    conn.execute("DELETE FROM media WHERE content_hash = 'abc'")  # same connection, not committed
    assert "abc" not in hashes
    conn.close()


def test_a_lookup_in_a_table_an_older_catalogue_lacks_finds_nothing():
    conn = sqlite3.connect(":memory:")
    assert "abc" not in _IndexedLookup(conn, "SELECT 1 FROM deleted_media WHERE content_hash = ? LIMIT 1")


def test_the_path_lookup_uses_an_index(tmp_path):
    conn = init_db(tmp_path / "iris.db")
    plan = " ".join(
        str(row[-1]) for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM media WHERE relative_path = ? LIMIT 1", ("x",)
        )
    )
    assert "USING" in plan and "INDEX" in plan, plan
    conn.close()


def test_the_duplicate_gates_read_nothing_of_the_library_when_indexes_exist(tmp_path, monkeypatch):
    import numpy as np

    from core.catalog import media_vectors
    from core.indexing import indexer
    from core.search import vector_sidecar

    db = tmp_path / "iris.db"
    conn = init_db(db)
    rng = np.random.default_rng(3)
    vectors = rng.normal(size=(30, 16)).astype(np.float32)
    for index, vector in enumerate(vectors):
        conn.execute(
            "INSERT INTO media (arquivo, caminho, content_hash) VALUES (?, ?, ?)",
            (f"IMG_{index:04}.jpg", f"/library/IMG_{index:04}.jpg", f"hash{index}"),
        )
        media_vectors.store(conn, index + 1, {"embedding": vector.tobytes()})
    conn.commit()
    vector_sidecar.refresh(db, conn)

    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    context = indexer._build_dedup_context(conn)
    conn.set_trace_callback(None)

    assert isinstance(context.clip_index, indexer._MappedClip)
    assert not [sql for sql in seen if "v.embedding" in sql or "SELECT content_hash FROM media" in sql]
    assert context.hash_to_meme.get("hash7") == 8 and context.hash_to_meme.get("nope") is None

    near = vectors[12] + rng.normal(scale=0.001, size=16).astype(np.float32)
    assert context.nearest_clip(near)[0] == 13
    assert context.nearest_clip(rng.normal(size=16).astype(np.float32)) is None
    # A file imported in the same run is found too.
    fresh = rng.normal(size=16).astype(np.float32)
    context.add(99, None, None, fresh)
    assert context.nearest_clip(fresh)[0] == 99

    # The snapshot read into memory, as without the sidecar, finds the same items.
    monkeypatch.setattr(indexer, "_mapped_clip", lambda conn: None)
    snapshot = indexer._build_dedup_context(conn)
    assert not isinstance(snapshot.clip_index, indexer._MappedClip)
    assert snapshot.nearest_clip(near)[0] == 13
    conn.close()
