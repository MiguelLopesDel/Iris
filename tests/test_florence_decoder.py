"""Our Florence-2 loop writes what transformers' ``generate`` writes (core/florence_decoder).

The loop reads the insides of transformers' classes, so an update of the library can break
it. These tests run the library that is installed on a tiny Florence-2 with random weights
(no download, CPU), in every precision Iris may use:

- full precision (float64, float32): the same tokens, one by one, once both settle ties the
  same way (see ``ties_in_order``);
- half precision (float16, bfloat16): rounding may pick another of two nearly tied words, so
  both score the same text, token by token, and the scores must agree;
- a loop that fails or writes something else is replaced by ``generate``.

With IRIS_INTEGRATION=1 the same comparison runs on the real Florence-2-large, on the GPU
when there is one.
"""
from __future__ import annotations

import os
from collections import namedtuple

import pytest
import torch
from PIL import Image, ImageDraw
from transformers import (
    BartConfig,
    Florence2Config,
    Florence2ForConditionalGeneration,
    GenerationConfig,
)

from core.ai import florence_decoder
from core.ai.florence_decoder import FlorenceDecoder, FlorenceGenerator, UnsupportedModel

IMAGE_TOKEN, PAD, EOS = 59, 1, 2
IMAGES = 5
FULL = [torch.float64, torch.float32]
HALF = [torch.float16, torch.bfloat16]


def tiny_model(seed: int = 0, dtype: torch.dtype = torch.float32, eos_scale: float = 1, **rules):
    """Florence-2 with the checkpoint's generation rules and random weights.

    The weights are larger than a fresh model's and the end token is made likelier: each image
    gets a text of its own, of its own length. A larger ``eos_scale`` ends most texts early.
    """
    torch.manual_seed(seed)
    text = BartConfig(
        vocab_size=60, d_model=32, encoder_layers=1, decoder_layers=2,
        encoder_attention_heads=4, decoder_attention_heads=4, encoder_ffn_dim=64,
        decoder_ffn_dim=64, max_position_embeddings=600, dropout=0.0, init_std=0.4,
    )
    vision = {
        "depths": [1, 1, 1, 1], "embed_dim": [8, 16, 16, 32], "num_heads": [1, 2, 2, 4],
        "num_groups": [1, 2, 2, 4], "window_size": 4, "projection_dim": 32,
        "drop_path_rate": 0.0,
    }
    config = Florence2Config(
        text_config=text.to_dict(), vision_config=vision, image_token_id=IMAGE_TOKEN
    )
    model = Florence2ForConditionalGeneration(config).eval().to(dtype)
    with torch.no_grad():
        model.get_input_embeddings().weight[EOS] *= eos_scale
    model.generation_config = GenerationConfig(**{
        "bos_token_id": 0, "eos_token_id": EOS, "pad_token_id": PAD,
        "decoder_start_token_id": 2, "forced_bos_token_id": 0, "forced_eos_token_id": EOS,
        "early_stopping": True, "no_repeat_ngram_size": 3, "num_beams": 3, **rules,
    })
    return model


def tiny_inputs(model, images: int = IMAGES, seed: int = 0):
    torch.manual_seed(1000 + seed)
    pixels = 3 * torch.randn(images, 3, 64, 64).to(model.dtype)
    with torch.inference_mode():
        places = model.model.get_image_features(pixels[:1]).pooler_output.shape[1]
    prompt = [IMAGE_TOKEN] * places + [0, 10, 11, EOS]
    return torch.tensor([prompt] * images), pixels


def library(model, ids, pixels, beams: int, limit: int):
    with torch.inference_mode():
        return model.generate(
            input_ids=ids, pixel_values=pixels, max_new_tokens=limit, num_beams=beams,
            do_sample=False,
        )


def texts(ids) -> list[list[int]]:
    """Each row without its padding: the batch's longest text decides how much there is."""
    return [[t for t in row if t != PAD] for row in ids.tolist()]


