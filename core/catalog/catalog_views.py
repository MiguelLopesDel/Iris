"""Values derived from the catalogue that follow its changes instead of being recomputed.

The gallery's orders, the counts by extension and by type, the paths /media/
may serve, the missing files, the fingerprint coverage and the document kinds
are each worked out from every item of the catalogue. Worked out again after
every change, one new photo cost a pass over the whole library, sometimes a
classification or a stat per item.

A followed catalogue (``IrisEngine.catch_up``) carries the :class:`CatalogStep`
that made it from the previous state: where the old positions went, which ones
left or changed, which new positions came in or changed. Each value here keeps
what it knows per position, so a step is applied by forgetting the positions
that left and working out only the ones that came in.
"""

from __future__ import annotations

import os
import re
import threading
from collections import Counter, OrderedDict
from collections.abc import Callable, Hashable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

# Entries one FollowedValue keeps (a few per library and view); the least
# recently used goes first, so those of replaced backends do not pile up.
MAX_ENTRIES = 64
# Steps kept behind a catalogue state, so a value not asked for during a few
# changes (an upload burst) still follows instead of starting over. Each step
# holds at most one position array of the catalogue's size.
MAX_STEPS = 16
# Positions one call works out when a value is built for the whole catalogue.
BUILD_CHUNK = 65536


@dataclass(frozen=True)
class CatalogStep:
    """How one followed catalogue state was made from the previous one."""

    base_version: int
    version: int
    old_size: int
    new_size: int
    # Old position -> new position, -1 for an item that left; None when every
    # old position kept its place (only appended at the end).
    moved: np.ndarray | None
    # Old positions whose item left or changed.
    left: np.ndarray
    # New positions whose item came in or changed.
    entered: np.ndarray
    previous: CatalogStep | None = field(default=None, repr=False, compare=False)

    def carry(self, values: np.ndarray, fill: Any = None) -> np.ndarray:
        """Per-position ``values`` of the base state, at their places in this one; ``fill`` where unknown."""
        out = np.empty(self.new_size, dtype=values.dtype)
        out[:] = fill
        if self.moved is None:
            out[: self.old_size] = values
        else:
            kept = self.moved >= 0
            out[self.moved[kept]] = values[kept]
        if len(self.entered):
            out[self.entered] = fill
        return out

    def with_previous(self, previous: CatalogStep | None) -> CatalogStep:
        """This step chained after ``previous``, keeping at most MAX_STEPS of them."""
        chain: list[CatalogStep] = []
        while previous is not None and len(chain) < MAX_STEPS - 1:
            chain.append(previous)
            previous = previous.previous
        linked = None
        for step in reversed(chain):
            linked = _relink(step, linked)
        return _relink(self, linked)


def _relink(step: CatalogStep, previous: CatalogStep | None) -> CatalogStep:
    return CatalogStep(
        step.base_version, step.version, step.old_size, step.new_size,
        step.moved, step.left, step.entered, previous,
    )


def steps_from(records: Any, version: int | None) -> list[CatalogStep] | None:
    """The steps that lead from catalogue state ``version`` to ``records``, oldest first.

    None when they are not known: the catalogue was read again, or too many
    changes happened since.
    """
    if version is None:
        return None
    step = getattr(records, "step", None)
    target = getattr(records, "version", None)
    if step is None or target is None or step.version != target:
        return None
    chain: list[CatalogStep] = []
    while step is not None:
        chain.append(step)
        if step.base_version == version:
            return chain[::-1]
        step = step.previous
    return None


