"""Full-text index of the catalogue's words, for searches that need no model.

A search by words looks at the text written on the image (OCR), Iris's
annotations (captions), the tags and the file name. Scanning those columns
for every item grows with the library; an SQLite FTS5 index answers from the
words alone, in milliseconds, and takes no memory beyond SQLite's cache.

The index reads its text from ``memes`` (external content) and follows it by
triggers, so an import, a worker's result or a rename updates only the rows
it touched. It is built once, the first time a catalogue opens without it.
Accents are folded by the tokenizer; a query word of up to three letters
matches whole words only and a longer one also the start of a word, as the
lexical score of the model search does (search_engine._has_term).

A utility: it imports nothing of Iris. Callers pass the query's words already
folded and without stop words (search_types.normalize_text and STOP_WORDS).
"""
from __future__ import annotations

import logging
import re
import sqlite3
import time
from collections.abc import Iterable, Iterator

logger = logging.getLogger("iris")

TABLE = "media_text"
# Indexed columns, in order; the weights below follow it.
COLUMNS = ("arquivo", "texto_extraido", "descricao_ia", "tags")
# Every column, or only what is written: the text on the image and the name.
ALL = "all"
WRITTEN = "written"
_FIELDS = {ALL: COLUMNS, WRITTEN: ("arquivo", "texto_extraido")}
# bm25 weight of each column: a tag is a chosen word, a name says little.
_WEIGHTS = (0.5, 1.0, 1.0, 1.5)
# Up to this many letters a query word matches whole words only.
_WHOLE_WORD_LENGTH = 3
_TOKEN = re.compile(r"\w+")
# Shorter words say nothing to a word search.
MIN_WORD_LENGTH = 3

_TRIGGERS = {
    f"{TABLE}_insert": (
        "AFTER INSERT ON memes",
        f"INSERT INTO {TABLE} (rowid, {', '.join(COLUMNS)})"
        f" VALUES (new.id, {', '.join('new.' + c for c in COLUMNS)});",
    ),
    f"{TABLE}_delete": (
        "AFTER DELETE ON memes",
        f"INSERT INTO {TABLE} ({TABLE}, rowid, {', '.join(COLUMNS)})"
        f" VALUES ('delete', old.id, {', '.join('old.' + c for c in COLUMNS)});",
    ),
    f"{TABLE}_update": (
        f"AFTER UPDATE OF {', '.join(COLUMNS)} ON memes",
        f"INSERT INTO {TABLE} ({TABLE}, rowid, {', '.join(COLUMNS)})"
        f" VALUES ('delete', old.id, {', '.join('old.' + c for c in COLUMNS)});"
        f" INSERT INTO {TABLE} (rowid, {', '.join(COLUMNS)})"
        f" VALUES (new.id, {', '.join('new.' + c for c in COLUMNS)});",
    ),
}


def exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (TABLE,)
    ).fetchone() is not None


def ensure(conn: sqlite3.Connection) -> None:
    """Create the index and its triggers, and fill it the first time. Idempotent.

    Needs ``memes`` with the indexed columns. The triggers are recreated when
    missing (a rebuilt ``memes`` loses its own); the rows, kept by id, stay valid.
    """
    names = {row[1] for row in conn.execute("PRAGMA table_info(memes)")}
    if not set(COLUMNS) <= names:
        return
    created = not exists(conn)
    if created:
        conn.execute(
            f"CREATE VIRTUAL TABLE {TABLE} USING fts5({', '.join(COLUMNS)},"
            " content='memes', content_rowid='id',"
            " tokenize='unicode61 remove_diacritics 2')"
        )
    for name, (event, body) in _TRIGGERS.items():
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {event} BEGIN {body} END")
    if created:
        started = time.perf_counter()
        conn.execute(f"INSERT INTO {TABLE} ({TABLE}) VALUES ('rebuild')")
        logger.info("text index built in %.1f s", time.perf_counter() - started)


def query_words(folded: str, stop_words: Iterable[str] = ()) -> list[str]:
    """The searchable words of an already folded query: no stop words, none too short."""
    stop = set(stop_words)
    words = _TOKEN.findall(folded)
    return list(dict.fromkeys(w for w in words if len(w) >= MIN_WORD_LENGTH and w not in stop))


def match_expression(words: list[str], fields: str = ALL, excluded: list[str] | None = None) -> str:
    """An FTS5 MATCH for ``words``: any of them, short ones whole, longer ones as prefixes."""
    def term(word: str) -> str:
        quoted = '"' + word.replace('"', '""') + '"'
        return quoted if len(word) <= _WHOLE_WORD_LENGTH else quoted + "*"

    expression = " OR ".join(term(word) for word in words)
    columns = _FIELDS[fields]
    if columns != COLUMNS:
        expression = "{" + " ".join(columns) + "} : (" + expression + ")"
    else:
        expression = "(" + expression + ")"
    for word in excluded or ():
        expression += " NOT " + term(word)
    return expression


def search(
    conn: sqlite3.Connection, words: list[str], fields: str = ALL, excluded: list[str] | None = None
) -> Iterator[tuple[int, float]]:
    """Matching item ids, best first, with their bm25 relevance (higher is better).

    A generator: the caller stops reading once it has enough items that pass
    its filters, so a common word does not build a list of the whole library.
    """
    if not words:
        return
    weights = ", ".join(str(w) for w in _WEIGHTS)
    cursor = conn.execute(
        f"SELECT rowid, -bm25({TABLE}, {weights}) FROM {TABLE}"  # noqa: S608
        f" WHERE {TABLE} MATCH ? ORDER BY bm25({TABLE}, {weights})",
        (match_expression(words, fields, excluded),),
    )
    for row in cursor:
        yield int(row[0]), float(row[1])
