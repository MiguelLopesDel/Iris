"""Objects a test builds in a model process (core/ai/model_process): no real model."""

from __future__ import annotations

import os
import sys

import numpy as np


class Doubler:
    def __init__(self, factor: float = 2.0):
        self.factor = factor

    def encode(self, values):
        return np.asarray(values, dtype=np.float32) * self.factor

    def pid(self) -> int:
        return os.getpid()

    def boom(self) -> None:
        raise ValueError("no such input")

    def modules(self) -> list[str]:
        return sorted(sys.modules)


class Broken:
    def __init__(self) -> None:
        raise OSError("weights missing")


class TorchUser:
    """Imports torch where it is built, as a real model does."""

    def __init__(self) -> None:
        import torch  # noqa: F401

    def has_torch(self) -> bool:
        return "torch" in sys.modules


class Environment:
    def get(self, name: str) -> str | None:
        return os.environ.get(name)
