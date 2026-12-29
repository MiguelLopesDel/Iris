"""The GPU runtime a machine needs, downloaded on demand instead of shipped in the image.

The image carries the CPU build of torch. A GPU build is large (an AMD one is a
5 GB download, 23 GB unpacked) and serves only the machines that have that
GPU, and the newest build does not always serve an older GPU: the rocBLAS of
torch for ROCm 6.4 and later has no kernels for gfx900 (Vega), so a Vega needs
torch for ROCm 6.3. So the hardware is read here, the runtime that serves it
is chosen from ``RUNTIMES``, downloaded once into the data folder, checked
against the hash the package index publishes, and unpacked without the GPU
kernels of every other architecture. The model processes
(core/ai/model_process) then import torch from it.

The hardware is read from sysfs, without torch: importing torch to answer
would leave it in the server process.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import html
import io
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import urllib.request
import zlib
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

_logger = logging.getLogger(__name__)

RUNTIMES_DIR = Path("data") / "runtimes"
_MARKER = "runtime.json"
_KFD_NODES = Path("/sys/class/kfd/kfd/topology/nodes")
_GFX_TOKEN = re.compile(r"gfx[0-9a-f]{3,4}")
_SHARED_LIBRARY = re.compile(r"\.so(\.\d+)*$")
# How far from the end of a wheel its end-of-directory records can start: the
# zip format bounds the trailing comment at 64 KiB (a format limit, not tuning).
_EOCD_SEARCH = 65536 + 22 + 56 + 20
# APUs whose SDMA copy engine hangs under ROCm: on a gfx902 APU loading a
# model's weights stalled in "ring sdma0 timeout", the GPU reset that followed
# left it broken, and a second reset locked a CPU core for good. A hardware
# fact, not tuning.
_UNSTABLE_SDMA = frozenset({"gfx902", "gfx909", "gfx90c"})
_CHECKED = "check.json"
_CHECK_VERSION = 2  # 1: a 64x64 product, which did not expose the SDMA hang
# How much longer than the CPU the GPU may take to load and run the same model
# before the check gives up on it: a tolerance on a measurement (the GPU reads
# the weights the CPU read just before, from the page cache, so it is normally
# faster), not a tuning number.
_GPU_SLACK = 3.0
_status: dict = {"state": "idle"}
_lock = threading.Lock()


@dataclass(frozen=True)
class Runtime:
    """One downloadable torch build and the AMD architectures its kernels cover."""

    name: str
    index_url: str
    packages: tuple[str, ...]  # "torch==2.9.1+rocm6.3", matched as name and version
    archs: frozenset[str]  # architectures with their own kernels in the build
    # Architectures run as another one the build has kernels for, through
    # HSA_OVERRIDE_GFX_VERSION (an APU of the same family as a supported GPU).
    stand_ins: dict[str, str]


# Compatibility facts, checked in each package's file list (rocBLAS kernels
# under torch/lib/rocblas/library), newest first: a machine gets the first
# build that covers its GPU. Not tuning numbers.
RUNTIMES: tuple[Runtime, ...] = (
    Runtime(
        name="rocm7.2-torch2.14.1",
        index_url="https://download.pytorch.org/whl/rocm7.2",
        packages=("torch==2.14.1+rocm7.2", "torchvision==0.29.1+rocm7.2"),
        archs=frozenset({"gfx908", "gfx90a", "gfx942", "gfx950", "gfx1030", "gfx1100", "gfx1101",
                         "gfx1102", "gfx1150", "gfx1151", "gfx1200", "gfx1201"}),
        stand_ins={},
    ),
    Runtime(
        name="rocm6.3-torch2.9.1",
        index_url="https://download.pytorch.org/whl/rocm6.3",
        packages=("torch==2.9.1+rocm6.3", "torchvision==0.24.1+rocm6.3"),
        archs=frozenset({"gfx900", "gfx906", "gfx908", "gfx90a", "gfx942", "gfx1030", "gfx1100",
                         "gfx1101", "gfx1102"}),
        # Vega APUs (Raven Ridge / Picasso, Renoir / Cezanne) run gfx900 code.
        stand_ins={"gfx902": "gfx900", "gfx909": "gfx900", "gfx90c": "gfx900"},
    ),
)


@dataclass(frozen=True)
class Choice:
    runtime: Runtime
    gpu_arch: str  # what the hardware is
    kernel_arch: str  # whose kernels it runs


def amd_gpus(nodes: Path = _KFD_NODES) -> list[str]:
    """The gfx architecture of each AMD GPU this process may use ("gfx902").

    A container without the GPU's device still sees its node, but the driver
    refuses to describe it: that GPU cannot be used from here.
    """
    found = []
    for properties in sorted(nodes.glob("*/properties")):
        try:
            text = properties.read_text()
        except OSError:
            continue
        fields = dict(line.split(maxsplit=1) for line in text.splitlines() if " " in line)
        version = int(fields.get("gfx_target_version", "0"))
        if version:  # 0 is a CPU node
            major, minor, step = version // 10000, version // 100 % 100, version % 100
            found.append(f"gfx{major}{minor:x}{step:x}")
    return found


def disabled() -> bool:
    """IRIS_GPU_RUNTIME=off: never download or use a GPU runtime (the tests set it too)."""
    return os.environ.get("IRIS_GPU_RUNTIME", "").strip().lower() == "off"


def choose(archs: list[str]) -> Choice | None:
    """The newest runtime with kernels for one of ``archs``, natively or through a stand-in."""
    if disabled():
        return None
    for runtime in RUNTIMES:
        for arch in archs:
            if arch in runtime.archs:
                return Choice(runtime, arch, arch)
            if arch in runtime.stand_ins:
                return Choice(runtime, arch, runtime.stand_ins[arch])
    return None


def _override(kernel_arch: str) -> str:
    """HSA_OVERRIDE_GFX_VERSION for ``kernel_arch``: "gfx900" -> "9.0.0", "gfx90a" -> "9.0.10"."""
    digits = kernel_arch.removeprefix("gfx")
    return f"{int(digits[:-2])}.{int(digits[-2], 16)}.{int(digits[-1], 16)}"


def wanted(member: str, kernel_arch: str) -> bool:
    """Whether a file of the package is unpacked: GPU kernels of other architectures are not.

    Shared libraries are always kept, whatever their name says: torch links
    them at load time.
    """
    name = member.rsplit("/", 1)[-1]
    if _SHARED_LIBRARY.search(name):  # not "Kernels.so-000-gfx1030.hsaco", a kernel file
        return True
    tokens = _GFX_TOKEN.findall(name)
    return not tokens or any(token == kernel_arch for token in tokens)


def _wheel_urls(runtime: Runtime) -> list[str]:
    """The URL of each package's wheel for this Python, from the package index."""
    tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    out = []
    for spec in runtime.packages:
        name, version = spec.split("==")
        page = urllib.request.urlopen(f"{runtime.index_url}/{name}/", timeout=60).read().decode()
        for href in (html.unescape(h) for h in re.findall(r'href="([^"]+)"', page)):
            url = href.split("#")[0]
            file = url.rsplit("/", 1)[-1].replace("%2B", "+")
            if file.startswith(f"{name}-{version}-{tag}-{tag}-") and "x86_64" in file:
                out.append(f"https://download.pytorch.org{url}" if url.startswith("/") else url)
                break
        else:
            raise LookupError(f"{spec} has no wheel for {tag} in {runtime.index_url}")
    return out


