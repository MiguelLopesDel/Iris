"""A release commit skips the suite; anything else, however small, runs it."""

from __future__ import annotations

from scripts.ci_scope import is_release_only, release_problems

RELEASE = {
    "pyproject.toml": ['version = "1.2.3"', 'version = "1.2.4"'],
    "desktop/iris_sync.py": ['VERSION = "1.2.3"', 'VERSION = "1.2.4"'],
    "docs/releases/1.2.4.md": ["# Iris 1.2.4"],
}


def test_only_versions_and_notes_are_a_release() -> None:
    assert is_release_only(RELEASE)
    assert not is_release_only({})
    assert not is_release_only({"docs/releases/1.2.4.md": ["# notes alone are not one"]})


def test_any_other_change_runs_everything() -> None:
    assert not is_release_only(RELEASE | {"server.py": ["x = 1"]})
    assert not is_release_only(RELEASE | {"pyproject.toml": ['version = "1.2.4"', '    "requests",']})
    assert not is_release_only(RELEASE | {"desktop/iris_sync.py": ['VERSION = "1.2.4"; run()']})


def test_a_release_whose_versions_disagree_is_refused(tmp_path) -> None:
    (tmp_path / "desktop").mkdir()
    (tmp_path / "docs" / "releases").mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.2.4"\n')
    (tmp_path / "desktop" / "iris_sync.py").write_text('VERSION = "1.2.3"\n')
    assert len(release_problems(tmp_path)) == 2

    (tmp_path / "desktop" / "iris_sync.py").write_text('VERSION = "1.2.4"\n')
    (tmp_path / "docs" / "releases" / "1.2.4.md").write_text("notes")
    assert release_problems(tmp_path) == []
