"""Hand the memory of a released model back to the operating system.

Dropping the last reference to a model frees its tensors to the C allocator,
not to the system: glibc keeps the pages on its free lists, spread over one
arena per thread that allocated, and the idle process stays as large as when
the model was loaded (and the kernel swaps that garbage out). ``malloc_trim(0)``
walks every arena and returns their free pages.

Self-contained: imports no module of the project. On a C library without
``malloc_trim`` (musl, macOS) trimming is a no-op; nothing here ever raises.
"""
from __future__ import annotations

import contextlib
import ctypes
import functools
import gc
import sys
from collections.abc import Callable


@functools.cache
def _trim_function() -> Callable[[int], int] | None:
    """glibc's ``malloc_trim`` from the C library already loaded, or None."""
    try:
        # dlopen(NULL): the symbols of the process itself, so the libc in use, whatever its file name.
        trim = ctypes.CDLL(None).malloc_trim
    except (OSError, AttributeError, TypeError):
        return None
    trim.argtypes = [ctypes.c_size_t]
    trim.restype = ctypes.c_int
    return trim


def trim_heap() -> bool:
    """Return the allocator's free pages to the system; True if some were returned."""
    try:
        trim = _trim_function()
        return bool(trim(0)) if trim is not None else False
    except Exception:
        return False


def release_freed_memory() -> None:
    """After a model is dropped: collect its cycles, empty torch's GPU cache, trim the heap."""
    with contextlib.suppress(Exception):
        gc.collect()
    torch = sys.modules.get("torch")  # never imported: it cached nothing
    if torch is not None:
        with contextlib.suppress(Exception):
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
    trim_heap()
