"""A client's file name, short enough for the names Iris builds from it."""
from __future__ import annotations

from pathlib import PurePosixPath

# File systems allow 255 bytes. The rest is room for what is put around the
# name: a hash or upload id before it, a staging or partial suffix after it.
MAX_STORED_NAME_BYTES = 180
_MAX_SUFFIX_BYTES = 20


def stored_name(filename: str) -> str:
    """``filename``, its stem cut at a character boundary when it is too long.

    The limit is in bytes: a name in Japanese reaches it with a third of the
    characters. The extension is kept, as the media type comes from it.
    """
    if len(filename.encode("utf-8", "surrogateescape")) <= MAX_STORED_NAME_BYTES:
        return filename
    suffix = PurePosixPath(filename).suffix
    if len(suffix.encode("utf-8", "surrogateescape")) > _MAX_SUFFIX_BYTES:
        suffix = ""
    stem = filename[: len(filename) - len(suffix)].encode("utf-8", "surrogateescape")
    room = MAX_STORED_NAME_BYTES - len(suffix.encode("utf-8", "surrogateescape"))
    return stem[:room].decode("utf-8", "ignore") + suffix
