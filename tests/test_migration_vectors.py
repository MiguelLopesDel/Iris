"""Vectors alone come out as the whole pipeline computes them.

While a library moves to another model, an item that has its AI gets only
the new model's vectors (core/indexer.search_vectors), from the text the
server stored for it (core/ai_jobs.embedding_text). Those must be the
vectors the whole pipeline would have written, or search would rank a
moved item differently from one indexed afresh.
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
import torch
from PIL import Image, ImageDraw

from core.ai import ai_jobs
from core.catalog.indexer_db import init_db
from core.indexing import indexer

MODEL = "sentence-transformers/clip-ViT-L-14"


class _Tokenizer:
    def __call__(self, text: str):
        return {"input_ids": [0, *text.split(), 0]}


class _Encoder:
    """Deterministic: the same picture or text always gives the same vector."""

    tokenizer = _Tokenizer()
    max_text_tokens = 77

    def __init__(self):
        self.inputs: list[str] = []

    def encode(self, inputs, batch_size=32, show_progress_bar=False, **_kwargs):
        vectors = []
        for item in inputs:
            if isinstance(item, str):
                self.inputs.append(item)
                data = item.encode()
            else:
                data = item.tobytes() + repr(item.size).encode()
            seed = int.from_bytes(hashlib.sha256(data).digest()[:8], "little")
            vectors.append(np.random.default_rng(seed).standard_normal(16).astype(np.float32))
        return np.array(vectors)


class _Reader:
    def read(self, _picture):
        return "PLACA DE TESTE"

    def release(self):
        pass


def _picture(path: Path, seed: int) -> None:
    image = Image.new("RGB", (300, 200), (seed * 40 % 255, 90, 160))
    ImageDraw.Draw(image).ellipse([20, 20, 180, 180], outline=(255, 255, 255), width=4)
    image.save(path)


def _media(folder: Path) -> list[Path]:
    folder.mkdir()
    _picture(folder / "IMG_0001.png", 1)
    frames = [Image.new("RGB", (64, 64), color) for color in ((200, 30, 30), (30, 200, 30))]
    frames[0].save(folder / "IMG_0002.gif", save_all=True, append_images=frames[1:], duration=100)
    (folder / "IMG_0003.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40">'
        '<rect width="40" height="40" fill="#3a6"/></svg>'
    )
    files = sorted(folder.iterdir())
    video = folder / "VID_0001.mp4"
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"), 10, (64, 48))
    for index in range(30):
        frame = np.full((48, 64, 3), (index * 8 % 255, 120, 60), np.uint8)
        cv2.rectangle(frame, (index, 10), (index + 20, 30), (250, 250, 250), -1)
        writer.write(frame)
    writer.release()
    if video.exists() and cv2.VideoCapture(str(video)).isOpened():
        files.append(video)
    return files


def test_a_file_named_by_the_caller_is_indexed_also_if_its_content_was_deleted_before(tmp_path):
    from core.catalog.deleted_registry import register_deleted_hashes

    (tmp_path / "media").mkdir()
    photo = tmp_path / "media" / "IMG_0001.png"
    _picture(photo, 1)
    models = indexer.LoadedModels(
        reader=_Reader(), florence_model=None, florence_processor=None, clip_model=_Encoder(),
        whisper_model=None, dtype=torch.float32, taxonomy_rows=[], taxonomy_embeddings=None,
    )
    db = tmp_path / "work.db"
    conn = init_db(db)
    register_deleted_hashes(conn, [indexer.file_sha256(photo)])
    conn.commit()
    conn.close()
    config = indexer.IndexerConfig(
        media_dir=tmp_path / "media", db_path=db, model_name=MODEL, batch_size=8, device="cpu",
        recursive=False, limit=None, rebuild_faiss_only=False, caption_model="none",
        whisper_model="none", sample_manifest=None, library_name="media",
        library_root=tmp_path, copy_to_library=False, extract_faces=False,
    )

    def indexed() -> list[tuple[str]]:
        with sqlite3.connect(db) as connection:
            return connection.execute("SELECT arquivo FROM media").fetchall()

    # A folder scan does not bring back what the person deleted.
    indexer.process_images(config, dedup_enabled=False, models=models)
    assert indexed() == []
    indexer.process_images(config, explicit_files=[photo], dedup_enabled=False, models=models)
    assert indexed() == [("IMG_0001.png",)]


def test_vectors_alone_equal_the_whole_pipeline(tmp_path, monkeypatch):
    monkeypatch.setattr(
        indexer, "describe_images",
        lambda images, *_a: [("a green shape on a plain background", "shape, background")] * len(images),
    )
    monkeypatch.setattr(indexer, "translate_text", lambda text: f"in english {text}")
    files = _media(tmp_path / "media")
    encoder = _Encoder()
    models = indexer.LoadedModels(
        reader=_Reader(), florence_model=None, florence_processor=None, clip_model=encoder,
        whisper_model=None, dtype=torch.float32, taxonomy_rows=[], taxonomy_embeddings=None,
    )
    db = tmp_path / "work.db"
    init_db(db).close()
    config = indexer.IndexerConfig(
        media_dir=tmp_path / "media", db_path=db, model_name=MODEL, batch_size=8, device="cpu",
        recursive=False, limit=None, rebuild_faiss_only=False, caption_model="none",
        whisper_model="none", sample_manifest=None, library_name="media",
        library_root=tmp_path, copy_to_library=False, extract_faces=False,
    )

    indexer.process_images(config, explicit_files=files, dedup_enabled=False, models=models)

    with sqlite3.connect(db) as conn:
        rows = {
            row[0]: row[1:]
            for row in conn.execute(
                "SELECT m.arquivo, m.texto_extraido, m.descricao_ia, m.tags, m.visual_json,"
                " v.embedding, v.desc_embedding FROM media m JOIN media_vectors v ON v.media_id = m.id"
            )
        }
    assert sorted(rows) == sorted(path.name for path in files)
    texts = [ai_jobs.embedding_text(*rows[path.name][:4]) for path in files]
    whole_pipeline_texts = list(encoder.inputs)
    encoder.inputs.clear()

    vectors = indexer.search_vectors(files, texts, encoder, MODEL)

    assert encoder.inputs == whole_pipeline_texts
    for path in files:
        image, description = vectors[path]
        assert image.tobytes() == rows[path.name][4], path.name
        assert description.tobytes() == rows[path.name][5], path.name


def test_a_file_that_cannot_be_read_is_left_out(tmp_path, monkeypatch):
    monkeypatch.setattr(indexer, "translate_text", lambda text: text)
    broken = tmp_path / "IMG_0001.jpg"
    broken.write_bytes(b"not a picture")
    good = tmp_path / "IMG_0002.png"
    _picture(good, 2)

    vectors = indexer.search_vectors([broken, good], [{}, {"ocr": "x"}], _Encoder(), MODEL)

    assert list(vectors) == [good]


@pytest.mark.parametrize("alone", [True, False])
def test_the_pipeline_answers_a_vectors_job_with_the_vectors_only(tmp_path, monkeypatch, alone):
    from core.ai import ai_pipeline

    encoder = _Encoder()
    loaded: list[str] = []
    monkeypatch.setattr(indexer, "load_encoder",
                        lambda name, **_kw: loaded.append(name) or encoder)
    monkeypatch.setattr(indexer, "translate_text", lambda text: text)
    _picture(tmp_path / "IMG_0001.png", 3)
    pipeline = ai_pipeline.Pipeline()
    # The whole pipeline is loaded for the same model.
    pipeline._models[(MODEL, indexer.resolve_device("auto"), True, True)] = SimpleNamespace(clip_model=encoder)

    results = pipeline.process_vectors([tmp_path / "IMG_0001.png"], MODEL,
                                       {"IMG_0001.png": {"visual": "a circle"}}, alone=alone)

    result = results["IMG_0001.png"]
    assert result["steps"] == ["vectors"] and result["model_name"] == MODEL
    assert result["embedding_dim"] == 16 and result["embedding"] and result["desc_embedding"]
    assert not set(result) & set(ai_jobs.TEXT_COLUMNS) and "faces" not in result
    # Alone, the whole pipeline's models are freed and only the encoder is loaded;
    # otherwise the whole pipeline lends its own.
    if alone:
        assert loaded == [MODEL] and list(pipeline._models) == [("encoder", MODEL, indexer.resolve_device("auto"))]
    else:
        assert loaded == [] and len(pipeline._models) == 1