@dataclass(frozen=True)
class _Member:
    name: str
    header_offset: int  # where its local header starts in the wheel
    compressed: int
    method: int  # 0 stored, 8 deflate
    flags: int = 0
    zip64: bool = False


def _get(url: str, start: int, end: int):
    """The bytes ``start``..``end`` (inclusive) of ``url``: always a closed range, never "to the end"."""
    request = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}"})
    response = urllib.request.urlopen(request, timeout=60)
    if response.status != 206:
        response.close()
        raise OSError(f"{url.rsplit('/', 1)[-1]}: the server does not send parts of a file")
    return response


def _read(url: str, start: int, end: int) -> bytes:
    with _get(url, start, end) as response:
        return response.read()


def _members(url: str) -> tuple[list[_Member], int]:
    """The wheel's file list, read from its central directory at the end: no other byte is fetched."""
    with _get(url, 0, 0) as response:
        size = int(response.headers["Content-Range"].rsplit("/", 1)[1])
    tail = _read(url, max(0, size - _EOCD_SEARCH), size - 1)
    at = tail.rfind(b"PK\x06\x06")  # zip64 end of central directory: wheels past 4 GB
    if at >= 0:
        cd_size, cd_offset = struct.unpack("<QQ", tail[at + 40 : at + 56])
    else:
        at = tail.rfind(b"PK\x05\x06")
        cd_size, cd_offset = struct.unpack("<II", tail[at + 12 : at + 20])
    directory = _read(url, cd_offset, cd_offset + cd_size - 1)
    found, pos = [], 0
    while directory[pos : pos + 4] == b"PK\x01\x02":
        flags, method = struct.unpack("<HH", directory[pos + 8 : pos + 12])
        compressed = struct.unpack("<I", directory[pos + 20 : pos + 24])[0]
        uncompressed = struct.unpack("<I", directory[pos + 24 : pos + 28])[0]
        name_len, extra_len, comment_len = struct.unpack("<HHH", directory[pos + 28 : pos + 34])
        offset = struct.unpack("<I", directory[pos + 42 : pos + 46])[0]
        name = directory[pos + 46 : pos + 46 + name_len].decode()
        extra = directory[pos + 46 + name_len : pos + 46 + name_len + extra_len]
        # zip64: the values that did not fit in 32 bits follow, in this order
        wide = [v for v in (uncompressed, compressed, offset) if v == 0xFFFFFFFF]
        if wide:
            values = iter(_zip64_values(extra, len(wide)))
            uncompressed = next(values) if uncompressed == 0xFFFFFFFF else uncompressed
            compressed = next(values) if compressed == 0xFFFFFFFF else compressed
            offset = next(values) if offset == 0xFFFFFFFF else offset
        found.append(_Member(name, offset, compressed, method, flags, bool(wide)))
        pos += 46 + name_len + extra_len + comment_len
    return found, cd_offset


