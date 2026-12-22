"""The server's search model in memory: loaded by halves, on demand, and let go.

A typed search needs only the text tower of the model and a search by image
only the image tower (core/embedding_models.load_tower), so each is loaded the
first time it is needed. A loaded model stays while memory is free: memory
nobody else wants costs nothing, and reading the model again costs the next
search seconds. It is given back:

- when memory runs short or the process is being paged out now: a model
  unused for half a minute (``PRESSURE_IDLE_SECONDS``) is let go rather than
  paged out and back in at the next search, which is slower than reading it
  again and slows everything else. One in use is never let go under it. What
  the process already has in swap is no sign of that: a machine with
  compressed swap (zram) moves idle pages there on purpose, with gigabytes
  still available, and reading that as "short" dropped the tower after every
  search;
- on request (Settings › AI and search), or for good with the ``off`` choice.

The same rule holds for the server's other models (its AI pipeline, the
annotation translator, the annotations' phrase encoder): ``idle_limit`` is
how long they may sit unused before they go.

Each model runs in a process of its own (core/ai/model_process): letting it
go ends that process, and the memory goes back to the system whole. Loaded in
the server's process, torch and the leftovers of the load stayed there. Those
processes are forked from a template that has the libraries imported already;
the template stays while models may be loaded (it is the kernel's first
choice to kill), and goes when every model is let go or content search is
turned off; the next load starts another.

A text search that translates the query needs the tower and the translator:
both start loading at once (``prefetch_query_translator``), and the search
box asks for them when it gets the focus (``warm_text_search``), so the
first search finds them loaded or on the way.

Before a load, the free memory is checked against the tower's size (read from
the checkpoint): with too little, the other tower is dropped if it is idle and,
failing that, the search is refused with a clear message instead of pushing the
server into swap.
"""
from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.ai import memory_release, model_process
from core.ai.embedding_models import IMAGE, TEXT, splits_into_towers, tower_bytes
from core.instance import polite
from core.search import query_translation

logger = logging.getLogger("iris")

TOWERS = (TEXT, IMAGE)
AUDIO = "audio"
TRANSLATOR = "translator"
CLAP_MODEL = "laion/clap-htsat-unfused"
MODES = ("auto", "always", "off")
MB = 2**20
CLAP_FALLBACK_BYTES = 615 * MB
TRANSLATOR_FALLBACK_BYTES = 300 * MB
# Memory a load must leave free, for the rest of the server and the page cache.
RESERVE_BYTES = 512 * MB
# A load needs a bit more than the weights: the processor, temporary buffers.
LOAD_FACTOR = 1.3
# With memory short, a tower unused this long is dropped.
PRESSURE_IDLE_SECONDS = 30.0
# The process's swap grew this much within SWAP_WINDOW_SECONDS: it is being
# paged out now. Its size alone says nothing (see the module's docstring).
SWAP_GROWTH_BYTES = 128 * MB
SWAP_WINDOW_SECONDS = 60.0
# The kernel reports tasks stalled on memory this share of the time (PSI "some", 10 s).
PRESSURE_STALL_PERCENT = 10.0
# After dropping a tower for lack of memory, the "always" choice waits this
# long before loading it again, so it does not load and drop in a loop.
RELOAD_BACKOFF_SECONDS = 600.0
CHECK_SECONDS = 15.0