@pytest.mark.parametrize("dtype", FULL, ids=str)
@pytest.mark.parametrize("beams", [1, 3])
@pytest.mark.parametrize("seed", range(4))
def test_full_precision_writes_the_same_tokens(dtype, beams, seed):
    model = tiny_model(seed, dtype)
    ids, pixels = tiny_inputs(model, seed=seed)
    expected = texts(library(model, ids, pixels, beams, 150))
    decoder = FlorenceDecoder(model)
    assert texts(decoder.generate(ids, pixels, 150, beams)) == expected
    alone = [
        texts(decoder.generate(ids[i : i + 1], pixels[i : i + 1], 150, beams))[0]
        for i in range(IMAGES)
    ]
    assert alone == expected


Ranked = namedtuple("Ranked", "values indices")


@pytest.fixture
def ties_in_order(monkeypatch):
    """Both searches keep the first of equal scores, so that they can be compared exactly.

    Scores are float32 sums whatever the model's precision, so two beams can tie. Which one
    ``torch.topk`` returns first is unspecified, and ``generate`` calls it a second time, on
    its first answer, to choose the beams that go on: it may swap two that tied and keep the
    later. Neither choice is the right one. With one order for both, nothing may differ.
    """
    def topk(scores, k, dim=-1):
        values, indices = scores.sort(dim=dim, descending=True, stable=True)
        return Ranked(values.narrow(dim, 0, k), indices.narrow(dim, 0, k))

    monkeypatch.setattr(torch, "topk", topk)  # generate's
    monkeypatch.setattr(torch.Tensor, "topk", topk)  # the loop's


@pytest.mark.parametrize("images", [2, 8])
@pytest.mark.parametrize("seed", range(4, 12))
def test_full_precision_writes_the_same_tokens_whichever_images_end_first(
    seed, images, ties_in_order
):
    """Beams that swap rows, and images that end first, in the middle or last of a batch.

    In double precision, so rounding is not what could tell the two apart.
    """
    model = tiny_model(seed, torch.float64)
    ids, pixels = tiny_inputs(model, images=images, seed=seed)
    expected = texts(library(model, ids, pixels, 3, 150))
    assert texts(FlorenceDecoder(model).generate(ids, pixels, 150, 3)) == expected


@pytest.mark.parametrize("seed", range(5, 9))
def test_beams_that_tie_go_on_in_the_order_they_were_ranked(seed, ties_in_order, monkeypatch):
    """Issue #291: a tie for the last place is the only thing that told the two apart.

    That one was an accident of rounding (with other CPU kernels it does not happen). Here
    the logits are coarse, as half precision makes them, and beams tie all the time.
    """
    model = tiny_model(seed, torch.float64)
    model.lm_head.register_forward_hook(lambda _module, _args, logits: (2 * logits).round() / 2)
    ids, pixels = tiny_inputs(model, images=8, seed=seed)
    ties, ranked = [], torch.topk

    def topk(scores, k, **kwargs):
        if scores.shape == (8, 6):  # generate choosing the 3 beams that go on
            best = scores.sort(dim=1, descending=True).values
            ties.append(int((best[:, 2] == best[:, 3]).sum()))
        return ranked(scores, k, **kwargs)

    monkeypatch.setattr(torch, "topk", topk)
    expected = texts(library(model, ids, pixels, 3, 100))
    assert sum(ties) > 20
    assert texts(FlorenceDecoder(model).generate(ids, pixels, 100, 3)) == expected


# (images, beams, most tokens): one, two and eight images; a text cut at once, before, at and
# after the cache grows.
SEARCHES = [(1, 3, 70), (2, 2, 64), (8, 3, 100), (2, 5, 65), (8, 1, 40), (8, 4, 17), (1, 3, 1),
            (2, 3, 2)]