def compose(steps: Sequence[CatalogStep]) -> CatalogStep:
    """One step doing what ``steps`` (oldest first) do in turn.

    Values are applied one step at a time only with the catalogue state each
    step made, which is gone but for the last: so the chain becomes one step
    from the first base to the last state, whose new items are read there.
    """
    if len(steps) == 1:
        return steps[0]
    first, last = steps[0], steps[-1]
    # Where each item of the first base is now; -1 once it left or changed.
    current = np.arange(first.old_size, dtype=np.int64)
    # Positions, in the state reached so far, of items that came in or changed.
    entered = np.zeros(0, dtype=np.int64)
    for step in steps:
        gone = np.zeros(step.old_size, dtype=bool)
        gone[step.left] = True
        alive = current >= 0
        current[np.flatnonzero(alive)[gone[current[alive]]]] = -1
        entered = entered[~gone[entered]]
        if step.moved is not None:
            alive = current >= 0
            current[alive] = step.moved[current[alive]]
            entered = step.moved[entered]
        entered = np.union1d(entered, step.entered).astype(np.int64)
    return CatalogStep(
        first.base_version, last.version, first.old_size, last.new_size,
        current, np.flatnonzero(current < 0).astype(np.int64), entered,
    )


def state_token(records: Any) -> Hashable:
    """What tells two catalogue states apart: the change number, or the object for one not followed.

    A holder of records may name its state itself with ``view_token``.
    """
    token = getattr(records, "view_token", None)
    if token is not None:
        return token
    version = getattr(records, "version", None)
    return ("v", version) if version is not None else ("o", id(records))


class FollowedValue[T]:
    """A value per key derived from a catalogue, carried along its steps.

    ``build(records)`` works it out from the whole catalogue; ``advance(value,
    step, records)`` returns the value for the state after ``step`` without
    changing ``value``, which requests still holding it may be reading.
    """

    def __init__(
        self,
        build: Callable[..., T],
        advance: Callable[[T, CatalogStep, Any], T] | None = None,
    ) -> None:
        self._build = build
        self._advance = advance
        self._entries: OrderedDict[Hashable, tuple[Hashable, int | None, T]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Hashable, records: Any, *args: Any) -> T:
        token = state_token(records)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
        if entry is not None and entry[0] == token:
            return entry[2]
        value: T | None = None
        if entry is not None and self._advance is not None:
            steps = steps_from(records, entry[1])
            if steps:
                value = self._advance(entry[2], compose(steps), records, *args)
        if value is None:
            value = self._build(records, *args)
        with self._lock:
            self._entries[key] = (token, getattr(records, "version", None), value)
            self._entries.move_to_end(key)
            while len(self._entries) > MAX_ENTRIES:
                self._entries.popitem(last=False)
        return value

    def drop(self, predicate: Callable[[Hashable], bool] | None = None) -> None:
        with self._lock:
            if predicate is None:
                self._entries.clear()
            else:
                for key in [key for key in self._entries if predicate(key)]:
                    del self._entries[key]


# ---------------------------------------------------------------------------
# A label per position, and how many positions carry each label
# ---------------------------------------------------------------------------
# (records, positions, *extra) -> the label of each position.
LabelsOf = Callable[..., Sequence[Any]]


class Vocabulary:
    """The distinct labels of one followed view, each with a number that never changes.

    Only grows, so the codes of an older state stay readable while a request
    still holds it.
    """

    def __init__(self) -> None:
        self._labels: list[Any] = []
        self._codes: dict[Any, int] = {}
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._labels)

    def __getitem__(self, code: int) -> Any:
        return self._labels[code]

    def code_of(self, label: Any) -> int:
        """The code of ``label``; -1 when no position carries it (or for None)."""
        return -1 if label is None else self._codes.get(label, -1)

    def encode(self, labels: Iterable[Any]) -> np.ndarray:
        """The code of each label (-1 for None), adding the labels not seen yet."""
        codes = self._codes
        out = []
        for label in labels:
            if label is None:
                out.append(-1)
                continue
            code = codes.get(label)
            if code is None:
                with self._lock:
                    code = codes.get(label)
                    if code is None:
                        code = codes[label] = len(self._labels)
                        self._labels.append(label)
            out.append(code)
        return np.asarray(out, dtype=np.int32)

    def decoded(self) -> np.ndarray:
        """Every label by code, with None last (so code -1 reads None)."""
        out = np.empty(len(self._labels) + 1, dtype=object)
        out[:-1] = self._labels[: len(out) - 1]
        out[-1] = None
        return out


