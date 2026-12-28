#!/usr/bin/env python3
"""Whether a CI run has to run the full suite, for .github/workflows/ci.yml.

A release commit changes only version numbers and its notes, so nothing in it
can fail the suite; its own light check runs here instead:

  python scripts/ci_scope.py BASE HEAD     # prints "full" or "release"

It exits with an error when a release commit is not consistent (the versions
disagree or the notes are missing). Any doubt answers "full".
"""
from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_NOTES = re.compile(r"docs/releases/\d+\.\d+\.\d+(-rc\.\d+)?\.md")
# The one line of each file a release may change.
_VERSION_LINES = {
    "pyproject.toml": re.compile(r'version = "[^"]+"'),
    "desktop/iris_sync.py": re.compile(r'VERSION = "[^"]+"'),
}


def is_release_only(changes: dict[str, list[str]]) -> bool:
    """``changes``: each changed file with its added and removed lines."""
    if not any(path in _VERSION_LINES for path in changes):
        return False
    return all(
        _NOTES.fullmatch(path)
        or (path in _VERSION_LINES and all(_VERSION_LINES[path].fullmatch(line) for line in lines))
        for path, lines in changes.items()
    )


def release_problems(root: Path) -> list[str]:
    """What makes the release in this checkout inconsistent."""
    version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    found = re.search(r'^VERSION = "([^"]+)"', (root / "desktop/iris_sync.py").read_text(encoding="utf-8"), re.M)
    problems = []
    if found is None or found[1] != version:
        problems.append(f"desktop/iris_sync.py says {found[1] if found else 'nothing'}, pyproject.toml {version}")
    if not (root / "docs" / "releases" / f"{version}.md").is_file():
        problems.append(f"docs/releases/{version}.md is missing")
    return problems


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout


def changes_between(base: str, head: str) -> dict[str, list[str]]:
    # No renames: a renamed file shows as one removed and one added.
    names = _git("diff", "--no-renames", "--name-only", "-z", base, head).split("\0")
    changes = {}
    for name in filter(None, names):
        diff = _git("diff", "--no-renames", "--unified=0", base, head, "--", name)
        # What precedes the first hunk is the header (file names, modes).
        hunks = diff.partition("\n@@")[2]
        changes[name] = [line[1:] for line in hunks.splitlines() if line[:1] in "+-" and line]
        if not hunks:
            changes[name] = ["(mode or binary change)"]
    return changes


def main(argv: list[str]) -> int:
    try:
        release = is_release_only(changes_between(argv[0], argv[1]))
    except (IndexError, subprocess.CalledProcessError):
        release = False  # no base to compare with
    if release and (problems := release_problems(ROOT)):
        print("\n".join(problems), file=sys.stderr)
        return 1
    print("release" if release else "full")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
