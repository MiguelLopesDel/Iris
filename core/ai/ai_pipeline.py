"""The AI pipeline as a processing computer runs it, and as the server runs it in its place.

Both run the indexer on a batch of originals into a scratch database and read
back what the server stores (core/ai_jobs.store_result): the AI columns, both
embeddings and the faces. A processing computer (desktop/iris_ai_worker.py)
posts that over HTTP; the server's own fallback (core/ai/ai_fallback.py, ADR 0003)
hands it straight to the same validation, so a result is the same whoever
computed it.

Models stay loaded between batches (loading them takes longer than a batch)
until :meth:`Pipeline.unload`, which the server calls once it has been idle.
"""
from __future__ import annotations

import base64
import contextlib
import gc
import io
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from core.ai import model_process

TEXT_COLUMNS = (
    "texto_extraido", "ocr_normalized", "descricao_ia", "tags", "visual_json",
    "objects", "style", "source_work", "humor", "context",
)
INT_COLUMNS = ("width", "height", "schema_version")
VIDEO_SUFFIXES = {".mp4", ".webm", ".mkv", ".mov", ".ogg"}


def b64(blob: bytes | None) -> str:
    return base64.b64encode(blob).decode() if blob else ""


@contextlib.contextmanager
def quiet(verbose: bool = False):
    """The indexer and the model libraries print a lot; a run shows one line per batch."""
    if verbose:
        yield
        return
    import warnings

    with warnings.catch_warnings(), contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        warnings.simplefilter("ignore")
        yield


def onnx_on_cpu_warning(device: str, providers: list[str]) -> str:
    """The warning for a GPU computer whose text and face models would run on the CPU, or ""."""
    if device != "cuda" or "CUDAExecutionProvider" in providers:
        return ""
    return ("Aviso: a GPU está em uso, mas a leitura de texto e a detecção de rostos vão "
            "rodar no processador, "
            "porque o onnxruntime deste ambiente não tem CUDA. Instale o onnxruntime-gpu "
            "neste ambiente (pip install onnxruntime-gpu) para elas usarem a GPU.")


class _NoModels:
    """load_media_preview reads pictures and frames without any model."""

    whisper_model = None


_NO_MODELS = _NoModels()


