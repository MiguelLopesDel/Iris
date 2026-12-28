"""Florence-2 reads and describes several images per call when the GPU holds them.

The batch changes only how images are grouped (core/gpu_batch.BatchSizer):
each image gets what it got alone, in order; the call size follows the free
memory and the memory an image was seen to need; an out-of-memory error
halves the call instead of costing an item its text. Captions, <OD> and <OCR>
all run together while core/florence_decoder writes the text; with
transformers' generate only captions gain, and the others go one by one. A
fake model and processor stand in for Florence-2 (no download).
"""
from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
import torch
from PIL import Image

from core.ai.gpu_batch import BatchSizer
from core.catalog.indexer_db import init_db
from core.indexing import indexer

MODEL = "sentence-transformers/clip-ViT-L-14"
SPECIAL = ("<pad>", "<s>", "</s>")
VOCAB: list[str] = list(SPECIAL)


def _token(piece: str) -> int:
    if piece not in VOCAB:
        VOCAB.append(piece)
    return VOCAB.index(piece)


class _Inputs(dict):
    def to(self, *_args):
        return self


class _Processor:
    """Florence-2's processor, reduced: an image is its red value at (0, 0).

    The real one resizes every image to 768x768, so images of any size stack
    into one tensor; here each is one number, which stacks just the same.
    """

    tokenizer = SimpleNamespace(pad_token="<pad>")

    def __call__(self, text, images, return_tensors="pt"):
        texts = [text] if isinstance(text, str) else text
        pictures = [images] if isinstance(images, Image.Image) else images
        assert len(texts) == len(pictures)
        return _Inputs(
            input_ids=torch.tensor([[_token(t)] for t in texts]),
            pixel_values=torch.tensor([[float(p.convert("RGB").getpixel((0, 0))[0])] for p in pictures]),
        )

    def batch_decode(self, ids, skip_special_tokens=False):
        texts = []
        for row in ids.tolist():
            pieces = [VOCAB[i] for i in row]
            if skip_special_tokens:
                pieces = [p for p in pieces if p not in SPECIAL]
            texts.append("".join(pieces))
        return texts

    def post_process_generation(self, text, task, image_size):
        # As the real one: it drops <s> and </s>, and knows nothing of <pad>.
        text = text.replace("<s>", "").replace("</s>", "")
        if task == "<OD>":
            return {task: {"labels": text.split(), "bboxes": [[0, 0, *image_size]] * len(text.split())}}
        return {task: text}


class _Model:
    """Answers depend on the image only; their lengths differ, so a batch is padded."""

    device = torch.device("cpu")
    dtype = torch.float32

    def __init__(self, fits: int | None = None):
        self.calls: list[int] = []  # images per caption call
        self.single: list[int] = []  # images per <OD> or <OCR> call
        self.last = 0  # images in the last call
        self.fits = fits

    def generate(self, input_ids, pixel_values, max_new_tokens, num_beams, do_sample=False, **_kw):
        assert (max_new_tokens, num_beams, do_sample) == (512, 3, False)
        captions = VOCAB[input_ids[0][0]] == "<MORE_DETAILED_CAPTION>"
        (self.calls if captions else self.single).append(len(input_ids))
        self.last = len(input_ids)
        if self.fits is not None and len(input_ids) > self.fits:
            raise torch.OutOfMemoryError("CUDA out of memory (fake)")
        rows = []
        for (task,), (red,) in zip(input_ids.tolist(), pixel_values.tolist(), strict=True):
            red = int(red)
            words = {
                "<MORE_DETAILED_CAPTION>": [f"a picture {red}", *[" and more"] * (red % 4)],
                "<OD>": [f"thing{red}", *[" other"] * (red % 3)],
                "<OCR>": [f"TEXT {red}", *[" LINE"] * (red % 2)],
            }[VOCAB[task]]
            rows.append([_token("</s>"), _token("<s>"), *map(_token, words), _token("</s>")])
        longest = max(map(len, rows))
        return torch.tensor([row + [_token("<pad>")] * (longest - len(row)) for row in rows])


class _Memory:
    """A GPU with ``free`` bytes; a call peaks at ``per_image`` bytes per image in it."""

    def __init__(self, model: _Model, free: int, per_image: int):
        self.model, self.free, self.per_image = model, free, per_image
        self.released = 0

    def available(self) -> int:
        return self.free

    def start(self) -> int:
        return 5_000

    def peak(self) -> int:
        return 5_000 + self.per_image * self.model.last

    def release(self) -> None:
        self.released += 1


class _Reader:
    def read(self, _picture):
        return "PLACA DE TESTE"

    def release(self):
        pass