def _zip64_values(extra: bytes, count: int) -> tuple[int, ...]:
    pos = 0
    while pos + 4 <= len(extra):
        tag, size = struct.unpack("<HH", extra[pos : pos + 4])
        if tag == 1:
            return struct.unpack(f"<{count}Q", extra[pos + 4 : pos + 4 + 8 * count])
        pos += 4 + size
    raise ValueError("zip64 member without its sizes")


def _record(url: str, members: list[_Member], directory_at: int) -> dict[str, str]:
    """path -> sha256 (hex) of every file, from the wheel's RECORD."""
    record = next(m for m in members if m.name.endswith(".dist-info/RECORD"))
    hashes = {}
    # A CSV file: some packages quote every path.
    for row in csv.reader(io.StringIO(_member_bytes(url, record, members, directory_at).decode())):
        if len(row) != 3:
            continue
        path, digest, _size = row
        if digest.startswith("sha256="):
            raw = base64.urlsafe_b64decode(digest[7:] + "=" * (-len(digest[7:]) % 4))
            hashes[path] = raw.hex()
    return hashes


def _member_bytes(url: str, member: _Member, members: list[_Member], directory_at: int) -> bytes:
    out = bytearray()
    ordered = sorted(m.header_offset for m in members) + [directory_at]
    end = ordered[ordered.index(member.header_offset) + 1]
    for _member, chunk in _stream_span(url, [member], end):
        out.extend(chunk)
    return bytes(out)


def _spans(members: list[_Member], directory_at: int, keep: Callable[[_Member], bool]) -> list[tuple[list[_Member], int]]:
    """Runs of neighbouring files to keep, each with the offset where it ends: one request per run.

    A run ends where the next file's header starts (or the central directory,
    after the last file), so a request asks for exactly the run's bytes.
    """
    ordered = sorted(members, key=lambda m: m.header_offset)
    runs: list[tuple[list[_Member], int]] = []
    current: list[_Member] = []
    for member in ordered:
        if keep(member):
            current.append(member)
        elif current:
            runs.append((current, member.header_offset))
            current = []
    if current:
        runs.append((current, directory_at))
    return runs


class _Reader:
    """Exact reads over one HTTP response."""

    def __init__(self, response) -> None:
        self._response = response
        self._buffer = bytearray()

    def take(self, size: int):
        """Yield the next ``size`` bytes in the pieces they arrive in."""
        while size:
            if not self._buffer:
                self._buffer.extend(self._response.read1() or b"")
                if not self._buffer:
                    raise OSError("the package ended early")
            piece = bytes(self._buffer[:size])
            del self._buffer[: len(piece)]
            size -= len(piece)
            yield piece

    def read(self, size: int) -> bytes:
        return b"".join(self.take(size))


