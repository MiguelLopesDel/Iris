"""Which runtime the SigLIP text encoder runs in on this machine: measured here, never assumed.

A search runs the text tower on one or two short texts, on the CPU. There
torch prepares each weight matrix again at every product, and ONNX Runtime
prepares them once, when the session opens: the same float32 arithmetic, and
the same vector up to rounding. How much that gains depends on the CPU, so
both are timed once per machine and the faster one is kept, as
``precision_choice`` does for int8.

Only the encoder's layers are exported. The token embeddings, most of the
tower's weights and one table lookup, stay in torch and mapped from the
checkpoint. The exported file is regenerable: it is written again when the
checkpoint, torch or ONNX Runtime changes, and whatever fails here leaves the
tower running in torch. That includes being killed: exporting needs more memory
than running the tower, and a process killed for it takes the search with it.
A mark left beside the file tells the next load, which stays in torch.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import tempfile
import time
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import numpy as np

from core.ai import precision_choice
from core.ai.memory_release import trim_heap

_logger = logging.getLogger(__name__)

FOLDER = Path("data") / "model_runtimes"
_OPSET = 17
# How far a vector may be from torch's, relative to its largest value: float32
# rounding through the layers. Anything beyond is another result, not rounding.
_ROUNDING = 1e-4
# How long torch is kept after an export or a timing that never ended. Killed
# for memory, it would be killed again at the next search; stopped along with
# the server, it deserves another try. A day bounds the first and allows the second.
_RETRY_SECONDS = 24 * 60 * 60


def _key(model_name: str, revision: str) -> str:
    import onnxruntime

    return f"{precision_choice.machine_key(model_name)} | onnxruntime {onnxruntime.__version__} | {revision}"


def _path(folder: Path, model_name: str) -> Path:
    return folder / (re.sub(r"[^\w.-]+", "--", model_name) + ".text.onnx")


def _identity(model_name: str, revision: str) -> str:
    """The name of the file's output: which checkpoint and torch it was exported from.

    Inside the file, so it can never disagree with the weights beside it.
    """
    import torch

    origin = f"{model_name}|{revision}|{torch.__version__}"
    return "vector_" + hashlib.sha256(origin.encode()).hexdigest()[:16]


class _CutShort(RuntimeError):
    """The last export or timing was killed, or is still running in another process."""


@contextmanager
def _marked(path: Path) -> Iterator[None]:
    """Hold a mark beside ``path`` that outlives only a killed process; refuse while one is recent."""
    mark = path.with_name(path.name + ".started")
    try:
        age = time.time() - mark.stat().st_mtime
    except FileNotFoundError:
        pass
    else:
        if age < _RETRY_SECONDS:
            raise _CutShort("the last attempt to leave torch did not end")
    path.parent.mkdir(parents=True, exist_ok=True)
    mark.touch()
    try:
        yield
    finally:
        mark.unlink(missing_ok=True)


def _export(tower: Any, hidden: Any, path: Path, identity: str) -> None:
    import torch

    class Layers(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.encoder, self.norm, self.head = tower.encoder, tower.final_layer_norm, tower.head

        def forward(self, hidden: Any) -> Any:
            out = self.encoder(inputs_embeds=hidden, attention_mask=None).last_hidden_state
            return self.head(self.norm(out)[:, -1, :])

    for killed in path.parent.glob(f".export-{path.name}-*"):
        shutil.rmtree(killed, ignore_errors=True)  # hundreds of MB a killed export could not remove
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=f".export-{path.name}-") as scratch:
        written = Path(scratch) / path.name
        with warnings.catch_warnings(), torch.no_grad():
            warnings.simplefilter("ignore")  # the TorchScript exporter is marked deprecated; it needs no other package
            torch.onnx.export(
                Layers().eval(), (hidden,), str(written), dynamo=False, opset_version=_OPSET,
                input_names=["hidden"], output_names=[identity],
                dynamic_axes={"hidden": {0: "batch"}, identity: {0: "batch"}},
            )
        os.replace(written, path)


def _open(path: Path, threads: int, identity: str) -> Callable[[Any], np.ndarray] | None:
    """The exported encoder, or None when the file is of another checkpoint or torch."""
    import onnxruntime

    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = threads
    # Idle threads sleep instead of spinning: the translator runs beside this.
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    session = onnxruntime.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
    if [output.name for output in session.get_outputs()] != [identity]:
        return None
    # Opening reads the file into the heap and copies the weights out of it.
    trim_heap()
    return lambda hidden: session.run(None, {"hidden": hidden.numpy()})[0]


def faster_text_encoder(
    tower: Any, model_name: str, revision: str, sample: Any, *,
    folder: Path | None = None, choices: Path | None = None,
) -> Callable[[Any], np.ndarray] | None:
    """``encode(input_ids)`` in ONNX Runtime where it is faster than ``tower``, else None.

    ``tower`` is transformers' SigLIP text model and ``sample`` the token ids
    of a text. When this returns an encoder, the tower's layers are dropped
    from ``tower``: only its embeddings are used from then on.
    """
    import torch

    if not revision:
        return None  # weights that cannot be told apart from later ones are never exported
    choices = precision_choice.CHOICES if choices is None else choices
    path = _path(FOLDER if folder is None else folder, model_name)
    try:
        key = _key(model_name, revision)
        known = precision_choice._read(choices).get(key, {}).get("runtime")
        if known == "torch":
            return None

        def embed(ids: Any) -> Any:
            with torch.no_grad():
                return tower.embeddings(input_ids=ids)

        identity, threads = _identity(model_name, revision), torch.get_num_threads()
        run = _open(path, threads, identity) if known and path.is_file() else None

        def encode(ids: Any) -> np.ndarray:
            return run(embed(ids))

        if run is None:
            with _marked(path):
                run = _open(path, threads, identity) if path.is_file() else None
                if run is None:
                    _export(tower, embed(sample), path, identity)
                    run = _open(path, threads, identity)
                if run is None or not _worth_it(tower, encode, sample, key, model_name, choices):
                    return None
    except Exception as exc:  # noqa: BLE001 - torch runs the tower whatever went wrong here
        _logger.info("the text encoder stays in torch: %s: %s", type(exc).__name__, exc)
        return None
    tower.encoder = tower.final_layer_norm = tower.head = None
    return encode


def _worth_it(
    tower: Any, encode: Callable[[Any], np.ndarray], sample: Any, key: str, model_name: str, choices: Path
) -> bool:
    """Time both ways, save the faster one; False when torch stays."""
    import torch

    def in_torch(ids: Any) -> np.ndarray:
        with torch.no_grad():
            return tower(input_ids=ids).pooler_output.numpy()

    expected = in_torch(sample)
    if np.abs(encode(sample) - expected).max() > _ROUNDING * np.abs(expected).max():
        _logger.warning("ONNX Runtime gave another vector for %s: the text encoder stays in torch", model_name)
        precision_choice._save(choices, key, {"runtime": "torch", "reason": "different vector"})
        return False
    torch_seconds = precision_choice._seconds(lambda run: run(sample), in_torch)
    onnx_seconds = precision_choice._seconds(lambda run: run(sample), encode)
    runtime = "onnxruntime" if onnx_seconds < torch_seconds else "torch"
    precision_choice._save(choices, key, {
        "runtime": runtime,
        "torch_ms": round(torch_seconds * 1000, 1),
        "onnxruntime_ms": round(onnx_seconds * 1000, 1),
    })
    _logger.info(
        "the text encoder of %s runs in %s here (torch %.0f ms, ONNX Runtime %.0f ms)",
        model_name, runtime, torch_seconds * 1000, onnx_seconds * 1000,
    )
    return runtime == "onnxruntime"