class _Encoder:
    max_text_tokens = 77
    tokenizer = staticmethod(lambda text: {"input_ids": text.split()})

    def encode(self, inputs, batch_size=32, show_progress_bar=False, **_kwargs):
        return np.ones((len(inputs), 8), dtype=np.float32)


class _Fast:
    """The fast loop working: it answers what the model would."""

    why_library = None

    def __init__(self, model: _Model):
        self.model = model
        self.looked: list[float] = []  # every image the vision tower was shown

    def look(self, pixel_values):
        self.looked += pixel_values[:, 0].tolist()
        return pixel_values + 1000

    def generate(self, input_ids, pixel_values, attention_mask=None, features=None, **options):
        assert torch.equal(features, pixel_values + 1000)  # each image with its own
        return self.model.generate(input_ids, pixel_values, **options)


def _models(
    model: _Model, sizer: BatchSizer | None = None, *, ocr: bool = True, fast: bool = False
):
    models = indexer.LoadedModels(
        reader=_Reader(), florence_model=model, florence_processor=_Processor(),
        clip_model=_Encoder(), whisper_model=None, dtype=torch.float32,
        taxonomy_rows=[], taxonomy_embeddings=None, florence_ocr=ocr,
        florence_generator=_Fast(model) if fast else None,
    )
    if sizer is not None:
        models.florence_batches = sizer
    return models


def _config(media: Path, db: Path) -> indexer.IndexerConfig:
    return indexer.IndexerConfig(
        media_dir=media, db_path=db, model_name=MODEL, batch_size=8, device="cpu",
        recursive=False, limit=None, rebuild_faiss_only=False, caption_model="large",
        whisper_model="none", sample_manifest=None, library_name="media",
        library_root=media.parent, copy_to_library=False, extract_faces=False, florence_ocr=True,
    )


def _images() -> list[Image.Image]:
    sizes = [(300, 200), (64, 64), (1200, 900), (90, 400), (640, 480), (32, 48)]
    return [Image.new("RGB", size, (10 + 37 * i, 90, 160)) for i, size in enumerate(sizes)]


def test_images_together_get_what_each_gets_alone(tmp_path):
    images = _images()
    alone = _Model()
    config = _config(tmp_path, tmp_path / "x.db")
    expected = indexer.describe_images(images, _models(alone), config)
    assert set(alone.calls) == {1}  # without a GPU: one image per call, as always

    together = _Model()
    models = _models(together, BatchSizer(_Memory(together, free=10**9, per_image=100)))
    described = indexer.describe_images(images, models, config)

    assert described == expected
    # The first call alone (it measures), then growing, measured at each step.
    assert together.calls == [1, 2, 3]
    assert together.single == [1] * len(images)  # <OD>
    assert "<pad>" not in repr(described)
    assert all(visual and tags for visual, tags in described)


def test_every_task_runs_together_with_the_fast_loop(tmp_path):
    images = _images()
    config = _config(tmp_path, tmp_path / "x.db")
    alone = _models(_Model())
    assert alone.florence_generator.why_library  # the fake has no layers to read: generate
    expected = indexer.describe_images(images, alone, config)
    read = indexer.florence_ocr_images(images, alone)

    model = _Model()
    models = _models(model, BatchSizer(_Memory(model, free=10**9, per_image=100)), fast=True)
    assert indexer.describe_images(images, models, config) == expected
    assert model.calls == [1, 2, 3] and model.single == [1, 2, 3]  # each task on its own
    assert indexer.florence_ocr_images(images, models) == read
    assert model.single == [1, 2, 3] * 2
    assert read[0] == "TEXT 10" and all(text.startswith("TEXT") for text in read)

    # A loop that gave up on the way: captions still run together, the others do not.
    models.florence_generator = _Fast(model)
    models.florence_generator.why_library = "broken"
    model.calls.clear()
    model.single.clear()
    assert indexer.describe_images(images, models, config) == expected
    assert model.calls == [6] and model.single == [1] * len(images)


def test_the_vision_tower_sees_each_image_once(tmp_path, monkeypatch):
    monkeypatch.setattr(indexer, "translate_text", lambda text: text)
    images = _images()
    config = _config(tmp_path, tmp_path / "x.db")
    expected = _models(_Model())
    items = [
        # Every other one has text to read: the tasks run on different images.
        {"face_image": image, "read_text": "SIGN" if i % 2 else "", "audio_text": ""}
        for i, image in enumerate(images)
    ]
    one_by_one = [dict(item) for item in items]
    assert indexer.add_florence_texts(one_by_one, expected, config) == []

    model = _Model(fits=3)
    models = _models(model, BatchSizer(_Memory(model, free=10**9, per_image=100)), fast=True)
    assert indexer.add_florence_texts(items, models, config) == []
    assert [{**item, "face_image": None} for item in items] == [
        {**item, "face_image": None} for item in one_by_one
    ]
    looked = models.florence_generator.looked
    assert sorted(looked) == sorted(float(image.getpixel((0, 0))[0]) for image in images)


