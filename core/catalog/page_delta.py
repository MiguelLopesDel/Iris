"""A database stored as a full copy plus the pages that changed since.

A backup disk that cannot reflink (ext4, NTFS, exFAT) would otherwise hold a
whole new copy of a catalogue every time one item changed. Instead, the first
copy is kept whole and each later one as a *page delta*: only the pages that
differ from the previous result, in a file that names the layer below it.

A chain is ``[full, delta, delta, ...]``; its result is the full copy with
each delta's pages written over it, in order, and cut to the last delta's
page count. Delta file layout (integers big-endian)::

    MAGIC (16 bytes)
    header length (u32), header (JSON, UTF-8):
        format, page_size, page_count (of the result), result_size,
        result_sha256, base (file name of the layer below), pages (how many)
    page numbers (u32 each, 1-based, strictly ascending)
    the pages, page_size bytes each, in that order

Reading a chain streams every layer once, front to back, so it costs one
sequential read of each file, never a seek per page.

Standard library only: restore runs on the host without Iris' dependencies.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
from collections.abc import Iterator
from pathlib import Path

MAGIC = b"IRIS-PAGE-DELTA\n"
FORMAT = 1
_SQLITE_HEADER = b"SQLite format 3\x00"
_BUFFER = 1024 * 1024
_MAX_HEADER = 1 << 20


class PageDeltaError(ValueError):
    """A chain that is missing a layer, is damaged or does not fit together."""


def page_size_of(path: Path) -> int:
    """The page size an SQLite file declares in its header."""
    with path.open("rb") as handle:
        head = handle.read(100)
    if len(head) < 100 or not head.startswith(_SQLITE_HEADER):
        raise PageDeltaError(f"{path.name} não é um banco SQLite")
    size = struct.unpack(">H", head[16:18])[0]
    size = 65536 if size == 1 else size
    if size < 512 or size & (size - 1):
        raise PageDeltaError(f"{path.name}: tamanho de página inválido ({size})")
    return size


def read_header(path: Path) -> tuple[dict, list[int], int]:
    """A delta's header, its page numbers and where its pages start."""
    try:
        with path.open("rb") as handle:
            if handle.read(len(MAGIC)) != MAGIC:
                raise PageDeltaError(f"{path.name} não é um delta de páginas")
            (length,) = struct.unpack(">I", handle.read(4))
            if length > _MAX_HEADER:
                raise PageDeltaError(f"{path.name}: cabeçalho inválido")
            header = json.loads(handle.read(length).decode("utf-8"))
            count = int(header["pages"])
            raw = handle.read(4 * count)
            page_size = int(header["page_size"])
            page_count = int(header["page_count"])
            str(header["base"])
        total = path.stat().st_size
    except PageDeltaError:
        raise
    except (OSError, ValueError, KeyError, TypeError, struct.error) as exc:
        raise PageDeltaError(f"{path.name}: cabeçalho ilegível ({exc})") from exc
    if header.get("format") != FORMAT or len(raw) != 4 * count:
        raise PageDeltaError(f"{path.name}: cabeçalho inválido")
    numbers = list(struct.unpack(f">{count}I", raw))
    if any(b <= a for a, b in zip(numbers, numbers[1:], strict=False)) or (
        numbers and (numbers[0] < 1 or numbers[-1] > page_count)
    ):
        raise PageDeltaError(f"{path.name}: números de página fora de ordem")
    start = len(MAGIC) + 4 + length + 4 * count
    if total != start + count * page_size:
        raise PageDeltaError(f"{path.name}: tamanho não confere (truncado?)")
    return header, numbers, start


