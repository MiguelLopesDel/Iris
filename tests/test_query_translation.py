"""A multilingual model searches with the query as typed plus a local translation."""
from __future__ import annotations

import numpy as np

from core.search import query_translation, search_engine
from core.search.vector_store import VectorStore


class _Encoder:
    """Maps each text to a fixed unit vector so the combination is checkable."""

    vectors = {"cachorro": np.array([1.0, 0.0, 0.0]), "dog": np.array([0.0, 1.0, 0.0])}

    def __init__(self):
        self.calls: list[str] = []

    def encode(self, text):
        self.calls.append(text)
        return self.vectors.get(text, np.array([0.0, 0.0, 1.0]))


def _engine(model_name: str) -> search_engine.IrisEngine:
    engine = search_engine.IrisEngine.__new__(search_engine.IrisEngine)
    engine.model = _Encoder()
    engine.model_name = model_name
    engine.vector_store = VectorStore.__new__(VectorStore)
    return engine


def test_siglip_averages_the_typed_query_and_its_local_translation(monkeypatch):
    monkeypatch.setattr(query_translation, "to_english", lambda text: "dog")
    engine = _engine("google/siglip2-base-patch16-224")

    vector, shown = engine.encode_text("cachorro")

    assert engine.model.calls == ["cachorro", "dog"]
    assert np.allclose(vector[0][:2], [2 ** -0.5, 2 ** -0.5])
    assert shown == "dog"


def test_without_a_translation_the_typed_query_is_used_alone(monkeypatch):
    monkeypatch.setattr(query_translation, "to_english", lambda text: "")
    engine = _engine("google/siglip2-base-patch16-224")

    vector, shown = engine.encode_text("cachorro")

    assert engine.model.calls == ["cachorro"]
    assert np.allclose(vector[0][:2], [1.0, 0.0])
    assert shown == "cachorro"


def test_siglip_never_calls_the_web_translator(monkeypatch):
    monkeypatch.setattr(query_translation, "to_english", lambda text: "")

    def web(*_a, **_k):
        raise AssertionError("the query must not leave the machine")

    monkeypatch.setattr(search_engine, "GoogleTranslator", web)
    _engine("google/siglip2-base-patch16-224").encode_text("cachorro")


class _Web:
    """Stands in for GoogleTranslator; records what it was asked."""

    calls: list[str] = []
    answer: str | None = "dog"

    def __init__(self, **_k):
        pass

    def translate(self, text):
        _Web.calls.append(text)
        if _Web.answer is None:
            raise RuntimeError("TooManyRequests")
        return _Web.answer


def _web(monkeypatch, answer):
    _Web.calls, _Web.answer = [], answer
    monkeypatch.setattr(search_engine, "GoogleTranslator", _Web)
    monkeypatch.setenv("IRIS_TRANSLATE_QUERIES", "1")
    query_translation.reset_online_translation_state()


def test_clip_searches_a_translated_query_by_the_translation_alone(monkeypatch):
    """To CLIP the typed Portuguese is near noise: averaging it in ranked worse than the English."""
    monkeypatch.setattr(query_translation, "to_english", lambda text: "dog")
    _web(monkeypatch, "never asked")
    engine = _engine("sentence-transformers/clip-ViT-L-14")

    vector, shown = engine.encode_text("cachorro")

    assert engine.model.calls == ["dog"]
    assert np.allclose(vector[0][:2], [0.0, 1.0])
    assert shown == "dog"
    assert _Web.calls == []  # the local model answered: nothing left the machine


def test_clip_asks_the_web_only_when_the_local_model_is_unavailable(monkeypatch):
    monkeypatch.setattr(query_translation, "to_english", lambda text: "")
    _web(monkeypatch, "dog")
    engine = _engine("sentence-transformers/clip-ViT-L-14")

    _vector, shown = engine.encode_text("cachorro")

    assert _Web.calls == ["cachorro"] and shown == "dog"


def test_a_blocked_web_translator_no_longer_leaves_clip_searching_portuguese(monkeypatch):
    """The web service refusing (rate limit) used to send the query to CLIP untranslated."""
    monkeypatch.setattr(query_translation, "to_english", lambda text: "dog")
    _web(monkeypatch, None)
    engine = _engine("sentence-transformers/clip-ViT-L-14")

    vector, shown = engine.encode_text("cachorro")

    assert shown == "dog" and np.allclose(vector[0][:2], [0.0, 1.0])


def test_a_query_no_translator_rendered_is_flagged(monkeypatch):
    monkeypatch.setattr(query_translation, "to_english", lambda text: "")
    _web(monkeypatch, None)
    engine = _engine("sentence-transformers/clip-ViT-L-14")

    vector, shown, english = engine._encode_english_only("cachorro", True)

    assert english == "" and shown == "cachorro"
    assert np.allclose(vector[0][:2], [1.0, 0.0])


def test_an_english_query_is_not_flagged_as_untranslated(monkeypatch):
    monkeypatch.setattr(query_translation, "to_english", lambda text: text)
    engine = _engine("sentence-transformers/clip-ViT-L-14")

    _vector, shown, english = engine._encode_english_only("dog", True)

    assert english == "dog" and engine.model.calls == ["dog"]


def test_text_read_from_an_item_is_translated_locally_a_sentence_at_a_time(monkeypatch):
    seen = []
    monkeypatch.setattr(query_translation, "to_english", lambda text: seen.append(text) or text.upper())

    def web(**_k):
        raise AssertionError("the text must not leave the machine")

    out = query_translation.text_to_english("bom dia. tudo bem?\nate logo", allow_online=True, translator_cls=web)

    assert seen == ["bom dia.", "tudo bem?", "ate logo"]
    assert out == "BOM DIA.\nTUDO BEM?\nATE LOGO"