class Pipeline:
    """One set of loaded models and the options they run with.

    ``florence_ocr``: Florence-2 also reads the text of images that have some
    (merged with RapidOCR's). ``captions``: Florence-2 describes each image, the
    caption search reads; loaded for OCR anyway, so a caption costs one more
    pass of a model already in memory.
    """

    def __init__(self, *, florence_ocr: bool = True, captions: bool = True, verbose: bool = False):
        self.florence_ocr = florence_ocr
        self.captions = captions
        self.verbose = verbose
        self._models: dict[tuple, object] = {}
        # Seconds the last model load took: what letting the models go costs later.
        self.load_seconds = 0.0
        self._onnx_checked = False

    def configure(self, *, florence_ocr: bool, captions: bool) -> None:
        """Settings for the next runs (set as a call, so it reaches a pipeline in another process)."""
        self.florence_ocr, self.captions = florence_ocr, captions

    @staticmethod
    def set_threads(count: int) -> int:
        """Let torch use ``count`` threads; the count it had (``count`` itself without torch)."""
        try:
            import torch
        except ImportError:
            return count
        previous = torch.get_num_threads()
        torch.set_num_threads(max(1, count))
        return previous

    @property
    def loaded(self) -> bool:
        if self._models:
            return True
        # A faces-only pass loads core.features.faces._detector outside self._models.
        faces = sys.modules.get("core.features.faces")
        return bool(faces is not None and faces.detector_loaded())

    def unload(self) -> None:
        """Free the models' memory (the server's fallback, once idle; a worker with nothing ahead)."""
        self._models.clear()
        # The face detector is kept by core/faces, not here: it holds GPU memory too.
        with contextlib.suppress(Exception):
            from core.features import faces

            faces.release_detector()
        self._free()

    @staticmethod
    def _free() -> None:
        gc.collect()
        with contextlib.suppress(Exception):
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        with contextlib.suppress(Exception):
            import ctypes

            # Hand freed heap pages back to the system, or the process keeps them.
            ctypes.CDLL("libc.so.6").malloc_trim(0)

    def _check_onnx_device(self, device: str) -> None:
        if self._onnx_checked:
            return
        self._onnx_checked = True
        try:
            import onnxruntime
            providers = list(onnxruntime.get_available_providers())
        except Exception:  # no such runtime at all: the indexer says so itself
            return
        if warning := onnx_on_cpu_warning(device, providers):
            print(warning, file=sys.stderr, flush=True)

    def process_batch(self, files: list[Path], model_name: str, workdir: Path, *,
                      faces: bool = True) -> dict[str, dict]:
        """Run the indexer on ``files`` into a scratch DB; results by file name.

        Each result carries what the server stores: the AI columns, both
        embeddings and the faces. A file the pipeline skipped is absent.
        """
        from core.catalog.indexer_db import init_db
        from core.indexing.indexer import (
            DEFAULT_CAPTION_MODEL,
            IndexerConfig,
            load_models,
            process_images,
            resolve_device,
        )

        db_path = workdir / "work.db"
        init_db(db_path).close()
        config = IndexerConfig(
            media_dir=files[0].parent,
            db_path=db_path,
            model_name=model_name,
            batch_size=8,
            device=resolve_device("auto"),
            recursive=False,
            limit=None,
            rebuild_faiss_only=False,
            caption_model=DEFAULT_CAPTION_MODEL if self.captions else "none",
            whisper_model="none",
            sample_manifest=None,
            library_name="media",
            library_root=workdir,
            copy_to_library=False,
            extract_faces=faces,
            florence_ocr=self.florence_ocr,
        )
        key = (model_name, config.device, self.florence_ocr, self.captions)
        self._check_onnx_device(config.device)
        with quiet(self.verbose):
            if key not in self._models:
                self._models.clear()  # a different model: free the GPU before loading it
                started = time.monotonic()
                self._models[key] = load_models(config)
                self.load_seconds = time.monotonic() - started
            process_images(config, explicit_files=files, dedup_enabled=False, models=self._models[key])
        return read_results(db_path)

    def process_vectors(self, files: list[Path], model_name: str, texts: dict[str, dict], *,
                        alone: bool = False) -> dict[str, dict]:
        """Only the search vectors of items that have their AI (a ``vectors`` job).

        ``texts`` holds each file's text by name, as the server sent it; the
        vectors come out as the whole pipeline computes them
        (core/indexer.search_vectors). Only the model's encoder is needed: the
        whole pipeline's is used when loaded for the same model. ``alone`` (no
        other job in the batch) frees the OCR and caption models first, so a
        small GPU holds the encoder alone.
        """
        from core.indexing.indexer import load_encoder, resolve_device, search_vectors

        device = resolve_device("auto")
        full_key = next((key for key in self._models if key[:2] == (model_name, device)), None)
        if alone and any(key[0] != "encoder" for key in self._models):
            for key in [key for key in self._models if key[0] != "encoder"]:
                del self._models[key]
            self._free()
            full_key = None
        with quiet(self.verbose):
            if full_key is not None:
                encoder = self._models[full_key].clip_model
            else:
                key = ("encoder", model_name, device)
                if key not in self._models:
                    for other in [k for k in self._models if k[0] == "encoder"]:
                        del self._models[other]
                    started = time.monotonic()
                    self._models[key] = load_encoder(model_name, device=device, half=True)
                    self.load_seconds = time.monotonic() - started
                encoder = self._models[key]
            vectors = search_vectors(files, [texts.get(path.name) or {} for path in files],
                                     encoder, model_name)
        return {
            path.name: {
                "steps": ["vectors"], "model_name": model_name, "embedding_dim": int(image.shape[0]),
                "embedding": b64(image.tobytes()), "desc_embedding": b64(description.tobytes()),
            }
            for path, (image, description) in vectors.items()
        }

    def process_faces(self, files: list[Path], workdir: Path) -> dict[str, dict]:
        """Face detection alone, for items that have everything else (a ``faces`` job).

        The images are read as the indexer reads them for faces: the picture,
        reduced to its working size, or six frames of a video.
        """
        from core.features import faces as faces_mod
        from core.indexing.indexer import _sample_video_frames, load_media_preview, resolve_device

        db_path = workdir / "faces.db"
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, arquivo TEXT)")
        faces_mod.create_face_tables(conn)
        device = resolve_device("auto")
        self._check_faces_device(device)
        results: dict[str, dict] = {}
        try:
            for index, path in enumerate(files, start=1):
                conn.execute("INSERT INTO media (id, arquivo) VALUES (?, ?)", (index, path.name))
                try:
                    if path.suffix.lower() in VIDEO_SUFFIXES:
                        sampled = _sample_video_frames(path, 6)
                        images, times = [img for img, _t in sampled], [t for _img, t in sampled]
                    else:
                        image, _audio = load_media_preview(path, _NO_MODELS, None)
                        images, times = [image], [None]
                    with quiet(self.verbose):
                        faces_mod.extract_faces_for_record(conn, index, images, frame_times=times, device=device)
                except Exception as exc:  # reported per item, like the indexer
                    results[path.name] = {"steps": ["faces"], "faces": [], "faces_done": False,
                                          "faces_error": f"{type(exc).__name__}: {exc}"[:300]}
                    continue
                results[path.name] = {
                    "steps": ["faces"], "faces_done": True,
                    "faces": [
                        {"bbox": face[0], "det_score": face[1], "frame_time": face[2],
                         "embedding": b64(face[3]), "thumbnail": b64(face[4])}
                        for face in conn.execute(
                            "SELECT bbox, det_score, frame_time, embedding, thumbnail FROM faces WHERE meme_id = ?",
                            (index,),
                        )
                    ],
                }
        finally:
            conn.close()
        return results