def test_one_generator_serves_each_loaded_model():
    model = _Model()
    models = _models(model)
    assert models.florence_generator.model is model
    none = indexer.LoadedModels(
        reader=None, florence_model=None, florence_processor=None, clip_model=None,
        whisper_model=None, dtype=torch.float32, taxonomy_rows=[], taxonomy_embeddings=None,
    )
    assert none.florence_generator is None
    assert indexer.describe_images(_images()[:2], none, None) == [("N/A", "N/A")] * 2


def test_an_image_florence_fails_on_costs_only_itself(tmp_path):
    class Choosy(_Model):
        def generate(self, input_ids, pixel_values, **options):
            if 47.0 in pixel_values:
                raise ValueError("unreadable")
            return super().generate(input_ids, pixel_values, **options)

    images = _images()  # the second one's red value is 47
    config = _config(tmp_path, tmp_path / "x.db")
    expected = indexer.describe_images(images, _models(_Model()), config)
    expected[1] = ("", "")
    model = Choosy()
    models = _models(model, BatchSizer(_Memory(model, free=10**9, per_image=100)), fast=True)
    assert indexer.describe_images(images, models, config) == expected
    texts = indexer.florence_ocr_images(images, models)
    assert texts[1] == "" and all(texts[:1] + texts[2:])


def test_out_of_memory_halves_the_call_and_no_item_fails(tmp_path):
    images = _images()
    config = _config(tmp_path, tmp_path / "x.db")
    expected = indexer.describe_images(images, _models(_Model()), config)

    model = _Model(fits=2)
    memory = _Memory(model, free=10**9, per_image=100)
    models = _models(model, BatchSizer(memory))
    described = indexer.describe_images(images, models, config)

    assert described == expected
    assert all(visual and tags for visual, tags in described)
    # One, two, three (out of memory: again as one), then the last two.
    assert model.calls == [1, 2, 3, 1, 2]
    assert memory.released == 1

    # The next round remembers that three did not fit.
    model.calls.clear()
    assert indexer.describe_images(images, models, config) == expected
    assert model.calls == [2, 2, 2]


def test_a_batch_that_fails_for_another_reason_runs_one_by_one(tmp_path, monkeypatch):
    images = _images()
    config = _config(tmp_path, tmp_path / "x.db")
    expected = indexer.describe_images(images, _models(_Model()), config)

    def broken(*_args, **_options):
        raise ValueError("not memory")

    model = _Model()
    ask = indexer._ask_florence
    monkeypatch.setattr(
        indexer, "_ask_florence",
        lambda images, *a, **kw: (ask if len(images) == 1 else broken)(images, *a, **kw),
    )
    models = _models(model, BatchSizer(_Memory(model, free=10**9, per_image=100)))
    assert indexer.describe_images(images, models, config) == expected
    assert set(model.calls) == {1}


class _Measured:
    """A GPU whose calls peak at ``per_item`` bytes per input."""

    def __init__(self, free: int):
        self.free, self.used, self.per_item = free, 0, 100

    def available(self):
        return self.free

    def start(self):
        self.used = 0
        return 0

    def peak(self):
        return self.used

    def release(self):
        pass

    def call(self, sizes):
        def run(chunk):
            sizes.append(len(chunk))
            self.used = self.per_item * len(chunk)
            return [item * 2 for item in chunk]
        return run


def test_call_size_follows_free_memory_and_observed_cost():
    memory = _Measured(free=1_000)
    sizer = BatchSizer(memory)
    sizes: list[int] = []

    assert sizer.run("k", list(range(10)), memory.call(sizes)) == [i * 2 for i in range(10)]
    assert sizes == [1, 2, 4, 3]  # no measure yet: one; then at most twice the largest that ran

    memory.free, sizes[:] = 350, []
    sizer.run("k", list(range(10)), memory.call(sizes))
    assert sizes == [3, 3, 3, 1]

    memory.free, memory.per_item, sizes[:] = 1_000, 200, []
    sizer.run("k", list(range(15)), memory.call(sizes))
    # 8 (twice 4) measured at 200 each: the costliest seen counts from then on,
    # and 4 is the most that stays under 1000 bytes (5 would fill them).
    assert sizes == [8, 4, 3]

    memory.free, sizes[:] = 10**12, []
    sizer.run("k", [1, 2], memory.call(sizes))
    assert sizes == [2]  # never more than the work at hand

    sizes[:] = []
    sizer.run("other", list(range(4)), memory.call(sizes))
    assert sizes == [1, 2, 1]  # each kind of call is measured on its own

    no_gpu, sizes[:] = BatchSizer(None), []
    no_gpu.run("k", list(range(4)), memory.call(sizes))
    assert sizes == [1, 1, 1, 1]


