

def test_catalogue_profile_agrees_with_the_per_column_queries():
    """One pass replaces four scans; it must reach the same numbers."""
    import sqlite3

    import numpy as np

    from core.search import vector_sidecar
    from tests.catalog import insert_media_many, vectors_table

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, arquivo TEXT)")
    vectors_table(conn)
    wide = np.ones(8, dtype=np.float32).tobytes()
    narrow = np.ones(4, dtype=np.float32).tobytes()
    rows = [
        (wide, wide), (wide, None), (wide, narrow), (narrow, narrow),
        (None, None), (b"abc", wide), (b"", None),
    ]
    insert_media_many(
        conn, "INSERT INTO media (arquivo, embedding, desc_embedding) VALUES ('x', ?, ?)", rows
    )

    profile = vector_sidecar.catalogue_profile(conn)

    def count(where):
        return conn.execute(f"SELECT COUNT(*) FROM media_vectors WHERE {where}").fetchone()[0]

    assert profile.records == conn.execute("SELECT COUNT(*) FROM media").fetchone()[0]
    assert profile.embedded == count("embedding IS NOT NULL")
    assert profile.described == count("desc_embedding IS NOT NULL")
    assert profile.image_width == vector_sidecar.dominant_width(conn, "embedding") == 8
    assert profile.desc_width == vector_sidecar.dominant_width(conn, "desc_embedding")
