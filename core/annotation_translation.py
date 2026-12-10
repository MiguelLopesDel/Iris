"""Iris's annotations translated into each account's language, for the word search.

The caption model writes in English ("a man standing on a pier, looking at
the ocean"), so a search by words in another language found nothing in the
annotations. Each annotation is translated once, here on the server, by a
small local model, and kept beside the original (core/text_index): the word
search reads both, so a query in either language finds it.

Work comes from the queue the text index's triggers fill (a new item, a new
or changed annotation, a new language), so looking for it reads a short list,
never the library. The runner yields to everything else, as the server's AI
fallback does: lowest thread priority, waits while the machine is under
pressure, lets the model go after an idle period.

The server injects the libraries, each with its account's language, and the
translator.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import core.text_index as text_index
from core.annotation_languages import (
    MARIAN,
    MARIAN_TARGETS,
    MODELS,
    NLLB,
    NLLB_TARGETS,
    OFF,
    SOURCE_LANGUAGE,
    TARGETS,
    translates_into,
)

logger = logging.getLogger("iris.translation")

# Items translated per transaction.
BATCH = 32
# Sentences generated at once: small, so a search waits for at most one chunk.
_CHUNK = 8
# With nothing queued, look again this often (a setting changed, nobody said so).
IDLE_RECHECK_S = 60.0
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_VISUAL = "Visual:"


def annotation_text(descricao: str | None) -> str:
    """The sentence part of an annotation ("Tags: …. Visual: <this>"), or "" when it says nothing."""
    text = (descricao or "").strip()
    if _VISUAL in text:
        text = text.split(_VISUAL, 1)[1].strip()
    elif text.startswith("Tags:"):
        return ""
    if len(text) <= 3 or text.upper().startswith("N/A"):
        return ""
    return text


def tags_text(tags: str | None) -> str:
    text = (tags or "").strip()
    return "" if text.upper().startswith("N/A") else text


class Translator:
    """A translation model, loaded on first use and let go on :meth:`unload`."""

    def __init__(
        self, translator: str = MARIAN, device: str = "cpu", *, max_new_tokens: int = 256,
        pause: Callable[[], Any] = lambda: None,
    ) -> None:
        if translator not in MODELS:
            raise ValueError(f"unknown translator: {translator}")
        self.translator = translator
        self.device = device
        self.max_new_tokens = max_new_tokens
        # Called between chunks: on a server, it waits while a person waits for a search.
        self._pause = pause
        self._model: Any = None
        self._tokenizer: Any = None
        self._lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _load(self) -> None:
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer

        name = MODELS[self.translator]
        options = {"src_lang": "eng_Latn"} if self.translator == NLLB else {}
        self._tokenizer = AutoTokenizer.from_pretrained(name, **options)
        self._model = AutoModelForSeq2SeqLM.from_pretrained(name).to(self.device).eval()
        logger.info("translator %s loaded", name)

    def unload(self) -> None:
        with self._lock:
            self._model = None
            self._tokenizer = None

    def translate(self, texts: list[str], language: str) -> list[str]:
        """``texts`` from English into ``language``, in order; each sentence apart.

        Translated as one long string, a caption came back cut short or with
        its first part dropped; one sentence at a time it does not.
        """
        targets = TARGETS[self.translator]
        if language not in targets:
            raise ValueError(f"{self.translator} does not translate into {language}")
        pieces = [[part for part in _SENTENCE_END.split(text.strip()) if part] for text in texts]
        unique = list(dict.fromkeys(part for parts in pieces for part in parts))
        done = dict(zip(unique, self._generate(unique, language), strict=True)) if unique else {}
        return [" ".join(done[part] for part in parts) for parts in pieces]

    def _generate(self, sentences: list[str], language: str) -> list[str]:
        import torch

        with self._lock:
            if self._model is None:
                self._load()
            options: dict[str, Any] = {"max_new_tokens": self.max_new_tokens, "num_beams": 1}
            if self.translator == NLLB:
                options["forced_bos_token_id"] = self._tokenizer.convert_tokens_to_ids(NLLB_TARGETS[language])
                prefix = ""
            else:
                prefix = MARIAN_TARGETS[language]
            out: list[str] = []
            for start in range(0, len(sentences), _CHUNK):
                if start:
                    self._pause()
                chunk = [prefix + sentence for sentence in sentences[start:start + _CHUNK]]
                encoded = self._tokenizer(
                    chunk, return_tensors="pt", padding=True, truncation=True, max_length=256
                ).to(self.device)
                with torch.inference_mode():
                    generated = self._model.generate(**encoded, **options)
                out += self._tokenizer.batch_decode(generated, skip_special_tokens=True)
            return [text.strip() for text in out]


def translate_batch(
    conn: sqlite3.Connection, translate: Callable[[list[str], str], list[str]], language: str,
    limit: int = BATCH,
) -> int:
    """Translate up to ``limit`` queued items into ``language``; return how many left the queue.

    An item already in ``language`` with the same annotation (queued by a
    rename, say) costs nothing; one with nothing to translate keeps no
    translation. An annotation changed while it was being translated stays
    queued: its trigger queued it again after this read.
    """
    rows = conn.execute(
        "SELECT q.media_id, m.descricao_ia, m.tags, t.language FROM translation_queue q"
        " LEFT JOIN memes m ON m.id = q.media_id"
        " LEFT JOIN media_translations t ON t.media_id = q.media_id"
        " ORDER BY q.media_id LIMIT ?",
        (limit,),
    ).fetchall()
    if not rows:
        return 0
    work: list[tuple[int, str, str, int | None, int | None]] = []
    texts: list[str] = []
    for media_id, descricao, tags, _current in rows:
        sentence, words = annotation_text(descricao), tags_text(tags)
        slot_sentence = slot_tags = None
        if sentence:
            slot_sentence = len(texts)
            texts.append(sentence)
        if words:
            slot_tags = len(texts)
            texts.append(words)
        work.append((int(media_id), descricao or "", tags or "", slot_sentence, slot_tags))
    out = translate(texts, language) if texts else []
    written: list[int] = []
    with conn:
        for media_id, descricao, tags, slot_sentence, slot_tags in work:
            # Read again under the write: an annotation changed meanwhile stays queued.
            current = conn.execute(
                "SELECT descricao_ia, tags FROM memes WHERE id = ?", (media_id,)
            ).fetchone()
            if current is not None and ((current[0] or "") != descricao or (current[1] or "") != tags):
                continue
            conn.execute("DELETE FROM translation_queue WHERE media_id = ?", (media_id,))
            if current is None:
                continue
            written.append(media_id)
            if slot_sentence is None and slot_tags is None:
                conn.execute("DELETE FROM media_translations WHERE media_id = ?", (media_id,))
                continue
            conn.execute(
                "INSERT INTO media_translations (media_id, language, descricao, tags) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(media_id) DO UPDATE SET language = excluded.language,"
                " descricao = excluded.descricao, tags = excluded.tags",
                (media_id, language,
                 out[slot_sentence] if slot_sentence is not None else "",
                 out[slot_tags] if slot_tags is not None else ""),
            )
        # The word search finds the item by its translation from now on.
        if written and text_index.exists(conn):
            text_index.reindex(conn, written)
    return len(rows)


def change_language(conn: sqlite3.Connection) -> int:
    """Queue every annotated item again, for an account that chose another language."""
    with conn:
        return text_index.enqueue_all(conn)


@dataclass(frozen=True)
class Library:
    """One account's catalogue and the language its annotations go into."""

    key: Any
    connect: Callable[[], sqlite3.Connection]
    language: str