def test_a_fixed_cost_does_not_keep_calls_small():
    """Part of what a call needs does not grow with it: 200 bytes here, plus 50 per input."""
    memory, sizes = _Measured(free=700), []
    sizer = BatchSizer(memory)

    def call(chunk):
        out = memory.call(sizes)(chunk)
        memory.used = 200 + 50 * len(chunk)
        return out

    for _ in range(4):
        sizer.run("k", list(range(8)), call)
    assert sizes[:2] == [1, 2] and sizes[-1] == 8  # at 250 each, as one input says, 2 would fit


def test_a_size_that_overflowed_is_not_tried_at_every_call():
    memory, sizes = _Measured(free=1_000), []
    sizer = BatchSizer(memory)

    def call(chunk):
        if len(chunk) > 5:
            sizes.append(-len(chunk))
            raise torch.OutOfMemoryError("full")  # although it was measured to fit
        return memory.call(sizes)(chunk)

    for _ in range(20):
        assert sizer.run("k", list(range(8)), call) == [2 * i for i in range(8)]
    assert [n for n in sizes if n < 0] == [-8, -7, -6]  # each once
    assert sizes[-2:] == [5, 3]


def test_only_out_of_memory_is_retried():
    sizer = BatchSizer(_Measured(free=10**9))
    sizer.cost["k"] = 1.0

    def broken(chunk):
        raise ValueError("not memory")

    with pytest.raises(ValueError):
        sizer.run("k", [1, 2, 3], broken)


def _media(folder: Path) -> list[Path]:
    folder.mkdir()
    for i, size in enumerate([(300, 200), (64, 64), (800, 600)]):
        Image.new("RGB", size, (20 + 50 * i, 90, 160)).save(folder / f"IMG_000{i + 1}.png")
    frames = [Image.new("RGB", (64, 64), color) for color in ((200, 30, 30), (30, 200, 30))]
    frames[0].save(folder / "IMG_0004.gif", save_all=True, append_images=frames[1:], duration=100)
    files = sorted(folder.iterdir())
    video = folder / "VID_0001.mp4"
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"), 10, (64, 48))
    for index in range(30):
        writer.write(np.full((48, 64, 3), (60, 120, (index * 8) % 255), np.uint8))
    writer.release()
    if video.exists() and cv2.VideoCapture(str(video)).isOpened():
        files.append(video)
    return files


def _index(tmp_path: Path, name: str, files: list[Path], models) -> dict[str, tuple]:
    db = tmp_path / f"{name}.db"
    init_db(db).close()
    indexer.process_images(_config(files[0].parent, db), explicit_files=files,
                           dedup_enabled=False, models=models)
    with sqlite3.connect(db) as conn:
        return {
            row[0]: row[1:]
            for row in conn.execute(
                "SELECT arquivo, texto_extraido, descricao_ia, tags, visual_json, objects FROM media"
            )
        }


@pytest.mark.parametrize("fast", [False, True], ids=["generate", "fast loop"])
def test_indexing_a_batch_together_stores_what_one_by_one_stores(tmp_path, monkeypatch, fast):
    monkeypatch.setattr(indexer, "translate_text", lambda text: f"in english {text}")
    files = _media(tmp_path / "media")

    alone = _Model()
    expected = _index(tmp_path, "alone", files, _models(alone))
    together = _Model(fits=3)
    stored = _index(tmp_path, "together", files, _models(
        together, BatchSizer(_Memory(together, free=10**9, per_image=100)), fast=fast))

    assert set(alone.calls) == {1}
    assert max(together.calls) > 1
    assert (max(together.single) > 1) is fast
    assert sorted(stored) == sorted(path.name for path in files)
    assert stored == expected
    assert all("TEXT" in row[0] and row[1] for row in stored.values())  # Florence read and described