@pytest.mark.parametrize("dtype", FULL, ids=str)
@pytest.mark.parametrize("seed", range(20, 28))
def test_every_shape_of_search_writes_the_same_tokens(dtype, seed, ties_in_order):
    penalty = (1.0, 2.0, 0.0, -1.0)[seed % 4]
    model = tiny_model(seed, dtype, eos_scale=1 + seed % 3, length_penalty=penalty)
    decoder = FlorenceDecoder(model)
    for images, beams, limit in SEARCHES:
        ids, pixels = tiny_inputs(model, images=images, seed=seed)
        expected = texts(library(model, ids, pixels, beams, limit))
        assert texts(decoder.generate(ids, pixels, limit, beams)) == expected, (
            images, beams, limit
        )


@pytest.mark.parametrize("dtype", FULL, ids=str)
def test_what_the_vision_tower_saw_serves_every_task(dtype, monkeypatch):
    model = tiny_model(2, dtype)
    ids, pixels = tiny_inputs(model, seed=2)
    other = ids.clone()
    other[:, -3:-1] = torch.tensor([20, 21])  # another task: another prompt
    decoder = FlorenceDecoder(model)
    expected = [texts(library(model, task, pixels, 3, 60)) for task in (ids, other)]
    assert expected[0] != expected[1]
    features = decoder.look(pixels)
    monkeypatch.setattr(decoder, "look", lambda _: pytest.fail("looked again"))
    for task, written in zip((ids, other), expected, strict=True):
        assert texts(decoder.generate(task, pixels, 60, 3, features)) == written
    picked = torch.tensor([3, 1])
    got = texts(decoder.generate(ids[picked], pixels[picked], 60, 3, features[picked]))
    assert got == [expected[0][3], expected[0][1]]


def test_the_beams_of_an_image_share_its_keys(monkeypatch):
    model = tiny_model(1)
    ids, pixels = tiny_inputs(model, seed=1)
    sizes = []
    real = FlorenceDecoder._step

    def step(self, tokens, position, cache, encoder):
        sizes.append((tokens.shape[0], encoder.shape[1]))
        return real(self, tokens, position, cache, encoder)

    monkeypatch.setattr(FlorenceDecoder, "_step", step)
    FlorenceDecoder(model).generate(ids, pixels, 150, 3)
    assert all(rows == 3 * images for rows, images in sizes)
    assert len({images for _, images in sizes}) > 1  # also after an image leaves the batch


def test_a_failure_to_look_means_generate(monkeypatch):
    model = tiny_model()
    ids, pixels = tiny_inputs(model)
    expected = texts(library(model, ids, pixels, 3, 40))

    def fail(error):
        def look(*_args):
            raise error
        return look

    generator = FlorenceGenerator(model)
    with monkeypatch.context() as patch:
        patch.setattr(FlorenceDecoder, "look", fail(torch.OutOfMemoryError("full")))
        with pytest.raises(torch.OutOfMemoryError):
            generator.look(pixels)
        assert generator.why_library is None
        patch.setattr(FlorenceDecoder, "look", fail(AttributeError("moved")))
        assert generator.look(pixels) is None
    assert "AttributeError" in generator.why_library
    assert generator.look(pixels) is None
    assert texts(generator.generate(ids, pixels, max_new_tokens=40)) == expected


def test_the_tiny_models_cover_the_hard_cases():
    """Or the test above could pass on five copies of one short text."""
    written = []
    for seed in range(4):
        model = tiny_model(seed)
        ids, pixels = tiny_inputs(model, seed=seed)
        written.append(texts(library(model, ids, pixels, 3, 150)))
    assert any(len({len(t) for t in batch}) > 1 for batch in written)  # images end apart
    assert any(len({tuple(t) for t in batch}) > 2 for batch in written)
    lengths = [len(t) for batch in written for t in batch]
    assert max(lengths) == 151  # cut by the limit, past two growths of the cache
    assert min(lengths) < florence_decoder._FIRST_CACHE


