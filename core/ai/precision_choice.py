"""Which precision a model runs in on this machine: measured here, never assumed.

int8 (dynamic quantization of the Linear layers) runs faster than float32 on
some CPUs and not on others, and a GPU runs the model as it is: no precision
is the best one for every machine. So a model that may run in int8 is timed
both ways, on a sample, once per machine (CPU, torch version, model and
threads), and the faster way is kept. The answer is saved, so later loads do
not time it again.

Only for models whose int8 output was checked to stay what float32 gives; a
model whose results int8 changes is never offered it (the caller decides).
"""

from __future__ import annotations

import json
import logging
import os
import platform
import statistics
import time
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

CHOICES = Path("data") / "model_precision.json"
# Timings per way: the median of a few runs after one warm-up run, so one
# disturbed run does not decide (a measurement tolerance, not a tuning value).
_RUNS = 3


def _cpu_name() -> str:
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as cpuinfo:
            for line in cpuinfo:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine()


def machine_key(model_name: str) -> str:
    """What a timing holds for: this CPU, this torch, this model, this many threads."""
    import torch

    return f"{_cpu_name()} | torch {torch.__version__} | {model_name} | threads {torch.get_num_threads()}"


def int8_of(model: Any) -> Any | None:
    """The model with its Linear layers in int8, or None where this torch cannot run that."""
    try:
        import torch

        if not torch.backends.quantized.supported_engines:
            return None
        quantize = torch.ao.quantization.quantize_dynamic
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # torch marks the eager API deprecated; it still runs
            return quantize(model, {torch.nn.Linear}, dtype=torch.qint8)
    except Exception as exc:  # noqa: BLE001 - no int8 here: the model runs as it is
        _logger.info("int8 unavailable for this model here: %s", type(exc).__name__)
        return None


def _seconds(run: Callable[[Any], Any], model: Any) -> float:
    run(model)
    samples = []
    for _ in range(_RUNS):
        start = time.perf_counter()
        run(model)
        samples.append(time.perf_counter() - start)
    return statistics.median(samples)


def _read(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(path: Path, key: str, entry: dict[str, Any]) -> None:
    choices = _read(path)
    choices[key] = entry
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{os.getpid()}")
        temporary.write_text(json.dumps(choices, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        _logger.info("could not save the precision choice: %s", type(exc).__name__)


def faster_of(model: Any, model_name: str, run: Callable[[Any], Any], path: Path | None = None) -> Any:
    """``model`` or its int8 copy, whichever ``run`` measured faster on this machine.

    ``run(model)`` does one representative piece of the model's work. The
    choice is read from ``path`` when this machine already measured it.
    """
    path = CHOICES if path is None else path
    quantized = int8_of(model)
    if quantized is None:
        return model
    key = machine_key(model_name)
    known = _read(path).get(key, {}).get("precision")
    if known in ("int8", "float32"):
        return quantized if known == "int8" else model
    float32_seconds = _seconds(run, model)
    int8_seconds = _seconds(run, quantized)
    precision = "int8" if int8_seconds < float32_seconds else "float32"
    _save(path, key, {
        "precision": precision,
        "float32_ms": round(float32_seconds * 1000, 1),
        "int8_ms": round(int8_seconds * 1000, 1),
    })
    _logger.info(
        "%s runs in %s here (float32 %.0f ms, int8 %.0f ms)",
        model_name, precision, float32_seconds * 1000, int8_seconds * 1000,
    )
    return quantized if precision == "int8" else model
