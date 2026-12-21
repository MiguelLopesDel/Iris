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

import hashlib
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import core.search.text_index as text_index
from core.ai import memory_release, model_process
from core.search.annotation_languages import (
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
        pause: Callable[[], Any] = lambda: None, chunk: int = _CHUNK,
    ) -> None:
        if translator not in MODELS:
            raise ValueError(f"unknown translator: {translator}")
        self.translator = translator
        self.device = device
        self.max_new_tokens = max_new_tokens
        # Called between chunks: on a server, it waits while a person waits for a search.
        self._pause = pause
        # Sentences generated at once: a GPU with no one waiting on it takes many more.
        self._chunk = chunk
        self._model: Any = None
        self._tokenizer: Any = None
        self._lock = threading.Lock()
        # Seconds the last load took: what letting the model go costs later.
        self.load_seconds = 0.0

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _load(self) -> None:
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer

        started = time.monotonic()
        name = MODELS[self.translator]
        options = {"src_lang": "eng_Latn"} if self.translator == NLLB else {}
        self._tokenizer = AutoTokenizer.from_pretrained(name, **options)
        self._model = AutoModelForSeq2SeqLM.from_pretrained(name).to(self.device).eval()
        self.load_seconds = time.monotonic() - started
        logger.info("translator %s loaded", name)

    def unload(self) -> None:
        with self._lock:
            dropped = self._model is not None or self._tokenizer is not None
            self._model = None
            self._tokenizer = None
        if dropped:
            memory_release.release_freed_memory()

    def translate(self, texts: list[str], language: str) -> list[str]:
        """``texts`` from English into ``language``, in order; each sentence apart.

        Translated as one long string, a caption came back cut short or with
        its first part dropped; one sentence at a time it does not.
        """
        targets = TARGETS[self.translator]
        if language not in targets:
            raise ValueError(f"{self.translator} does not translate into {language}")
        pieces, unique = _sentences(texts)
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
            # A chunk is generated until its longest sentence is done, the others
            # padded meanwhile: sentences of like length go together. On real
            # annotations this halved the time, with the same translations.
            order = sorted(range(len(sentences)), key=lambda k: len(sentences[k]))
            out: list[str] = [""] * len(sentences)
            for start in range(0, len(order), self._chunk):
                if start:
                    self._pause()
                picked = order[start:start + self._chunk]
                chunk = [prefix + sentences[k] for k in picked]
                encoded = self._tokenizer(
                    chunk, return_tensors="pt", padding=True, truncation=True, max_length=256
                ).to(self.device)
                with torch.inference_mode():
                    generated = self._model.generate(**encoded, **options)
                for k, text in zip(picked, self._tokenizer.batch_decode(generated, skip_special_tokens=True),
                                   strict=True):
                    out[k] = text.strip()
            return out


def _sentences(texts: list[str]) -> tuple[list[list[str]], list[str]]:
    """Each text's sentences, and every sentence once."""
    pieces = [[part for part in _SENTENCE_END.split(text.strip()) if part] for text in texts]
    return pieces, list(dict.fromkeys(part for parts in pieces for part in parts))