def _code_counts(codes: np.ndarray, vocabulary: Vocabulary) -> Counter:
    present = codes[codes >= 0]
    if not len(present):
        return Counter()
    found, counts = np.unique(present, return_counts=True)
    return Counter({vocabulary[int(code)]: int(count) for code, count in zip(found, counts, strict=True)})


def _chunks(size: int, chunk: int) -> Iterator[np.ndarray]:
    """Consecutive runs of positions ``0..size``, ``chunk`` at a time."""
    for start in range(0, size, chunk):
        yield np.arange(start, min(start + chunk, size), dtype=np.int64)


@dataclass(frozen=True)
class PositionLabels:
    """A label per catalogue position (None: no label) and how many positions carry each.

    Labels repeat (a month, an extension, a state), so each position keeps the
    number of its label (-1: none): a string per item cost tens of megabytes
    for a million items, where a number costs four bytes.
    """

    codes: np.ndarray
    vocabulary: Vocabulary
    counts: Counter

    @classmethod
    def build(
        cls, records: Any, labels_of: LabelsOf, *extra: Any, chunk: int = BUILD_CHUNK
    ) -> PositionLabels:
        vocabulary = Vocabulary()
        codes = np.full(len(records), -1, dtype=np.int32)
        # A run at a time: working out every label at once held them all, and
        # whatever they were made from, together.
        for positions in _chunks(len(records), chunk):
            codes[positions] = vocabulary.encode(labels_of(records, positions, *extra))
        return cls(codes, vocabulary, _code_counts(codes, vocabulary))

    def advance(
        self, step: CatalogStep, records: Any, labels_of: LabelsOf, *extra: Any
    ) -> PositionLabels:
        counts = self.counts.copy()
        counts.subtract(_code_counts(self.codes[step.left], self.vocabulary))
        codes = step.carry(self.codes, -1)
        if len(step.entered):
            fresh = self.vocabulary.encode(labels_of(records, step.entered, *extra))
            codes[step.entered] = fresh
            counts.update(_code_counts(fresh, self.vocabulary))
        return PositionLabels(codes, self.vocabulary, +counts)

    def label_at(self, position: int) -> Any:
        code = int(self.codes[position])
        return None if code < 0 else self.vocabulary[code]

    def positions_of(self, label: Any) -> np.ndarray:
        """Positions carrying ``label``, in order."""
        code = self.vocabulary.code_of(label)
        return np.zeros(0, dtype=np.int64) if code < 0 else np.flatnonzero(self.codes == code)

    def labelled(self) -> np.ndarray:
        """Positions carrying any label, in order."""
        return np.flatnonzero(self.codes >= 0)

    @property
    def labels(self) -> np.ndarray:
        """The label of every position as an object array, made on each call."""
        return self.vocabulary.decoded()[self.codes]


def _object_array(values: Sequence[Any]) -> np.ndarray:
    out = np.empty(len(values), dtype=object)
    out[:] = list(values)
    return out


def followed_labels(labels_of: LabelsOf, chunk: int = BUILD_CHUNK) -> FollowedValue[PositionLabels]:
    """Labels worked out by ``labels_of``; extra arguments of ``get`` are passed on to it.

    ``chunk`` bounds how many positions one call to ``labels_of`` is given
    when the whole catalogue is labelled.
    """
    return FollowedValue(
        lambda records, *extra: PositionLabels.build(records, labels_of, *extra, chunk=chunk),
        lambda value, step, records, *extra: value.advance(step, records, labels_of, *extra),
    )


def followed_array(values_of: LabelsOf, dtype: Any = object, fill: Any = None) -> FollowedValue[np.ndarray]:
    """A value per position (no counts), worked out only for the positions a step brings in."""

    def as_array(values: Sequence[Any]) -> np.ndarray:
        return _object_array(values) if dtype is object else np.asarray(values, dtype=dtype)

    def build(records: Any, *extra: Any) -> np.ndarray:
        out = np.empty(len(records), dtype=dtype)
        for positions in _chunks(len(records), BUILD_CHUNK):
            out[positions] = as_array(values_of(records, positions, *extra))
        return out

    def advance(value: np.ndarray, step: CatalogStep, records: Any, *extra: Any) -> np.ndarray:
        out = step.carry(value, fill)
        if len(step.entered):
            out[step.entered] = as_array(values_of(records, step.entered, *extra))
        return out

    return FollowedValue(build, advance)


