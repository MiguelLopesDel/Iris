"""Timeline do acervo e renomeação de mídia.

O rename mexe em disco e banco ao mesmo tempo: a resolução de caminho usa
``storage_path``, ``relative_path`` e ``caminho``, então atualizar só uma delas
deixa a mídia inalcançável. Estes testes existem para travar esse contrato.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import sqlite3
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image

from core.catalog.indexer_db import init_db
from tests.catalog import insert_media


class _AsgiClient:
    def __init__(self, app):
        self.app = app

    def _run(self, method: str, path: str, **kw):
        async def go():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
                return await c.request(method, path, **kw)

        return asyncio.run(go())

    def get(self, path: str, **kw):
        return self._run("GET", path, **kw)

    def post(self, path: str, **kw):
        return self._run("POST", path, **kw)


def _seed(root: Path) -> Path:
    """Catálogo com meses distintos, para a timeline ter mais de um balde."""
    media = root / "media"
    media.mkdir(parents=True, exist_ok=True)
    db_path = root / "catalog.db"
    init_db(db_path).close()

    embedding = np.ones(768, dtype=np.float32)
    # (nome, epoch)  — junho/2026, junho/2026, maio/2026, vídeo em abril/2026
    linhas = [
        ("foto-a.png", 1_781_000_000.0, "image"),
        ("foto-b.png", 1_780_900_000.0, "image"),
        ("foto-c.png", 1_778_000_000.0, "image"),
        ("clipe.mp4", 1_775_000_000.0, "video"),
    ]
    conn = sqlite3.connect(db_path)
    try:
        for nome, mtime, _kind in linhas:
            caminho = media / nome
            if caminho.suffix == ".png":
                Image.new("RGB", (32, 32), (10, 20, 30)).save(caminho)
            else:
                caminho.write_bytes(b"nao-e-video-de-verdade")
            insert_media(conn,
                "INSERT INTO media (arquivo, caminho, relative_path, texto_extraido,"
                " descricao_ia, tags, file_mtime, embedding, desc_embedding)"
                " VALUES (?, ?, ?, '', '', '', ?, ?, ?)",
                (nome, str(caminho), nome, mtime, embedding.tobytes(), embedding.tobytes()),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


@pytest.fixture
def client(tmp_path):
    import server
    from core.search.backend import create_backend

    db_path = _seed(tmp_path)
    anterior = getattr(server, "_backend", None)
    server._backend = create_backend(
        db_path=str(db_path), media_root=str(tmp_path / "media"), load_model=False
    )
    server._invalidate_view_caches()
    try:
        yield _AsgiClient(server.app)
    finally:
        server._backend = anterior
        server._invalidate_view_caches()


# ── Timeline ─────────────────────────────────────────────────────────────────


def test_timeline_groups_by_month_newest_first(client):
    body = client.get("/api/records/timeline").json()

    assert body["total"] == 4
    meses = [b["month"] for b in body["buckets"]]
    assert meses == sorted(meses, reverse=True), "a timeline tem de seguir a galeria"
    assert sum(b["count"] for b in body["buckets"]) == body["total"]


def test_timeline_offsets_line_up_with_the_gallery(client):
    """O offset é a promessa do scrubber: saltar para o mês sem baixar o resto."""
    timeline = client.get("/api/records/timeline").json()
    pagina = client.get("/api/records?page=1&per_page=100&sort_by=data").json()

    for bucket in timeline["buckets"]:
        registro = pagina["records"][bucket["offset"]]
        assert registro["file_mtime"], "registro sem data no offset anunciado"


@pytest.mark.parametrize("media_type", ["all", "image", "video"])
def test_each_month_starts_exactly_at_its_offset(client, media_type):
    """The app jumps to a month by its offset: the item there opens the month, the one before closes the next."""
    timeline = client.get(f"/api/records/timeline?media_type={media_type}").json()
    page = client.get(f"/api/records?page=1&per_page=100&sort_by=data&light=1&media_type={media_type}").json()
    months = [dt.datetime.fromtimestamp(r["file_mtime"]).strftime("%Y-%m") for r in page["records"]]

    assert timeline["total"] == page["total"] == len(months) > 0
    for bucket in timeline["buckets"]:
        start, end = bucket["offset"], bucket["offset"] + bucket["count"]
        assert set(months[start:end]) == {bucket["month"]}
        assert bucket["month"] not in months[:start] + months[end:]


def test_timeline_respects_the_media_type_filter(client):
    todos = client.get("/api/records/timeline").json()
    videos = client.get("/api/records/timeline?media_type=video").json()

    assert todos["total"] == 4
    assert videos["total"] == 1
    assert "days" not in todos


@pytest.mark.parametrize("media_type", ["all", "image", "video"])
def test_timeline_day_granularity_matches_gallery_offsets(client, media_type):
    """granularity=day adds per-day buckets whose offsets match /api/records?sort_by=data."""
    timeline = client.get(f"/api/records/timeline?media_type={media_type}&granularity=day").json()
    page = client.get(f"/api/records?page=1&per_page=100&sort_by=data&light=1&media_type={media_type}").json()
    days = [dt.datetime.fromtimestamp(r["file_mtime"]).strftime("%Y-%m-%d") for r in page["records"]]

    assert timeline["total"] == page["total"] == len(days) > 0
    assert sum(d["count"] for d in timeline["days"]) == timeline["total"]
    for bucket in timeline["days"]:
        start, end = bucket["offset"], bucket["offset"] + bucket["count"]
        assert set(days[start:end]) == {bucket["day"]}
        assert bucket["day"] not in days[:start] + days[end:]


# ── Documentos ───────────────────────────────────────────────────────────────


def test_documents_are_grouped_by_kind_from_their_text(client, tmp_path):
    db_path = tmp_path / "catalog.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE media SET texto_extraido = 'REPUBLICA FEDERATIVA DO BRASIL CARTEIRA DE IDENTIDADE'"
        " WHERE arquivo = 'foto-a.png'"
    )
    conn.execute(
        "UPDATE media SET texto_extraido = 'Comprovante de pagamento Pix' WHERE arquivo = 'foto-c.png'"
    )
    conn.commit()
    conn.close()

    body = client.get("/api/documents").json()

    assert body["total"] == 2
    assert [(k["key"], k["count"]) for k in body["kinds"]] == [("identidade", 1), ("comprovantes", 1)]
    assert body["kinds"][0]["cover"]["arquivo"] == "foto-a.png"
    pagina = client.get("/api/documents/comprovantes").json()
    assert [r["arquivo"] for r in pagina["records"]] == ["foto-c.png"]


def test_an_unknown_document_kind_is_not_found(client):
    assert client.get("/api/documents/receitas-de-bolo").status_code == 404


# ── Versão da biblioteca ─────────────────────────────────────────────────────


def test_library_version_changes_when_media_arrives(client, tmp_path):
    import server
    from core.search.backend import create_backend

    antes = client.get("/api/records/version").json()
    assert antes["total"] == 4

    db_path = tmp_path / "catalog.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO media (arquivo, caminho, relative_path, texto_extraido, descricao_ia, tags,"
        " file_mtime) VALUES ('nova.png', 'nova.png', 'nova.png', '', '', '', 1781000500.0)"
    )
    conn.commit()
    conn.close()
    server._backend = create_backend(
        db_path=str(db_path), media_root=str(tmp_path / "media"), load_model=False
    )
    server._invalidate_view_caches()

    depois = client.get("/api/records/version").json()
    assert depois["total"] == 5
    assert depois["version"] != antes["version"]


def test_library_version_is_stable_while_nothing_changes(client):
    assert client.get("/api/records/version").json() == client.get("/api/records/version").json()


# ── Favoritos ────────────────────────────────────────────────────────────────


def test_a_heart_marks_an_item_and_the_favourites_list_shows_it(client):
    pagina = client.get("/api/records?page=1&per_page=100&sort_by=data").json()
    assert not any(r["favorite"] for r in pagina["records"])
    alvo = pagina["records"][1]

    resposta = client.post(f"/api/records/{alvo['index']}/favorite", data={"favorite": "true"})
    assert resposta.json() == {"ok": True, "favorite": True}

    assert client.get(f"/api/records/{alvo['index']}").json()["favorite"] is True
    favoritos = client.get("/api/favorites").json()
    assert favoritos["total"] == 1
    assert [r["arquivo"] for r in favoritos["records"]] == [alvo["arquivo"]]

    client.post(f"/api/records/{alvo['index']}/favorite", data={"favorite": "false"})
    assert client.get("/api/favorites").json()["total"] == 0
    assert client.get(f"/api/records/{alvo['index']}").json()["favorite"] is False


def test_a_heart_on_a_missing_item_is_not_found(client):
    assert client.post("/api/records/999/favorite", data={"favorite": "true"}).status_code == 404


# ── Neste dia ────────────────────────────────────────────────────────────────


def test_on_this_day_returns_the_same_date_in_earlier_years(client):
    import datetime as dt

    dia = dt.datetime.fromtimestamp(1_778_000_000.0).date()
    um_ano_depois = dia.replace(year=dia.year + 1).isoformat()

    body = client.get(f"/api/records/on-this-day?date={um_ano_depois}").json()

    assert body["date"] == um_ano_depois
    assert [(y["year"], y["years_ago"], y["total"]) for y in body["years"]] == [(dia.year, 1, 1)]
    assert [r["arquivo"] for r in body["years"][0]["records"]] == ["foto-c.png"]


def test_on_this_day_is_empty_on_a_day_without_memories(client):
    body = client.get("/api/records/on-this-day?date=2030-01-01").json()

    assert body == {"date": "2030-01-01", "years": []}


def test_on_this_day_rejects_a_malformed_date(client):
    assert client.get("/api/records/on-this-day?date=18/11/2026").status_code == 400


# ── Rename ───────────────────────────────────────────────────────────────────


def test_rename_moves_the_file_and_updates_every_path_column(client, tmp_path):
    antes = client.get("/api/records?page=1&per_page=100&sort_by=data").json()["records"]
    alvo = next(r for r in antes if r["arquivo"] == "foto-a.png")

    resposta = client.post(f"/api/records/{alvo['index']}/rename", data={"name": "praia"})
    assert resposta.status_code == 200, resposta.text

    assert (tmp_path / "media" / "praia.png").is_file()
    assert not (tmp_path / "media" / "foto-a.png").exists()

    depois = client.get("/api/records?page=1&per_page=100&sort_by=data").json()["records"]
    renomeado = next(r for r in depois if r["db_id"] == alvo["db_id"])
    assert renomeado["arquivo"] == "praia.png"
    # O que importa de verdade: a mídia continua alcançável depois do rename.
    assert renomeado["resolved_path"], "o registro ficou sem caminho resolvível"
    assert Path(renomeado["resolved_path"]).is_file()


def test_rename_keeps_the_original_extension(client, tmp_path):
    registros = client.get("/api/records?page=1&per_page=100&sort_by=data").json()["records"]
    video = next(r for r in registros if r["arquivo"] == "clipe.mp4")

    client.post(f"/api/records/{video['index']}/rename", data={"name": "ferias.png"})

    # Deixar o usuário trocar a extensão transformaria o vídeo em algo que a
    # galeria classifica como imagem.
    assert (tmp_path / "media" / "ferias.mp4").is_file()
    depois = client.get("/api/records?page=1&per_page=100&sort_by=data").json()["records"]
    assert next(r for r in depois if r["db_id"] == video["db_id"])["media_type"] == "video"


@pytest.mark.parametrize("nome", ["../fuga", "pasta/foto", ".."])
def test_rename_refuses_anything_that_is_a_path(client, nome):
    registros = client.get("/api/records?page=1&per_page=100&sort_by=data").json()["records"]
    alvo = registros[0]

    resposta = client.post(f"/api/records/{alvo['index']}/rename", data={"name": nome})

    assert resposta.status_code == 400


def test_rename_refuses_an_empty_name(client):
    registros = client.get("/api/records?page=1&per_page=100&sort_by=data").json()["records"]

    resposta = client.post(f"/api/records/{registros[0]['index']}/rename", data={"name": "   "})

    assert resposta.status_code in (400, 422)


def test_rename_refuses_to_overwrite_another_file(client, tmp_path):
    registros = client.get("/api/records?page=1&per_page=100&sort_by=data").json()["records"]
    alvo = next(r for r in registros if r["arquivo"] == "foto-a.png")

    resposta = client.post(f"/api/records/{alvo['index']}/rename", data={"name": "foto-b"})

    assert resposta.status_code == 409
    assert (tmp_path / "media" / "foto-a.png").is_file(), "não podia ter movido nada"


def test_rename_on_a_missing_record_is_a_404(client):
    assert client.post("/api/records/99999/rename", data={"name": "x"}).status_code == 404
