import base64
import hashlib
import io
import random
import zipfile
from pathlib import Path

import pytest

from core.ai import gpu_runtime

# Saved before conftest's fixture replaces it for every test.
_read_amd_gpus = gpu_runtime.amd_gpus


@pytest.fixture(autouse=True)
def _runtime_on(monkeypatch):
    """conftest turns the runtime off for the whole suite; these tests are about it."""
    monkeypatch.delenv("IRIS_GPU_RUNTIME", raising=False)


def test_iris_gpu_runtime_off_chooses_nothing(monkeypatch):
    monkeypatch.setenv("IRIS_GPU_RUNTIME", "off")
    assert gpu_runtime.choose(["gfx902"]) is None
    assert gpu_runtime.status() == {"state": "disabled"}


def _node(root: Path, index: int, version: int) -> None:
    folder = root / str(index)
    folder.mkdir(parents=True)
    (folder / "properties").write_text(f"cpu_cores_count 4\ngfx_target_version {version}\nsimd_count 32\n")


def test_amd_gpus_reads_the_architecture_and_skips_cpu_nodes(tmp_path):
    _node(tmp_path, 0, 0)
    _node(tmp_path, 1, 90002)
    _node(tmp_path, 2, 90010)
    _node(tmp_path, 3, 110001)
    assert _read_amd_gpus(tmp_path) == ["gfx902", "gfx90a", "gfx1101"]


def test_no_kfd_means_no_gpu(tmp_path):
    assert _read_amd_gpus(tmp_path / "missing") == []


def test_a_gpu_the_container_was_not_given_is_no_gpu(tmp_path, monkeypatch):
    """The driver shows its node and refuses the read; models must still start, on the CPU."""
    _node(tmp_path, 0, 0)
    _node(tmp_path, 1, 90002)
    read = Path.read_text

    def refuse(path, *args, **kwargs):
        if path == tmp_path / "1" / "properties":
            raise PermissionError(1, "Operation not permitted")
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", refuse)
    assert _read_amd_gpus(tmp_path) == []
    monkeypatch.setattr(gpu_runtime, "amd_gpus", lambda: _read_amd_gpus(tmp_path))
    assert gpu_runtime.child_environment(tmp_path / "runtimes") == {}


def test_a_vega_apu_gets_the_last_build_with_gfx900_kernels():
    choice = gpu_runtime.choose(["gfx902"])
    assert choice.runtime.name == "rocm6.3-torch2.9.1"
    assert choice.kernel_arch == "gfx900"


def test_a_newer_gpu_gets_the_newest_build():
    choice = gpu_runtime.choose(["gfx1100"])
    assert choice.runtime.name == "rocm7.2-torch2.14.1"
    assert choice.kernel_arch == "gfx1100"


def test_an_unknown_gpu_gets_nothing():
    assert gpu_runtime.choose(["gfx801"]) is None
    assert gpu_runtime.choose([]) is None


def test_override_spells_the_hsa_version():
    assert gpu_runtime._override("gfx900") == "9.0.0"
    assert gpu_runtime._override("gfx90a") == "9.0.10"
    assert gpu_runtime._override("gfx1030") == "10.3.0"


def test_only_the_kernels_of_the_architecture_in_use_are_unpacked():
    lib = "torch/lib/rocblas/library/"
    assert gpu_runtime.wanted(lib + "TensileLibrary_Type_SS_Contraction_l_Ailk_Bljk_Cijk_Dijk_gfx900.co", "gfx900")
    assert gpu_runtime.wanted(lib + "TensileLibrary_lazy_gfx900.dat", "gfx900")
    assert gpu_runtime.wanted(lib + "TensileLibrary_Type_HH_Contraction_l_Ailk_Bjlk_Cijk_Dijk_fallback.dat", "gfx900")
    assert not gpu_runtime.wanted(lib + "TensileLibrary_Type_SS_Contraction_l_Ailk_Bljk_Cijk_Dijk_gfx90a.co", "gfx900")
    assert not gpu_runtime.wanted("torch/lib/hipblaslt/library/TensileLibrary_gfx942.dat", "gfx900")
    assert not gpu_runtime.wanted(lib + "Kernels.so-000-gfx1030.hsaco", "gfx900")


def test_shared_libraries_are_always_kept():
    assert gpu_runtime.wanted("torch/lib/librocblas.so", "gfx900")
    assert gpu_runtime.wanted("torch/lib/libtorch_hip.so", "gfx900")


