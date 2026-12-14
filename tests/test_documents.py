"""Documents are told apart from media by look, and their kind by their text."""
from __future__ import annotations

import numpy as np

from core.indexing import documents
from core.indexing.documents import PromptMatrix, classify, kind_from_text


def test_ocr_cues_settle_the_kind():
    assert kind_from_text("REPÚBLICA FEDERATIVA DO BRASIL\\nCARTEIRA NACIONAL DE HABILITAÇÃO") == "identidade"
    assert kind_from_text("Comprovante de transferência Pix  R$ 10,00") == "comprovantes"
    assert kind_from_text("23790.12345 60000.123456 78901.234567 1 98760000010000") == "boletos"
    assert kind_from_text("DANFE NFC-e consumidor") == "notas"
    assert kind_from_text("Receituário  Dr. Fulano CRM 123456") == "saude"


def test_a_word_alone_in_a_meme_is_not_a_document():
    assert kind_from_text("quando o boleto chega antes do salário") is None
    assert kind_from_text("meu passaporte pro rolê") is None
    assert kind_from_text("") is None


def _prompts():
    # Axis 0: identity cards, axis 1: paper documents, axis 2: memes.
    vectors = np.eye(3, dtype=np.float32)
    return PromptMatrix(vectors, ("identidade", "outros", None))


def test_the_image_decides_when_there_is_no_text():
    matrix = np.array(
        [
            [0.9, 0.1, 0.0],   # an ID card
            [0.2, 0.5, 0.1],   # a paper page
            [0.3, 0.0, 0.9],   # a meme that mentions documents
            [0.1, 0.1, 0.1],   # as much like a meme as like a document: not one
        ],
        dtype=np.float32,
    )
    present = np.array([True, True, True, True])
    some_text = {i: "texto qualquer lido na imagem" for i in range(4)}

    assert classify(matrix, present, _prompts(), some_text) == {0: "identidade", 1: "outros"}


def test_a_picture_without_text_is_not_a_document():
    """A portrait or an icon can look formal; a document always has text."""
    matrix = np.array([[0.9, 0.1, 0.0], [0.9, 0.1, 0.0]], dtype=np.float32)
    texts = {1: "NOME FILIACAO DATA DE NASCIMENTO"}

    assert classify(matrix, np.array([True, True]), _prompts(), texts) == {1: "identidade"}


def test_text_wins_over_the_image_and_reaches_items_without_one():
    matrix = np.array([[0.0, 0.0, 0.9], [0.0, 0.0, 0.0]], dtype=np.float32)
    present = np.array([True, False])
    texts = {0: "Comprovante de pagamento Pix", 1: "CARTEIRA DE IDENTIDADE"}

    assert classify(matrix, present, _prompts(), texts) == {0: "comprovantes", 1: "identidade"}


def test_prompts_are_built_for_every_kind_and_contrast():
    calls = []

    def encode(text):
        calls.append(text)
        return np.ones(4, dtype=np.float32)

    built = documents.build_prompts(encode)
    assert len(built.owners) == len(calls)
    assert {o for o in built.owners if o} == {k.key for k in documents.KINDS}
    assert built.owners.count(None) == len(documents.CONTRAST_PROMPTS)
    assert np.allclose(np.linalg.norm(built.vectors, axis=1), 1.0)


def test_rows_need_not_be_normalised():
    matrix = np.array([[9.0, 1.0, 0.0]], dtype=np.float32)

    texts = {0: "texto qualquer lido na imagem"}
    assert classify(matrix, np.array([True]), _prompts(), texts) == {0: "identidade"}


def test_classify_only_gathers_vectors_for_readable_unsettled_candidates():
    """Photos without OCR text or already settled by text cues never touch their embeddings."""

    class SpyVectors:
        def __init__(self, rows: np.ndarray) -> None:
            self._rows = rows
            self.gathered: list[list[int]] = []

        def __len__(self) -> int:
            return len(self._rows)

        def gather(self, indices: np.ndarray) -> np.ndarray:
            idx = np.asarray(indices, dtype=np.int64)
            self.gathered.append(idx.tolist())
            return self._rows[idx]

        def norms(self) -> np.ndarray:
            return np.linalg.norm(self._rows, axis=1)

    rows = np.array(
        [
            [0.9, 0.1, 0.0],  # 0: no text -> skipped
            [0.9, 0.1, 0.0],  # 1: too short text -> skipped
            [0.9, 0.1, 0.0],  # 2: settled by regex -> skipped
            [0.9, 0.1, 0.0],  # 3: readable, not present -> skipped
            [0.9, 0.1, 0.0],  # 4: readable, present, unsettled -> gathered!
        ],
        dtype=np.float32,
    )
    spy = SpyVectors(rows)
    present = np.array([True, True, True, False, True])
    texts = {
        1: "curto",
        2: "Comprovante de pagamento Pix R$ 10,00",
        3: "texto qualquer lido na imagem sem vetor",
        4: "texto qualquer lido na imagem com vetor",
    }

    found = classify(spy, present, _prompts(), texts)

    assert found == {2: "comprovantes", 4: "identidade"}
    assert spy.gathered == [[4]]