# ---------------------------------------------------------------------------
# A short text per position, packed in one buffer
# ---------------------------------------------------------------------------
_TEXT_END = 0  # ends each text in the buffer; never part of one (a match cannot span two)


@dataclass(frozen=True)
class PositionTexts:
    """A short text per position (a folded file name), UTF-8 in one buffer.

    A Python string per item cost about 60 bytes on top of its characters,
    and a million objects for the collector to walk; here each position is
    its bytes and one offset. ``starts[p]`` is where position ``p`` begins;
    each text is followed by a NUL byte.
    """

    buffer: bytes
    starts: np.ndarray

    @classmethod
    def build(cls, records: Any, texts_of: LabelsOf, *extra: Any, chunk: int = BUILD_CHUNK) -> PositionTexts:
        pieces: list[bytes] = []
        lengths = np.zeros(len(records), dtype=np.int64)
        for positions in _chunks(len(records), chunk):
            encoded = [_encoded(text) for text in texts_of(records, positions, *extra)]
            lengths[positions] = [len(text) for text in encoded]
            pieces.append(b"".join(encoded))
            del encoded
        return cls(b"".join(pieces), _starts(lengths))

    def advance(self, step: CatalogStep, records: Any, texts_of: LabelsOf, *extra: Any) -> PositionTexts:
        # New position -> old position whose text it keeps (-1: worked out now).
        source = np.full(step.new_size, -1, dtype=np.int64)
        if step.moved is None:
            source[: step.old_size] = np.arange(step.old_size)
        else:
            kept = np.flatnonzero(step.moved >= 0)
            source[step.moved[kept]] = kept
        if len(step.entered):
            source[step.entered] = -1
        fresh = {
            int(position): _encoded(text)
            for position, text in zip(
                step.entered.tolist(), texts_of(records, step.entered, *extra), strict=True
            )
        }
        old_lengths = np.diff(self.starts)
        lengths = np.where(source >= 0, old_lengths[np.maximum(source, 0)], 0)
        for position, text in fresh.items():
            lengths[position] = len(text)
        # Copied in runs of consecutive old texts: as many runs as changes,
        # not one piece per item.
        if step.new_size:
            breaks = np.flatnonzero((source[1:] != source[:-1] + 1) | (source[1:] < 0)) + 1
        else:
            breaks = np.zeros(0, dtype=np.int64)
        view = memoryview(self.buffer)
        pieces: list[Any] = []
        bounds = np.concatenate(([0], breaks, [step.new_size])).tolist() if step.new_size else []
        for start, end in zip(bounds[:-1], bounds[1:], strict=True):
            first = int(source[start])
            if first < 0:
                pieces.extend(fresh[position] for position in range(start, end))
            else:
                last = int(source[end - 1])
                pieces.append(view[int(self.starts[first]) : int(self.starts[last + 1])])
        return PositionTexts(b"".join(pieces), _starts(lengths))

    def __len__(self) -> int:
        return len(self.starts) - 1

    def text_at(self, position: int) -> str:
        start, end = int(self.starts[position]), int(self.starts[position + 1])
        return self.buffer[start : end - 1].decode("utf-8")

    def containing(self, words: Iterable[str]) -> np.ndarray:
        """Positions whose text contains any of ``words``, in order."""
        hits = []
        for word in words:
            needle = word.encode("utf-8")
            if not needle or bytes([_TEXT_END]) in needle:
                continue
            offsets = np.fromiter(
                (match.start() for match in re.finditer(re.escape(needle), self.buffer)),
                dtype=np.int64,
            )
            hits.append(np.searchsorted(self.starts, offsets, side="right") - 1)
        if not hits:
            return np.zeros(0, dtype=np.int64)
        return np.unique(np.concatenate(hits))


