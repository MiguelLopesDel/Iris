"""Search filters: period, place, origin, person and subject (Android "Busca" → "Filtros").

Each filter narrows the library to a set of media ids; search, filename
search and the gallery listing then keep only those. The period uses the date
the gallery shows and sorts by (``file_mtime``, which is the capture time, see
core/indexing/media_dates.py), so a filtered search agrees with the gallery's months.
Days are the server's local days, as the gallery's month headers are.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import sqlite3
import threading
from collections import Counter
from dataclasses import dataclass
from typing import Any

import numpy as np

from core.catalog import catalog_changes
from core.features import smart_albums
from core.search import text_index
from core.search.search_types import LOCATION_LABEL_SQL

# Origins a search can be narrowed to (the smart albums made from folders).
SOURCES = ("camera", "screenshots", "whatsapp", "downloads")
_MAX_LOCATIONS = 50
_FACETS_LOCK = threading.Lock()
_FACETS_CACHE: dict[str, tuple[tuple[int | None, int | None], dict[str, Any]]] = {}


@dataclass(frozen=True)
class SearchFilters:
    date_from: dt.date | None = None
    date_to: dt.date | None = None
    location: str = ""
    source: str = ""
    person_id: int | None = None
    # One of the tags Iris gave the item ("Assuntos" in its details).
    subject: str = ""

    @property
    def empty(self) -> bool:
        return (
            self.date_from is None and self.date_to is None and not self.location
            and not self.source and self.person_id is None and not self.subject
        )


def parse_filters(
    date_from: str = "", date_to: str = "", location: str = "", source: str = "", person_id: int = 0,
    subject: str = "",
) -> SearchFilters:
    """The query parameters as filters; ValueError for a malformed date or an unknown origin."""
    source = source.strip()
    if source and source not in SOURCES:
        raise ValueError(f"origem desconhecida: {source}")
    return SearchFilters(
        date_from=dt.date.fromisoformat(date_from) if date_from.strip() else None,
        date_to=dt.date.fromisoformat(date_to) if date_to.strip() else None,
        location=location.strip(),
        source=source,
        person_id=person_id or None,
        subject=subject.strip(),
    )


def _dates(records) -> tuple[list[int], list[float]]:
    """(db ids, shown dates as epoch seconds) of the catalogue."""
    columns = getattr(records, "columns", None)
    if columns is not None:
        return [int(x) for x in columns.db_id], [float(x) for x in columns.file_mtime]
    ids, mtimes = [], []
    for record in records:
        ids.append(int(record.db_id or 0))
        mtimes.append(float(record.file_mtime or 0.0))
    return ids, mtimes


def _local_epoch(day: dt.date) -> float:
    return dt.datetime.combine(day, dt.time.min).timestamp()


def _period(first: dt.date | None, last: dt.date | None) -> tuple[float, float]:
    """[start, end) of the days ``first`` to ``last``; a day no clock can tell is no limit."""
    start, end = float("-inf"), float("inf")
    if first is not None:
        with contextlib.suppress(ValueError, OverflowError, OSError):
            start = _local_epoch(first)
    if last is not None:
        with contextlib.suppress(ValueError, OverflowError, OSError):
            end = _local_epoch(last + dt.timedelta(days=1))
    return start, end


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _location_ids(conn: sqlite3.Connection, label: str) -> set[int]:
    return {
        int(row[0])
        for row in conn.execute(f"SELECT id FROM media WHERE {LOCATION_LABEL_SQL} = ?", (label,))  # noqa: S608
    }


def _date_ids(conn: sqlite3.Connection, start: float, end: float) -> set[int]:
    """Items dated in [start, end), through the file_mtime index."""
    clauses, params = ["file_mtime IS NOT NULL", "file_mtime != 0"], []
    if start != float("-inf"):
        clauses.append("file_mtime >= ?")
        params.append(start)
    if end != float("inf"):
        clauses.append("file_mtime < ?")
        params.append(end)
    return {
        int(row[0])
        for row in conn.execute(f"SELECT id FROM media WHERE {' AND '.join(clauses)}", params)  # noqa: S608
    }


def _person_ids(conn: sqlite3.Connection, person_id: int) -> set[int]:
    if not _has_table(conn, "faces"):
        return set()
    return {int(row[0]) for row in conn.execute("SELECT DISTINCT meme_id FROM faces WHERE person_id = ?", (person_id,))}


def _subject_ids(conn: sqlite3.Connection, subject: str) -> set[int]:
    """Items tagged ``subject``, from the word index brought up to date as a word search does."""
    if not text_index.exists(conn):
        with conn:
            text_index.ensure(conn)
        if not text_index.exists(conn):
            return set()
    text_index.follow(conn, catalog_changes.current, catalog_changes.since)
    return text_index.tagged(conn, subject)


def allowed_ids(conn: sqlite3.Connection, records, filters: SearchFilters) -> frozenset[int] | None:
    """Media ids that pass every filter; None when there is no filter at all."""
    if filters.empty:
        return None
    allowed: set[int] | None = None

    def narrow(ids: set[int]) -> None:
        nonlocal allowed
        allowed = ids if allowed is None else allowed & ids

    if filters.date_from is not None or filters.date_to is not None:
        narrow(_date_ids(conn, *_period(filters.date_from, filters.date_to)))
    if filters.location:
        narrow(_location_ids(conn, filters.location))
    if filters.source:
        narrow(smart_albums.source_album_ids(conn)[filters.source])
    if filters.person_id is not None:
        narrow(_person_ids(conn, filters.person_id))
    if filters.subject:
        narrow(_subject_ids(conn, filters.subject))
    return frozenset(allowed or ())


def _database_file(conn: sqlite3.Connection) -> str:
    return next((str(row[2]) for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")


def _clone_facets(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "years": [dict(item) for item in data["years"]],
        "locations": [dict(item) for item in data["locations"]],
        "sources": [dict(item) for item in data["sources"]],
    }


def invalidate_facets_cache() -> None:
    """Clear cached facet payloads (used when tests swap catalogues in place)."""
    with _FACETS_LOCK:
        _FACETS_CACHE.clear()


def facets(conn: sqlite3.Connection, records, days: np.ndarray | None = None) -> dict[str, Any]:
    """What the filter panel offers, each with how many items it holds.

    ``days`` is each position's local day as YYYYMMDD (0: none), as the
    gallery follows it; without it the years are worked out from the dates.
    Cached per database file against catalogue and origin change counters so
    re-opening the Filters panel does not re-scan locations on every click.
    """
    database = _database_file(conn)
    # The state these records are of, not the database's: a photo catalogued a
    # moment ago is in the database before the records follow it, and the counts
    # without it would be kept as the ones of the newer state.
    loaded = getattr(records, "version", None)
    version = (
        (loaded if loaded is not None else catalog_changes.current(conn), smart_albums.origins_version(conn))
        if database
        else (None, None)
    )
    can_cache = bool(database) and version[0] is not None and version[1] is not None
    if can_cache:
        with _FACETS_LOCK:
            cached = _FACETS_CACHE.get(database)
        if cached is not None and cached[0] == version:
            return _clone_facets(cached[1])

    if days is not None:
        values, counts = np.unique(days[days > 0] // 10000, return_counts=True)
        years = Counter(dict(zip(values.tolist(), counts.tolist(), strict=True)))
    else:
        _ids, mtimes = _dates(records)
        years = Counter(dt.datetime.fromtimestamp(when).year for when in mtimes if when and when == when)
    locations = Counter({
        str(label): int(count)
        for label, count in conn.execute(
            f"SELECT {LOCATION_LABEL_SQL} AS label, COUNT(*) FROM media"  # noqa: S608
            f" WHERE {LOCATION_LABEL_SQL} > '' GROUP BY label"
        )
    })
    sources = smart_albums.source_album_ids(conn)
    result = {
        "years": [{"year": year, "count": count} for year, count in sorted(years.items(), reverse=True)],
        "locations": [
            {"label": label, "count": count} for label, count in locations.most_common(_MAX_LOCATIONS)
        ],
        "sources": [{"key": key, "count": len(sources[key])} for key in SOURCES if sources[key]],
    }
    if can_cache:
        with _FACETS_LOCK:
            _FACETS_CACHE[database] = (version, result)
    return _clone_facets(result)
