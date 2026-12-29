"""Full-text index of the catalogue's words, for searches that need no model.

A search by words looks at the text written on the image (OCR), Iris's
annotations (captions), the tags and the file name. Scanning those columns
for every item grows with the library; an SQLite FTS5 index answers from the
words alone, in milliseconds, and takes no memory beyond SQLite's cache.

Each item's annotation translated into its account's language is indexed with
it, so a query in either language finds the item; core/annotation_translation
writes the translations and rewrites their rows (:func:`reindex`).

The other columns the model search's word score reads (objects, style, source
work, humour, context) are indexed too, for :func:`held`: the model search asks
it which of its candidates hold each word of the query, and in which columns,
and scores their words from that, without their text. Reading every
candidate's text from the catalogue was most of a search's time on a hard disk
(thousands of rows in random places); the index is small and read in order. A
search by words never looks at those columns.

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
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from typing import Any

logger = logging.getLogger("iris")

TABLE = "media_text"
# FTS5's own table of how many words each item has, which bm25 asks for per hit.
SIZES = f"{TABLE}_docsize"
# FTS5's own table of the index itself, a page of it per row.
PAGES = f"{TABLE}_data"
# The change number the index has caught up to (core/catalog_changes).
STATE = "media_text_state"
# Annotations translated into the account's language (core/annotation_translation),
# kept apart from ``media`` so that writing one does not mark the item as changed.
TRANSLATIONS = "media_translations"
# Items whose annotation is to be translated (again): filled by triggers (plain
# writes, no FTS5), so the translator reads a short list, not the library.
QUEUE = "translation_queue"
# Indexed columns, in order; the weights below follow it.
_OWN = ("arquivo", "texto_extraido", "descricao_ia", "tags")
_TRANSLATED = ("descricao_traduzida", "tags_traduzidas")
# Read by the model search's word score only (search_engine._LEXICAL_WEIGHTS).
_SCORED = ("objects", "style", "source_work", "humor", "context")
COLUMNS = _OWN + _TRANSLATED + _SCORED
# What a search by words looks at: every column but the scored ones, or only
# what is written (the text on the image and the name).
ALL = "all"
WRITTEN = "written"
_FIELDS = {ALL: _OWN + _TRANSLATED, WRITTEN: ("arquivo", "texto_extraido")}
# bm25 weight of each column: a tag is a chosen word, a name says little.
_WEIGHTS = (0.5, 1.0, 1.0, 1.5, 1.0, 1.5) + (0.0,) * len(_SCORED)
# Up to this many letters a query word matches whole words only.
_WHOLE_WORD_LENGTH = 3
_TOKEN = re.compile(r"\w+")
# A word as people write it, with the signs that join its parts.
_INNER_SIGN = re.compile(r"[-_.'’/&@+]+")
_WRITTEN_WORD = re.compile(r"[\w\-.'’/&@+]+")
# Folded words separated by single spaces: a phrase the index can look up.
_PHRASE = re.compile(r"\w+(?: \w+)*")
# Ids per statement in :func:`held`, under SQLite's limit on bound values.
_IDS = 30_000
# Shorter words say nothing to a word search.
MIN_WORD_LENGTH = 3
# Past this many changes since the index last caught up, it is rebuilt: one
# pass over the catalogue costs less than looking the items up one by one.
_MAX_FOLLOWED = 50_000
_CHUNK = 500
# Triggers of an earlier version. An FTS5 write inside a trigger breaks the
# other triggers of the same statement once another connection changed the
# schema (SQLite before 3.50: "no such table: media" on a delete).
_OLD_TRIGGERS = ("media_text_insert", "media_text_delete", "media_text_update")
_QUEUE_TRIGGERS = {
    f"{QUEUE}_insert": (
        "AFTER INSERT ON media",
        f"INSERT OR IGNORE INTO {QUEUE} (media_id) VALUES (new.id);",
    ),
    # A new or changed annotation is translated (again).
    f"{QUEUE}_annotation": (
        "AFTER UPDATE OF descricao_ia, tags ON media"
        " WHEN old.descricao_ia IS NOT new.descricao_ia OR old.tags IS NOT new.tags",
        f"INSERT OR IGNORE INTO {QUEUE} (media_id) VALUES (new.id);",
    ),
    f"{QUEUE}_delete": (
        "AFTER DELETE ON media",
        f"DELETE FROM {TRANSLATIONS} WHERE media_id = old.id; DELETE FROM {QUEUE} WHERE media_id = old.id;",
    ),
}


def exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (STATE,)
    ).fetchone() is not None


def has_sizes(conn: sqlite3.Connection) -> bool:
    return _has_table(conn, SIZES)


def _create(conn: sqlite3.Connection) -> None:
    # Contentless: the text stays in media only, and rows go by id. Before
    # SQLite 3.43 a contentless table could not delete by id: it keeps a copy.
    contentless = sqlite3.sqlite_version_info >= (3, 43, 0)
    content = " content='', contentless_delete=1," if contentless else ""
    conn.execute(
        f"CREATE VIRTUAL TABLE {TABLE} USING fts5({', '.join(COLUMNS)},{content}"
        " tokenize='unicode61 remove_diacritics 2')"
    )


def _insert(conn: sqlite3.Connection, ids: list[int] | None) -> None:
    present = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
    # A catalogue from before a scored column existed has nothing in it to match.
    scored = ", ".join(f"m.{c}" if c in present else "''" for c in _SCORED)
    select = (
        f"INSERT INTO {TABLE} (rowid, {', '.join(COLUMNS)})"
        f" SELECT m.id, {', '.join('m.' + c for c in _OWN)}, t.descricao, t.tags, {scored}"
        f" FROM media m LEFT JOIN {TRANSLATIONS} t ON t.media_id = m.id"
    )
    if ids is None:
        conn.execute(select)
        return
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start:start + _CHUNK]
        conn.execute(f"{select} WHERE m.id IN ({', '.join('?' * len(chunk))})", chunk)  # noqa: S608


def _delete(conn: sqlite3.Connection, ids: list[int]) -> None:
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start:start + _CHUNK]
        conn.execute(f"DELETE FROM {TABLE} WHERE rowid IN ({', '.join('?' * len(chunk))})", chunk)  # noqa: S608


def reindex(conn: sqlite3.Connection, ids: list[int]) -> None:
    """Rewrite the rows of ``ids`` from the catalogue and their translations, in the caller's transaction."""
    _delete(conn, ids)
    _insert(conn, ids)