def _encoded(text: Any) -> bytes:
    return str(text or "").replace("\x00", "").encode("utf-8") + b"\x00"


def _starts(lengths: np.ndarray) -> np.ndarray:
    starts = np.zeros(len(lengths) + 1, dtype=np.int64)
    np.cumsum(lengths, out=starts[1:])
    return starts


def followed_texts(texts_of: LabelsOf, chunk: int = BUILD_CHUNK) -> FollowedValue[PositionTexts]:
    """Texts worked out by ``texts_of``, only for the positions a step brings in."""
    return FollowedValue(
        lambda records, *extra: PositionTexts.build(records, texts_of, *extra, chunk=chunk),
        lambda value, step, records, *extra: value.advance(step, records, texts_of, *extra),
    )


# ---------------------------------------------------------------------------
# Positions in the order of a key
# ---------------------------------------------------------------------------
# (records, positions, *extra) -> the sort key of each position.
KeysOf = Callable[..., Sequence[Any]]


class Positions(Sequence[int]):
    """An order of catalogue positions held as one array and read as ints.

    A list of a million Python ints costs about 36 MB; the array costs 8 and a
    page reads only its slice.
    """

    __slots__ = ("_array",)

    def __init__(self, array: np.ndarray) -> None:
        self._array = array

    def __len__(self) -> int:
        return len(self._array)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return self._array[index].tolist()
        return int(self._array[index])

    def __iter__(self) -> Iterator[int]:
        for start in range(0, len(self._array), 4096):
            yield from self._array[start : start + 4096].tolist()

    def __array__(self, dtype=None, copy=None) -> np.ndarray:
        return self._array if dtype is None else self._array.astype(dtype, copy=False)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Sequence | np.ndarray):
            return len(self) == len(other) and bool(np.array_equal(self._array, np.asarray(other)))
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return f"Positions({self._array!r})"


