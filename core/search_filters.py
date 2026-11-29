"""Search filters: period, place, origin and person (Android "Busca" → "Filtros").

Each filter narrows the library to a set of media ids; search, filename
search and the gallery listing then keep only those. The period uses the date
the gallery shows and sorts by (``file_mtime``, which is the capture time, see
core/media_dates.py), so a filtered search agrees with the gallery's months.
Days are the server's local days, as the gallery's month headers are.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections import Counter
from dataclasses import dataclass
from typing import Any

from core import smart_albums

# Origins a search can be narrowed to (the smart albums made from folders).
SOURCES = ("camera", "screenshots", "whatsapp", "downloads")
_MAX_LOCATIONS = 50


@dataclass(frozen=True)
class SearchFilters:
    date_from: dt.date | None = None
    date_to: dt.date | None = None
    location: str = ""
    source: str = ""
    person_id: int | None = None

    @property
    def empty(self) -> bool:
        return (
            self.date_from is None and self.date_to is None and not self.location
            and not self.source and self.person_id is None
        )


def parse_filters(
    date_from: str = "", date_to: str = "", location: str = "", source: str = "", person_id: int = 0,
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


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _location_ids(conn: sqlite3.Connection, label: str) -> set[int]:
    return {
        int(row[0])
        for row in conn.execute(
            "SELECT id FROM memes WHERE metadata_json LIKE '%location_label%'"
            " AND json_valid(metadata_json) AND json_extract(metadata_json, '$.location_label') = ?",
            (label,),
        )
    }


def _person_ids(conn: sqlite3.Connection, person_id: int) -> set[int]:
    if not _has_table(conn, "faces"):
        return set()
    return {int(row[0]) for row in conn.execute("SELECT DISTINCT meme_id FROM faces WHERE person_id = ?", (person_id,))}


def allowed_ids(conn: sqlite3.Connection, records, filters: SearchFilters) -> frozenset[int] | None:
    """Media ids that pass every filter; None when there is no filter at all."""
    if filters.empty:
        return None
    allowed: set[int] | None = None

    def narrow(ids: set[int]) -> None:
        nonlocal allowed
        allowed = ids if allowed is None else allowed & ids

    if filters.date_from is not None or filters.date_to is not None:
        start = _local_epoch(filters.date_from) if filters.date_from else float("-inf")
        end = _local_epoch(filters.date_to + dt.timedelta(days=1)) if filters.date_to else float("inf")
        ids, mtimes = _dates(records)
        narrow({db_id for db_id, when in zip(ids, mtimes, strict=True) if when and start <= when < end})
    if filters.location:
        narrow(_location_ids(conn, filters.location))
    if filters.source:
        narrow(smart_albums.source_album_ids(conn)[filters.source])
    if filters.person_id is not None:
        narrow(_person_ids(conn, filters.person_id))
    return frozenset(allowed or ())


def facets(conn: sqlite3.Connection, records) -> dict[str, Any]:
    """What the filter panel offers, each with how many items it holds."""
    _ids, mtimes = _dates(records)
    years = Counter(dt.datetime.fromtimestamp(when).year for when in mtimes if when and when == when)
    locations = Counter(
        str(row[0])
        for row in conn.execute(
            "SELECT json_extract(metadata_json, '$.location_label') FROM memes"
            " WHERE metadata_json LIKE '%location_label%' AND json_valid(metadata_json)"
            " AND COALESCE(json_extract(metadata_json, '$.location_label'), '') != ''"
        )
    )
    sources = smart_albums.source_album_ids(conn)
    return {
        "years": [{"year": year, "count": count} for year, count in sorted(years.items(), reverse=True)],
        "locations": [
            {"label": label, "count": count} for label, count in locations.most_common(_MAX_LOCATIONS)
        ],
        "sources": [{"key": key, "count": len(sources[key])} for key in SOURCES if sources[key]],
    }