def _stream_span(url: str, run: list[_Member], end: int):
    """(member, unpacked bytes) for the files of one run, fetched in a single request up to ``end``."""
    with _get(url, run[0].header_offset, end - 1) as response:
        reader = _Reader(response)
        for member in run:
            header = reader.read(30)
            if header[:4] != b"PK\x03\x04":
                raise ValueError(f"{member.name}: not where the directory says")
            name_len, extra_len = struct.unpack("<HH", header[26:30])
            reader.read(name_len + extra_len)
            inflate = zlib.decompressobj(-zlib.MAX_WBITS) if member.method == 8 else None
            for chunk in reader.take(member.compressed):
                yield member, inflate.decompress(chunk) if inflate else chunk
            if inflate:
                yield member, inflate.flush()
            if member.flags & 0x08:  # a data descriptor follows the data
                reader.read(24 if member.zip64 else 16)


def install(choice: Choice, root: Path = RUNTIMES_DIR) -> Path:
    """Fetch the files of ``choice`` this GPU uses into ``root/<name>``; returns that folder.

    Only the needed files leave the server (asked for by byte range), so the
    GPU kernels of other architectures are never downloaded: for a Vega, about
    3 GB of a 5 GB package. Each file is checked against the sha256 the
    package's own RECORD lists; the RECORD comes over HTTPS from the index.
    """
    final = root / choice.runtime.name
    if (final / _MARKER).exists():
        return final
    work = root / f"{choice.runtime.name}.partial"
    shutil.rmtree(work, ignore_errors=True)  # an attempt cut short: a download, never a library
    site = (work / "site").resolve()
    site.mkdir(parents=True)

    def keep(member: _Member) -> bool:
        # RECORD lists no hash of itself, and imports never read it.
        return (not member.name.endswith("/") and not member.name.endswith(".dist-info/RECORD")
                and wanted(member.name, choice.kernel_arch))

    plans = []
    for url in _wheel_urls(choice.runtime):
        members, directory_at = _members(url)
        plans.append((url, _spans(members, directory_at, keep), _record(url, members, directory_at)))
    _status.update(state="downloading", runtime=choice.runtime.name, done=0,
                   total=sum(m.compressed for _u, runs, _r in plans for run, _end in runs for m in run))
    for url, runs, record in plans:
        for run, end in runs:
            _write_run(url, run, end, site, record)
    (work / _MARKER).write_text(json.dumps({
        "runtime": choice.runtime.name, "gpu_arch": choice.gpu_arch, "kernel_arch": choice.kernel_arch,
        "packages": list(choice.runtime.packages),
    }))
    os.replace(work, final)
    return final


def _write_run(url: str, run: list[_Member], end: int, site: Path, record: dict[str, str]) -> None:
    """Write one run's files under ``site``, each checked against RECORD before the next starts."""
    current, out, digest = None, None, None

    def finish() -> None:
        out.close()
        if digest.hexdigest() != record.get(current.name):
            raise ValueError(f"{current.name}: hash does not match the package's RECORD")
        _status["done"] += current.compressed

    try:
        for member, chunk in _stream_span(url, run, end):
            if member is not current:
                if current is not None:
                    finish()
                target = (site / member.name).resolve()
                if site not in target.parents:
                    raise ValueError(f"{member.name}: outside the runtime folder")
                target.parent.mkdir(parents=True, exist_ok=True)
                current, out, digest = member, target.open("wb"), hashlib.sha256()
            digest.update(chunk)
            out.write(chunk)
        if current is not None:
            finish()
    finally:
        if out is not None and not out.closed:
            out.close()


def environment(folder: Path, kernel_arch: str, gpu_arch: str) -> dict[str, str]:
    """What a Python needs to import torch from the runtime in ``folder``."""
    env = {"PYTHONPATH": str(folder / "site")}
    if kernel_arch != gpu_arch:
        env["HSA_OVERRIDE_GFX_VERSION"] = _override(kernel_arch)
    if gpu_arch in _UNSTABLE_SDMA:
        # Copies go through shader kernels instead of the SDMA engine.
        env["HSA_ENABLE_SDMA"] = "0"
    return env


def _check_environment(folder: Path, choice: Choice) -> dict[str, str]:
    env = dict(os.environ)
    extra = environment(folder, choice.kernel_arch, choice.gpu_arch)
    project = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [project, extra.pop("PYTHONPATH"), env.get("PYTHONPATH")]))
    env.update(extra)
    return env


class _Lines:
    """The lines a child prints, each awaited with its own deadline."""

    def __init__(self, process: subprocess.Popen) -> None:
        self._process = process
        self._lines: list[str] = []
        self._ready = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self._process.stdout:
            with self._ready:
                self._lines.append(line.strip())
                self._ready.notify_all()
        with self._ready:
            self._lines.append("")  # end of output
            self._ready.notify_all()

    def next(self, timeout: float | None) -> str | None:
        """The next line, "" at the end, None when ``timeout`` passed first."""
        with self._ready:
            if not self._ready.wait_for(lambda: self._lines, timeout):
                return None
            return self._lines.pop(0)


