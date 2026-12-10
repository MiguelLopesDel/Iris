"""Full-text index of the catalogue's words, for searches that need no model.

A search by words looks at the text written on the image (OCR), Iris's
annotations (captions), the tags and the file name. Scanning those columns
for every item grows with the library; an SQLite FTS5 index answers from the
words alone, in milliseconds, and takes no memory beyond SQLite's cache.

The index keeps no text of its own (contentless) and follows the catalogue by
its change numbers (core/catalog_changes), as the search engine does: an
import, a worker's result or a rename rewrites only the rows it touched, at
the next search. It is built once, the first time a catalogue opens without it.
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
from collections.abc import Callable, Iterable, Iterator
from typing import Any

logger = logging.getLogger("iris")

TABLE = "media_text"
# The change number the index has caught up to (core/catalog_changes).
STATE = "media_text_state"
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
# Past this many changes since the index last caught up, it is rebuilt: one
# pass over the catalogue costs less than looking the items up one by one.
_MAX_FOLLOWED = 50_000
_CHUNK = 500
# Triggers of an earlier version. An FTS5 write inside a trigger breaks the
# other triggers of the same statement once another connection changed the
# schema (SQLite before 3.50: "no such table: memes" on a delete).
_OLD_TRIGGERS = ("media_text_insert", "media_text_delete", "media_text_update")


def exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (STATE,)
    ).fetchone() is not None


def _create(conn: sqlite3.Connection) -> None:
    # Contentless: the text stays in memes only, and rows go by id. Before
    # SQLite 3.43 a contentless table could not delete by id: it keeps a copy.
    contentless = sqlite3.sqlite_version_info >= (3, 43, 0)
    content = " content='', contentless_delete=1," if contentless else ""
    conn.execute(
        f"CREATE VIRTUAL TABLE {TABLE} USING fts5({', '.join(COLUMNS)},{content}"
        " tokenize='unicode61 remove_diacritics 2')"
    )


def _insert(conn: sqlite3.Connection, ids: list[int] | None) -> None:
    columns = ", ".join(COLUMNS)
    select = f"INSERT INTO {TABLE} (rowid, {columns}) SELECT id, {columns} FROM memes"
    if ids is None:
        conn.execute(select)
        return
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start:start + _CHUNK]
        conn.execute(f"{select} WHERE id IN ({', '.join('?' * len(chunk))})", chunk)  # noqa: S608


def _delete(conn: sqlite3.Connection, ids: list[int]) -> None:
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start:start + _CHUNK]
        conn.execute(f"DELETE FROM {TABLE} WHERE rowid IN ({', '.join('?' * len(chunk))})", chunk)  # noqa: S608


def _rebuild(conn: sqlite3.Connection, seq: int | None) -> None:
    started = time.perf_counter()
    conn.execute(f"DROP TABLE IF EXISTS {TABLE}")
    _create(conn)
    _insert(conn, None)
    conn.execute(f"DELETE FROM {STATE}")
    conn.execute(f"INSERT INTO {STATE} (seq) VALUES (?)", (seq,))
    logger.info("text index built in %.1f s", time.perf_counter() - started)


def ensure(conn: sqlite3.Connection) -> None:
    """Create the index and fill it, once; drop an earlier version's triggers. Idempotent.

    Needs ``memes`` with the indexed columns. The index then follows the
    catalogue by its change numbers (:func:`follow`), not by triggers.
    """
    names = {row[1] for row in conn.execute("PRAGMA table_info(memes)")}
    if not set(COLUMNS) <= names:
        return
    for name in _OLD_TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    if exists(conn):
        return
    conn.execute(f"CREATE TABLE {STATE} (seq INTEGER)")
    seq = conn.execute("SELECT value FROM catalog_state WHERE key = 'seq'").fetchone() if _has_table(
        conn, "catalog_state") else None
    _rebuild(conn, int(seq[0]) if seq else None)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def follow(
    conn: sqlite3.Connection,
    current: Callable[[sqlite3.Connection], int | None],
    since: Callable[..., Any],
) -> int:
    """Bring the index up to the catalogue's changes; return how many items it rewrote.

    ``current`` and ``since`` are core/catalog_changes's: the catalogue's
    change number, and the items changed and removed after a given one. Only
    those items are read; a catalogue too far ahead (or one whose counter went
    back, a restored backup) is indexed again in full. Opens its own write
    transaction; a no-op costs two small reads.
    """
    seen_row = conn.execute(f"SELECT seq FROM {STATE}").fetchone()
    seen = seen_row[0] if seen_row else None
    if seen is not None and seen == current(conn):
        return 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        seen_row = conn.execute(f"SELECT seq FROM {STATE}").fetchone()
        seen = seen_row[0] if seen_row else None
        now = current(conn)
        if seen is not None and seen == now:
            conn.execute("COMMIT")
            return 0
        changes = since(conn, seen, limit=_MAX_FOLLOWED) if seen is not None else None
        if changes is None:
            _rebuild(conn, now)
            done = -1
        else:
            _delete(conn, changes.changed + changes.removed)
            _insert(conn, changes.changed)
            conn.execute(f"UPDATE {STATE} SET seq = ?", (changes.seq,))
            done = len(changes)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return done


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