class ModelUnavailable(RuntimeError):
    """The search model cannot be used now: turned off, or not enough memory."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason  # "off" | "memory" | "error"


@dataclass(frozen=True)
class Policy:
    # auto: loaded on demand | always: the text tower and the query translator
    # loaded ahead too | off: never.
    # Either of the first two keeps what is loaded while memory is free.
    mode: str = "auto"


_policy_provider: Callable[[], Policy] = Policy
_ready_upkeep: Callable[[], object] | None = None


def set_policy_provider(provider: Callable[[], Policy]) -> None:
    """Where the choice comes from (the instance settings, in the server)."""
    global _policy_provider
    _policy_provider = provider


def set_ready_upkeep(upkeep: Callable[[], object]) -> None:
    """What else a search needs kept ready with "always" (``keep_ready``)."""
    global _ready_upkeep
    _ready_upkeep = upkeep


def policy() -> Policy:
    try:
        return _policy_provider()
    except Exception:  # noqa: BLE001 - a broken settings read must not break search
        logger.exception("search model policy unreadable; using the default")
        return Policy()


# ── Memory readings ────────────────────────────────────────────────────────


def _read(path: str) -> str:
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def _meminfo(key: str) -> int | None:
    for line in _read("/proc/meminfo").splitlines():
        if line.startswith(key + ":"):
            return int(line.split()[1]) * 1024
    return None


def _cgroup_stat(key: str) -> int:
    for line in _read("/sys/fs/cgroup/memory.stat").splitlines():
        name, _, value = line.partition(" ")
        if name == key and value.strip().isdigit():
            return int(value)
    return 0


def available_bytes() -> int | None:
    """Memory a load can take without swapping: the machine's, or the container's if lower.

    The container's ``memory.current`` counts its page cache too. Inactive file
    pages are dropped before the limit makes anything swap, so they count as
    free, as MemAvailable does for the machine; otherwise a container that has
    read its library refuses a load it has room for.
    """
    values = []
    if (machine := _meminfo("MemAvailable")) is not None:
        values.append(machine)
    limit, used = _read("/sys/fs/cgroup/memory.max").strip(), _read("/sys/fs/cgroup/memory.current").strip()
    if limit.isdigit() and used.isdigit():
        held = max(0, int(used) - _cgroup_stat("inactive_file"))
        values.append(max(0, int(limit) - held))
    return min(values) if values else None


def process_swap_bytes() -> int:
    for line in _read("/proc/self/status").splitlines():
        if line.startswith("VmSwap:"):
            return int(line.split()[1]) * 1024
    return 0


_swap_seen: deque[tuple[float, int]] = deque()
_swap_lock = threading.Lock()


def swap_growth_bytes(now: float | None = None) -> int:
    """How much the process's swap grew within the last SWAP_WINDOW_SECONDS."""
    now = time.monotonic() if now is None else now
    current = process_swap_bytes()
    with _swap_lock:
        _swap_seen.append((now, current))
        while now - _swap_seen[0][0] > SWAP_WINDOW_SECONDS:
            _swap_seen.popleft()
        return max(0, current - min(seen for _, seen in _swap_seen))


def memory_stall_percent() -> float:
    """Share of the last 10 s some task waited for memory (Linux PSI); 0 if unknown."""
    for path in ("/sys/fs/cgroup/memory.pressure", "/proc/pressure/memory"):
        for line in _read(path).splitlines():
            if line.startswith("some "):
                fields = dict(part.split("=", 1) for part in line.split()[1:] if "=" in part)
                with contextlib.suppress(KeyError, ValueError):
                    return float(fields["avg10"])
    return 0.0


def memory_is_short() -> bool:
    available = available_bytes()
    return (
        (available is not None and available < 2 * RESERVE_BYTES)
        or swap_growth_bytes() > SWAP_GROWTH_BYTES
        or memory_stall_percent() > PRESSURE_STALL_PERCENT
    )


def idle_limit() -> float:
    """Seconds a loaded model may sit unused: forever while memory is free, PRESSURE_IDLE_SECONDS when short."""
    return PRESSURE_IDLE_SECONDS if memory_is_short() else math.inf


def free_memory() -> None:
    """Hand the memory of dropped models back to the system."""
    memory_release.release_freed_memory()


# ── The host ────────────────────────────────────────────────────────────────


# A search runs the text tower and the query translator at the same time
# (query_translation.encode_multilingual): two processes, sharing the cores.
_SEARCH_MODELS_AT_ONCE = 2