class TranslatorProcess:
    """A :class:`Translator` run in a process of its own (core/ai/model_process), for the server.

    The model loads in that process at the first translation and ``unload``
    ends the process, so its memory and torch itself leave the server's process
    whole. The chunks are cut here, shortest sentences first as the translator
    does, so ``pause`` still runs in the server between them.
    """

    def __init__(
        self, translator: str = MARIAN, device: str = "cpu", *,
        pause: Callable[[], Any] = lambda: None, chunk: int = _CHUNK,
        start: Callable[[], Any] | None = None,
    ) -> None:
        if translator not in MODELS:
            raise ValueError(f"unknown translator: {translator}")
        self.translator = translator
        self._pause = pause
        self._chunk = chunk
        self._start = start or (
            lambda: model_process.Child(
                "core.search.annotation_translation:Translator", translator, device, chunk=chunk
            )
        )
        self._child: Any = None
        self._lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        with self._lock:
            return self._child is not None and getattr(self._child, "alive", True)

    def _model(self) -> Any:
        with self._lock:
            if self._child is None or not getattr(self._child, "alive", True):
                self._child = self._start()
            return self._child

    def unload(self) -> None:
        with self._lock:
            child, self._child = self._child, None
        close = getattr(child, "close", None)
        if close is not None:
            close()

    def translate(self, texts: list[str], language: str) -> list[str]:
        if language not in TARGETS[self.translator]:
            raise ValueError(f"{self.translator} does not translate into {language}")
        pieces, unique = _sentences(texts)
        order = sorted(unique, key=len)
        done: dict[str, str] = {}
        for start in range(0, len(order), self._chunk):
            if start:
                self._pause()
            chunk = order[start:start + self._chunk]
            done.update(zip(chunk, self._model().translate(chunk, language), strict=True))
        return [" ".join(done[part] for part in parts) for parts in pieces]


@dataclass(frozen=True)
class Pending:
    """A queued item: its annotation as read, and what of it is to be translated."""

    media_id: int
    descricao: str
    tags: str
    # annotation_text(descricao) and tags_text(tags): "" when there is nothing.
    sentence: str
    words: str

    @property
    def fingerprint(self) -> str:
        """Names the annotation translated: a result for another one is not stored."""
        return fingerprint(self.descricao, self.tags)


def fingerprint(descricao: str | None, tags: str | None) -> str:
    return hashlib.sha256(f"{descricao or ''}\0{tags or ''}".encode()).hexdigest()[:16]


def pending(conn: sqlite3.Connection, limit: int = BATCH) -> list[Pending]:
    """The first ``limit`` items of the translation queue."""
    rows = conn.execute(
        "SELECT q.media_id, m.descricao_ia, m.tags FROM translation_queue q"
        " LEFT JOIN media m ON m.id = q.media_id ORDER BY q.media_id LIMIT ?",
        (limit,),
    ).fetchall()
    return [
        Pending(int(media_id), descricao or "", tags or "", annotation_text(descricao), tags_text(tags))
        for media_id, descricao, tags in rows
    ]


def store(conn: sqlite3.Connection, language: str, done: Iterable[tuple[int, str, str, str]]) -> int:
    """Keep translations into ``language``: (media_id, fingerprint, sentence, tags) each.

    An item whose annotation is no longer the one translated (changed while
    the translation was made) stays queued: its trigger queued it again. An
    item with nothing to translate keeps no translation. Returns how many
    items left the queue.
    """
    written: list[int] = []
    left = 0
    with conn:
        for media_id, translated_from, sentence, words in done:
            current = conn.execute(
                "SELECT descricao_ia, tags FROM media WHERE id = ?", (media_id,)
            ).fetchone()
            if current is not None and fingerprint(current[0], current[1]) != translated_from:
                continue
            left += conn.execute("DELETE FROM translation_queue WHERE media_id = ?", (media_id,)).rowcount
            if current is None:
                continue
            written.append(media_id)
            if not sentence and not words:
                conn.execute("DELETE FROM media_translations WHERE media_id = ?", (media_id,))
                continue
            conn.execute(
                "INSERT INTO media_translations (media_id, language, descricao, tags) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(media_id) DO UPDATE SET language = excluded.language,"
                " descricao = excluded.descricao, tags = excluded.tags",
                (media_id, language, sentence, words),
            )
        # The word search finds the item by its translation from now on.
        if written and text_index.exists(conn):
            text_index.reindex(conn, written)
    return left