class Chain:
    """The result of a full copy and the deltas over it, read without writing it out."""

    def __init__(self, layers: list[Path]) -> None:
        if not layers:
            raise PageDeltaError("cadeia vazia")
        self.layers = layers
        base = layers[0]
        if not base.is_file():
            raise PageDeltaError(f"falta a cópia completa {base.name}")
        self.page_size = page_size_of(base)
        size = base.stat().st_size
        if size % self.page_size:
            raise PageDeltaError(f"{base.name}: tamanho não é múltiplo da página")
        self.base_pages = size // self.page_size
        self.page_count = self.base_pages
        # What the last delta says its result hashes to; None for a lone full copy.
        self.result_sha256: str | None = None
        self.deltas: list[tuple[Path, list[int], int]] = []
        below = base.name
        for layer in layers[1:]:
            if not layer.is_file():
                raise PageDeltaError(f"falta o delta {layer.name}")
            header, numbers, start = read_header(layer)
            if header["base"] != below:
                raise PageDeltaError(f"{layer.name} não segue {below}")
            if int(header["page_size"]) != self.page_size:
                raise PageDeltaError(f"{layer.name}: tamanho de página diferente")
            self.deltas.append((layer, numbers, start))
            self.page_count = int(header["page_count"])
            self.result_sha256 = str(header.get("result_sha256"))
            below = layer.name

    @property
    def delta_pages(self) -> int:
        """Pages held by the deltas together: what a restore reads beyond the full copy."""
        return sum(len(numbers) for _, numbers, _ in self.deltas)

    def pages(self) -> Iterator[bytes]:
        """Every page of the result, in order."""
        size = self.page_size
        handles = []
        try:
            base = self.layers[0].open("rb", buffering=_BUFFER)
            handles.append(base)
            cursors: list[list] = []
            for path, numbers, start in self.deltas:
                handle = path.open("rb", buffering=_BUFFER)
                handles.append(handle)
                handle.seek(start)
                cursors.append([handle, numbers, 0])
            for number in range(1, self.page_count + 1):
                page = base.read(size) if number <= self.base_pages else b""
                # Older layers first, so the newest copy of the page wins.
                for cursor in cursors:
                    handle, numbers, index = cursor
                    if index < len(numbers) and numbers[index] == number:
                        page = handle.read(size)
                        cursor[2] = index + 1
                if len(page) != size:
                    raise PageDeltaError(f"página {number} ausente na cadeia")
                yield page
        except OSError as exc:
            raise PageDeltaError(str(exc)) from exc
        finally:
            for handle in handles:
                handle.close()

    def digest(self) -> tuple[str, int]:
        """SHA-256 and size of the result, reading each layer once."""
        digest = hashlib.sha256()
        for page in self.pages():
            digest.update(page)
        return digest.hexdigest(), self.page_count * self.page_size

    def write_to(self, destination: Path) -> tuple[str, int]:
        """Write the result to ``destination``; return its SHA-256 and size."""
        digest = hashlib.sha256()
        with destination.open("wb", buffering=_BUFFER) as writer:
            for page in self.pages():
                digest.update(page)
                writer.write(page)
            writer.flush()
            os.fsync(writer.fileno())
        return digest.hexdigest(), self.page_count * self.page_size


def changed_pages(previous: Chain, fresh: Path) -> tuple[list[int], str] | None:
    """Pages of ``fresh`` that differ from ``previous``'s result, and that result's SHA-256.

    None when ``fresh`` cannot be a delta over it (another page size, or a
    size that is not whole pages): it is then stored as a new full copy.
    """
    size = previous.page_size
    if page_size_of(fresh) != size or fresh.stat().st_size % size:
        return None
    count = fresh.stat().st_size // size
    changed: list[int] = []
    digest = hashlib.sha256()
    older = previous.pages()
    with fresh.open("rb", buffering=_BUFFER) as reader:
        for number in range(1, count + 1):
            page = reader.read(size)
            before = next(older, None)
            if before is not None:
                digest.update(before)
            if page != before:
                changed.append(number)
    # The previous result is read to its end, to prove it whole.
    for before in older:
        digest.update(before)
    return changed, digest.hexdigest()


def write_delta(
    fresh: Path, changed: list[int], destination: Path, *, base: str, result_sha256: str
) -> int:
    """Write the ``changed`` pages of ``fresh`` as a delta over ``base``; return its size."""
    size = page_size_of(fresh)
    header = json.dumps({
        "format": FORMAT,
        "page_size": size,
        "page_count": fresh.stat().st_size // size,
        "result_size": fresh.stat().st_size,
        "result_sha256": result_sha256,
        "base": base,
        "pages": len(changed),
    }, sort_keys=True).encode("utf-8")
    with fresh.open("rb") as reader, destination.open("xb", buffering=_BUFFER) as writer:
        writer.write(MAGIC + struct.pack(">I", len(header)) + header)
        writer.write(struct.pack(f">{len(changed)}I", *changed))
        for number in changed:
            reader.seek((number - 1) * size)
            writer.write(reader.read(size))
        writer.flush()
        os.fsync(writer.fileno())
    return destination.stat().st_size
