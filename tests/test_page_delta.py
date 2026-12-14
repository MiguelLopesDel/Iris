"""A database as a full copy plus page deltas: exact results, damage refused."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

from core.catalog import page_delta
from core.catalog.page_delta import Chain, PageDeltaError

PAGE = 512


def _database(path: Path, pages: int) -> Path:
    """A real SQLite file of ``pages`` pages, the pages after the first random."""
    path.unlink(missing_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute(f"PRAGMA page_size = {PAGE}")
        connection.execute("CREATE TABLE t (x)")
    connection.close()
    head = path.read_bytes()[:PAGE]
    path.write_bytes(head + os.urandom(PAGE * (pages - 1)))
    return path


def _next(previous: list[Path], fresh: Path, name: str) -> list[Path]:
    """Add ``fresh`` to the chain as a delta, the way a backup does."""
    chain = Chain(previous)
    changed, _ = page_delta.changed_pages(chain, fresh)
    layer = previous[0].parent / name
    page_delta.write_delta(fresh, changed, layer, base=previous[-1].name,
                           result_sha256=hashlib.sha256(fresh.read_bytes()).hexdigest())
    return [*previous, layer]


def test_a_chain_that_shrinks_and_grows_rebuilds_every_version_exactly(tmp_path: Path) -> None:
    versions = tmp_path / "versions"
    versions.mkdir()
    store = tmp_path / "store"
    store.mkdir()
    base = _database(store / "full.db", 10)
    chain = [base]
    expected = [base.read_bytes()]
    shrunk = versions / "v1"
    shrunk.write_bytes(base.read_bytes()[:6 * PAGE])  # cut to 6 pages
    grown = versions / "v2"
    grown.write_bytes(shrunk.read_bytes()[:3 * PAGE] + os.urandom(9 * PAGE))  # 12 pages
    same = versions / "v3"
    same.write_bytes(grown.read_bytes())
    for n, fresh in enumerate((shrunk, grown, same), start=1):
        chain = _next(chain, fresh, f"d{n}")
        expected.append(fresh.read_bytes())

    assert page_delta.read_header(chain[1])[0]["pages"] == 0  # a cut changes no page
    assert page_delta.read_header(chain[3])[0]["pages"] == 0
    for length, content in enumerate(expected, start=1):
        out = tmp_path / f"out{length}"
        digest, size = Chain(chain[:length]).write_to(out)
        assert out.read_bytes() == content
        assert (digest, size) == (hashlib.sha256(content).hexdigest(), len(content))


def test_damaged_or_mismatched_layers_are_refused(tmp_path: Path) -> None:
    base = _database(tmp_path / "full.db", 8)
    fresh = tmp_path / "fresh"
    fresh.write_bytes(base.read_bytes()[:PAGE * 4] + os.urandom(PAGE * 4))
    chain = _next([base], fresh, "d1")

    truncated = tmp_path / "truncated"
    truncated.write_bytes(chain[1].read_bytes()[:-10])
    with pytest.raises(PageDeltaError, match="truncado"):
        Chain([base, truncated])
    with pytest.raises(PageDeltaError, match="não segue"):
        Chain([fresh, chain[1]])  # a delta over another base
    with pytest.raises(PageDeltaError, match="falta"):
        Chain([base, tmp_path / "gone"])
    with pytest.raises(PageDeltaError, match="não é um delta"):
        Chain([base, base])
