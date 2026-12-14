"""core/text_reader: RapidOCR set up and called the way the indexer needs it."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import onnxruntime
import pytest
import rapidocr
from PIL import Image, ImageDraw, ImageFont

from core.ai import text_reader
from core.ai.text_reader import TextReader, engine_options

_FONT = Path(__file__).parent / "quality/fonts/DejaVuSans-Bold.ttf"  # Pillow's own has no accented letters
_CUDA = "EngineConfig.onnxruntime.use_cuda"
_THREADS = "EngineConfig.onnxruntime.intra_op_num_threads"


class _Engine:
    """RapidOCR without its models: remembers each call and answers ``txts``."""

    txts: tuple[str, ...] | None = None

    def __init__(self, params):
        self.params = params
        self.calls: list[tuple[np.ndarray, bool | None]] = []

    def __call__(self, picture, use_det=None):
        self.calls.append((picture, use_det))
        return SimpleNamespace(txts=self.txts)


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setattr(_Engine, "txts", None)
    monkeypatch.setattr(rapidocr, "RapidOCR", _Engine)
    return _Engine


def test_lines_are_joined_and_the_picture_reaches_the_engine_in_bgr(engine, tmp_path):
    reader = TextReader(models_dir=tmp_path)
    engine.txts = ("PLACA", "DE TESTE")
    red = np.zeros((40, 60, 3), dtype=np.uint8)
    red[..., 0] = 255

    assert reader.read(red) == "PLACA DE TESTE"
    seen, _ = reader._engine.calls[-1]
    assert seen[0, 0].tolist() == [0, 0, 255]
    assert seen.flags["C_CONTIGUOUS"]


def test_a_picture_without_text_reads_as_nothing(engine, tmp_path):
    assert TextReader(models_dir=tmp_path).read(np.zeros((40, 60, 3), dtype=np.uint8)) == ""


def test_both_models_load_with_the_reader(engine, tmp_path):
    reader = TextReader(models_dir=tmp_path / "models")
    # Reading alone, then finding lines: the engine keeps the last choice for what follows.
    assert [use_det for _, use_det in reader._engine.calls] == [False, True]
    assert reader._engine.params["Global.model_root_dir"] == str(tmp_path / "models")
    assert (tmp_path / "models").is_dir()


def test_a_model_that_cannot_load_stops_the_loading_not_each_file(monkeypatch, tmp_path):
    class Broken(_Engine):
        def __call__(self, picture, use_det=None):
            raise RuntimeError("download failed")

    monkeypatch.setattr(rapidocr, "RapidOCR", Broken)
    with pytest.raises(RuntimeError, match="download failed"):
        TextReader(models_dir=tmp_path)


@pytest.mark.parametrize(("device", "providers", "cuda"), [
    ("cuda", ["CUDAExecutionProvider", "CPUExecutionProvider"], True),
    ("cuda", ["CPUExecutionProvider"], False),
    ("cpu", ["CUDAExecutionProvider", "CPUExecutionProvider"], False),
    ("mps", ["CPUExecutionProvider"], False),
])
def test_the_gpu_is_used_when_chosen_and_there(monkeypatch, tmp_path, device, providers, cuda):
    monkeypatch.setattr(onnxruntime, "get_available_providers", lambda: providers)
    assert (_CUDA in engine_options(device, None, tmp_path)) is cuda


def test_the_thread_limit_reaches_the_runtime(tmp_path):
    assert engine_options("cpu", 3, tmp_path)[_THREADS] == 3
    assert _THREADS not in engine_options("cpu", None, tmp_path)


class _Session:
    """An ONNX Runtime session that notes what it was asked to run."""

    def __init__(self, fails: bool = False):
        self.fails = fails
        self.runs: list[tuple[tuple[int, ...], str]] = []

    def get_inputs(self):
        return [SimpleNamespace(name="x")]

    def run(self, _outputs, inputs, options):
        if self.fails:
            raise RuntimeError("no such option")
        entry = options.get_run_config_entry("memory.enable_memory_arena_shrinkage")
        self.runs.append((inputs["x"].shape, entry))


def _reader_on(engine, monkeypatch, tmp_path, device, **session):
    monkeypatch.setattr(onnxruntime, "get_available_providers", lambda: ["CUDAExecutionProvider"])
    reader = TextReader(device, models_dir=tmp_path)
    sessions = _Session(**session), _Session(**session)
    reader._engine.text_det, reader._engine.text_rec = (
        SimpleNamespace(session=SimpleNamespace(session=one)) for one in sessions
    )
    return reader, sessions


def test_the_gpu_memory_of_both_models_is_handed_back(engine, monkeypatch, tmp_path):
    reader, sessions = _reader_on(engine, monkeypatch, tmp_path, "cuda")
    reader.release()
    assert [one.runs for one in sessions] == [
        [((1, 3, 32, 32), "gpu:0")], [((1, 3, 48, 32), "gpu:0")],
    ]


def test_the_cpu_has_nothing_to_hand_back(engine, monkeypatch, tmp_path):
    reader, sessions = _reader_on(engine, monkeypatch, tmp_path, "cpu")
    reader.release()
    assert [one.runs for one in sessions] == [[], []]


def test_memory_that_cannot_be_handed_back_does_not_stop_the_import(
    engine, monkeypatch, tmp_path, capsys
):
    reader, _ = _reader_on(engine, monkeypatch, tmp_path, "cuda", fails=True)
    reader.release()
    reader.release()
    assert capsys.readouterr().out.count("keeps its GPU memory") == 1


@pytest.mark.skipif(
    os.environ.get("IRIS_INTEGRATION") != "1" and not any(text_reader.MODELS_DIR.glob("latin_*.onnx")),
    reason="downloads RapidOCR's models; run with IRIS_INTEGRATION=1",
)
def test_the_real_models_read_accented_portuguese():
    picture = Image.new("RGB", (900, 240), "white")
    draw, font = ImageDraw.Draw(picture), ImageFont.truetype(_FONT, 52)
    draw.text((30, 30), "Promoção de verão", fill="black", font=font)
    draw.text((30, 130), "Não perca amanhã", fill="black", font=font)

    reader = TextReader(threads=2)

    assert reader.read(np.array(picture)) == "Promoção de verão Não perca amanhã"
    assert reader.read(np.full((200, 300, 3), 255, dtype=np.uint8)) == ""
    # release() reaches for these inside the library; an update may move them.
    assert all(isinstance(one, onnxruntime.InferenceSession) for one, _ in reader._sessions())
