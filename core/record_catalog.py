"""Compact, on-demand view of the searchable catalogue.

``IndexRecord`` is a useful interchange object: the web server, duplicate
review and scripts can all consume one without knowing where its fields came
from.  It is not, however, a good *resident* catalogue representation.  Even
with ``__slots__``, one Python object and its many pointers per row dominate
memory long before the vectors do.

``RecordCatalog`` keeps those fields in columns and materialises an
``IndexRecord`` only at the sequence seam.  Callers deliberately still see a
read-only sequence, so the storage change stays local to the search engine.
The engine itself can read the scalar columns directly on hot paths.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, overload

import numpy as np

from core.record_text import TEXT_COLUMNS, TextStore
from core.search_types import IndexRecord

_UNRESOLVED = object()


class LazyPaths(Sequence[str | None]):
    """Each item's file path, worked out the first time it is asked for.

    Finding a file means testing where it may live (library, media folder,
    original path), a stat each. Done for every item at start, that was most
    of the time the server took to open a catalogue; a request needs only the
    paths of the items it shows. A path once found is kept until the
    catalogue reloads.
    """

    def __init__(self, count: int, resolve: Callable[[int], str | None]) -> None:
        self._resolve = resolve
        self._values: list[Any] = [_UNRESOLVED] * count

    def __len__(self) -> int:
        return len(self._values)

    @overload
    def __getitem__(self, index: int) -> str | None: ...

    @overload
    def __getitem__(self, index: slice) -> list[str | None]: ...

    def __getitem__(self, index: int | slice) -> str | None | list[str | None]:
        if isinstance(index, slice):
            return [self[position] for position in range(*index.indices(len(self)))]
        if index < 0:
            index += len(self._values)
        value = self._values[index]
        if value is _UNRESOLVED:
            value = self._values[index] = self._resolve(index)
        return value


# Columns a request needs only for the items it shows. Kept in memory for every
# item they were most of the catalogue: 560 of 630 MB for a million items, three
# spellings of each path and four hashes. They are read by id instead.
COLD_COLUMNS = (
    "caminho", "relative_path", "storage_path", "source_path",
    "content_hash", "perceptual_hash", "thumb_hash", "audio_fingerprint",
)
# Read as "" when empty, like the columns they replace; the others keep None.
# content_hash keeps None: the API answers null for an item not hashed yet.
COLD_AS_TEXT = frozenset({"caminho", "perceptual_hash", "thumb_hash", "audio_fingerprint"})
# A run of consecutive positions (a loop over the catalogue) reads this many
# rows per statement; a lone item (a gallery page, a detail) reads one.
_READ_AHEAD = 512
_COLD_CACHE = 16384


class ColdStore:
    """The :data:`COLD_COLUMNS` of each item, read from SQLite by id when asked for."""

    def __init__(self, db, present: Sequence[str], db_ids: np.ndarray) -> None:
        self._db = db
        self._present = tuple(name for name in COLD_COLUMNS if name in present)
        self._ids = db_ids
        self._cache: OrderedDict[int, tuple[Any, ...]] = OrderedDict()
        self._last = -2
        self._lock = threading.Lock()
        self._empty = tuple("" if name in COLD_AS_TEXT else None for name in COLD_COLUMNS)

    def __len__(self) -> int:
        return len(self._ids)

    def view(self, name: str) -> ColdView:
        return ColdView(self, COLD_COLUMNS.index(name))

    def row(self, index: int) -> tuple[Any, ...]:
        db_id = int(self._ids[index])
        with self._lock:
            cached = self._cache.get(db_id)
            sequential = index == self._last + 1
            self._last = index
            if cached is not None:
                self._cache.move_to_end(db_id)
                return cached
        stop = min(index + _READ_AHEAD, len(self._ids)) if sequential else index + 1
        self._read([int(db_id) for db_id in self._ids[index:stop]])
        with self._lock:
            return self._cache.get(db_id, self._empty)

    def _read(self, db_ids: list[int]) -> None:
        rows: list[Any] = []
        if self._present:
            marks = ",".join("?" * len(db_ids))
            sql = f"SELECT id, {', '.join(self._present)} FROM memes WHERE id IN ({marks})"  # noqa: S608
            try:
                rows = self._db.get_connection().execute(sql, db_ids).fetchall()
            except Exception:
                rows = []  # an unreadable row shows as empty rather than failing the page
        found: dict[int, tuple[Any, ...]] = {}
        for row in rows:
            by_name = dict(zip(self._present, row[1:], strict=True))
            found[int(row[0])] = tuple(
                (by_name.get(name) or "") if name in COLD_AS_TEXT else by_name.get(name)
                for name in COLD_COLUMNS
            )
        with self._lock:
            for db_id in db_ids:
                self._cache[db_id] = found.get(db_id, self._empty)
                self._cache.move_to_end(db_id)
            while len(self._cache) > max(_COLD_CACHE, len(db_ids)):
                self._cache.popitem(last=False)


class ColdView(Sequence[Any]):
    """One cold column, indexed by catalogue position like the resident ones."""

    def __init__(self, store: ColdStore, position: int) -> None:
        self._store = store
        self._position = position

    def __len__(self) -> int:
        return len(self._store)

    @overload
    def __getitem__(self, index: int) -> Any: ...

    @overload
    def __getitem__(self, index: slice) -> list[Any]: ...

    def __getitem__(self, index: int | slice) -> Any:
        if isinstance(index, slice):
            return [self[position] for position in range(*index.indices(len(self)))]
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError("record index out of range")
        return self._store.row(index)[self._position]


@dataclass(frozen=True, slots=True)
class RecordColumns:
    """Aligned scalar columns for one searchable record per position."""

    arquivo: tuple[str, ...]
    caminho: Sequence[str]
    resolved_path: Sequence[str | None]
    relative_path: Sequence[str | None]
    content_hash: Sequence[str]
    file_size: np.ndarray
    file_mtime: np.ndarray
    library_id: np.ndarray
    storage_path: Sequence[str | None]
    source_path: Sequence[str | None]
    db_id: np.ndarray
    audio_fingerprint: Sequence[str]
    audio_embedding: tuple[np.ndarray | None, ...]
    perceptual_hash: Sequence[str]
    thumb_hash: Sequence[str]
    eager_text: tuple[tuple[str, ...] | None, ...]
    image_present: np.ndarray | None = None

    def __len__(self) -> int:
        return len(self.arquivo)


class RecordCatalog(Sequence[IndexRecord]):
    """Read-only sequence adapter over :class:`RecordColumns`.

    Indexing is the only materialisation point.  An ``IndexRecord`` therefore
    survives only for the request or loop iteration that needs it; no list of
    them is retained for the life of a large server process.
    """

    def __init__(
        self,
        columns: RecordColumns,
        *,
        image_matrix: np.ndarray | None,
        desc_matrix: np.ndarray | None,
        desc_present: np.ndarray | None,
        text_store: TextStore | None,
    ) -> None:
        size = len(columns)
        if image_matrix is not None and image_matrix.shape[0] != size:
            raise ValueError("Image matrix and record columns must stay aligned.")
        if desc_matrix is not None and desc_matrix.shape[0] != size:
            raise ValueError("Description matrix and record columns must stay aligned.")
        if desc_present is not None and len(desc_present) != size:
            raise ValueError("Description presence and record columns must stay aligned.")
        self.columns = columns
        self._image_matrix = image_matrix
        self._desc_matrix = desc_matrix
        self._desc_present = desc_present
        self._text_store = text_store
        if columns.image_present is None:
            self._image_present = np.full(size, image_matrix is not None, dtype=bool)
        else:
            if len(columns.image_present) != size:
                raise ValueError("Image presence and record columns must stay aligned.")
            self._image_present = columns.image_present

    def __len__(self) -> int:
        return len(self.columns)

    @overload
    def __getitem__(self, index: int) -> IndexRecord: ...

    @overload
    def __getitem__(self, index: slice) -> list[IndexRecord]: ...

    def __getitem__(self, index: int | slice) -> IndexRecord | list[IndexRecord]:
        if isinstance(index, slice):
            return [self.record_at(position) for position in range(*index.indices(len(self)))]
        return self.record_at(index)

    def __iter__(self) -> Iterator[IndexRecord]:
        for index in range(len(self)):
            yield self.record_at(index)

    def record_at(self, index: int) -> IndexRecord:
        """Materialise one compatibility object from the compact columns."""
        if index < 0:
            index += len(self)
        if index < 0 or index >= len(self):
            raise IndexError("record index out of range")

        eager_text = self.columns.eager_text[index]
        text_values: dict[str, str] = {}
        if eager_text is not None:
            text_values = dict(zip(TEXT_COLUMNS, eager_text, strict=True))
        has_desc = self._desc_present is None or bool(self._desc_present[index])
        has_image = bool(self._image_present[index])
        return IndexRecord(
            index=index,
            arquivo=self.columns.arquivo[index],
            caminho=self.columns.caminho[index],
            resolved_path=self.columns.resolved_path[index],
            embedding=(
                self._image_matrix[index]
                if has_image and self._image_matrix is not None
                else np.empty(0, dtype=np.float32)
            ),
            desc_embedding=self._desc_matrix[index] if has_desc and self._desc_matrix is not None else None,
            text_store=self._text_store,
            **text_values,
            relative_path=self.columns.relative_path[index],
            content_hash=self.columns.content_hash[index],
            file_size=_optional_int(self.columns.file_size[index]),
            file_mtime=_optional_float(self.columns.file_mtime[index]),
            library_id=_optional_int(self.columns.library_id[index]),
            storage_path=self.columns.storage_path[index],
            source_path=self.columns.source_path[index],
            db_id=int(self.columns.db_id[index]),
            audio_fingerprint=self.columns.audio_fingerprint[index],
            audio_embedding=self.columns.audio_embedding[index],
            perceptual_hash=self.columns.perceptual_hash[index],
            thumb_hash=self.columns.thumb_hash[index],
        )

    def db_id_at(self, index: int) -> int:
        return int(self.columns.db_id[index])

    def filename_at(self, index: int) -> str:
        return self.columns.arquivo[index]

    def resolved_path_at(self, index: int) -> str | None:
        return self.columns.resolved_path[index]

    def has_image_embedding(self, index: int) -> bool:
        return bool(self._image_present[index])


def _optional_int(value: np.integer[Any]) -> int | None:
    integer = int(value)
    return None if integer < 0 else integer


def _optional_float(value: np.floating[Any]) -> float | None:
    number = float(value)
    return None if np.isnan(number) else number
