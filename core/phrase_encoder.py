"""A sentence as a vector of what it means, whatever the language it is written in.

A small multilingual model (MiniLM, 12 layers) puts a sentence and its
paraphrase, or its translation, close together: "carinha sorrindo" beside "a
smiley face". The search by meaning in Iris's annotations (core/annotation_phrases)
is built on it. It compares text with text, which the model that looks at the
pictures does not do well, and needs none of that model.

It runs on the CPU through ONNX Runtime, in the quantized form the model's
authors publish (118 MB against 471 MB), loaded on first use and let go on
:meth:`PhraseEncoder.unload`. A utility: it imports nothing of Iris.
"""
from __future__ import annotations

import platform
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

import numpy as np

MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
# Pinned: the vectors stored in the catalogues are this revision's.
REVISION = "e8f8c211226b894fcb81acc59f3b34ba3efd5f42"
FULL = "onnx/model.onnx"
DIMENSION = 384
# What the stored vectors are marked with (core/phrase_index.ensure).
NAME = f"{MODEL}@{REVISION[:12]}"
# The model was trained on sentences up to this long; the rest is cut.
MAX_TOKENS = 128
_BATCH = 16


def quantized_file() -> str:
    """The quantized weights for this processor."""
    arm = platform.machine().lower() in ("arm64", "aarch64")
    return "onnx/model_qint8_arm64.onnx" if arm else "onnx/model_quint8_avx2.onnx"


class PhraseEncoder:
    """The model, loaded on first use. Safe to share between threads.

    With one thread (the default) the work runs on the caller's, at the
    caller's priority: ONNX Runtime's own threads would keep the priority of
    whoever loaded the model, a search's or the background runner's.
    """

    def __init__(
        self, *, weights: str | None = None, threads: int = 1, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._weights = weights or quantized_file()
        self._threads = threads
        self._clock = clock
        self._lock = threading.Lock()
        self._session: Any = None
        self._tokenizer: Any = None
        self._inputs: frozenset[str] = frozenset()
        self._last_use = clock()

    @property
    def loaded(self) -> bool:
        return self._session is not None

    def idle_seconds(self) -> float:
        return self._clock() - self._last_use

    def unload(self) -> None:
        with self._lock:
            self._session = None
            self._tokenizer = None

    def _load(self) -> None:
        import onnxruntime
        from huggingface_hub import hf_hub_download
        from tokenizers import Tokenizer

        tokenizer = Tokenizer.from_file(hf_hub_download(MODEL, "tokenizer.json", revision=REVISION))
        tokenizer.enable_truncation(MAX_TOKENS)
        tokenizer.enable_padding(pad_id=tokenizer.token_to_id("<pad>"), pad_token="<pad>")  # noqa: S106
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = self._threads
        # Idle threads sleep instead of spinning, and memory goes back after a run.
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        options.enable_cpu_mem_arena = False
        session = onnxruntime.InferenceSession(
            hf_hub_download(MODEL, self._weights, revision=REVISION), options,
            providers=["CPUExecutionProvider"],
        )
        self._inputs = frozenset(item.name for item in session.get_inputs())
        self._tokenizer = tokenizer
        self._session = session

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        """One unit vector per text, in order: float32, (len(texts), DIMENSION)."""
        out = np.zeros((len(texts), DIMENSION), dtype=np.float32)
        # Texts of about the same length together: less padding to compute.
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        for start in range(0, len(order), _BATCH):
            chunk = order[start:start + _BATCH]
            # Locked per batch, so a search waits for one batch of background work at most.
            with self._lock:
                if self._session is None:
                    self._load()
                encoded = self._tokenizer.encode_batch([texts[i] for i in chunk])
                ids = np.array([item.ids for item in encoded], dtype=np.int64)
                mask = np.array([item.attention_mask for item in encoded], dtype=np.int64)
                feed = {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
                tokens = self._session.run(None, {k: v for k, v in feed.items() if k in self._inputs})[0]
                self._last_use = self._clock()
            weight = mask[:, :, None].astype(np.float32)
            mean = (tokens * weight).sum(axis=1) / np.maximum(weight.sum(axis=1), 1.0)
            out[chunk] = mean / np.maximum(np.linalg.norm(mean, axis=1, keepdims=True), 1e-12)
        return out
