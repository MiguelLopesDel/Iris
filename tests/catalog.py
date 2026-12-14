"""Test helpers that write catalogue rows whose vectors live in ``media_vectors``.

Tests describe an item as one row, the way the catalogue used to store it:
``insert_media(conn, "INSERT INTO media (arquivo, embedding) VALUES (?, ?)", params)``.
The helper sends the vector columns to their table and the rest to ``media``.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable, Sequence

from core.catalog import media_vectors

_INSERT = re.compile(
    r"^\s*INSERT\s+(?:OR\s+\w+\s+)?INTO\s+media\s*\((?P<columns>[^)]*)\)\s*VALUES\s*\((?P<values>.*)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _split_values(text: str) -> list[str]:
    """Top-level comma-separated SQL values; quotes and parentheses respected."""
    parts, current, depth, quote = [], [], 0, ""
    for char in text:
        if quote:
            current.append(char)
            if char == quote:
                quote = ""
            continue
        if char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    parts.append("".join(current).strip())
    return parts


def _literal(text: str) -> object:
    if text.upper() == "NULL":
        return None
    if text[:1] in "'\"":
        return text[1:-1]
    raise ValueError(f"unsupported vector value in test SQL: {text}")


def insert_media(conn: sqlite3.Connection, sql: str, params: Sequence[object] = ()) -> int:
    """Run one ``INSERT INTO media`` that may name vector columns; returns the id."""
    match = _INSERT.match(sql)
    if not match:
        raise ValueError(f"not an INSERT INTO media: {sql}")
    columns = [name.strip() for name in match["columns"].split(",")]
    values = _split_values(match["values"])
    if len(columns) != len(values):
        raise ValueError(f"columns and values differ in count: {sql}")
    params = list(params)
    row_columns: list[str] = []
    row_values: list[str] = []
    row_params: list[object] = []
    vectors: dict[str, object] = {}
    for column, value in zip(columns, values, strict=True):
        bound = value == "?"
        argument = params.pop(0) if bound else None
        if column in media_vectors.VECTOR_COLUMNS:
            vectors[column] = argument if bound else _literal(value)
            continue
        row_columns.append(column)
        row_values.append(value)
        if bound:
            row_params.append(argument)
    verb = sql.strip().split("(", 1)[0].rsplit("media", 1)[0]
    cursor = conn.execute(
        f"{verb}media ({', '.join(row_columns)}) VALUES ({', '.join(row_values)})", row_params
    )
    media_id = int(cursor.lastrowid)
    if any(value is not None for value in vectors.values()):
        media_vectors.store(conn, media_id, vectors)
    return media_id


def insert_media_many(
    conn: sqlite3.Connection, sql: str, rows: Iterable[Sequence[object]]
) -> list[int]:
    """``insert_media`` once per row, as ``executemany`` would."""
    return [insert_media(conn, sql, row) for row in rows]


def set_vectors(conn: sqlite3.Connection, media_id: int, **vectors: object) -> None:
    """Write (or with None, clear) some vectors of an item already in ``media``."""
    media_vectors.store(conn, media_id, vectors)


def vectors_table(conn: sqlite3.Connection) -> None:
    """The vectors table, for tests that build a bare ``media`` by hand."""
    media_vectors.create_table(conn)


def set_vectors_where(
    conn: sqlite3.Connection, where: str, params: Sequence[object] = (), **vectors: object
) -> None:
    """``set_vectors`` for every item of ``media`` matching ``where``."""
    ids = [row[0] for row in conn.execute(f"SELECT id FROM media WHERE {where}", params)]  # noqa: S608
    media_vectors.store_many(conn, [(media_id, vectors) for media_id in ids])
