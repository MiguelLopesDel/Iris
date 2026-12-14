"""The background thumbnail warm-up: newest first, only what is missing."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from core.imaging.thumbnail_warmer import Library, Original, ThumbnailWarmer, missing_thumbnails


@dataclass
class Record:
    resolved_path: str | None
    file_mtime: float | None


def _key(original) -> str:
    return hashlib.md5(original.path.encode()).hexdigest()


class Store:
    """Thumbnails held in memory by (folder, key), as the server holds them in a pack."""

    def __init__(self, key=_key, draws=lambda source: True, fails=()):
        self.key = key
        self.draws = draws
        self.fails = fails
        self.held: dict[tuple[Path, str], bool] = {}
        self.made: list[str] = []

    def has(self, thumb_dir: Path, original) -> bool:
        return (thumb_dir, self.key(original)) in self.held

    def build(self, thumb_dir: Path, original) -> bool:
        if original.path in self.fails:
            raise OSError("cannot decode")
        self.made.append(Path(original.path).name)
        drawn = self.draws(original.path)
        self.held[(thumb_dir, self.key(original))] = drawn  # "has none" is remembered too
        return drawn


def _warmer(store: Store, thumbs: Path, records, **kwargs) -> ThumbnailWarmer:
    return ThumbnailWarmer(
        lambda: [Library("ana", thumbs, lambda: records)], store.has, store.build, pause=0, **kwargs
    )


def test_missing_thumbnails_are_built_newest_first_and_only_once(tmp_path: Path) -> None:
    thumbs = tmp_path / "thumbnails"
    records = [
        Record("/library/old.jpg", 100.0),
        Record("/library/new.jpg", 300.0),
        Record("/library/middle.jpg", 200.0),
        Record("/library/new.jpg", 300.0),  # the same file twice in the catalogue
        Record(None, 400.0),                # no original to read
        Record("/library/undated.jpg", float("nan")),
    ]
    store = Store()

    assert _warmer(store, thumbs, records).run_once() == 4
    assert store.made == ["new.jpg", "middle.jpg", "old.jpg", "undated.jpg"]


def test_existing_thumbnails_are_left_alone(tmp_path: Path) -> None:
    thumbs = tmp_path / "thumbnails"
    store = Store()
    store.held[(thumbs, _key(Original("/library/a.jpg")))] = True
    records = [Record("/library/a.jpg", 1.0), Record("/library/b.jpg", 2.0)]

    assert [o.path for o in missing_thumbnails(records, thumbs, store.has)] == ["/library/b.jpg"]


def test_one_unreadable_original_does_not_stop_the_rest(tmp_path: Path) -> None:
    store = Store(fails={"/library/broken.jpg"})
    records = [Record("/library/broken.jpg", 2.0), Record("/library/fine.jpg", 1.0)]

    assert _warmer(store, tmp_path / "t", records).run_once() == 1
    assert store.made == ["fine.jpg"]


def test_stopping_ends_the_run(tmp_path: Path) -> None:
    store = Store()
    warmer: ThumbnailWarmer
    build = store.build

    def build_then_stop(thumb_dir, original) -> bool:
        built = build(thumb_dir, original)
        warmer.stop(timeout=0)
        return built

    store.build = build_then_stop
    records = [Record(f"/library/{n}.jpg", float(n)) for n in range(5)]
    warmer = _warmer(store, tmp_path / "t", records)

    assert warmer.run_once() == 1


def test_each_thumbnail_waits_for_a_calm_machine(tmp_path: Path) -> None:
    """The warm-up is background work: before each item it asks whether the
    machine is busy, so it never piles onto someone else's disk or CPU."""

    class Gate:
        calls = 0

        def wait_until_calm(self, stopping=None) -> float:
            Gate.calls += 1
            return 0.0

    records = [Record("/library/a.jpg", 1.0), Record("/library/b.jpg", 2.0)]

    assert _warmer(Store(), tmp_path / "t", records, gate=Gate()).run_once() == 2
    assert Gate.calls == 2


def test_an_original_without_a_thumbnail_is_read_once_not_on_every_restart(tmp_path: Path) -> None:
    """``build`` remembers the answer; the server's keeps it in the pack (tests/test_thumbnail_pack.py)."""
    records = [Record("/library/drawing.svg", 100.0)]
    store = Store(draws=lambda source: False)

    assert _warmer(store, tmp_path / "t", records).run_once() == 0
    assert _warmer(store, tmp_path / "t", records).run_once() == 0
    assert store.made == ["drawing.svg"]

    # The key follows the content: an edited file gets another chance.
    store.key = lambda original: _key(original) + " edited"
    _warmer(store, tmp_path / "t", records).run_once()
    assert len(store.made) == 2


def test_an_unloaded_account_is_read_from_its_database_a_page_at_a_time(tmp_path: Path) -> None:
    from core.catalog.indexer_db import init_db
    from core.imaging.thumbnail_warmer import StoredOriginals
    from core.search.search_engine import stored_path_resolver

    db = tmp_path / "iris.db"
    media = tmp_path / "media"
    library_root = tmp_path / "library"
    conn = init_db(db)
    conn.execute("INSERT INTO media_libraries (id, name, root_path) VALUES (7, 'lib', ?)", (str(library_root),))
    rows = [
        ("old.jpg", 100.0, None, None),
        ("new.jpg", 300.0, None, None),
        ("tie-a.jpg", 200.0, None, None),
        ("tie-b.jpg", 200.0, None, None),
        ("undated-1.jpg", None, None, None),
        ("stored.jpg", 250.0, "2026/stored.jpg", 7),
        ("undated-2.jpg", None, None, None),
    ]
    for name, mtime, storage_path, library_id in rows:
        conn.execute(
            "INSERT INTO media (arquivo, caminho, file_mtime, storage_path, library_id) VALUES (?, ?, ?, ?, ?)",
            (name, f"/photos/{name}", mtime, storage_path, library_id),
        )
    conn.commit()
    conn.close()

    originals = StoredOriginals(db, stored_path_resolver(db, media), page=2)
    assert [original.path for original in originals.newest_first()] == [
        "/photos/new.jpg",
        str(library_root.resolve() / "2026/stored.jpg"),
        "/photos/tie-b.jpg",
        "/photos/tie-a.jpg",
        "/photos/old.jpg",
        "/photos/undated-1.jpg",
        "/photos/undated-2.jpg",
    ]
    assert _warmer(Store(), tmp_path / "t", originals).run_once() == 7
