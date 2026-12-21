"""The one place that picks the compute device, honouring the instance's GPU choice.

Search, indexing, upload processing and faces all ask here. Whether the
container can see an NVIDIA GPU is decided by the installer (the CUDA image
and Docker GPU access); whether Iris uses it is the administrator's choice
in System > Installation (setting ``gpu``).
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_lock = threading.Lock()
_gpu_allowed = True


def set_gpu_allowed(allowed: bool) -> None:
    global _gpu_allowed
    with _lock:
        _gpu_allowed = bool(allowed)


def gpu_allowed() -> bool:
    with _lock:
        return _gpu_allowed


@dataclass(frozen=True)
class GpuStatus:
    available: bool
    name: str | None
    # "cpu_image": this install has no CUDA support (CPU image or CPU wheels);
    # "not_visible": CUDA support is there but no GPU reaches the container.
    reason: str | None


_CPU_ONLY = {"cuda": [False, None, "cpu_image"], "mps": False}


def _torch_view() -> dict:
    """What torch sees: the CUDA status as [available, name, reason] and whether MPS is there."""
    try:
        import torch
    except Exception:
        return dict(_CPU_ONLY)
    status: list = [False, None, "cpu_image"]
    # ROCm builds (AMD GPUs) answer through the same torch.cuda API, with
    # torch.version.hip set instead of torch.version.cuda.
    if torch.version.cuda is not None or getattr(torch.version, "hip", None) is not None:
        status = [False, None, "not_visible"]
        if torch.cuda.is_available():
            try:
                name = torch.cuda.get_device_name(0)
            except Exception:
                name = None
            status = [True, name, None]
    mps = hasattr(torch.backends, "mps") and torch.backends.mps.is_available()
    return {"cuda": status, "mps": bool(mps)}


@lru_cache(maxsize=1)
def _probe() -> dict:
    """``_torch_view`` here when torch is loaded already, else in a short-lived Python.

    Importing torch to answer leaves about 150 MB in the process for good, and
    the server runs its models in processes of their own (core/ai/model_process).
    """
    # A downloaded runtime that passed its check (core/ai/gpu_runtime) is
    # answered from that check's record: the models run in processes that
    # import it, whatever torch this one holds, and starting torch here
    # would touch the GPU on every reprobe, a settings read included.
    runtime = _gpu_runtime_record()
    if runtime is not None:
        return {"cuda": [True, runtime.get("device"), None], "mps": False}
    if "torch" in sys.modules:
        return _torch_view()
    root = str(Path(__file__).resolve().parents[2])
    code = (
        "import json, sys; sys.path.insert(0, sys.argv[1]); "
        "from core.ai.compute_device import _torch_view; print(json.dumps(_torch_view()))"
    )
    try:
        # Asked of the torch the model processes import: a downloaded GPU
        # runtime (core/ai/gpu_runtime) when there is one.
        done = subprocess.run(
            [sys.executable, "-c", code, root],
            capture_output=True, text=True, check=True, env=_probe_environment(),
        )
        return json.loads(done.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.CalledProcessError, ValueError, IndexError):
        return dict(_CPU_ONLY)


@lru_cache(maxsize=1)
def gpu_status() -> GpuStatus:
    """Probed once per process: the hardware a container sees does not change while it runs."""
    available, name, reason = _probe()["cuda"]
    return GpuStatus(bool(available), name, reason)


# Set by the composition root (server.py) when the deployment may download a
# GPU runtime: the record of one that passed its check, and the environment
# the model processes run in.
def _no_runtime() -> dict | None:
    return None


def _inherited_environment() -> dict[str, str] | None:
    return None  # subprocess's default: this process's environment


_gpu_runtime_record: Callable[[], dict | None] = _no_runtime
_probe_environment: Callable[[], dict[str, str] | None] = _inherited_environment


def use_gpu_runtime(record: Callable[[], dict | None], environment: Callable[[], dict[str, str]]) -> None:
    """Answer from ``record()`` when it has a checked runtime; probe torch in ``environment()`` otherwise."""
    global _gpu_runtime_record, _probe_environment
    _gpu_runtime_record, _probe_environment = record, environment
    forget_probe()


def forget_probe() -> None:
    """Ask torch again on the next call: a GPU runtime (core/ai/gpu_runtime) was just installed."""
    _probe.cache_clear()
    gpu_status.cache_clear()
    _mps_available.cache_clear()


@lru_cache(maxsize=1)
def _mps_available() -> bool:
    if sys.platform != "darwin":
        return False
    return bool(_probe()["mps"])


def resolve(requested: str = "auto") -> str:
    """The device to use for ``requested`` ("auto", "cuda", "mps" or "cpu").

    With the GPU turned off, "cuda" and "auto" fall back to the CPU: the
    administrator's choice wins over a per-import request.
    """
    if requested == "cpu":
        return "cpu"
    if requested in {"auto", "cuda"} and gpu_allowed() and gpu_status().available:
        return "cuda"
    if requested in {"auto", "mps"} and _mps_available():
        return "mps"
    return "cpu"