def test_text_stays_as_read_when_no_translator_may_answer(monkeypatch):
    monkeypatch.setattr(query_translation, "to_english", lambda text: "")

    assert query_translation.text_to_english("bom dia", allow_online=False) == "bom dia"


def test_local_translation_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("IRIS_LOCAL_QUERY_TRANSLATION", "0")
    query_translation.to_english.cache_clear()

    assert query_translation.to_english("cachorro") == ""


def test_a_search_says_when_its_query_went_untranslated(monkeypatch):
    from core.search.search_types import SearchOptions

    _web(monkeypatch, None)
    engine = _engine("sentence-transformers/clip-ViT-L-14")
    monkeypatch.setattr(engine, "_try_concept_embedding", lambda query: None, raising=False)
    monkeypatch.setattr(engine, "search_by_embedding", lambda **_k: [], raising=False)

    for local, flagged in (("", True), ("dog", False)):
        monkeypatch.setattr(query_translation, "to_english", lambda text, local=local: local)
        options = SearchOptions()
        engine.search_text("cachorro", options)
        assert options.untranslated is flagged


def test_the_hint_says_the_query_may_leave_only_for_a_model_that_reads_english_alone(monkeypatch):
    # A multilingual model translates on the server; only CLIP can fall back
    # to the web translator, and only when the instance allows it.
    from types import SimpleNamespace

    import server

    def may_leave(model: str) -> bool:
        return server._query_may_leave(SimpleNamespace(engine=SimpleNamespace(model_name=model)))

    monkeypatch.setattr(server, "_LOAD_MODEL", True)
    monkeypatch.setenv("IRIS_TRANSLATE_QUERIES", "1")
    assert not may_leave("google/siglip2-base-patch16-224")
    assert may_leave("sentence-transformers/clip-ViT-L-14")

    monkeypatch.setenv("IRIS_TRANSLATE_QUERIES", "0")
    assert not may_leave("sentence-transformers/clip-ViT-L-14")
    monkeypatch.setattr(server, "_LOAD_MODEL", False)
    monkeypatch.setenv("IRIS_TRANSLATE_QUERIES", "1")
    assert not may_leave("sentence-transformers/clip-ViT-L-14")


def test_the_query_is_translated_while_the_typed_words_are_encoded(monkeypatch):
    import threading

    translating = threading.Event()

    def to_english(text):
        translating.set()
        return "dog on the beach"

    class Model:
        def __init__(self):
            self.saw_translation_running = []

        def encode(self, text):
            # Waits for the translation to start: done in turn, it never would.
            self.saw_translation_running.append(translating.wait(timeout=5))
            return np.ones(4, dtype=np.float32)

    monkeypatch.setattr(query_translation, "to_english", to_english)
    model = Model()
    _vector, shown = query_translation.encode_multilingual(model, "cachorro na praia")
    assert shown == "dog on the beach"
    assert model.saw_translation_running[0] is True


def test_a_failed_translation_reaches_the_caller(monkeypatch):
    import pytest

    def to_english(text):
        raise RuntimeError("translator gone")

    class Model:
        def encode(self, text):
            return np.ones(4, dtype=np.float32)

    monkeypatch.setattr(query_translation, "to_english", to_english)
    with pytest.raises(RuntimeError, match="translator gone"):
        query_translation.encode_multilingual(Model(), "cachorro")


def test_the_local_translator_uses_the_precision_chooser_it_is_given(monkeypatch):
    from core.ai import precision_choice

    monkeypatch.setattr(query_translation, "load_local_model", lambda: ("tokenizer", "float32 model"))
    monkeypatch.setattr(query_translation, "_generate", lambda tokenizer, model, text: f"{model}: {text}")
    chosen = []
    monkeypatch.setattr(
        precision_choice, "faster_of", lambda model, name, run: chosen.append(name) or "int8 model"
    )
    plain = query_translation.LocalTranslator()
    assert plain.translate("gato") == "float32 model: gato"  # no chooser: float32, nothing timed
    chooser = query_translation.LocalTranslator(choose_precision="core.ai.precision_choice:faster_of")
    assert chooser.translate("gato") == "int8 model: gato"
    assert chooser.translate("cão") == "int8 model: cão"
    assert chosen == [query_translation.MODEL]  # chosen once


def test_the_same_query_again_is_not_encoded_again(monkeypatch):
    monkeypatch.setattr(query_translation, "to_english", lambda text: "dog")
    monkeypatch.setattr(query_translation, "cached", lambda text: True)
    engine = _engine("google/siglip2-base-patch16-224")

    first, _ = engine.encode_text("cachorro")
    first[0][0] = 9.0  # a caller's change must not reach the kept answer
    again, shown = engine.encode_text("cachorro")
    other, _ = engine.encode_text("gato")

    assert engine.model.calls == ["cachorro", "dog", "gato", "dog"]
    assert np.allclose(again[0][:2], [2 ** -0.5, 2 ** -0.5])
    assert shown == "dog"
    assert not np.allclose(other, again)


def test_an_untranslated_answer_is_not_kept(monkeypatch):
    # The translator was not available: the next search tries it again.
    monkeypatch.setattr(query_translation, "to_english", lambda text: "")
    monkeypatch.setattr(query_translation, "cached", lambda text: False)
    engine = _engine("google/siglip2-base-patch16-224")

    engine.encode_text("cachorro")
    engine.encode_text("cachorro")

    assert engine.model.calls == ["cachorro", "cachorro"]
