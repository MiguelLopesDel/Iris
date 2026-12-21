"""Objects a test builds in a model process (core/ai/model_process): no real model."""

from __future__ import annotations

import importlib
import os
import sys
import time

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

    def importable(self, name: str) -> bool:
        try:
            importlib.import_module(name)
        except ImportError:
            return False
        return True


class GatedTextEncoder:
    """Encodes a text as its length; the first call waits for a gate file, and every call's size is kept."""

    def __init__(self, folder: str):
        self.folder = folder
        self.sizes: list[int] = []

    def encode(self, texts):
        single = isinstance(texts, str)
        items = [texts] if single else list(texts)
        if not self.sizes:
            open(os.path.join(self.folder, "started"), "w").close()
            while not os.path.exists(os.path.join(self.folder, "go")):
                time.sleep(0.01)
        self.sizes.append(len(items))
        matrix = np.array([[float(len(text))] for text in items], dtype=np.float32)
        return matrix[0] if single else matrix

    def batch_sizes(self) -> list[int]:
        return self.sizes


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