@pytest.mark.parametrize("copied", [False, True], ids=["in place", "library copy"])
def test_a_forced_reimport_keeps_the_item_and_what_refers_to_it(tmp_path, monkeypatch, copied):
    """It came back with a new id, out of its albums and favourites."""
    monkeypatch.setattr(indexer, "translate_text", lambda text: text)
    video = _media(tmp_path / "media")[-1]
    if video.suffix != ".mp4":
        pytest.skip("this OpenCV writes no video")
    db = tmp_path / "forced.db"
    init_db(db).close()
    config = _config(video.parent, db)
    config = dataclasses.replace(config, copy_to_library=copied, library_root=tmp_path / "library")

    def index(**changes):
        indexer.process_images(dataclasses.replace(config, **changes), explicit_files=[video],
                               dedup_enabled=False, models=_models(_Model()))
        with sqlite3.connect(db) as conn:
            return conn.execute("SELECT id, arquivo, caminho, imported_at, descricao_ia FROM media").fetchall()

    [first] = index()
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO collections (id, name, created_at) VALUES (1, 'Férias', '')")
        conn.execute("INSERT INTO media_collections (meme_id, collection_id) VALUES (?, 1)", (first[0],))
        conn.execute("UPDATE media SET arquivo = 'praia.mp4', descricao_ia = 'old'")
    [again] = index(force_reimport_video_audio=True)

    assert again == (first[0], "praia.mp4", *first[2:])  # described again, the name given to it kept
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT meme_id FROM media_collections").fetchall() == [(first[0],)]
        assert conn.execute("SELECT media_id FROM media_vectors").fetchall() == [(first[0],)]


def test_only_files_with_text_are_read_by_florence(tmp_path, monkeypatch):
    monkeypatch.setattr(indexer, "translate_text", lambda text: text)
    files = _media(tmp_path / "media")
    answers = iter(["", "PLACA", "", "PLACA", "PLACA"])
    model = _Model()
    models = _models(model, BatchSizer(_Memory(model, free=10**9, per_image=100)), fast=True)
    models.reader = SimpleNamespace(
        read=lambda _picture: next(answers), release=lambda: None
    )
    stored = _index(tmp_path, "db", files, models)

    read = [name for name, row in sorted(stored.items()) if "TEXT" in row[0]]
    assert read == [path.name for path, has in zip(files, [0, 1, 0, 1, 1], strict=False) if has]
    assert all(row[1] for row in stored.values())  # every one is described


def test_an_item_that_cannot_be_finished_fails_alone(tmp_path, monkeypatch):
    def translate(text):
        if "TEXT 70" in text:
            raise RuntimeError("translator down")
        return text

    monkeypatch.setattr(indexer, "translate_text", translate)
    files = _media(tmp_path / "media")
    model = _Model()
    stored = _index(tmp_path, "db", files, _models(
        model, BatchSizer(_Memory(model, free=10**9, per_image=100))))

    assert "IMG_0002.png" not in stored  # its red value is 70
    assert sorted(stored) == sorted(path.name for path in files if path.name != "IMG_0002.png")


def test_the_text_reader_hands_its_memory_back_before_florence_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(indexer, "translate_text", lambda text: text)
    model = _Model()
    models = _models(model)
    events = []
    models.reader = SimpleNamespace(
        read=lambda _picture: events.append("read") or "PLACA",
        release=lambda: events.append(f"release, florence calls: {len(model.calls)}"),
    )
    files = _media(tmp_path / "media")
    _index(tmp_path, "db", files, models)

    assert events == ["read"] * len(files) + ["release, florence calls: 0"]
    assert model.calls


def test_a_page_the_text_reader_read_is_not_read_again(tmp_path, monkeypatch):
    monkeypatch.setattr(indexer, "translate_text", lambda text: text)
    limit = indexer.FLORENCE_OCR_MAX_WORDS
    files = _media(tmp_path / "media")[:3]
    answers = iter([" ".join(["palavra"] * words) for words in (limit, limit + 1, 1)])
    model = _Model()
    models = _models(model, BatchSizer(_Memory(model, free=10**9, per_image=100)), fast=True)
    models.reader = SimpleNamespace(read=lambda _picture: next(answers), release=lambda: None)
    stored = _index(tmp_path, "db", files, models)

    assert ["TEXT" in stored[path.name][0] for path in files] == [True, False, True]
    assert all(row[1] for row in stored.values())  # every one is still described


def test_one_image_alone_follows_the_same_limit():
    models = _models(_Model())
    words = ["palavra"] * indexer.FLORENCE_OCR_MAX_WORDS
    assert indexer.florence_reads_too(" ".join(words), models)
    assert not indexer.florence_reads_too(" ".join([*words, "mais"]), models)
    assert not indexer.florence_reads_too("", models)
    assert not indexer.florence_reads_too(None, models)
    assert not indexer.florence_reads_too("PLACA", _models(_Model(), ocr=False))