def _command(*args: str) -> list[str]:
    """A check child: this module run by the Python the server runs on."""
    return [sys.executable, "-m", "core.ai.gpu_runtime", *args]


def _stop(process: subprocess.Popen) -> None:
    # A process stuck inside the GPU driver may not die; it is never waited on.
    process.kill()


def check(folder: Path, choice: Choice, loader: str, model_name: str) -> dict:
    """Load ``model_name``'s text tower on the GPU in a separate Python, then ask a fresh one to compute.

    ``loader`` is the "module:function" that builds a tower, called as
    ``function(model_name, "text", device=..., half=...)``; it is imported
    only in the child.

    The first child loads the tower on the CPU and encodes a query, then does
    the same on the GPU: the GPU must finish within ``_GPU_SLACK`` times what
    the CPU took, and give the same vector. A second, fresh child then has to
    start the GPU and multiply within the same slack of the first one's start
    (its own start and imports, which do not touch the GPU, have no deadline):
    a GPU left broken by a reset during the load fails here. The result is
    saved, so a GPU that failed is never tried again on its own.
    """
    env = _check_environment(folder, choice)
    process = subprocess.Popen(
        _command("probe", loader, model_name),
        env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    lines = _Lines(process)
    cpu = lines.next(None)  # loading on the CPU has no deadline: it reads from disk
    if not cpu or not cpu.startswith("cpu "):
        _stop(process)
        # The model is not on disk yet, or the runtime does not import: not
        # the GPU's fault, so nothing is recorded and the next start tries again.
        return {"result": "unavailable", "reason": "the model did not load on the CPU"}
    cpu_seconds = cpu.split()[1]
    gpu = lines.next(float(cpu_seconds) * _GPU_SLACK)
    if gpu is None or not gpu.startswith("gpu "):
        _stop(process)
        reason = "the GPU did not load the model in time" if gpu is None else "the GPU failed to run the model"
        return _save_outcome(folder, {"result": "rejected", "reason": reason})
    _phase, similarity, init, name = gpu.split(" ", 3)
    process.wait()
    if float(similarity) < _SAME_VECTOR:
        return _save_outcome(folder, {"result": "rejected", "reason": f"the GPU's vector differs ({similarity})"})
    again = subprocess.Popen(
        _command("alive"),
        env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    replies = _Lines(again)
    imported = replies.next(None)
    answer = replies.next(max(float(init), 1e-3) * _GPU_SLACK) if imported == "imported" else None
    if answer != "alive":
        _stop(again)
        return _save_outcome(folder, {"result": "rejected", "reason": "the GPU stopped answering after the load"})
    return _save_outcome(folder, {"result": "passed", "device": name})


# Cosine similarity below which the GPU's vector is not the CPU's (half
# precision moves it by about 1e-3): a measurement tolerance.
_SAME_VECTOR = 0.99


def _save_outcome(folder: Path, outcome: dict) -> dict:
    outcome = {**outcome, "check_version": _CHECK_VERSION}
    (folder / _CHECKED).write_text(json.dumps(outcome))
    return outcome


def _probe_main(loader: str, model_name: str) -> None:
    """Child of ``check``: load and encode on the CPU, then on the GPU, reported line by line.

    Nothing touches the GPU before the CPU line is printed: the parent's
    deadline covers every GPU call, starting it included.
    """
    import importlib
    import time

    import torch

    module, _, function = loader.partition(":")
    load_tower = getattr(importlib.import_module(module), function)

    query = ["cachorro correndo na praia"]
    started = time.monotonic()
    on_cpu = load_tower(model_name, "text", device="cpu").encode(query)
    print(f"cpu {time.monotonic() - started:.3f}", flush=True)
    started = time.monotonic()
    torch.zeros(1, device="cuda")
    torch.cuda.synchronize()
    init = time.monotonic() - started
    on_gpu = load_tower(model_name, "text", device="cuda", half=True).encode(query)
    torch.cuda.synchronize()
    a, b = torch.as_tensor(on_cpu).float().flatten(), torch.as_tensor(on_gpu).float().flatten()
    similarity = float(torch.nn.functional.cosine_similarity(a, b, dim=0))
    print(f"gpu {similarity:.5f} {init:.3f} {torch.cuda.get_device_name(0)}", flush=True)


def _alive_main() -> None:
    import torch

    print("imported", flush=True)
    a = torch.randn(64, 64, device="cuda")
    torch.cuda.synchronize()
    assert torch.allclose((a @ a).cpu(), a.cpu() @ a.cpu(), atol=1e-3)
    print("alive", flush=True)


def checked(folder: Path) -> dict | None:
    """The saved outcome of the current check for the runtime in ``folder``, or None."""
    path = folder / _CHECKED
    if not path.exists():
        return None
    outcome = json.loads(path.read_text())
    return outcome if outcome.get("check_version") == _CHECK_VERSION else None


def installed(root: Path = RUNTIMES_DIR) -> dict | None:
    """The runtime installed for this machine's GPU, or None (no GPU, none needed, not downloaded)."""
    choice = choose(amd_gpus())
    if choice is None:
        return None
    marker = root / choice.runtime.name / _MARKER
    if not marker.exists():
        return None
    outcome = checked(marker.parent)
    if not outcome or outcome["result"] != "passed":
        return None  # downloaded but not checked, or the GPU failed the check
    return {**json.loads(marker.read_text()), "device": outcome.get("device"), "folder": str(marker.parent)}


def child_environment(root: Path = RUNTIMES_DIR) -> dict[str, str]:
    """Variables for a model process to use the installed runtime; empty without one."""
    found = installed(root)
    if not found:
        return {}
    return environment(Path(found["folder"]), found["kernel_arch"], found["gpu_arch"])


def status() -> dict:
    """What the administrator sees: the runtime this machine needs and where its download is."""
    if disabled():
        return {"state": "disabled"}
    choice = choose(amd_gpus())
    if choice is None:
        return {"state": "not_needed"}
    found = installed()
    if found:
        return {"state": "ready", "runtime": found["runtime"], "gpu_arch": found["gpu_arch"]}
    outcome = checked(RUNTIMES_DIR / choice.runtime.name)
    if outcome and outcome["result"] == "rejected":
        return {"state": "rejected", "runtime": choice.runtime.name, "gpu_arch": choice.gpu_arch,
                "reason": outcome["reason"]}
    with _lock:
        return {"runtime": choice.runtime.name, "gpu_arch": choice.gpu_arch, **_status}


def ensure_in_background(on_ready: Callable[[], None], loader: str, model_name: str) -> bool:
    """Download and check the runtime this machine's GPU needs, once; ``on_ready`` runs when it is usable.

    False when nothing is to be done: no supported GPU, a runtime already
    checked (passed or rejected: a GPU that failed is never tried again on
    its own), or work already running.
    """
    choice = choose(amd_gpus())
    if choice is None or installed() is not None:
        return False
    folder = RUNTIMES_DIR / choice.runtime.name
    if (checked(folder) or {}).get("result") == "rejected":
        return False
    with _lock:
        if _status.get("state") in {"downloading", "checking", "listing"}:
            return False
        _status.clear()
        _status.update(state="listing", runtime=choice.runtime.name)

    def run() -> None:
        try:
            install(choice)
            with _lock:
                _status.update(state="checking")
            outcome = check(folder, choice, loader, model_name)
        except Exception as exc:  # noqa: BLE001 - offline, disk full
            _logger.warning("gpu runtime %s not installed: %s", choice.runtime.name, exc)
            with _lock:
                _status.update(state="failed", error=f"{type(exc).__name__}: {exc}"[:300])
            return
        with _lock:
            _status.clear()
            _status.update(state=outcome["result"], runtime=choice.runtime.name, reason=outcome.get("reason"))
        if outcome["result"] == "passed":
            on_ready()
        else:
            _logger.warning("gpu runtime %s not used: %s", choice.runtime.name, outcome.get("reason"))

    threading.Thread(target=run, name="iris-gpu-runtime", daemon=True).start()
    return True


def main() -> None:
    choice = choose(amd_gpus())
    if choice is None:
        print("no GPU here that a downloadable runtime serves")
        return
    print(json.dumps({**asdict(choice), "runtime": choice.runtime.name}, default=sorted))
    if sys.argv[1:] == ["install"]:
        print(install(choice))


if __name__ == "__main__":
    if sys.argv[1:2] == ["probe"]:
        _probe_main(sys.argv[2], sys.argv[3])
    elif sys.argv[1:2] == ["alive"]:
        _alive_main()
    else:
        main()
