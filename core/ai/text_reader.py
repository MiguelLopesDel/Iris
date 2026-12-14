"""The text printed in a picture, read by RapidOCR: PaddleOCR's models on ONNX Runtime.

One model finds the lines of text (PP-OCRv6), another reads them (PP-OCRv5 for the Latin
alphabet: Portuguese, English, Spanish and the others that share it). The check for text that
is upside down is off: on 400 photos it cost time and lost more words than it found.

The models (some 18 MB) are downloaded on first use, checked against the hashes the library
carries, and kept in ``~/.rapidocr``.

Self-contained (core.* imports none of the project).
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

MODELS_DIR = Path.home() / ".rapidocr"


def engine_options(device: str, threads: int | None, models_dir: Path) -> dict[str, object]:
    """RapidOCR's settings for ``device``; ``threads`` limits the CPU (None: the runtime's choice)."""
    import onnxruntime
    from rapidocr import LangRec, ModelType, OCRVersion

    options: dict[str, object] = {
        "Global.log_level": "error",  # it warns about every picture without text
        "Global.model_root_dir": str(models_dir),
        "Global.use_cls": False,
        "Rec.lang_type": LangRec.LATIN,
        "Rec.ocr_version": OCRVersion.PPOCRV5,
        "Rec.model_type": ModelType.MOBILE,
    }
    if device == "cuda" and "CUDAExecutionProvider" in onnxruntime.get_available_providers():
        options["EngineConfig.onnxruntime.use_cuda"] = True
    if threads:
        options["EngineConfig.onnxruntime.intra_op_num_threads"] = threads
    return options


class TextReader:
    """``read(picture)`` gives the text in it; the models load with the object."""

    def __init__(self, device: str = "cpu", *, threads: int | None = None,
                 models_dir: Path | None = None):
        from rapidocr import RapidOCR

        models_dir = models_dir or MODELS_DIR
        models_dir.mkdir(parents=True, exist_ok=True)
        options = engine_options(device, threads, models_dir)
        self._engine = RapidOCR(params=options)
        # RapidOCR loads (and downloads) each model at its first use. Done here, a failure
        # stops the loading of the models, not every file of an import one by one. The
        # options of a call stay for the next, so the last call leaves both models on.
        self._on_gpu = "EngineConfig.onnxruntime.use_cuda" in options
        blank = np.full((48, 320, 3), 255, dtype=np.uint8)
        self._engine(blank, use_det=False)
        self._engine(blank, use_det=True)

    def read(self, picture: np.ndarray) -> str:
        """The text of an RGB picture, its lines joined by spaces; "" when there is none."""
        found = self._engine(np.ascontiguousarray(picture[:, :, ::-1]))  # it expects BGR
        return " ".join(getattr(found, "txts", None) or ()).strip()

    def release(self) -> None:
        """Hand the GPU memory kept between pictures back; the models stay loaded.

        ONNX Runtime keeps what its largest picture needed (some 700 MB) where torch
        cannot use it. On a 6 GB card that halved Florence-2's batches and made indexing
        a third slower. It only gives memory back at the end of a run that asks for it,
        hence a tiny run of each model (20 ms for both).
        """
        if not self._on_gpu:
            return
        import onnxruntime

        options = onnxruntime.RunOptions()
        options.add_run_config_entry("memory.enable_memory_arena_shrinkage", "gpu:0")
        try:
            for session, height in self._sessions():
                picture = np.zeros((1, 3, height, 32), dtype=np.float32)
                session.run(None, {session.get_inputs()[0].name: picture}, options)
        except Exception as exc:  # only speed is lost: the import goes on
            self._on_gpu = False
            print(f"  ! RapidOCR keeps its GPU memory: {exc}")

    def _sessions(self) -> list[tuple[object, int]]:
        """Each model's ONNX Runtime session, inside RapidOCR, and the smallest height it takes."""
        return [
            (self._engine.text_det.session.session, 32),
            (self._engine.text_rec.session.session, 48),
        ]