def translate_items(
    items: list[tuple[int, str, str, str]], translate: Callable[[list[str], str], list[str]], language: str
) -> list[tuple[int, str, str, str]]:
    """(media_id, fingerprint, sentence, tags) each, the sentence and tags translated, for :func:`store`.

    One call of ``translate`` for the lot; empty texts cost nothing. A
    processing computer translates what it claimed with this too.
    """
    texts = [text for _id, _print, sentence, words in items for text in (sentence, words) if text]
    out = iter(translate(texts, language) if texts else [])
    return [
        (media_id, translated_from, next(out) if sentence else "", next(out) if words else "")
        for media_id, translated_from, sentence, words in items
    ]


def translate_batch(
    conn: sqlite3.Connection, translate: Callable[[list[str], str], list[str]], language: str,
    limit: int = BATCH,
) -> int:
    """Translate up to ``limit`` queued items into ``language``; return how many were taken from the queue.

    An item with nothing to translate costs no model. An annotation changed
    while it was being translated stays queued (:func:`store`).
    """
    items = pending(conn, limit)
    if items:
        work = [(item.media_id, item.fingerprint, item.sentence, item.words) for item in items]
        store(conn, language, translate_items(work, translate, language))
    return len(items)


def change_language(conn: sqlite3.Connection) -> int:
    """Queue every annotated item again, for an account that chose another language."""
    with conn:
        return text_index.enqueue_all(conn)


class Handoff:
    """Libraries whose translation a processing computer took, as far as this server knows.

    A worker with a GPU translates a whole library in minutes where the server's
    CPU takes days. While one keeps asking for a library's translations (each
    claim, even an empty one, counts), the server leaves that queue to it; once
    it has not asked for ``hold_s``, the server takes the queue back.
    """

    def __init__(self, hold_s: float = 120.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.hold_s = hold_s
        self._clock = clock
        self._lock = threading.Lock()
        self._asked: dict[Any, float] = {}

    def asked(self, key: Any) -> None:
        with self._lock:
            self._asked[key] = self._clock()

    def held(self, key: Any) -> bool:
        with self._lock:
            when = self._asked.get(key)
        return when is not None and self._clock() - when < self.hold_s


class WorkerQueue:
    """The annotation queue as the routes hand it to processing computers (routers/ai_jobs).

    The server builds one around its :class:`Handoff` and keeps it on the app's
    state, so the routes get the queue injected instead of importing it.
    """

    def __init__(self, handoff: Handoff | None = None) -> None:
        self.handoff = handoff if handoff is not None else Handoff()

    def pending(self, conn: sqlite3.Connection, limit: int) -> list[Pending]:
        return pending(conn, limit)

    def store(self, conn: sqlite3.Connection, language: str, done: list[tuple[int, str, str, str]]) -> int:
        return store(conn, language, done)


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
        translator: Callable[[], Translator | TranslatorProcess],
        polite: Callable[[], Any] = lambda: None,
        calm: Callable[[threading.Event], Any] = lambda _stop: None,
        idle_unload: Callable[[], float] = lambda: 600.0,
        phrases: Callable[[], Callable[[sqlite3.Connection], int] | None] = lambda: None,
        tidy: Callable[[], Any] = lambda: None,
        handoff: Handoff | None = None,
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
        # Libraries a processing computer translates: their queue is left to it.
        self._handoff = handoff
        self._clock = clock
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_work = clock()
        self._in_use: Translator | TranslatorProcess | None = None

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
            if translator is not None and self._handoff is not None and self._handoff.held(library.key):
                translator = None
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

    def _translator_for(self, language: str) -> Translator | TranslatorProcess | None:
        if language in (OFF, SOURCE_LANGUAGE):
            return None
        translator = self._translator()
        return translator if translates_into(translator.translator, language) else None

    def _translate(self, library: Library, conn: sqlite3.Connection, translator: Translator | TranslatorProcess) -> int:
        done = 0
        try:
            while not self._stop.is_set():
                self._calm(self._stop)
                # A processing computer took this library meanwhile: the rest is its.
                if self._handoff is not None and self._handoff.held(library.key):
                    break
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