@pytest.mark.parametrize("dtype", FULL + HALF, ids=str)
@pytest.mark.parametrize("seed", range(4))
def test_every_precision_scores_a_text_as_the_library_does(dtype, seed):
    model = tiny_model(seed, dtype)
    ids, pixels = tiny_inputs(model, seed=seed)
    decoder = FlorenceDecoder(model)
    for i, text in enumerate(decoder.generate(ids, pixels, 150, 3)):
        one = slice(i, i + 1)
        difference = decoder.step_difference(ids[one], pixels[one], text)
        assert difference < florence_decoder.STEP_TOLERANCE[dtype]


@pytest.mark.parametrize("rules", [
    {"no_repeat_ngram_size": 0}, {"no_repeat_ngram_size": 2}, {"length_penalty": 2.0},
    {"forced_bos_token_id": None},
], ids=str)
def test_the_rules_come_from_the_generation_config(rules):
    model = tiny_model(1, torch.float64, **rules)
    ids, pixels = tiny_inputs(model)
    expected = texts(library(model, ids, pixels, 3, 80))
    assert texts(FlorenceDecoder(model).generate(ids, pixels, 80, 3)) == expected


@pytest.mark.parametrize("rules", [
    {"early_stopping": False}, {"repetition_penalty": 1.3}, {"forced_eos_token_id": None},
    {"min_length": 20},
], ids=str)
def test_rules_the_loop_does_not_implement_use_generate(rules):
    model = tiny_model(1, torch.float64, **rules)
    with pytest.raises(UnsupportedModel):
        FlorenceDecoder(model)
    ids, pixels = tiny_inputs(model)
    generator = FlorenceGenerator(model)
    assert generator.why_library
    expected = texts(library(model, ids, pixels, 3, 40))
    assert texts(generator.generate(ids, pixels, max_new_tokens=40)) == expected


def test_a_good_loop_is_checked_once_and_kept(monkeypatch):
    model = tiny_model()
    ids, pixels = tiny_inputs(model)
    checks = []
    real = FlorenceDecoder.step_difference
    monkeypatch.setattr(
        FlorenceDecoder, "step_difference", lambda *a: checks.append(1) or real(*a)
    )
    generator = FlorenceGenerator(model)
    monkeypatch.setattr(model, "generate", lambda **_: pytest.fail("the loop was not used"))
    generator.generate(ids, pixels, max_new_tokens=10)
    assert checks == [1]  # a short text may agree by chance: the next is checked too
    for _ in range(3):
        generator.generate(ids, pixels, max_new_tokens=60)
    assert checks == [1, 1]
    assert generator.why_library is None


def _moved_layer(model, _monkeypatch):
    del model.model.language_model.decoder.layers[1].encoder_attn


def _renamed_decoder(model, _monkeypatch):
    del model.model.language_model.decoder.layernorm_embedding


def _wrong_position(_model, monkeypatch):
    real = FlorenceDecoder._step
    monkeypatch.setattr(
        FlorenceDecoder, "_step",
        lambda self, tokens, position, cache, encoder: real(
            self, tokens, max(position - 1, 0), cache, encoder
        ),
    )


def _not_a_number(_model, monkeypatch):
    monkeypatch.setattr(FlorenceDecoder, "step_difference", lambda *_: float("nan"))


@pytest.mark.parametrize("dtype", [torch.float32, *HALF], ids=str)
@pytest.mark.parametrize("damage", [_wrong_position, _not_a_number])
def test_a_loop_that_writes_something_else_is_replaced(dtype, damage, monkeypatch):
    model = tiny_model(1, dtype)
    ids, pixels = tiny_inputs(model)
    expected = texts(library(model, ids, pixels, 3, 60))
    damage(model, monkeypatch)
    generator = FlorenceGenerator(model)
    assert texts(generator.generate(ids, pixels, max_new_tokens=60)) == expected
    assert "differ from the library" in generator.why_library


