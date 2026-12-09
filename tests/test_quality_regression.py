"""The model quality regression suite: its synthetic catalogue and its arithmetic.

The suite itself (scripts/quality_regression.py) loads the real models and runs
on a developer machine; it runs here too with IRIS_QUALITY=1. What CI checks
is that the catalogue is drawn the same everywhere, that its answer holds
together, and that the metrics and the baseline comparison count right.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.quality import metrics
from tests.quality import synthetic_catalog as catalog

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def drawn(tmp_path_factory) -> tuple[Path, catalog.Manifest]:
    folder = tmp_path_factory.mktemp("synthetic")
    return folder, catalog.build(folder)


def test_the_same_seed_draws_the_same_catalogue(drawn, tmp_path):
    folder, _manifest = drawn
    catalog.build(tmp_path)
    assert catalog.fingerprint(tmp_path) == catalog.fingerprint(folder)


def test_the_answer_holds_together(drawn):
    folder, manifest = drawn
    names = {item.name for item in manifest.items}
    assert names == {path.name for path in folder.glob("*.png")}
    for query in manifest.queries:
        assert set(query.expected) <= names, query.text
        assert query.modes, query.text
    for item in manifest.items:
        assert not item.duplicate_of or item.duplicate_of in names
    # Every mode of the gallery is asked something.
    asked = {mode for query in manifest.queries for mode in query.modes}
    assert {catalog.QUICK, catalog.WRITTEN, *catalog.MODEL_MODES, catalog.QUICK_TRANSLATED} <= asked


def test_the_manifest_reads_back(drawn):
    folder, manifest = drawn
    again = catalog.Manifest.from_json((folder / "manifest.json").read_text(encoding="utf-8"))
    assert again == manifest


def test_ocr_counts_words_without_case_or_accents():
    found = metrics.ocr({"a.png": ["cão", "bravo"], "b.png": ["senha", "wifi"]},
                        {"a.png": "CUIDADO CAO BRAVO", "b.png": "senha do wi fi"})
    assert found["ocr.word_recall"] == metrics.Metric(0.75, 2)
    assert found["ocr.pictures_read_whole"] == metrics.Metric(0.5, 2)


def test_a_caption_is_right_when_it_names_the_subject():
    found = metrics.captions({"a.png": ["circle"], "b.png": ["tree"]},
                             {"a.png": "A red circle on a white background.", "b.png": "A green blob."})
    assert found["caption.names_the_subject"] == metrics.Metric(0.5, 2)


def test_ranking_takes_the_first_expected_picture():
    found = metrics.ranking("quick", [
        (["a.png"], ["a.png", "x.png"]),           # first
        (["b.png", "c.png"], ["x.png", "c.png"]),  # second, either answer counts
        (["d.png"], ["x.png"] * 10),                # missed
    ])
    assert found["search.quick.recall@1"].value == pytest.approx(1 / 3)
    assert found["search.quick.recall@5"].value == pytest.approx(2 / 3)
    assert found["search.quick.mrr"].value == pytest.approx((1 + 0.5) / 3)


def test_duplicates_count_pairs():
    found = metrics.duplicates([["a", "a1", "a2"]], [["a", "a1"], ["a2", "z"]])
    assert found["duplicates.pair_recall"] == metrics.Metric(1 / 3, 3)
    assert found["duplicates.pair_precision"] == metrics.Metric(0.5, 2)


def test_one_case_flipping_is_noise_and_two_are_a_regression():
    baseline = {"search.quick.recall@1": {"value": 0.9, "n": 20}}

    def change(value: float) -> metrics.Change:
        return metrics.compare({"search.quick.recall@1": metrics.Metric(value, 20)}, baseline)[0]

    assert not change(0.85).worse   # one search of twenty
    assert change(0.80).worse       # two
    assert change(1.0).better


@pytest.mark.skipif(os.environ.get("IRIS_QUALITY") != "1", reason="loads the real models: IRIS_QUALITY=1")
def test_the_models_have_not_regressed():
    command = [sys.executable, "scripts/quality_regression.py"]
    if os.environ.get("IRIS_QUALITY_MODEL"):
        command += ["--model", os.environ["IRIS_QUALITY_MODEL"]]
    finished = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    assert finished.returncode == 0, finished.stdout + finished.stderr
