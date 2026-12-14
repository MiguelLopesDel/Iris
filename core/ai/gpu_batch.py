"""How many inputs go into one call of a model on the GPU, learned from the GPU itself.

A generation (Florence-2's captions, with beam search) runs faster on several
images at once, but each image in the call holds memory until the longest
output is done. How much depends on the model, the task and the outputs, so
it is measured, not assumed: :class:`BatchSizer` keeps, per kind of call, the
memory one input needs (the peak a call reached above what was allocated
before it, divided by its inputs; the most seen at the largest call that
ran), and sizes the next call by
the memory the GPU has free: as many inputs as that cost leaves strictly
under it. Before the first measure of a kind a call takes one input: the
conservative start, and the measure for the next.

A small call says little about a larger one: what a call needs whatever its
size (a vision tower that takes a few images at a time) counts whole against
its few inputs, and outputs padded to the longest of more inputs need more.
So a call grows to at most twice the largest that ran, and a larger call's
measure replaces the smaller one's. An out-of-memory error halves the call and runs the same
inputs again, down to one; the sizer keeps what it proved (an input needs
more than the memory that was free divided by the inputs that did not fit),
so the next call is smaller. Without a GPU (no ``memory``) every call takes
one input, which is the path the CPU always ran.

Self-contained (core.* imports none of the project); torch is imported only
when a GPU is in use.
"""
from __future__ import annotations

import gc
import math
from collections.abc import Callable, Sequence
from typing import Protocol, TypeVar

T = TypeVar("T")
R = TypeVar("R")


class GpuMemory(Protocol):
    """What the sizer reads from the device (tests inject a fake)."""

    def available(self) -> int:
        """Bytes a call can still use: free on the device plus cached and unused."""

    def start(self) -> int:
        """Begin a measure; the bytes allocated now."""

    def peak(self) -> int:
        """The most bytes allocated since :meth:`start`."""

    def release(self) -> None:
        """Hand cached memory back after an out-of-memory error."""


class CudaMemory:
    """:class:`GpuMemory` of the current CUDA device, through torch."""

    def __init__(self) -> None:
        import torch

        self._cuda = torch.cuda

    def available(self) -> int:
        free, _total = self._cuda.mem_get_info()
        return int(free + self._cuda.memory_reserved() - self._cuda.memory_allocated())

    def start(self) -> int:
        self._cuda.reset_peak_memory_stats()
        return int(self._cuda.memory_allocated())

    def peak(self) -> int:
        return int(self._cuda.max_memory_allocated())

    def release(self) -> None:
        gc.collect()
        self._cuda.empty_cache()


def is_out_of_memory(exc: BaseException) -> bool:
    """True for torch's out-of-memory error (on any device)."""
    try:
        import torch
    except ImportError:  # pragma: no cover - torch is a dependency of every model
        return False
    return isinstance(exc, torch.OutOfMemoryError)


class BatchSizer:
    """Chooses how many inputs a call takes, per kind of call (``key``)."""

    def __init__(self, memory: GpuMemory | None) -> None:
        self.memory = memory
        # Bytes one input needs, by key: the most seen at the largest call.
        self.cost: dict[str, float] = {}
        # The share of memory that was not enough for one input, by key.
        self.refused: dict[str, float] = {}
        # The largest call that ran, by key.
        self.largest: dict[str, int] = {}

    def size(self, key: str, pending: int) -> int:
        """Inputs for the next call: what the free memory holds, at most ``pending``."""
        if pending <= 1 or self.memory is None or key not in self.cost:
            return 1
        # The most inputs whose measured cost stays under the free memory.
        cost = max(self.cost[key], self.refused.get(key, 0.0), 1.0)
        fits = math.ceil(self.memory.available() / cost) - 1
        return max(1, min(fits, 2 * self.largest.get(key, 1), pending))

    def observe(self, key: str, inputs: int, before: int, peak: int) -> None:
        """A call of ``inputs`` reached ``peak`` bytes from ``before``."""
        per_input = max(peak - before, 0) / max(inputs, 1)
        largest = self.largest.get(key, 0)
        if inputs > largest:
            self.cost[key], self.largest[key] = per_input, inputs
        elif inputs == largest:  # a smaller call's says nothing new (see the module)
            self.cost[key] = max(self.cost.get(key, 0.0), per_input)

    def overflowed(self, key: str, inputs: int, available: int) -> None:
        """``inputs`` did not fit in ``available`` bytes: each needs more than its share."""
        self.refused[key] = max(self.refused.get(key, 0.0), available / inputs)

    def run(self, key: str, items: Sequence[T], call: Callable[[list[T]], list[R]]) -> list[R]:
        """``call`` over ``items`` in calls sized by memory; results in order.

        ``call`` takes a list and returns one result per input; it raises
        torch's out-of-memory error to have the inputs run again in halves.
        """
        results: list[R] = []
        position = 0
        while position < len(items):
            size = self.size(key, len(items) - position)
            while True:
                chunk = list(items[position : position + size])
                available = self.memory.available() if self.memory is not None else 0
                before = self.memory.start() if self.memory is not None else 0
                try:
                    out = call(chunk)
                except Exception as exc:
                    if size <= 1 or self.memory is None or not is_out_of_memory(exc):
                        raise
                    overflowed = True
                else:
                    overflowed = False
                if overflowed:
                    # Outside the except block, so the error's frames (and the
                    # tensors they hold) are gone before the cache is released.
                    self.memory.release()
                    self.overflowed(key, size, available)
                    size = max(size // 2, 1)
                    continue
                if self.memory is not None:
                    self.observe(key, len(chunk), before, self.memory.peak())
                break
            if len(out) != len(chunk):
                raise ValueError(f"{key}: {len(out)} results for {len(chunk)} inputs")
            results.extend(out)
            position += len(chunk)
        return results