@pytest.mark.parametrize("damage", [_moved_layer, _renamed_decoder])
def test_a_library_that_moved_its_parts_means_generate(damage, monkeypatch):
    model = tiny_model()
    ids, pixels = tiny_inputs(model)
    damage(model, monkeypatch)
    asked = []
    monkeypatch.setattr(model, "generate", lambda **kw: asked.append(kw) or "library")
    generator = FlorenceGenerator(model)
    assert generator.generate(ids, pixels) == "library"
    assert generator.generate(ids, pixels) == "library"
    assert len(asked) == 2 and asked[0]["num_beams"] == 3
    assert "AttributeError" in generator.why_library


def test_out_of_memory_is_left_to_the_caller(monkeypatch):
    model = tiny_model()
    ids, pixels = tiny_inputs(model)
    generator = FlorenceGenerator(model)

    def full(*_args, **_kwargs):
        raise torch.OutOfMemoryError("full")

    with monkeypatch.context() as patch:
        patch.setattr(FlorenceDecoder, "_encode", full)
        with pytest.raises(torch.OutOfMemoryError):
            generator.generate(ids, pixels)
    assert generator.why_library is None  # a smaller batch may still use the loop
    generator.generate(ids[:1], pixels[:1], max_new_tokens=10)
    assert generator.why_library is None


def test_padded_prompts_use_generate(monkeypatch):
    model = tiny_model()
    ids, pixels = tiny_inputs(model)
    mask = torch.ones_like(ids)
    generator = FlorenceGenerator(model)
    monkeypatch.setattr(model, "generate", lambda **_: "library")
    assert generator.generate(ids, pixels, attention_mask=mask) != "library"
    mask[0, -1] = 0
    assert generator.generate(ids, pixels, attention_mask=mask) == "library"


def _pictures() -> list[Image.Image]:
    """Synthetic: a blank, shapes, and a page with enough text to write for long."""
    shapes = Image.new("RGB", (640, 480), "skyblue")
    draw = ImageDraw.Draw(shapes)
    draw.rectangle((0, 320, 640, 480), fill="green")
    draw.ellipse((420, 40, 540, 160), fill="yellow")
    page = Image.new("RGB", (900, 1200), "white")
    draw = ImageDraw.Draw(page)
    for line in range(30):
        draw.text((40, 30 + 38 * line), f"Item {line}: {line * 37} units in box {line % 7}",
                  fill="black", font_size=28)
    return [Image.new("RGB", (64, 64), "gray"), shapes, page]


@pytest.mark.skipif(
    os.environ.get("IRIS_INTEGRATION") != "1",
    reason="loads Florence-2-large; run with IRIS_INTEGRATION=1",
)
@pytest.mark.parametrize("dtype", [torch.float32, *HALF], ids=str)
def test_the_real_model(dtype):
    from transformers import AutoProcessor

    device = "cuda" if torch.cuda.is_available() else "cpu"
    if dtype in HALF and device == "cpu":
        pytest.skip("half precision is for the GPU")
    name = "florence-community/Florence-2-large"
    processor = AutoProcessor.from_pretrained(name)
    model = Florence2ForConditionalGeneration.from_pretrained(name, dtype=dtype).to(device).eval()
    decoder, pictures = FlorenceDecoder(model), _pictures()
    for task in ("<MORE_DETAILED_CAPTION>", "<OD>", "<OCR>"):
        inputs = processor(
            text=[task] * len(pictures), images=pictures, return_tensors="pt"
        ).to(device, dtype)
        ids, pixels = inputs["input_ids"], inputs["pixel_values"]
        ours = decoder.generate(ids, pixels)
        if dtype == torch.float32:
            for i, text in enumerate(texts(ours)):
                one = slice(i, i + 1)
                assert text == texts(library(model, ids[one], pixels[one], 3, 512))[0]
        for i, text in enumerate(ours):
            one = slice(i, i + 1)
            difference = decoder.step_difference(ids[one], pixels[one], text)
            assert difference < florence_decoder.STEP_TOLERANCE[dtype]
