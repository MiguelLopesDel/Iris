"""A model's precision is the one measured faster on this machine, saved per machine (core/ai/precision_choice)."""

from __future__ import annotations

import json

import pytest

from core.ai import precision_choice

torch = pytest.importorskip("torch")


def _model():
    return torch.nn.Sequential(torch.nn.Linear(8, 8)).eval()


def _is_int8(model) -> bool:
    return any("quantized" in type(module).__module__ for module in model.modules())


@pytest.mark.parametrize(("float32", "int8", "expected"), [(2.0, 1.0, "int8"), (1.0, 2.0, "float32")])
def test_the_faster_way_here_is_kept_and_saved(tmp_path, monkeypatch, float32, int8, expected):
    path = tmp_path / "choices.json"
    monkeypatch.setattr(precision_choice, "_seconds", lambda run, model: int8 if _is_int8(model) else float32)
    chosen = precision_choice.faster_of(_model(), "m", lambda model: None, path)
    assert _is_int8(chosen) is (expected == "int8")
    saved = json.loads(path.read_text())
    assert [entry["precision"] for entry in saved.values()] == [expected]


def test_a_machine_that_measured_does_not_measure_again(tmp_path, monkeypatch):
    path = tmp_path / "choices.json"
    path.write_text(json.dumps({precision_choice.machine_key("m"): {"precision": "int8"}}))

    def never(run, model):
        raise AssertionError("timed again")

    monkeypatch.setattr(precision_choice, "_seconds", never)
    assert _is_int8(precision_choice.faster_of(_model(), "m", lambda model: None, path))


def test_another_machine_measures_for_itself(tmp_path, monkeypatch):
    path = tmp_path / "choices.json"
    path.write_text(json.dumps({"another cpu | torch 0 | m | threads 1": {"precision": "int8"}}))
    monkeypatch.setattr(precision_choice, "_seconds", lambda run, model: 2.0 if _is_int8(model) else 1.0)
    assert not _is_int8(precision_choice.faster_of(_model(), "m", lambda model: None, path))


def test_without_int8_the_model_runs_as_it_is(tmp_path, monkeypatch):
    monkeypatch.setattr(precision_choice, "int8_of", lambda model: None)
    model = _model()
    assert precision_choice.faster_of(model, "m", lambda m: None, tmp_path / "c.json") is model
    assert not (tmp_path / "c.json").exists()