class TranslationRunner:
    """Empties the annotation queues of the libraries, in the background, politely.

    Two pieces of work per library: the translation into its account's
    language, and the vectors of the search by meaning (``phrases``), which
    does not depend on a language.
    """

    def __init__(
        self,
        *,
        libraries: Callable[[], Iterable[Library]],
        translator: Callable[[], Translator],
        polite: Callable[[], Any] = lambda: None,
        calm: Callable[[threading.Event], Any] = lambda _stop: None,
        idle_unload: Callable[[], float] = lambda: 600.0,
        phrases: Callable[[], Callable[[sqlite3.Connection], int] | None] = lambda: None,
        tidy: Callable[[], Any] = lambda: None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._libraries = libraries
        self._translator = translator
        self._polite = polite
        self._calm = calm
        self._idle_unload = idle_unload
        # Encodes one batch of a catalogue's annotations for the search by
        # meaning, or None when that is off. In this same thread, so the two
        # models never work at the same time.
        self._phrases = phrases
        self._tidy = tidy
        self._clock = clock
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_work = clock()
        self._in_use: Translator | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="iris-translation", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        """Look at the queues now (a language changed, items arrived)."""
        self._wake.set()

    def run_once(self) -> int:
        """One pass over every library; returns how many items left the translation queues."""
        done = 0
        for library in self._libraries():
            if self._stop.is_set():
                break
            translator = self._translator_for(library.language)
            phrases = self._phrases()
            if translator is None and phrases is None:
                continue
            try:
                conn = library.connect()
            except sqlite3.Error:
                logger.exception("annotations: cannot open library %s", library.key)
                continue
            try:
                if translator is not None:
                    done += self._translate(library, conn, translator)
                if phrases is not None:
                    self._encode(library, conn, phrases)
            finally:
                conn.close()
        return done

    def _translator_for(self, language: str) -> Translator | None:
        if language in (OFF, SOURCE_LANGUAGE):
            return None
        translator = self._translator()
        return translator if translates_into(translator.translator, language) else None

    def _translate(self, library: Library, conn: sqlite3.Connection, translator: Translator) -> int:
        done = 0
        try:
            while not self._stop.is_set():
                self._calm(self._stop)
                moved = translate_batch(conn, translator.translate, library.language)
                if not moved:
                    break
                done += moved
                self._in_use = translator
                self._last_work = self._clock()
        except Exception:
            logger.exception("translation failed in library %s", library.key)
        return done

    def _encode(
        self, library: Library, conn: sqlite3.Connection, phrases: Callable[[sqlite3.Connection], int]
    ) -> None:
        try:
            while not self._stop.is_set():
                self._calm(self._stop)
                # Looked up again each batch: turned off, it stops here.
                if self._phrases() is None or not phrases(conn):
                    break
        except Exception:
            logger.exception("annotation phrases failed in library %s", library.key)

    def _run(self) -> None:
        self._polite()
        while not self._stop.is_set():
            self.run_once()
            idle = self._clock() - self._last_work
            if self._in_use is not None and idle >= self._idle_unload():
                self._in_use.unload()
                self._in_use = None
            self._tidy()
            self._wake.wait(IDLE_RECHECK_S)
            self._wake.clear()