def search_model_threads() -> int:
    """Threads torch gets in each of the two processes a search runs at once.

    Each gets its share of the CPUs. Measured on a 4-core server: the
    translator took 294 ms with 4 threads and 396 ms with 1, for 2.2 times the
    CPU; with every core asked of two processes, their threads wait on each
    other besides.
    """
    return max(1, (os.cpu_count() or 1) // _SEARCH_MODELS_AT_ONCE)


def load_tower(model_name: str, tower: str, device: str = "cpu", half: bool = False) -> Any:
    """The tower (core/embedding_models.load_tower), run in a process of its own: its ``encode`` is forwarded.

    The text tower runs beside the translator in a search, so it gets its
    share of the cores (``search_model_threads``); the image tower keeps them all.
    """
    child = model_process.BatchingChild(
        "core.ai.embedding_models:load_tower", model_name, tower, device=device, half=half
    )
    if tower == TEXT and device == "cpu":
        child.set_threads(search_model_threads())
        if splits_into_towers(model_name):
            child.run_fastest_here("core.ai.text_encoder_runtime:faster_text_encoder")
    return child


def _query_translator() -> Any:
    child = model_process.Child(
        "core.search.query_translation:LocalTranslator", choose_precision="core.ai.precision_choice:faster_of"
    )
    child.set_threads(search_model_threads())
    return child


def _alive(model: Any) -> bool:
    """False for a model whose process ended; a model in this process is always alive."""
    return bool(getattr(model, "alive", True))


def _close(model: Any) -> None:
    """End the process of a model run in one (core/ai/model_process); nothing for any other."""
    if isinstance(model, model_process.Child):
        model.close()


class _Slot:
    def __init__(self) -> None:
        self.encoder: Any = None
        self.last_used = 0.0
        self.bytes = 0
        self.lock = threading.Lock()


class ModelHost:
    """One checkpoint on one device, shared by every library searched with it."""

    def __init__(
        self,
        model_name: str,
        device: str,
        *,
        loader: Callable[[str], Any] | None = None,
        size_of: Callable[[str], int | None] | None = None,
        split: bool | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.model_name = model_name
        self.device = device
        self._loader = loader or (lambda tower: load_tower(model_name, tower, device=device, half=True))
        self._size_of = size_of or (lambda tower: tower_bytes(model_name, tower))
        self._split = splits_into_towers(model_name) if split is None else split
        self._clock = clock
        self._slots = {tower: _Slot() for tower in TOWERS}
        self.dropped_for_memory_at = float("-inf")

    def _slot(self, tower: str) -> tuple[str, _Slot]:
        # A checkpoint that does not split serves both kinds of input whole.
        tower = tower if self._split else TEXT
        return tower, self._slots[tower]

    def get(self, tower: str) -> Any:
        """The tower's encoder, loaded if needed; raises ModelUnavailable."""
        if policy().mode == "off":
            raise ModelUnavailable("off", "A busca pelo conteúdo está desligada nas configurações de IA")
        tower, slot = self._slot(tower)
        with slot.lock:
            if slot.encoder is not None and not _alive(slot.encoder):
                slot.encoder = None  # its process ended (killed for memory): load again
            if slot.encoder is None:
                self._make_room(tower)
                try:
                    slot.encoder = self._loader(tower)
                except Exception as exc:
                    logger.exception("Could not load the %s tower of %s", tower, self.model_name)
                    raise ModelUnavailable("error", "Não foi possível carregar o modelo de busca") from exc
                slot.bytes = self._size_of(tower if self._split else IMAGE) or 0
                if not self._split:
                    slot.bytes += self._size_of(TEXT) or 0
                logger.info("search model %s: %s tower loaded", self.model_name, tower)
            slot.last_used = self._clock()
            return slot.encoder

    def _make_room(self, tower: str) -> None:
        size = self._size_of(tower) if self._split else None
        if not size:
            return
        needed = int(size * LOAD_FACTOR) + RESERVE_BYTES
        available = available_bytes()
        if available is None or available >= needed:
            return
        others = [name for name in TOWERS if name != tower]
        if self.unload(*others, idle_for=PRESSURE_IDLE_SECONDS):
            available = available_bytes()
            if available is None or available >= needed:
                return
        if _unload_idle_auxiliaries(idle_for=PRESSURE_IDLE_SECONDS):
            available = available_bytes()
            if available is None or available >= needed:
                return
        raise ModelUnavailable(
            "memory",
            f"Memória insuficiente para carregar o modelo de busca agora: precisa de cerca de "
            f"{needed // MB} MB livres e há {available // MB} MB",
        )

    def unload(self, *towers: str, idle_for: float = 0.0) -> list[str]:
        """Drop these towers (all by default) if unused for ``idle_for`` seconds.

        A tower being loaded or used right now is skipped, never waited for.
        """
        now = self._clock()
        dropped = []
        for name in towers or TOWERS:
            slot = self._slots[name]
            if not slot.lock.acquire(blocking=False):
                continue
            try:
                if slot.encoder is not None and now - slot.last_used >= idle_for:
                    _close(slot.encoder)
                    slot.encoder = None
                    slot.bytes = 0
                    dropped.append(name)
            finally:
                slot.lock.release()
        if dropped:
            free_memory()
            logger.info("search model %s: %s unloaded", self.model_name, ", ".join(dropped))
        return dropped

    def loaded(self) -> dict[str, int]:
        """The towers in memory and their approximate size in bytes (a process that ended holds none)."""
        return {
            name: slot.bytes
            for name, slot in self._slots.items()
            if slot.encoder is not None and _alive(slot.encoder)
        }


class AuxiliaryHost:
    """An auxiliary search model (CLAP audio, query translator) managed like a search tower.

    Loaded on demand, checked against available memory before loading, held under
    its slot lock while in use, and dropped on idleness, memory pressure, ``off``
    policy, or ``unload_all()``. Unlike the text tower in ``always`` mode, it is
    never eagerly pre-loaded.
    """

    def __init__(
        self,
        model_name: str,
        device: str,
        role: str,
        *,
        loader: Callable[[], Any],
        size_of: Callable[[], int | None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.model_name = model_name
        self.device = device
        self.role = role
        self._loader = loader
        self._size_of = size_of
        self._clock = clock
        self._slot = _Slot()

    def _make_room(self) -> None:
        size = self._size_of()
        if not size:
            return
        needed = int(size * LOAD_FACTOR) + RESERVE_BYTES
        available = available_bytes()
        if available is None or available >= needed:
            return
        freed = False
        for host in hosts():
            if host.unload(idle_for=PRESSURE_IDLE_SECONDS):
                freed = True
        if _unload_idle_auxiliaries(idle_for=PRESSURE_IDLE_SECONDS, exclude=self):
            freed = True
        if freed:
            available = available_bytes()
            if available is None or available >= needed:
                return
        raise ModelUnavailable(
            "memory",
            f"Memória insuficiente para carregar o modelo de busca agora: precisa de cerca de "
            f"{needed // MB} MB livres e há {available // MB} MB",
        )

    @contextlib.contextmanager
    def acquire(self) -> Iterator[Any]:
        """Load if needed and yield the model while holding its slot lock."""
        if policy().mode == "off":
            raise ModelUnavailable("off", "A busca pelo conteúdo está desligada nas configurações de IA")
        with self._slot.lock:
            if self._slot.encoder is not None and not _alive(self._slot.encoder):
                self._slot.encoder = None  # its process ended (killed for memory): load again
            if self._slot.encoder is None:
                self._make_room()
                try:
                    self._slot.encoder = self._loader()
                except Exception as exc:
                    logger.exception("Could not load %s (%s)", self.model_name, self.role)
                    raise ModelUnavailable("error", "Não foi possível carregar o modelo de busca") from exc
                self._slot.bytes = self._size_of() or 0
                logger.info("search model %s: %s loaded", self.model_name, self.role)
            self._slot.last_used = self._clock()
            try:
                yield self._slot.encoder
            finally:
                self._slot.last_used = self._clock()

    def get(self) -> Any:
        with self.acquire() as loaded:
            return loaded

    def unload(self, idle_for: float = 0.0) -> bool:
        """Drop the model if unused for ``idle_for`` seconds; skip if currently in use."""
        now = self._clock()
        if not self._slot.lock.acquire(blocking=False):
            return False
        dropped = False
        try:
            if self._slot.encoder is not None and now - self._slot.last_used >= idle_for:
                _close(self._slot.encoder)
                self._slot.encoder = None
                self._slot.bytes = 0
                dropped = True
        finally:
            self._slot.lock.release()
        if dropped:
            free_memory()
            logger.info("search model %s: %s unloaded", self.model_name, self.role)
        return dropped

    def loaded(self) -> dict[str, int]:
        encoder = self._slot.encoder
        return {self.role: self._slot.bytes} if encoder is not None and _alive(encoder) else {}


class FixedHost:
    """An encoder given from outside (tests, a shared fake): always there, never dropped."""

    def __init__(self, encoder: Any):
        self.encoder = encoder

    def get(self, _tower: str) -> Any:
        return self.encoder

    def unload(self, *_towers: str, idle_for: float = 0.0) -> list[str]:  # noqa: ARG002
        return []

    def loaded(self) -> dict[str, int]:
        return {}


# ── Every host of the process, and their upkeep ─────────────────────────────

_hosts: dict[tuple[str, str], ModelHost] = {}
_aux_hosts: dict[tuple[str, str, str], AuxiliaryHost] = {}
_hosts_lock = threading.Lock()
_reaper: threading.Thread | None = None
_TRANSLATOR_ERROR_BACKOFF_SECONDS = 300.0
_translator_error_until = 0.0


def _ensure_reaper_locked() -> None:
    global _reaper
    if _reaper is None:
        _reaper = threading.Thread(target=_reap_forever, name="iris-model-memory", daemon=True)
        _reaper.start()
        threading.Thread(target=_keep_ready_forever, name="iris-search-ready", daemon=True).start()


def _checkpoint_bytes(repo_id: str, fallback: int) -> int:
    """Size of cached weights for ``repo_id``, or ``fallback`` when not cached yet."""
    try:
        from huggingface_hub import try_to_load_from_cache

        for filename in ("model.safetensors", "pytorch_model.bin"):
            path = try_to_load_from_cache(repo_id, filename)
            if isinstance(path, str) and os.path.isfile(path):
                return os.path.getsize(path)
    except Exception:
        pass
    return fallback


def host_for(model_name: str, device: str) -> ModelHost:
    """The shared host of this checkpoint and device; a new device drops the others' (the GPU choice changed)."""
    with _hosts_lock:
        host = _hosts.get((model_name, device))
        if host is None:
            for key in [key for key in _hosts if key[1] != device]:
                _hosts.pop(key).unload()
            host = _hosts[(model_name, device)] = ModelHost(model_name, device)
        _ensure_reaper_locked()
        return host


def auxiliary_for(
    role: str,
    model_name: str,
    device: str,
    *,
    loader: Callable[[], Any],
    size_of: Callable[[], int | None],
) -> AuxiliaryHost:
    """The shared host for an auxiliary search model (CLAP audio, query translator)."""
    with _hosts_lock:
        key = (role, model_name, device)
        host = _aux_hosts.get(key)
        if host is None:
            for existing in [k for k in _aux_hosts if k[0] == role and k[1] == model_name and k[2] != device]:
                _aux_hosts.pop(existing).unload()
            host = _aux_hosts[key] = AuxiliaryHost(
                model_name, device, role, loader=loader, size_of=size_of
            )
        _ensure_reaper_locked()
        return host


class ClapText:
    """CLAP's text side, built in the model's process: a query in, its unit vector out."""

    def __init__(self, device: str):
        self.device = device
        self._processor, self._model = _load_clap(device)

    def encode_text(self, query: str) -> Any:
        import torch

        inputs = self._processor(text=[query], return_tensors="pt", padding=True).to(self.device)
        with torch.no_grad():
            vector = self._model.get_text_features(**inputs)
            vector = vector / vector.norm(dim=-1, keepdim=True)
        return vector.cpu().float().numpy().reshape(1, -1)


def _load_clap(device: str) -> tuple[Any, Any]:
    import torch
    from transformers import ClapModel, ClapProcessor

    try:
        model = ClapModel.from_pretrained(
            CLAP_MODEL, torch_dtype=torch.float32, local_files_only=True
        ).to(device).eval()
        processor = ClapProcessor.from_pretrained(CLAP_MODEL, local_files_only=True)
    except OSError:
        model = ClapModel.from_pretrained(CLAP_MODEL, torch_dtype=torch.float32).to(device).eval()
        processor = ClapProcessor.from_pretrained(CLAP_MODEL)
    return processor, model


def clap_host(device: str) -> AuxiliaryHost:
    """Managed host for the CLAP audio-text search model."""
    return auxiliary_for(
        AUDIO,
        CLAP_MODEL,
        device,
        loader=lambda: model_process.Child("core.ai.model_host:ClapText", device),
        size_of=lambda: _checkpoint_bytes(CLAP_MODEL, CLAP_FALLBACK_BYTES),
    )


def query_translator_host() -> AuxiliaryHost:
    """Managed host for the local MarianMT query translator."""
    return auxiliary_for(
        TRANSLATOR,
        query_translation.MODEL,
        "cpu",
        loader=_query_translator,
        size_of=lambda: _checkpoint_bytes(query_translation.MODEL, TRANSLATOR_FALLBACK_BYTES),
    )


def hosts() -> list[ModelHost]:
    with _hosts_lock:
        return list(_hosts.values())


def auxiliary_hosts() -> list[AuxiliaryHost]:
    with _hosts_lock:
        return list(_aux_hosts.values())


def _unload_idle_auxiliaries(*, idle_for: float = 0.0, exclude: AuxiliaryHost | None = None) -> list[str]:
    dropped = []
    for aux in auxiliary_hosts():
        if aux is exclude:
            continue
        if aux.unload(idle_for=idle_for):
            dropped.append(f"{aux.model_name}: {aux.role}")
    return dropped


def unload_all() -> list[str]:
    """Drop every loaded tower and auxiliary model now; returns what was dropped, as "model: tower"."""
    dropped = [f"{host.model_name}: {tower}" for host in hosts() for tower in host.unload()]
    for aux in auxiliary_hosts():
        if aux.unload():
            dropped.append(f"{aux.model_name}: {aux.role}")
    model_process.end_template()
    return dropped


def status() -> list[dict]:
    items = [
        {"model": host.model_name, "tower": tower, "bytes": size}
        for host in hosts()
        for tower, size in host.loaded().items()
    ]
    for aux in auxiliary_hosts():
        for role, size in aux.loaded().items():
            items.append({"model": aux.model_name, "tower": role, "bytes": size})
    return items


# When the translator was last dropped for lack of memory (see RELOAD_BACKOFF_SECONDS).
_translator_dropped_at = -math.inf
# What a model loaded ahead runs once, so a search does not pay for its first
# run (the translator imports code then; a tower's weights are only mapped by
# the load, and read from disk then): any short phrase will do.
WARM_UP_TEXT = "bom dia"


def load_text_tower_warm(host: Any) -> None:
    """Load the text tower and run it once, so the first search does not wait for its weights.

    Loading only maps the checkpoint: the weights are read from disk by the
    first run, seconds on a hard disk, and stay in memory after it.
    Raises ModelUnavailable as ``get`` does; a failed run is only logged: the
    tower is loaded, and a search runs it again.
    """
    encoder = host.get(TEXT)
    try:
        encoder.encode(WARM_UP_TEXT)
    except Exception as exc:  # noqa: BLE001 - warming must never break the load
        logger.warning("warming the text tower of %s failed: %s", getattr(host, "model_name", "?"), exc)


def _keep_translator_ready(now: float | None) -> None:
    """With "always", the query translator is kept ready beside the text tower.

    A search that translates needs both, and loading the translator only when
    it came made the first search wait for the load and for its first run,
    which reads from disk the code a translation imports the first time. It
    is loaded in the background and run once, so the first search finds it
    warm. Nothing when it is loaded, not wanted, failing, recently dropped for
    lack of memory, or when memory does not hold it.
    """
    translator = _translator_wanted()
    if translator is None:
        return
    clock = translator._clock() if now is None else now
    if clock - _translator_dropped_at < RELOAD_BACKOFF_SECONDS:
        return
    available = available_bytes()
    if available is not None and available < _bytes_to_load(None, translator):
        return

    def warm() -> None:
        with _query_translator_session() as loaded:
            if loaded is not None:
                loaded.translate(WARM_UP_TEXT)

    _in_background(TRANSLATOR, warm)


def reap(now: float | None = None) -> None:
    """One round of upkeep: drop what the choice or short memory say to drop.

    Idleness alone drops nothing: while memory is free, a loaded model stays.
    """
    chosen = policy()
    short = memory_is_short()
    for host in hosts():
        clock = host._clock() if now is None else now
        if chosen.mode == "off":
            host.unload()
        elif short:
            if host.unload(idle_for=PRESSURE_IDLE_SECONDS):
                host.dropped_for_memory_at = clock
        elif (chosen.mode == "always" and TEXT not in host.loaded()
              and clock - host.dropped_for_memory_at >= RELOAD_BACKOFF_SECONDS):
            # Kept ready for the first search; a failure is retried next round.
            # Only a missing tower is loaded: touching a loaded one would make it
            # look in use and never idle enough to give way when memory runs short.
            with contextlib.suppress(ModelUnavailable):
                load_text_tower_warm(host)
    global _translator_dropped_at
    for aux in auxiliary_hosts():
        if chosen.mode == "off":
            aux.unload()
        elif short:
            was_translator = TRANSLATOR in aux.loaded()
            if aux.unload(idle_for=PRESSURE_IDLE_SECONDS) and was_translator:
                _translator_dropped_at = aux._clock() if now is None else now
    if chosen.mode == "always" and not short and hosts():
        _keep_translator_ready(now)
    if chosen.mode == "off":
        model_process.end_template()
    # Short memory leaves the template alone: ended, its libraries' file pages
    # leave memory first under pressure, and on a hard disk the next import
    # read them back in about a minute. Idle it holds little (its own memory
    # goes to swap), and the kernel kills it before any model.


@contextlib.contextmanager
def _query_translator_session() -> Iterator[tuple | None]:
    global _translator_error_until
    host = query_translator_host()
    if host._clock() < _translator_error_until:
        yield None
        return
    try:
        with host.acquire() as loaded:
            _translator_error_until = 0.0
            yield loaded
    except ModelUnavailable as exc:
        if exc.reason == "error":
            _translator_error_until = host._clock() + _TRANSLATOR_ERROR_BACKOFF_SECONDS
        yield None


query_translation.set_model_provider(_query_translator_session)


def _watch_template() -> None:
    with _hosts_lock:
        _ensure_reaper_locked()  # it ends the template when content search is turned off


# What the model processes import before reading weights, imported once in the
# template they are forked from (core/ai/model_process); none of it runs torch.
model_process.warm_in_template((
    "torch",
    "transformers",
    *(f"transformers:{name}" for name in (
        "AutoConfig", "AutoProcessor", "AutoTokenizer",
        "SiglipTextModel", "SiglipVisionModel", "Siglip2TextModel", "Siglip2VisionModel",
        "CLIPTextModelWithProjection", "CLIPVisionModelWithProjection",
        "MarianMTModel", "MarianTokenizer", "ClapModel", "ClapProcessor",
    )),
    "core.ai.embedding_models",
    "core.search.query_translation",
    "onnxruntime",
    "tokenizers",
    "core.search.phrase_encoder",
))
# Optional packages a library imports only when installed, that no model here
# uses: triton (torch's GPU compiler, reached through transformers' masking
# helpers) and scikit-learn with scipy (transformers' candidate generation).
# On a hard disk they were about a sixth of a cold start's reads.
model_process.keep_out_of_template(("triton", "sklearn"))
model_process.on_template_start(_watch_template)
# A child waits on the template: from now on it is that child's work, at the normal disk priority.
model_process.on_first_fork(lambda pid: polite.set_idle_io(pid, idle=False))


def warm_template_in_background() -> bool:
    """Start the template now, at the idle disk priority, so the first search does not wait for its imports.

    On a hard disk those imports are thousands of small reads that took most
    of a minute cold; at the idle class they give way to everything else, and
    a search that needs a model first takes the idle class off (see
    ``on_first_fork``). Nothing when content search is off. True if started.
    """
    if policy().mode == "off":
        return False
    return model_process.start_template(prepare=polite.set_idle_io) is not None


# ── Loading ahead of the search ─────────────────────────────────────────────

_prefetch_lock = threading.Lock()
_prefetching: set[str] = set()


def _in_background(key: str, work: Callable[[], None]) -> bool:
    """Run ``work`` in a thread unless one for ``key`` still runs; True if started."""
    with _prefetch_lock:
        if key in _prefetching:
            return False
        _prefetching.add(key)

    def run() -> None:
        try:
            work()
        except ModelUnavailable:
            pass  # the search that needs it says why
        except Exception:  # noqa: BLE001 - loading ahead must never break anything
            logger.exception("loading %s ahead failed", key)
        finally:
            with _prefetch_lock:
                _prefetching.discard(key)

    threading.Thread(target=run, name=f"iris-model-ahead-{key}", daemon=True).start()
    return True


def _bytes_to_load(host: Any, translator: AuxiliaryHost) -> int:
    """Memory the text tower (if not loaded) and the translator need together."""
    needed = 0
    if isinstance(host, ModelHost) and TEXT not in host.loaded():
        tower = host._size_of(TEXT) if host._split else None
        needed += int((tower or 0) * LOAD_FACTOR)
    needed += int((translator._size_of() or 0) * LOAD_FACTOR)
    return needed + RESERVE_BYTES


def _translator_wanted(text: str | None = None) -> AuxiliaryHost | None:
    """The translator's host when it is to be loaded now, None when it is loaded or not needed."""
    if not query_translation.enabled() or policy().mode == "off":
        return None
    if text is not None and query_translation.cached(text):
        return None  # the search will not ask the model
    translator = query_translator_host()
    if translator.loaded() or translator._clock() < _translator_error_until:
        return None
    return translator


def prefetch_query_translator(host: Any, text: str | None = None) -> bool:
    """Start loading the query translator beside the text tower; True if started.

    Loading one after the other made the first search wait for both, one
    after the other. Both are loaded at once only if memory holds both: with
    less, the translator waits for the tower as before, and its own memory
    check decides.
    """
    translator = _translator_wanted(text)
    if translator is None:
        return False
    available = available_bytes()
    if available is not None and available < _bytes_to_load(host, translator):
        return False

    def load() -> None:
        with _query_translator_session():
            pass

    return _in_background(TRANSLATOR, load)


def warm_text_search(host: Any, *, translate: bool = True) -> bool:
    """Start loading what a text search needs, in the background; True if anything started.

    Nothing when content search is off, everything is loaded already, or memory
    is short; it never raises: the search itself reports why it cannot run.
    """
    if host is None or policy().mode == "off" or memory_is_short():
        return False
    started = False
    if isinstance(host, ModelHost) and TEXT not in host.loaded():
        started = _in_background(f"{TEXT}:{host.model_name}", lambda: load_text_tower_warm(host))
    if translate:
        started = prefetch_query_translator(host) or started
    return started


def keep_ready() -> None:
    """One round of keeping what else a search needs ready, with "always" and unless memory is short."""
    if _ready_upkeep is not None and policy().mode == "always" and not memory_is_short():
        _ready_upkeep()


def _keep_ready_forever() -> None:
    """``keep_ready`` in a thread of its own: ``reap`` waits for the models it
    loads, up to minutes on a hard disk, and the files would be lost meanwhile."""
    while True:
        time.sleep(CHECK_SECONDS)
        try:
            keep_ready()
        except Exception:  # noqa: BLE001 - upkeep must outlive one bad round
            logger.exception("keeping the search files ready failed")


def _reap_forever() -> None:
    while True:
        time.sleep(CHECK_SECONDS)
        try:
            reap()
        except Exception:  # noqa: BLE001 - upkeep must outlive one bad round
            logger.exception("search model upkeep failed")


class PhraseEncoderService:
    """The phrase encoder (core/search/phrase_encoder) as built in its model process.

    ONNX Runtime runs a call on the calling thread (one intra-op thread), so a
    call runs on one of two threads here: one at normal priority for searches,
    one made polite (core/instance/polite) for background indexing, as the
    server's own threads were before the encoder moved out.
    """

    def __init__(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        from core.instance.polite import make_current_thread_polite
        from core.search.phrase_encoder import PhraseEncoder

        self._encoder = PhraseEncoder()
        self._normal = ThreadPoolExecutor(max_workers=1, thread_name_prefix="phrases")
        self._polite = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="phrases-polite", initializer=make_current_thread_polite
        )

    def encode(self, texts: list[str], polite: bool = False) -> Any:
        pool = self._polite if polite else self._normal
        return pool.submit(self._encoder.encode, texts).result()


def _thread_is_polite() -> bool:
    """Whether the calling thread runs below normal CPU priority (background work)."""
    try:
        return os.getpriority(os.PRIO_PROCESS, threading.get_native_id()) > 0
    except (AttributeError, OSError):
        return False


class PhraseEncoderProcess:
    """The phrase encoder run in a model process, for the server.

    Loaded at the first encode, kept while memory is free, ended by ``unload``
    (core/ai/model_process): what ONNX Runtime and its tokenizer held leaves
    with the process. Texts go a batch per call, so a search waits behind one
    batch of background work at most, as it did in the server's process; a
    caller running polite (background indexing) is served at low priority.
    """

    def __init__(
        self, start: Callable[[], Any] | None = None, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._start = start or (lambda: model_process.Child("core.ai.model_host:PhraseEncoderService"))
        self._clock = clock
        self._child: Any = None
        self._lock = threading.Lock()
        self._last_use = clock()

    @property
    def loaded(self) -> bool:
        with self._lock:
            return self._child is not None and _alive(self._child)

    def idle_seconds(self) -> float:
        return self._clock() - self._last_use

    def _encoder(self) -> Any:
        with self._lock:
            if self._child is None or not _alive(self._child):
                self._child = self._start()
            return self._child

    def unload(self) -> None:
        with self._lock:
            child, self._child = self._child, None
        if child is not None:
            close = getattr(child, "close", None)
            if close is not None:
                close()

    def encode(self, texts: Sequence[str]) -> Any:
        import numpy as np

        from core.search import phrase_encoder

        items = list(texts)
        polite = _thread_is_polite()
        batch = max(phrase_encoder.BATCH, 1)
        parts = []
        for start in range(0, len(items), batch):
            parts.append(self._encode_batch(items[start:start + batch], polite))
            self._last_use = self._clock()
        if not parts:
            return np.zeros((0, phrase_encoder.DIMENSION), dtype=np.float32)
        return np.concatenate(parts)

    def _encode_batch(self, texts: list[str], polite: bool) -> Any:
        try:
            return self._encoder().encode(texts, polite)
        except model_process.ChildDied:
            logger.warning("phrase encoder process ended; loading it again")
            return self._encoder().encode(texts, polite)