def read_results(db_path: Path) -> dict[str, dict]:
    """What the indexer wrote into a scratch database, as the results the server stores."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        has_faces = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'faces'"
        ).fetchone()
        # Whether face detection ran on each item, as the indexer recorded it.
        face_steps: dict[int, tuple[str, str]] = {}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ai_steps'").fetchone():
            face_steps = {
                row["meme_id"]: (row["status"], row["error"])
                for row in conn.execute("SELECT meme_id, status, error FROM ai_steps WHERE step = 'faces'")
            }
        results: dict[str, dict] = {}
        for row in conn.execute(
            "SELECT m.*, v.embedding, v.desc_embedding FROM media m"
            " LEFT JOIN media_vectors v ON v.media_id = m.id"
        ):
            if not row["embedding"]:
                continue
            result = {
                "model_name": row["model_name"],
                "embedding_dim": len(row["embedding"]) // 4,
                "embedding": b64(row["embedding"]),
                "desc_embedding": b64(row["desc_embedding"]),
                **{name: row[name] or "" for name in TEXT_COLUMNS},
                **{name: int(row[name] or 0) for name in INT_COLUMNS},
                "faces": [],
            }
            if has_faces:
                result["faces"] = [
                    {"bbox": face["bbox"], "det_score": face["det_score"],
                     "frame_time": face["frame_time"], "embedding": b64(face["embedding"]),
                     "thumbnail": b64(face["thumbnail"])}
                    for face in conn.execute(
                        "SELECT bbox, det_score, frame_time, embedding, thumbnail FROM faces WHERE meme_id = ?",
                        (row["id"],),
                    )
                ]
            status, error = face_steps.get(row["id"], ("", ""))
            if status:
                result["faces_done"] = status == "done"
                if error:
                    result["faces_error"] = error
            results[row["arquivo"]] = result
        secondary = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'secondary_vectors'"
        ).fetchone()
        if secondary:
            names = {r["id"]: r["arquivo"] for r in conn.execute("SELECT id, arquivo FROM media")}
            for row in conn.execute("SELECT meme_id, model_name, embedding, desc_embedding FROM secondary_vectors"):
                name = names.get(row["meme_id"])
                if name in results:
                    # The current model's vectors, so an item without AI can be
                    # searched before the library finishes moving.
                    results[name]["current_vectors"] = {
                        "model_name": row["model_name"],
                        "embedding": b64(row["embedding"]),
                        "desc_embedding": b64(row["desc_embedding"]),
                    }
        return results
    finally:
        conn.close()


class PipelineProcess:
    """The pipeline run in a process of its own (core/ai/model_process), for the server.

    Started by the first call that needs it; ``unload`` ends the process, so
    the models' memory and torch itself leave the server's process whole.
    Thread-safe like the pipeline it stands for: one call at a time.
    """

    def __init__(self, start: Callable[[], Any] | None = None):
        self._start = start or (lambda: model_process.Child("core.ai.ai_pipeline:Pipeline"))
        self._child: Any = None
        self._lock = threading.Lock()

    def _pipeline(self) -> Any:
        with self._lock:
            if self._child is None or not getattr(self._child, "alive", True):
                self._child = self._start()
            return self._child

    def configure(self, *, florence_ocr: bool, captions: bool) -> None:
        self._pipeline().configure(florence_ocr=florence_ocr, captions=captions)

    def set_threads(self, count: int) -> int:
        return self._pipeline().set_threads(count)

    def process_batch(self, *args: Any, **kwargs: Any) -> dict:
        return self._pipeline().process_batch(*args, **kwargs)

    def process_faces(self, *args: Any, **kwargs: Any) -> dict:
        return self._pipeline().process_faces(*args, **kwargs)

    @property
    def loaded(self) -> bool:
        with self._lock:
            return self._child is not None and getattr(self._child, "alive", True)

    def unload(self) -> None:
        with self._lock:
            child, self._child = self._child, None
        if child is not None:
            close = getattr(child, "close", None)
            if close is not None:
                close()
