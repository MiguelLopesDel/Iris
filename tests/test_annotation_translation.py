"""Iris's annotations translated into each account's language, for the word search.

A fake translator stands in for the model, so none of these download one.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.catalog import catalog_changes
from core.catalog.indexer_db import init_db
from core.search import annotation_translation as translation
from core.search import text_index

WORDS = {"a man looking at the ocean": "um homem olhando o mar", "man, ocean": "homem, mar"}


class FakeTranslator:
    translator = translation.MARIAN

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str]] = []

    def translate(self, texts: list[str], language: str) -> list[str]:
        self.calls.append((list(texts), language))
        return [WORDS[text] if language == "pt" and text in WORDS else f"[{language}] {text}" for text in texts]

    def unload(self) -> None:
        pass


@pytest.fixture
def conn(tmp_path: Path):
    opened = init_db(tmp_path / "iris.db")
    yield opened
    opened.close()


def _add(conn: sqlite3.Connection, name: str, descricao: str = "", tags: str = "") -> int:
    cursor = conn.execute(
        "INSERT INTO media (arquivo, descricao_ia, tags) VALUES (?, ?, ?)", (name, descricao, tags)
    )
    conn.commit()
    return int(cursor.lastrowid)


def _queued(conn: sqlite3.Connection) -> list[int]:
    return [row[0] for row in conn.execute("SELECT media_id FROM translation_queue ORDER BY media_id")]


def _found(conn: sqlite3.Connection, *words: str) -> list[int]:
    conn.commit()
    text_index.follow(conn, catalog_changes.current, catalog_changes.since)
    return [media_id for media_id, _ in text_index.search(conn, list(words))]


def test_only_the_sentence_and_the_tags_are_translated():
    assert translation.annotation_text("Tags: man. Visual: a man looking at the ocean") == (
        "a man looking at the ocean"
    )
    assert translation.annotation_text("Tags: N/A. Visual: N/A") == ""
    assert translation.annotation_text("Tags: man, ocean") == ""
    assert translation.tags_text("N/A") == ""


def test_a_translated_annotation_is_found_by_words_in_that_language(conn):
    sea = _add(conn, "IMG_0001.jpg", "Tags: man. Visual: a man looking at the ocean", "man, ocean")
    assert _found(conn, "homem") == []

    translator = FakeTranslator()
    assert translation.translate_batch(conn, translator.translate, "pt") == 1

    assert _found(conn, "homem", "mar") == [sea]
    assert _found(conn, "ocean") == [sea]  # the English stays searchable
    assert _queued(conn) == []
    assert text_index.translated(conn, "pt") == 1


def test_an_item_with_nothing_to_translate_leaves_the_queue_without_a_model(conn):
    _add(conn, "IMG_0002.jpg", "Tags: N/A. Visual: N/A")
    translator = FakeTranslator()

    assert translation.translate_batch(conn, translator.translate, "pt") == 1

    assert translator.calls == []
    assert _queued(conn) == []
    assert text_index.translated(conn, "pt") == 0


def test_a_changed_annotation_is_translated_again_and_a_rename_is_not(conn):
    sea = _add(conn, "IMG_0001.jpg", "Visual: a man looking at the ocean")
    translation.translate_batch(conn, FakeTranslator().translate, "pt")

    conn.execute("UPDATE media SET arquivo = 'IMG_0009.jpg' WHERE id = ?", (sea,))
    conn.commit()
    assert _queued(conn) == []
    assert _found(conn, "homem") == [sea]  # the renamed row keeps its translation

    conn.execute("UPDATE media SET descricao_ia = 'Visual: a dog' WHERE id = ?", (sea,))
    conn.commit()
    assert _queued(conn) == [sea]
    translation.translate_batch(conn, FakeTranslator().translate, "pt")
    assert _found(conn, "homem") == []
    assert _found(conn, "dog") == [sea]


def test_an_annotation_changed_during_the_translation_stays_queued(conn):
    sea = _add(conn, "IMG_0001.jpg", "Visual: a man looking at the ocean")

    def translate_while_the_worker_writes(texts: list[str], language: str) -> list[str]:
        conn.execute("UPDATE media SET descricao_ia = 'Visual: a dog' WHERE id = ?", (sea,))
        conn.commit()
        return FakeTranslator().translate(texts, language)

    translation.translate_batch(conn, translate_while_the_worker_writes, "pt")

    assert _queued(conn) == [sea]
    assert text_index.translated(conn, "pt") == 0


def test_a_deleted_item_takes_its_translation_along(conn):
    sea = _add(conn, "IMG_0001.jpg", "Visual: a man looking at the ocean")
    translation.translate_batch(conn, FakeTranslator().translate, "pt")

    conn.execute("DELETE FROM media WHERE id = ?", (sea,))
    conn.commit()

    assert conn.execute("SELECT COUNT(*) FROM media_translations").fetchone()[0] == 0
    assert _found(conn, "homem") == []
    conn.execute(f"INSERT INTO {text_index.TABLE} ({text_index.TABLE}) VALUES ('integrity-check')")


def test_another_language_translates_everything_again(conn):
    sea = _add(conn, "IMG_0001.jpg", "Visual: a man looking at the ocean")
    _add(conn, "IMG_0002.jpg")  # nothing to translate: not queued again
    translation.translate_batch(conn, FakeTranslator().translate, "pt")

    assert translation.change_language(conn) == 1
    translation.translate_batch(conn, FakeTranslator().translate, "es")

    assert conn.execute("SELECT language FROM media_translations WHERE media_id = ?", (sea,)).fetchone()[0] == "es"
    assert _found(conn, "homem") == []


def test_a_catalogue_indexed_before_translations_is_rebuilt_and_queued(tmp_path: Path):
    db = tmp_path / "old.db"
    conn = init_db(db)
    sea = _add(conn, "IMG_0001.jpg", "Visual: a man looking at the ocean")
    conn.execute(f"DROP TABLE {text_index.TABLE}")
    conn.execute(f"DROP TABLE {text_index.QUEUE}")
    conn.execute(
        f"CREATE VIRTUAL TABLE {text_index.TABLE} USING fts5(arquivo, texto_extraido, descricao_ia, tags,"
        " content='', contentless_delete=1)"
    )
    conn.commit()
    conn.close()

    conn = init_db(db)
    assert _queued(conn) == [sea]
    assert _found(conn, "ocean") == [sea]
    translation.translate_batch(conn, FakeTranslator().translate, "pt")
    assert _found(conn, "homem") == [sea]
    conn.close()


def test_the_runner_skips_accounts_that_keep_english_or_a_language_it_cannot_write(tmp_path: Path):
    dbs = {}
    for language in ("pt", "off", "en", "de"):
        dbs[language] = tmp_path / f"{language}.db"
        conn = init_db(dbs[language])
        _add(conn, "IMG_0001.jpg", "Visual: a man looking at the ocean")
        conn.close()
    translator = FakeTranslator()
    runner = translation.TranslationRunner(
        libraries=lambda: [
            translation.Library(language, lambda path=dbs[language]: sqlite3.connect(path), language)
            for language in dbs
        ],
        translator=lambda: translator,
    )

    assert runner.run_once() == 1

    assert [language for _texts, language in translator.calls] == ["pt"]


def test_the_account_language_follows_the_interface_until_chosen(tmp_path: Path):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from core.accounts.users_db import create_user, user_annotation_language
    from routers import ai_settings

    users = tmp_path / "users.db"
    user = create_user(users, tmp_path, username="alice", password_hash="x", is_admin=False)
    conn = init_db(user.db_path)
    _add(conn, "IMG_0001.jpg", "Visual: a man looking at the ocean")
    translation.translate_batch(conn, FakeTranslator().translate, "pt")
    conn.close()
    woken: list[bool] = []

    app = FastAPI()
    app.include_router(ai_settings.router)
    app.state.users_db_path = users
    app.state.load_model = True
    app.state.translation = SimpleNamespace(wake=lambda: woken.append(True))

    @app.middleware("http")
    async def as_alice(request: Request, call_next):
        request.state.iris_user = user
        return await call_next(request)

    client = TestClient(app)
    assert user_annotation_language(users, user.id) == ("pt", "default")

    answer = client.put("/api/me/ai/annotation-language", json={"language": "es", "source": "interface"})
    assert answer.status_code == 200, answer.text
    assert answer.json()["annotations"]["pending"] == 1  # queued again for Spanish
    assert woken

    client.put("/api/me/ai/annotation-language", json={"language": "off"})
    client.put("/api/me/ai/annotation-language", json={"language": "pt", "source": "interface"})
    assert user_annotation_language(users, user.id) == ("off", "chosen")

    refused = client.put("/api/me/ai/annotation-language", json={"language": "xx"})
    assert refused.status_code == 422


class _Tokens(dict):
    def to(self, _device):
        return self


class _Tokenizer:
    def __call__(self, chunk, **_options):
        return _Tokens(texts=list(chunk))

    def batch_decode(self, generated, **_options):
        return list(generated)


class _Model:
    def __init__(self, log):
        self.log = log
        self.seen: list = []

    def generate(self, texts, **_options):
        self.log.append(("chunk", len(texts)))
        self.seen.append([text.split(" ", 1)[1] for text in texts])
        return [text.split(" ", 1)[1].upper() for text in texts]


def test_the_model_pauses_between_chunks_so_a_search_does_not_share_the_cpu_with_it():
    log: list = []
    model = translation.Translator(translation.MARIAN, pause=lambda: log.append("pause"))
    model._model, model._tokenizer = _Model(log), _Tokenizer()
    sentences = [f"sentence {i}." for i in range(20)]

    out = model.translate([" ".join(sentences)], "pt")

    assert out == [" ".join(f"SENTENCE {i}." for i in range(20))]
    # 20 sentences in chunks of 8: a pause before the second and the third.
    assert log == [("chunk", 8), "pause", ("chunk", 8), "pause", ("chunk", 4)]



def test_sentences_of_like_length_are_generated_together_and_each_comes_back_in_its_place():
    log: list = []
    model = translation.Translator(translation.MARIAN, chunk=2)
    model._model, model._tokenizer = _Model(log), _Tokenizer()
    texts = ["a very long first sentence here.", "short one.", "a mid sized one.", "tiny."]

    out = model.translate(texts, "pt")

    assert out == ["A VERY LONG FIRST SENTENCE HERE.", "SHORT ONE.", "A MID SIZED ONE.", "TINY."]
    # The two shortest went in one chunk, the two longest in the other.
    assert log == [("chunk", 2), ("chunk", 2)]
    assert model._model.seen == [["tiny.", "short one."], ["a mid sized one.", "a very long first sentence here."]]
def test_a_library_a_processing_computer_translates_is_left_to_it_until_it_stops_asking(tmp_path: Path):
    db = tmp_path / "pt.db"
    conn = init_db(db)
    _add(conn, "IMG_0001.jpg", "Visual: a man looking at the ocean")
    conn.close()
    now = [0.0]
    handoff = translation.Handoff(hold_s=120, clock=lambda: now[0])
    translator = FakeTranslator()
    runner = translation.TranslationRunner(
        libraries=lambda: [translation.Library("alice", lambda: sqlite3.connect(db), "pt")],
        translator=lambda: translator, handoff=handoff,
    )

    handoff.asked("alice")
    now[0] = 100.0
    assert runner.run_once() == 0
    assert translator.calls == []

    # Quiet for two minutes: the server takes the queue back.
    now[0] = 121.0
    assert runner.run_once() == 1


def test_a_translation_of_an_annotation_changed_since_the_claim_is_not_kept(conn):
    sea = _add(conn, "IMG_0001.jpg", "Visual: a man looking at the ocean", "man, ocean")
    [item] = translation.pending(conn)
    conn.execute("UPDATE media SET descricao_ia = 'Visual: a dog' WHERE id = ?", (sea,))
    conn.commit()

    done = translation.translate_items(
        [(item.media_id, item.fingerprint, item.sentence, item.words)], FakeTranslator().translate, "pt")
    assert translation.store(conn, "pt", done) == 0

    assert _queued(conn) == [sea]
    assert conn.execute("SELECT COUNT(*) FROM media_translations").fetchone()[0] == 0


def test_the_server_stops_translating_a_library_as_soon_as_a_processing_computer_takes_it(tmp_path: Path):
    db = tmp_path / "pt.db"
    conn = init_db(db)
    # More than one batch.
    for i in range(translation.BATCH + 5):
        _add(conn, f"IMG_{i:04d}.jpg", f"Visual: picture {i}")
    conn.close()
    handoff = translation.Handoff(hold_s=120)

    class TakenAfterOneBatch(FakeTranslator):
        def translate(self, texts, language):
            handoff.asked("alice")
            return super().translate(texts, language)

    translator = TakenAfterOneBatch()
    runner = translation.TranslationRunner(
        libraries=lambda: [translation.Library("alice", lambda: sqlite3.connect(db), "pt")],
        translator=lambda: translator, handoff=handoff,
    )
    assert runner.run_once() == translation.BATCH
    assert len(translator.calls) == 1
