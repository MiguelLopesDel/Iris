"""The background thumbnail warm-up: newest first, only what is missing."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from core.thumbnail_warmer import Library, ThumbnailWarmer, missing_thumbnails


@dataclass
class Record:
    resolved_path: str | None
    file_mtime: float | None


def _key(original) -> str:
    # The warmer hands over an Original; the tests name items by their path.
    path = getattr(original, "path", original)
    return hashlib.md5(path.encode()).hexdigest()


def _generate(made: list[str]):
    def generate(source: str, target: Path) -> None:
        made.append(Path(source).name)
        target.write_bytes(b"jpeg")
    return generate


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
    made: list[str] = []
    warmer = ThumbnailWarmer(lambda: [Library("ana", thumbs, lambda: records)], _key, _generate(made), pause=0)

    assert warmer.run_once() == 4
    assert made == ["new.jpg", "middle.jpg", "old.jpg", "undated.jpg"]


def test_existing_thumbnails_are_left_alone(tmp_path: Path) -> None:
    thumbs = tmp_path / "thumbnails"
    thumbs.mkdir()
    (thumbs / f"{_key('/library/a.jpg')}.jpg").write_bytes(b"already there")
    records = [Record("/library/a.jpg", 1.0), Record("/library/b.jpg", 2.0)]

    assert [source for source, _ in missing_thumbnails(records, thumbs, _key)] == ["/library/b.jpg"]


def test_one_unreadable_original_does_not_stop_the_rest(tmp_path: Path) -> None:
    made: list[str] = []
    good = _generate(made)

    def flaky(source: str, target: Path) -> None:
        if source.endswith("broken.jpg"):
            raise OSError("cannot decode")
        good(source, target)

    records = [Record("/library/broken.jpg", 2.0), Record("/library/fine.jpg", 1.0)]
    warmer = ThumbnailWarmer(lambda: [Library("ana", tmp_path / "t", lambda: records)], _key, flaky, pause=0)

    assert warmer.run_once() == 1
    assert made == ["fine.jpg"]


def test_stopping_ends_the_run(tmp_path: Path) -> None:
    made: list[str] = []
    warmer: ThumbnailWarmer

    def generate_then_stop(source: str, target: Path) -> None:
        _generate(made)(source, target)
        warmer.stop(timeout=0)

    records = [Record(f"/library/{n}.jpg", float(n)) for n in range(5)]
    warmer = ThumbnailWarmer(
        lambda: [Library("ana", tmp_path / "t", lambda: records)], _key, generate_then_stop, pause=0
    )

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
    made: list[str] = []
    warmer = ThumbnailWarmer(
        lambda: [Library("ana", tmp_path / "t", lambda: records)], _key, _generate(made), pause=0, gate=Gate()
    )

    assert warmer.run_once() == 2
    assert Gate.calls == 2


def test_an_original_without_a_thumbnail_is_read_once_not_on_every_restart(tmp_path: Path) -> None:
    records = [Record("/library/drawing.svg", 100.0)]
    read: list[str] = []

    def yields_nothing(source: str, target: Path) -> None:
        read.append(source)

    def restart(key=_key) -> None:
        library = Library("ana", tmp_path / "thumbnails", lambda: records)
        ThumbnailWarmer(lambda: [library], key, yields_nothing, pause=0).run_once()

    restart()
    restart()
    assert read == ["/library/drawing.svg"]

    # The key follows the content: an edited file gets another chance.
    restart(key=lambda original: _key(original.path + " edited"))
    assert len(read) == 2


def test_an_unloaded_account_is_read_from_its_database_a_page_at_a_time(tmp_path: Path) -> None:
    from core.indexer_db import init_db
    from core.search_engine import stored_path_resolver
    from core.thumbnail_warmer import StoredOriginals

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
    made: list[str] = []
    warmer = ThumbnailWarmer(
        lambda: [Library("ana", tmp_path / "t", lambda: originals)], _key, _generate(made), pause=0
    )
    assert warmer.run_once() == 7