def pieces(conn: sqlite3.Connection) -> int:
    """How many segments the index is in; each one is read apart for every query word."""
    if not _has_table(conn, f"{TABLE}_idx"):
        return 0
    return int(conn.execute(f"SELECT COUNT(DISTINCT segid) FROM {TABLE}_idx").fetchone()[0])  # noqa: S608


def optimize(conn: sqlite3.Connection) -> bool:
    """Merge the index into one segment, in the caller's transaction; False when there is none.

    Followed a few items at a time, the index ends up in many segments
    written at different moments, so on a hard disk a word's list of items
    is read from all over the file. One segment, written in one go, keeps each
    list together (and a VACUUM afterwards keeps it in file order). It rewrites
    the whole index: a maintenance step, not something for a request.
    """
    if not _has_table(conn, TABLE):
        return False
    conn.execute(f"INSERT INTO {TABLE} ({TABLE}) VALUES ('optimize')")  # noqa: S608
    return True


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

    Needs ``media`` with the indexed columns. The index then follows the
    catalogue by its change numbers (:func:`follow`), not by triggers.
    """
    names = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
    if not set(_OWN) <= names:
        return
    for name in _OLD_TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {TRANSLATIONS} (media_id INTEGER PRIMARY KEY,"
        " language TEXT NOT NULL, descricao TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '')"
    )
    queue_created = not _has_table(conn, QUEUE)
    conn.execute(f"CREATE TABLE IF NOT EXISTS {QUEUE} (media_id INTEGER PRIMARY KEY)")
    for name, (event, body) in _QUEUE_TRIGGERS.items():
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {event} BEGIN {body} END")
    if queue_created:
        enqueue_all(conn)
    if exists(conn) and _columns(conn) == COLUMNS:
        return
    conn.execute(f"DROP TABLE IF EXISTS {STATE}")
    conn.execute(f"CREATE TABLE {STATE} (seq INTEGER)")
    seq = conn.execute("SELECT value FROM catalog_state WHERE key = 'seq'").fetchone() if _has_table(
        conn, "catalog_state") else None
    _rebuild(conn, int(seq[0]) if seq else None)


def _columns(conn: sqlite3.Connection) -> tuple[str, ...]:
    return tuple(row[1] for row in conn.execute(f"PRAGMA table_info({TABLE})"))


def enqueue_all(conn: sqlite3.Connection) -> int:
    """Put every item with an annotation in the translation queue (a new language)."""
    cursor = conn.execute(
        f"INSERT OR IGNORE INTO {QUEUE} (media_id) SELECT id FROM media"
        " WHERE COALESCE(descricao_ia, '') <> '' OR COALESCE(tags, '') <> ''"
    )
    return cursor.rowcount


def pending(conn: sqlite3.Connection) -> int:
    """Items waiting for a translation (0 when the catalogue has no queue yet)."""
    if not _has_table(conn, QUEUE):
        return 0
    return int(conn.execute(f"SELECT COUNT(*) FROM {QUEUE}").fetchone()[0])


def translated(conn: sqlite3.Connection, language: str) -> int:
    if not _has_table(conn, TRANSLATIONS):
        return 0
    return int(conn.execute(
        f"SELECT COUNT(*) FROM {TRANSLATIONS} WHERE language = ?", (language,)
    ).fetchone()[0])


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


def query_words(text: str, fold: Callable[[str], str], stop_words: Iterable[str] = ()) -> list[str]:
    """The searchable words of a query, each folded by ``fold``: no stop words, none too short.

    A word written with signs inside ("IMG_0014", "t-shirt") is several to the
    index, which breaks at each sign; it comes back as those, separated by a
    space, and is looked up as a phrase.
    """
    stop = set(stop_words)
    words = (
        " ".join(filter(None, (fold(piece) for piece in _INNER_SIGN.split(word))))
        for word in _WRITTEN_WORD.findall(unicodedata.normalize("NFC", text))
    )
    return list(dict.fromkeys(w for w in words if len(w) >= MIN_WORD_LENGTH and w not in stop))


def _term(word: str) -> str:
    quoted = '"' + word.replace('"', '""') + '"'
    return quoted if len(word) <= _WHOLE_WORD_LENGTH else quoted + "*"


def match_expression(words: list[str], fields: str = ALL, excluded: list[str] | None = None) -> str:
    """An FTS5 MATCH for ``words``: any of them, short ones whole, longer ones as prefixes."""
    term = _term
    expression = " OR ".join(term(word) for word in words)
    columns = _FIELDS[fields]
    if columns != COLUMNS:
        expression = "{" + " ".join(columns) + "} : (" + expression + ")"
    else:
        expression = "(" + expression + ")"
    for word in excluded or ():
        expression += " NOT " + term(word)
    return expression


def searchable(phrase: str) -> bool:
    """Whether ``phrase`` (folded) is words the index tokenizes as they are, so :func:`held` can look it up."""
    return bool(_PHRASE.fullmatch(phrase))


def held(
    conn: sqlite3.Connection, ids: Sequence[int], phrase: str, columns: Sequence[str]
) -> dict[int, int]:
    """The items among ``ids`` that hold ``phrase``, each with a bit per column of ``columns`` holding it.

    ``phrase`` is one folded word or several (:func:`searchable`), taken as
    :func:`match_expression` takes a word: whole when short, else its last word
    also as the start of a word. The work follows how many items hold the
    phrase, read from the index in order; ``ids`` only filter the answer (as a
    constraint, they made SQLite look the phrase up once per id).
    """
    unknown = set(columns) - set(COLUMNS)
    if unknown:
        raise ValueError(f"not indexed: {sorted(unknown)}")
    if not ids:
        return {}
    # bm25 weighted on one column is not 0 exactly when that column holds the phrase.
    picks = ", ".join(
        f"bm25({TABLE}, {', '.join('1' if name == column else '0' for name in COLUMNS)})" for column in columns
    )
    expression = "{" + " ".join(columns) + "} : " + _term(phrase)
    found: dict[int, int] = {}
    for start in range(0, len(ids), _IDS):
        chunk = list(ids[start:start + _IDS])
        rows = conn.execute(
            f"SELECT rowid, {picks} FROM {TABLE} WHERE {TABLE} MATCH ?"  # noqa: S608
            f" AND +rowid IN ({', '.join('?' * len(chunk))})",
            (expression, *chunk),
        )
        for row in rows:
            mask = 0
            for bit, value in enumerate(row[1:]):
                if value:
                    mask |= 1 << bit
            found[int(row[0])] = mask
    return found


def holders(conn: sqlite3.Connection, ids: Sequence[int], word: str) -> set[int]:
    """The items among ``ids`` that hold ``word`` in any column, as :func:`search` takes a word.

    Like :func:`held`, without telling the columns apart: the index's list of
    the word is read once, in order, and ``ids`` only filter the answer.
    """
    found: set[int] = set()
    for start in range(0, len(ids), _IDS):
        chunk = list(ids[start:start + _IDS])
        rows = conn.execute(
            f"SELECT rowid FROM {TABLE} WHERE {TABLE} MATCH ?"  # noqa: S608
            f" AND +rowid IN ({', '.join('?' * len(chunk))})",
            (_term(word), *chunk),
        )
        found.update(int(row[0]) for row in rows)
    return found


def tagged(conn: sqlite3.Connection, tag: str) -> set[int]:
    """The items whose tags hold ``tag``: its words whole, together and in order.

    Answered by the index's own list of each word, read in order; the tags
    themselves would be a random read per item. The index does not keep where
    one tag ends, so "face" also finds an item tagged "human face".
    """
    if not _TOKEN.search(tag):
        return set()
    phrase = tag.replace('"', '""')
    rows = conn.execute(f"SELECT rowid FROM {TABLE} WHERE {TABLE} MATCH ?", (f'{{tags}} : "{phrase}"',))  # noqa: S608
    return {int(row[0]) for row in rows}


_FTS_IN_LIMIT = 900


def search(
    conn: sqlite3.Connection,
    words: list[str],
    fields: str = ALL,
    excluded: list[str] | None = None,
    allowed_ids: Collection[int] | None = None,
) -> Iterator[tuple[int, float]]:
    """Matching item ids, best first, with their bm25 relevance (higher is better).

    A generator: the caller stops reading once it has enough items that pass
    its filters, so a common word does not build a list of the whole library.
    When a small ``allowed_ids`` subset is provided, SQLite restricts the FTS5
    query directly via ``rowid IN (...)`` so common terms do not scan outside
    the selected album or filter.
    """
    if not words:
        return
    if allowed_ids is not None and not allowed_ids:
        return
    weights = ", ".join(str(w) for w in _WEIGHTS)
    expr = match_expression(words, fields, excluded)
    if allowed_ids is not None and len(allowed_ids) <= _FTS_IN_LIMIT:
        ids = [int(x) for x in allowed_ids]
        placeholders = ",".join("?" * len(ids))
        cursor = conn.execute(
            f"SELECT rowid, bm25({TABLE}, {weights}) AS relevance FROM {TABLE}"  # noqa: S608
            f" WHERE {TABLE} MATCH ? AND rowid IN ({placeholders}) ORDER BY relevance",
            [expr, *ids],
        )
    else:
        cursor = conn.execute(
            # Sorted by the value it returns: spelled twice, bm25 was worked out twice per hit.
            f"SELECT rowid, bm25({TABLE}, {weights}) AS relevance FROM {TABLE}"  # noqa: S608
            f" WHERE {TABLE} MATCH ? ORDER BY relevance",
            (expr,),
        )
    for row in cursor:
        yield int(row[0]), -float(row[1])