def test_environment_overrides_only_a_stand_in(tmp_path):
    assert gpu_runtime.environment(tmp_path, "gfx900", "gfx902") == {
        "PYTHONPATH": str(tmp_path / "site"),
        "HSA_OVERRIDE_GFX_VERSION": "9.0.0",
        "HSA_ENABLE_SDMA": "0",
    }
    assert "HSA_OVERRIDE_GFX_VERSION" not in gpu_runtime.environment(tmp_path, "gfx1100", "gfx1100")


def test_the_vega_apus_copy_without_the_sdma_engine(tmp_path):
    # Their SDMA engine hung loading a model, and the GPU reset that followed froze the machine.
    assert gpu_runtime.environment(tmp_path, "gfx900", "gfx902")["HSA_ENABLE_SDMA"] == "0"
    assert "HSA_ENABLE_SDMA" not in gpu_runtime.environment(tmp_path, "gfx1100", "gfx1100")


def test_child_environment_is_empty_until_the_runtime_passed_its_check(tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_runtime, "amd_gpus", lambda: ["gfx902"])
    assert gpu_runtime.child_environment(tmp_path) == {}
    folder = tmp_path / "rocm6.3-torch2.9.1"
    folder.mkdir()
    (folder / "runtime.json").write_text(
        '{"runtime": "rocm6.3-torch2.9.1", "gpu_arch": "gfx902", "kernel_arch": "gfx900"}'
    )
    assert gpu_runtime.child_environment(tmp_path) == {}  # downloaded, not checked
    gpu_runtime._save_outcome(folder, {"result": "rejected", "reason": "x"})
    assert gpu_runtime.child_environment(tmp_path) == {}
    gpu_runtime._save_outcome(folder, {"result": "passed", "device": "Vega"})
    env = gpu_runtime.child_environment(tmp_path)
    assert env["PYTHONPATH"] == str(folder / "site")
    assert env["HSA_OVERRIDE_GFX_VERSION"] == "9.0.0"


class _Response(io.BytesIO):
    status = 206

    def __init__(self, data: bytes, total: int) -> None:
        super().__init__(data)
        self.headers = {"Content-Range": f"bytes 0-0/{total}"}


def _wheel(files: dict[str, bytes]) -> bytes:
    """A package whose RECORD lists each file's hash, like a real wheel; deflated and stored files mixed."""
    record = []
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for index, (name, data) in enumerate(files.items()):
            method = zipfile.ZIP_DEFLATED if index % 2 else zipfile.ZIP_STORED
            archive.writestr(name, data, compress_type=method)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            # Quoted, as some real packages (torch for ROCm) write it.
            record.append(f'"{name}",sha256={digest},{len(data)}' if index % 2 else f"{name},sha256={digest},{len(data)}")
        record.append("torch-0.dist-info/RECORD,,")
        archive.writestr("torch-0.dist-info/RECORD", "\n".join(record))
    return buffer.getvalue()


@pytest.fixture
def served(monkeypatch):
    """Serve one fake package by byte range, counting the bytes asked for."""
    asked = []

    def serve(data: bytes):
        def get(url, start, end):
            asked.append(min(end, len(data) - 1) - start + 1)
            return _Response(data[start : end + 1], len(data))

        monkeypatch.setattr(gpu_runtime, "_get", get)
        monkeypatch.setattr(gpu_runtime, "_wheel_urls", lambda runtime: ["https://x/torch.whl"])
        return asked

    return serve


_FILES = {
    "torch/__init__.py": b"VERSION = 'rocm'\n",
    "torch/lib/libtorch_hip.so": b"\x7fELF" + b"h" * 5000,
    "torch/lib/rocblas/library/TensileLibrary_gfx900.dat": b"vega" * 3000,
    # Kernels do not compress: the skipped ones stay large inside the package.
    "torch/lib/rocblas/library/TensileLibrary_gfx90a.dat": random.Random(1).randbytes(300_000),
    "torch/lib/rocblas/library/TensileLibrary_fallback.dat": b"generic" * 100,
    "torch/lib/hipblaslt/library/TensileLibrary_gfx942.co": random.Random(2).randbytes(300_000),
}


