"""EXIF orientation helpers shared across thumbnails, placeholders, and metadata.

Phones often store portrait photos in landscape pixel order with an EXIF
Orientation tag (0x0112, values 2..8). Reading the tag inspects only the
image header (no pixel decode); transposing applies the display orientation
and drops the tag from the resulting image.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL import Image

EXIF_ORIENTATION_TAG = 0x0112  # 274

_TRANSPOSE_ORIENTATIONS = frozenset({2, 3, 4, 5, 6, 7, 8})
_SWAP_DIM_ORIENTATIONS = frozenset({5, 6, 7, 8})


def exif_orientation(source: Path | str | Image.Image) -> int:
    """Return EXIF Orientation (1..8), defaulting to 1 when absent or unreadable."""
    from PIL import Image

    try:
        if isinstance(source, (str, Path)):
            with Image.open(source) as img:
                raw = img.getexif().get(EXIF_ORIENTATION_TAG, 1)
        else:
            raw = source.getexif().get(EXIF_ORIENTATION_TAG, 1)
        value = int(raw)
        return value if 1 <= value <= 8 else 1
    except Exception:
        return 1


def needs_transpose(orientation: int) -> bool:
    """True when the image pixels need rotation or mirroring for upright display."""
    return orientation in _TRANSPOSE_ORIENTATIONS


def swaps_dimensions(orientation: int) -> bool:
    """True when display orientation swaps width and height (90°/270° turns)."""
    return orientation in _SWAP_DIM_ORIENTATIONS


def display_size(image: Image.Image) -> tuple[int, int]:
    """Upright (width, height) accounting for EXIF orientation without decoding pixels."""
    width, height = image.size
    if swaps_dimensions(exif_orientation(image)):
        return height, width
    return width, height


def apply_exif_orientation(image: Image.Image) -> Image.Image:
    """Return ``image`` transposed to its upright EXIF orientation.

    Leaves already-upright images untouched without copying; falls back to
    ``image`` if malformed EXIF metadata causes Pillow to fail.
    """
    if not needs_transpose(exif_orientation(image)):
        return image
    from PIL import ImageOps

    try:
        return ImageOps.exif_transpose(image)
    except Exception:
        return image