def _make_library_db(tmp_path):
    from core.catalog import media_vectors
    from core.catalog.indexer_db import init_db

    db = tmp_path / "iris.db"
    media = tmp_path / "media"
    media.mkdir(exist_ok=True)
    conn = init_db(db)
    for i in range(12):
        path = media / f"IMG_{i:04}.jpg"
        path.write_bytes(b"bytes")
        text = ""
        if i == 1:
            text = "Comprovante de transferência Pix R$ 42,00"
        elif i == 2:
            text = "texto generico longo o bastante para parecer documento"
        conn.execute(
            "INSERT INTO media (arquivo, caminho, content_hash, file_size, file_mtime, texto_extraido)"
            " VALUES (?, ?, ?, 5, ?, ?)",
            (path.name, str(path), f"{i:064x}", 1.7e9 + i, text),
        )
        vec = np.array([0.9, 0.1, 0.0] if i == 2 else [0.0, 0.0, 1.0], dtype=np.float32)
        media_vectors.store(conn, i + 1, {"embedding": vec.tobytes()})
    conn.commit()
    conn.close()
    return db, media


def test_persisted_document_kinds_skip_media_scan_and_follow_deltas_across_restarts(tmp_path, monkeypatch):
    import sqlite3

    from core.search.backend import create_backend
    from routers import records as record_routes

    db, media = _make_library_db(tmp_path)

    # First run builds and persists document_kinds.
    backend1 = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    labels1 = record_routes._document_kinds(backend1)
    assert sorted(label for label in labels1.labels.tolist() if label) == ["comprovantes"]

    # Restart (fresh backend): must read persisted rows with zero media text scans and zero classify calls.
    backend2 = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    statements: list[str] = []
    conn2 = backend2.engine.db.get_connection()
    conn2.set_trace_callback(statements.append)
    monkeypatch.setattr(documents, "classify", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not classify")))
    try:
        labels2 = record_routes._document_kinds(backend2)
    finally:
        conn2.set_trace_callback(None)
    assert sorted(label for label in labels2.labels.tolist() if label) == ["comprovantes"]
    assert not [s for s in statements if "texto_extraido" in s]

    # Mutate offline: insert one new document and delete the previous document.
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM media WHERE id = 2")
        conn.execute(
            "INSERT INTO media (arquivo, caminho, content_hash, file_size, file_mtime, texto_extraido)"
            " VALUES ('nota.jpg', 'nota.jpg', ?, 5, 1.8e9, 'DANFE NFC-e consumidor')",
            ("f" * 64,),
        )

    # Restart again: only the 1 newly inserted item is classified; the deleted one is dropped.
    classified_counts: list[int] = []
    monkeypatch.setattr(
        documents,
        "classify",
        lambda vectors, present, prompts, texts: classified_counts.append(len(texts))
        or classify(vectors, present, prompts, texts),
    )
    backend3 = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    labels3 = record_routes._document_kinds(backend3)
    assert sorted(label for label in labels3.labels.tolist() if label) == ["notas"]
    assert classified_counts == [1]

    # Fourth restart: clean cache hit again.
    classified_counts.clear()
    backend4 = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    labels4 = record_routes._document_kinds(backend4)
    assert sorted(label for label in labels4.labels.tolist() if label) == ["notas"]
    assert classified_counts == []


def test_persisted_visual_document_kinds_survive_lazy_model_restart_and_rules_bump(tmp_path, monkeypatch):
    import sqlite3

    from core.search.backend import create_backend
    from routers import records as record_routes

    db, media = _make_library_db(tmp_path)
    backend1 = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    model_name = str(getattr(backend1.engine, "model_name", "") or "")
    monkeypatch.setitem(record_routes._PROMPTS, model_name, _prompts())

    labels1 = record_routes._document_kinds(backend1)
    assert sorted(label for label in labels1.labels.tolist() if label) == ["comprovantes", "identidade"]

    # Simulate restart before the search model loads lazily (no prompts available yet).
    monkeypatch.delitem(record_routes._PROMPTS, model_name)
    backend2 = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    statements: list[str] = []
    conn2 = backend2.engine.db.get_connection()
    conn2.set_trace_callback(statements.append)
    try:
        labels2 = record_routes._document_kinds(backend2)
    finally:
        conn2.set_trace_callback(None)
    assert sorted(label for label in labels2.labels.tolist() if label) == ["comprovantes", "identidade"]
    assert not [s for s in statements if "texto_extraido" in s]
    # Persisted visual state must not be downgraded to OCR-only.
    assert documents.read_state(conn2).model_key == f"visual:{model_name}"

    # Bumping rules_version forces a rebuild.
    with sqlite3.connect(db) as conn:
        conn.execute(f"UPDATE {documents.STATE} SET rules_version = 'old'")
    backend3 = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    labels3 = record_routes._document_kinds(backend3)
    assert sorted(label for label in labels3.labels.tolist() if label) == ["comprovantes"]
    assert documents.read_state(backend3.engine.db.get_connection()).rules_version == documents.RULES_VERSION


def test_documents_route_supports_light_covers(tmp_path, monkeypatch):
    import asyncio

    import httpx

    import server
    from core.search.backend import create_backend

    db, media = _make_library_db(tmp_path)
    backend = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    monkeypatch.setattr(server, "_backend", backend)
    server._invalidate_view_caches()

    async def fetch(path: str):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            response = await client.get(path)
            assert response.status_code == 200
            return response.json()

    try:
        light = asyncio.run(fetch("/api/documents?light=1"))
        full = asyncio.run(fetch("/api/documents"))
    finally:
        server._invalidate_view_caches()

    assert light["total"] == 1
    assert light["kinds"][0]["cover"]["texto_extraido"] is None
    assert light["kinds"][0]["cover"]["resolved_path"] is None
    assert full["total"] == 1
    assert "Pix" in (full["kinds"][0]["cover"]["texto_extraido"] or "")