@dataclass(frozen=True)
class PositionOrder:
    """Catalogue positions sorted by a key, ties by position (as a stable sort of positions does).

    Kept by ascending key; descending is served reversed, so its ties are kept
    by descending position here and come out ascending. Numeric keys (dates,
    sizes) are kept, one float each; text keys (names, extensions) are not --
    a string per item cost more than the order itself -- and are worked out
    again for the few positions a new item is compared with.
    """

    positions: np.ndarray
    keys: np.ndarray | None
    descending: bool
    _listed: list[Positions] = field(default_factory=list, repr=False, compare=False)

    @classmethod
    def build(cls, records: Any, keys_of: KeysOf, descending: bool, *extra: Any) -> PositionOrder:
        positions = np.arange(len(records), dtype=np.int64)
        raw = keys_of(records, positions, *extra)
        tie = -positions if descending else positions
        if len(raw) and all(type(key) in (int, float) for key in raw):
            # Numbers sort in C; names and extensions need Python's string order.
            keys = np.asarray(raw, dtype=np.float64)
            index = np.lexsort((tie, keys))
            return cls(positions[index], keys[index], descending)
        values = _object_array(raw)
        del raw
        # A stable sort keeps ties by position; for descending order they are
        # kept by descending position, so sort the positions reversed.
        start = positions[::-1] if descending else positions
        index = start[np.argsort(values[start], kind="stable")]
        return cls(positions[index], None, descending)

    def advance(self, step: CatalogStep, records: Any, keys_of: KeysOf, *extra: Any) -> PositionOrder:
        if len(step.entered) > max(1024, step.new_size // 8):
            # Many items came in: placing each costs more than sorting again.
            return PositionOrder.build(records, keys_of, self.descending, *extra)
        gone = np.zeros(step.old_size, dtype=bool)
        gone[step.left] = True
        keep = ~gone[self.positions] if len(self.positions) else np.zeros(0, dtype=bool)
        positions = self.positions[keep]
        keys = None if self.keys is None else self.keys[keep]
        if step.moved is not None and len(positions):
            positions = step.moved[positions]
        if not len(step.entered):
            return PositionOrder(positions, keys, self.descending)
        entered = np.asarray(step.entered, dtype=np.int64)
        fresh_keys = list(keys_of(records, entered, *extra))
        sign = -1 if self.descending else 1
        incoming = sorted(zip(fresh_keys, entered.tolist(), strict=True), key=lambda kp: (kp[0], sign * kp[1]))

        def key_at(position: int) -> Any:
            return keys_of(records, np.asarray([position], dtype=np.int64), *extra)[0]

        slots = []
        for key, position in incoming:
            if keys is not None:
                lo = int(np.searchsorted(keys, key, side="left"))
                hi = int(np.searchsorted(keys, key, side="right"))
                run = positions[lo:hi]
                if self.descending:
                    slots.append(lo + int(np.searchsorted(-run, -position)))
                else:
                    slots.append(lo + int(np.searchsorted(run, position)))
                continue
            # Binary search on (key, tie), reading only the keys it compares.
            target = (key, sign * position)
            lo, hi = 0, len(positions)
            while lo < hi:
                mid = (lo + hi) // 2
                other = int(positions[mid])
                if (key_at(other), sign * other) < target:
                    lo = mid + 1
                else:
                    hi = mid
            slots.append(lo)
        placed = [position for _, position in incoming]
        if keys is not None:
            keys = np.insert(keys, slots, np.asarray([key for key, _ in incoming], dtype=np.float64))
        return PositionOrder(np.insert(positions, slots, placed), keys, self.descending)

    def listed(self) -> Positions:
        """The positions in the order served (made once)."""
        if not self._listed:
            self._listed.append(Positions(self.positions[::-1] if self.descending else self.positions))
        return self._listed[0]


def followed_order(keys_of: KeysOf) -> FollowedValue[PositionOrder]:
    """Orders by ``keys_of``; ``get(key, records, descending, *extra)`` passes ``extra`` on to it."""
    return FollowedValue(
        lambda records, descending, *extra: PositionOrder.build(records, keys_of, descending, *extra),
        lambda value, step, records, descending, *extra: value.advance(step, records, keys_of, *extra),
    )


# ---------------------------------------------------------------------------
# Masks over positions: filters applied in one vectorised step
# ---------------------------------------------------------------------------
# A filter asked of every item in Python cost the library's size per request;
# these make it a boolean array from what follows the catalogue (an extension
# code per position) or from id lookups (binary search).

_EXTENSION_CODES: dict[str, int] = {}
_EXTENSION_LOCK = threading.Lock()


def extension_code(extension: str) -> int:
    """A small number standing for ``extension`` (lower case, with its dot), for this process."""
    code = _EXTENSION_CODES.get(extension)
    if code is None:
        with _EXTENSION_LOCK:
            code = _EXTENSION_CODES.setdefault(extension, len(_EXTENSION_CODES) + 1)
    return code


def _extension_codes_at(records: Any, positions: np.ndarray) -> list[int]:
    names = records.columns.arquivo
    return [extension_code(os.path.splitext(str(names[p]))[1].lower()) for p in positions.tolist()]


def extension_codes(holder: Any, records: Any) -> np.ndarray:
    """Each position's extension code, following the catalogue; kept on ``holder``."""
    followed = getattr(holder, "_iris_extension_codes", None)
    if followed is None:
        followed = followed_array(_extension_codes_at, np.int32, 0)
        try:
            holder._iris_extension_codes = followed
        except AttributeError:
            pass
    return followed.get(None, records)


def extension_mask(holder: Any, records: Any, extensions: Iterable[str]) -> np.ndarray:
    """Positions whose file has one of ``extensions``."""
    return np.isin(extension_codes(holder, records), [extension_code(e) for e in extensions])


def id_mask(records: Any, ids: Iterable[int] | None) -> np.ndarray:
    """Positions of the items with these ids (ids not in the catalogue are ignored)."""
    mask = np.zeros(len(records), dtype=bool)
    if ids:
        lookup = records.id_positions
        if hasattr(lookup, "positions"):
            found = lookup.positions(ids)
        else:
            found = np.fromiter((lookup.get(int(i), -1) for i in ids), dtype=np.int64)
        mask[found[found >= 0]] = True
    return mask
