"""The text encoder runs in the runtime measured faster on this machine, with the same vectors (core/ai/text_encoder_runtime)."""

from __future__ import annotations

import json
import os
import signal
import time

import numpy as np
import pytest

from core.ai import precision_choice, text_encoder_runtime

torch = pytest.importorskip("torch")
pytest.importorskip("onnx")


@pytest.fixture
def tower():
    from transformers import Siglip2TextConfig, Siglip2TextModel

    torch.manual_seed(0)
    return Siglip2TextModel(Siglip2TextConfig(
        vocab_size=50, hidden_size=16, intermediate_size=32, num_hidden_layers=2,
        num_attention_heads=2, max_position_embeddings=8, projection_size=16,
        bos_token_id=1, eos_token_id=2, pad_token_id=0,
    )).eval()


IDS = torch.tensor([[5, 6, 7, 1, 0, 0, 0, 0]])
TWO = torch.tensor([[5, 6, 7, 1, 0, 0, 0, 0], [9, 8, 3, 4, 1, 0, 0, 0]])


@pytest.fixture
def choose(tmp_path, monkeypatch):
    """Run the choice with made-up timings: torch's first, then ONNX Runtime's."""

    def run(tower, *timings, revision="r1"):
        answers = iter(timings)
        monkeypatch.setattr(precision_choice, "_seconds", lambda run, model: next(answers))
        return text_encoder_runtime.faster_text_encoder(
            tower, "org/model", revision, IDS, folder=tmp_path / "runtimes", choices=tmp_path / "choices.json"
        )

    return run


def _vectors(tower, ids):
    with torch.no_grad():
        return tower(input_ids=ids).pooler_output.numpy()


def test_onnx_runtime_gives_the_same_vectors_for_one_or_more_texts(tower, choose):
    one, two = _vectors(tower, IDS), _vectors(tower, TWO)
    encode = choose(tower, 2.0, 1.0)
    np.testing.assert_allclose(encode(IDS), one, atol=1e-5)
    np.testing.assert_allclose(encode(TWO), two, atol=1e-5)
    assert tower.encoder is None  # its layers are not kept twice


def test_torch_stays_where_it_is_faster(tower, choose):
    before = _vectors(tower, IDS)
    assert choose(tower, 1.0, 2.0) is None
    np.testing.assert_array_equal(_vectors(tower, IDS), before)
    # And a machine that measured does not export or measure again.
    assert choose(tower) is None


def test_a_measured_machine_only_opens_the_file(tower, choose, monkeypatch):
    import copy

    again, expected = copy.deepcopy(tower), _vectors(tower, IDS)
    choose(tower, 2.0, 1.0)
    monkeypatch.setattr(text_encoder_runtime, "_export", lambda *a: pytest.fail("exported again"))
    np.testing.assert_allclose(choose(again)(IDS), expected, atol=1e-5)


def test_another_checkpoint_revision_is_exported_again(tower, choose):
    import copy

    changed = copy.deepcopy(tower)
    with torch.no_grad():
        changed.head.bias += 1.0
    expected = _vectors(changed, IDS)
    choose(tower, 2.0, 1.0)
    np.testing.assert_allclose(choose(changed, 2.0, 1.0, revision="r2")(IDS), expected, atol=1e-5)


def test_weights_of_an_unknown_revision_are_not_exported(tower, choose, tmp_path):
    assert choose(tower, revision="") is None
    assert not (tmp_path / "runtimes").exists()


def test_going_back_to_a_measured_revision_does_not_use_the_other_ones_file(tower, choose):
    import copy

    changed, first = copy.deepcopy(tower), copy.deepcopy(tower)
    with torch.no_grad():
        changed.head.bias += 1.0
    expected = _vectors(tower, IDS)
    choose(tower, 2.0, 1.0)
    choose(changed, 2.0, 1.0, revision="r2")
    np.testing.assert_allclose(choose(first, 2.0, 1.0)(IDS), expected, atol=1e-5)


def _off(run):
    return lambda hidden: run(hidden) * 1.01


def test_another_vector_is_refused(tower, choose, tmp_path, monkeypatch):
    real = text_encoder_runtime._open
    monkeypatch.setattr(text_encoder_runtime, "_open", lambda *a: _off(real(*a)))
    assert choose(tower) is None
    assert _vectors(tower, IDS).shape == (1, 16)
    assert [e["runtime"] for e in json.loads((tmp_path / "choices.json").read_text()).values()] == ["torch"]


def test_a_failed_export_leaves_torch_and_is_not_remembered(tower, choose, tmp_path, monkeypatch):
    def fail(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(text_encoder_runtime, "_export", fail)
    assert choose(tower) is None
    assert _vectors(tower, IDS).shape == (1, 16)
    assert not (tmp_path / "choices.json").exists()


def _export_killed(tower, choose, monkeypatch):
    """Run the choice in a process killed in the middle of the export, as the kernel does for memory."""

    def die(_tower, _hidden, path, _identity):
        scratch = path.parent / f".export-{path.name}-killed"
        scratch.mkdir()
        (scratch / "partial").write_bytes(b"x")
        os.kill(os.getpid(), signal.SIGKILL)

    with monkeypatch.context() as patch:
        patch.setattr(text_encoder_runtime, "_export", die)
        pid = os.fork()
        if pid == 0:
            signal.alarm(60)  # a fork that deadlocks ends too
            try:
                choose(tower)
            finally:
                os._exit(1)
        _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_a_killed_export_is_not_repeated_by_the_next_load(tower, choose, monkeypatch):
    before = _vectors(tower, IDS)
    _export_killed(tower, choose, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(text_encoder_runtime, "_export", lambda *a: pytest.fail("exported again"))
        assert choose(tower) is None
    np.testing.assert_array_equal(_vectors(tower, IDS), before)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_a_killed_export_is_tried_again_later_and_leaves_nothing_behind(tower, choose, tmp_path, monkeypatch):
    expected = _vectors(tower, IDS)
    _export_killed(tower, choose, monkeypatch)
    (mark,) = (tmp_path / "runtimes").glob("*.started")
    long_ago = time.time() - 2 * text_encoder_runtime._RETRY_SECONDS
    os.utime(mark, (long_ago, long_ago))
    np.testing.assert_allclose(choose(tower, 2.0, 1.0)(IDS), expected, atol=1e-5)
    assert [file.name for file in (tmp_path / "runtimes").iterdir()] == ["org--model.text.onnx"]