def test_install_fetches_only_the_files_this_gpu_uses(tmp_path, served):
    data = _wheel(_FILES)
    asked = served(data)
    choice = gpu_runtime.choose(["gfx902"])
    folder = gpu_runtime.install(choice, tmp_path)
    site = folder / "site"
    for name in ("torch/__init__.py", "torch/lib/libtorch_hip.so",
                 "torch/lib/rocblas/library/TensileLibrary_gfx900.dat",
                 "torch/lib/rocblas/library/TensileLibrary_fallback.dat"):
        assert (site / name).read_bytes() == _FILES[name]
    assert not (site / "torch/lib/rocblas/library/TensileLibrary_gfx90a.dat").exists()
    assert not (site / "torch/lib/hipblaslt").exists()
    # The other architectures' kernels were never downloaded.
    assert sum(asked) < len(data) / 2
    assert (folder / "runtime.json").exists()
    assert not (tmp_path / f"{choice.runtime.name}.partial").exists()


def test_a_file_that_does_not_match_record_stops_the_install(tmp_path, served):
    data = bytearray(_wheel(_FILES))
    at = data.find(b"vegavega")
    data[at : at + 4] = b"evil"
    served(bytes(data))
    choice = gpu_runtime.choose(["gfx902"])
    with pytest.raises(ValueError, match="RECORD"):
        gpu_runtime.install(choice, tmp_path)
    assert not (tmp_path / choice.runtime.name).exists()


def _children(
    monkeypatch, probe: str, alive: str = "time.sleep(0.5)\nprint('imported', flush=True)\nprint('alive', flush=True)"
) -> None:
    """Replace the check's children with scripts that act like a GPU."""
    import sys

    scripts = {"probe": probe, "alive": alive}
    monkeypatch.setattr(
        gpu_runtime, "_command", lambda name, *args: [sys.executable, "-c", "import time\n" + scripts[name]]
    )


def _vega(tmp_path):
    return gpu_runtime.choose(["gfx902"])


def test_a_gpu_that_loads_the_model_and_still_answers_passes(tmp_path, monkeypatch):
    _children(monkeypatch, "print('cpu 0.200', flush=True)\nprint('gpu 0.99950 0.010 Fake Vega', flush=True)")
    outcome = gpu_runtime.check(tmp_path, _vega(tmp_path), "fake:loader", "model")
    assert outcome["result"] == "passed" and outcome["device"] == "Fake Vega"
    assert gpu_runtime.checked(tmp_path)["result"] == "passed"


def test_a_gpu_slower_than_the_cpu_allows_is_rejected_and_remembered(tmp_path, monkeypatch):
    _children(monkeypatch, "print('cpu 0.050', flush=True)\ntime.sleep(30)")
    outcome = gpu_runtime.check(tmp_path, _vega(tmp_path), "fake:loader", "model")
    assert outcome == {"result": "rejected", "reason": "the GPU did not load the model in time", "check_version": 2}
    assert gpu_runtime.checked(tmp_path)["result"] == "rejected"


def test_a_gpu_that_stops_answering_after_the_load_is_rejected(tmp_path, monkeypatch):
    _children(
        monkeypatch,
        "print('cpu 0.200', flush=True)\nprint('gpu 0.99950 0.010 Fake Vega', flush=True)",
        alive="print('imported', flush=True)\ntime.sleep(30)",
    )
    outcome = gpu_runtime.check(tmp_path, _vega(tmp_path), "fake:loader", "model")
    assert outcome["reason"] == "the GPU stopped answering after the load"


def test_a_gpu_whose_vector_differs_is_rejected(tmp_path, monkeypatch):
    _children(monkeypatch, "print('cpu 0.200', flush=True)\nprint('gpu 0.41000 0.010 Fake Vega', flush=True)")
    assert gpu_runtime.check(tmp_path, _vega(tmp_path), "fake:loader", "model")["result"] == "rejected"


def test_a_model_that_does_not_load_on_the_cpu_is_not_the_gpus_fault(tmp_path, monkeypatch):
    _children(monkeypatch, "raise SystemExit(1)")
    assert gpu_runtime.check(tmp_path, _vega(tmp_path), "fake:loader", "model")["result"] == "unavailable"
    assert gpu_runtime.checked(tmp_path) is None  # tried again at the next start


def test_a_rejected_gpu_is_never_tried_again_on_its_own(tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_runtime, "amd_gpus", lambda: ["gfx902"])
    monkeypatch.setattr(gpu_runtime, "RUNTIMES_DIR", tmp_path)
    folder = tmp_path / "rocm6.3-torch2.9.1"
    folder.mkdir()
    gpu_runtime._save_outcome(folder, {"result": "rejected", "reason": "the GPU did not load the model in time"})
    started = []
    monkeypatch.setattr(gpu_runtime, "install", lambda choice: started.append(choice))
    assert gpu_runtime.ensure_in_background(lambda: None, "fake:loader", "model") is False
    assert started == []
    assert gpu_runtime.status()["state"] == "rejected"
