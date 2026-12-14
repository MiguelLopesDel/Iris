"""The search model in memory: loaded by halves when needed, given back when not."""
from __future__ import annotations

import pytest

from core.ai import model_host
from core.ai.model_host import IMAGE, TEXT, ModelHost, ModelUnavailable, Policy

MB = 2**20


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def world(monkeypatch):
    """A host with fake towers, a clock, and memory readings the test sets."""
    state = {"policy": Policy("auto", 600.0), "available": 8 * 1024 * MB, "short": False}
    monkeypatch.setattr(model_host, "_policy_provider", lambda: state["policy"])
    monkeypatch.setattr(model_host, "available_bytes", lambda: state["available"])
    monkeypatch.setattr(model_host, "memory_is_short", lambda: state["short"])
    monkeypatch.setattr(model_host, "free_memory", lambda: None)
    clock = Clock()
    loads: list[str] = []

    def loader(tower):
        loads.append(tower)
        return f"{tower}-encoder"

    host = ModelHost("m", "cpu", loader=loader, size_of={TEXT: 500 * MB, IMAGE: 1200 * MB}.get,
                     split=True, clock=clock)
    monkeypatch.setattr(model_host, "_hosts", {("m", "cpu"): host})
    monkeypatch.setattr(model_host, "_aux_hosts", {})
    monkeypatch.setattr(model_host, "_translator_error_until", 0.0)
    return host, clock, loads, state


def test_each_tower_is_loaded_the_first_time_it_is_needed(world):
    host, _clock, loads, _state = world
    assert host.loaded() == {}

    assert host.get(TEXT) == "text-encoder"
    assert host.get(TEXT) == "text-encoder"
    assert loads == [TEXT]
    assert host.loaded() == {TEXT: 500 * MB}


def test_a_model_that_does_not_split_is_loaded_once_for_both_kinds(world):
    _host, clock, _loads, _state = world
    loads = []
    whole = ModelHost("w", "cpu", loader=lambda tower: loads.append(tower) or "whole", size_of=lambda _t: 10 * MB,
                      split=False, clock=clock)
    assert whole.get(TEXT) == whole.get(IMAGE) == "whole"
    assert loads == [TEXT]


def test_an_idle_tower_is_let_go_after_the_chosen_minutes(world):
    host, clock, _loads, _state = world
    host.get(TEXT)

    clock.now += 599
    model_host.reap()
    assert TEXT in host.loaded()

    clock.now += 2
    model_host.reap()
    assert host.loaded() == {}


def test_short_memory_lets_go_of_a_tower_idle_for_half_a_minute(world):
    host, clock, _loads, state = world
    host.get(TEXT)
    state["short"] = True

    clock.now += 10
    model_host.reap()
    assert TEXT in host.loaded()  # in use a moment ago: kept

    clock.now += model_host.PRESSURE_IDLE_SECONDS
    model_host.reap()
    assert host.loaded() == {}


def test_always_ready_keeps_the_text_tower_and_backs_off_after_a_memory_drop(world):
    host, clock, loads, state = world
    state["policy"] = Policy("always", 600.0)

    model_host.reap()
    assert loads == [TEXT]
    clock.now += 3600
    model_host.reap()
    assert TEXT in host.loaded()  # never let go for idleness

    state["short"] = True
    model_host.reap()
    assert host.loaded() == {}
    state["short"] = False
    clock.now += 60
    model_host.reap()
    assert host.loaded() == {}  # not loaded straight back into a tight machine
    clock.now += model_host.RELOAD_BACKOFF_SECONDS
    model_host.reap()
    assert TEXT in host.loaded()


def test_off_refuses_to_load_and_lets_go_of_what_is_loaded(world):
    host, _clock, loads, state = world
    host.get(TEXT)
    state["policy"] = Policy("off", 600.0)

    with pytest.raises(ModelUnavailable) as refused:
        host.get(IMAGE)
    assert refused.value.reason == "off"
    model_host.reap()
    assert host.loaded() == {} and loads == [TEXT]


def test_a_load_that_does_not_fit_drops_the_idle_other_tower_first(world, monkeypatch):
    host, clock, loads, state = world
    host.get(IMAGE)
    clock.now += 60
    # Room for the text tower only once the image one is gone.
    needed = int(500 * MB * model_host.LOAD_FACTOR) + model_host.RESERVE_BYTES
    readings = iter([needed - 1, needed])
    monkeypatch.setattr(model_host, "available_bytes", lambda: next(readings))
    assert host.get(TEXT) == "text-encoder"
    assert host.loaded() == {TEXT: 500 * MB}
    assert loads == [IMAGE, TEXT]


def test_a_load_that_cannot_fit_is_refused_instead_of_swapping(world):
    host, _clock, loads, state = world
    state["available"] = 300 * MB

    with pytest.raises(ModelUnavailable) as refused:
        host.get(IMAGE)
    assert refused.value.reason == "memory"
    assert "Memória insuficiente" in str(refused.value)
    assert loads == []


def test_a_tower_in_use_is_never_dropped_under_it(world):
    host, clock, _loads, _state = world
    host.get(TEXT)
    clock.now += 3600
    slot = host._slots[TEXT]
    with slot.lock:  # a search loading or using it right now
        assert host.unload() == []
    assert host.unload() == [TEXT]


def test_freeing_now_drops_every_tower_and_reports_it(world):
    host, _clock, _loads, _state = world
    host.get(TEXT)
    host.get(IMAGE)
    assert sorted(entry["tower"] for entry in model_host.status()) == [IMAGE, TEXT]

    assert sorted(model_host.unload_all()) == ["m: image", "m: text"]
    assert model_host.status() == []


def test_swap_the_process_already_has_is_not_short_memory_only_swap_growing_is(monkeypatch):
    # A machine with compressed swap keeps idle pages there with gigabytes
    # available: read as "short", that dropped the tower after every search.
    swap = {"bytes": 2048 * MB}
    monkeypatch.setattr(model_host, "available_bytes", lambda: 4096 * MB)
    monkeypatch.setattr(model_host, "memory_stall_percent", lambda: 0.0)
    monkeypatch.setattr(model_host, "process_swap_bytes", lambda: swap["bytes"])
    monkeypatch.setattr(model_host, "_swap_seen", model_host.deque())
    clock = {"now": 100.0}
    real = model_host.swap_growth_bytes
    monkeypatch.setattr(model_host, "swap_growth_bytes", lambda: real(clock["now"]))

    assert not model_host.memory_is_short()
    clock["now"] += 15
    assert not model_host.memory_is_short()

    swap["bytes"] += 200 * MB  # paged out now
    clock["now"] += 15
    assert model_host.memory_is_short()

    clock["now"] += model_host.SWAP_WINDOW_SECONDS + 1  # and then it stopped
    assert not model_host.memory_is_short()


def test_auxiliary_models_follow_idle_pressure_off_and_unload_all(world):
    host, clock, _loads, state = world
    aux_loads: list[str] = []
    clap = model_host.AuxiliaryHost(
        model_host.CLAP_MODEL,
        "cpu",
        model_host.AUDIO,
        loader=lambda: aux_loads.append("clap") or ("proc", "clap"),
        size_of=lambda: 600 * MB,
        clock=clock,
    )
    translator = model_host.AuxiliaryHost(
        "Helsinki-NLP/opus-mt-ROMANCE-en",
        "cpu",
        model_host.TRANSLATOR,
        loader=lambda: aux_loads.append("translator") or ("tok", "marian"),
        size_of=lambda: 300 * MB,
        clock=clock,
    )
    model_host._aux_hosts[(model_host.AUDIO, clap.model_name, "cpu")] = clap
    model_host._aux_hosts[(model_host.TRANSLATOR, translator.model_name, "cpu")] = translator

    # "always" keeps the text tower ready, but never pre-loads CLAP or translator.
    state["policy"] = Policy("always", 600.0)
    model_host.reap()
    assert aux_loads == []

    # Loaded on demand and reported in status().
    assert clap.get() == ("proc", "clap")
    assert translator.get() == ("tok", "marian")
    towers = {entry["tower"]: entry["bytes"] for entry in model_host.status()}
    assert towers[model_host.AUDIO] == 600 * MB
    assert towers[model_host.TRANSLATOR] == 300 * MB

    # Dropped after idle minutes even in "always" mode.
    clock.now += 601
    model_host.reap()
    assert clap.loaded() == {} and translator.loaded() == {}
    assert model_host.TEXT in host.loaded()

    # Dropped under short memory once idle for PRESSURE_IDLE_SECONDS.
    clap.get()
    state["short"] = True
    clock.now += 10
    model_host.reap()
    assert model_host.AUDIO in clap.loaded()
    clock.now += model_host.PRESSURE_IDLE_SECONDS
    model_host.reap()
    assert clap.loaded() == {}
    state["short"] = False

    # Included in unload_all() ("Free the memory now").
    clap.get()
    translator.get()
    dropped = model_host.unload_all()
    assert f"{clap.model_name}: {model_host.AUDIO}" in dropped
    assert f"{translator.model_name}: {model_host.TRANSLATOR}" in dropped
    assert model_host.status() == []

    # Refused when search model policy is "off".
    state["policy"] = Policy("off", 600.0)
    with pytest.raises(ModelUnavailable) as refused:
        clap.get()
    assert refused.value.reason == "off"


def test_auxiliary_model_checks_memory_and_evicts_idle_towers_before_loading(world, monkeypatch):
    host, clock, _loads, state = world
    host.get(TEXT)
    clock.now += 60

    clap = model_host.AuxiliaryHost(
        model_host.CLAP_MODEL,
        "cpu",
        model_host.AUDIO,
        loader=lambda: ("proc", "clap"),
        size_of=lambda: 600 * MB,
        clock=clock,
    )
    model_host._aux_hosts[(model_host.AUDIO, clap.model_name, "cpu")] = clap

    needed = int(600 * MB * model_host.LOAD_FACTOR) + model_host.RESERVE_BYTES
    readings = iter([needed - 1, needed])
    monkeypatch.setattr(model_host, "available_bytes", lambda: next(readings))
    assert clap.get() == ("proc", "clap")
    assert host.loaded() == {}

    # Still too little memory -> refused before loading.
    clap.unload()
    monkeypatch.setattr(model_host, "available_bytes", lambda: 200 * MB)
    with pytest.raises(ModelUnavailable) as refused:
        clap.get()
    assert refused.value.reason == "memory"


def test_query_translation_uses_model_host_and_does_not_poison_cache_when_memory_short(world):
    from core.search import query_translation

    _host, clock, _loads, state = world
    loaded_count = 0

    class _FakeTokenizer:
        def __call__(self, texts, **_kw):
            return {"input_ids": texts}

        def batch_decode(self, outputs, **_kw):
            return [f"en:{item}" for item in outputs]

    class _FakeModel:
        def generate(self, **batch):
            return batch["input_ids"]

    def fake_loader():
        nonlocal loaded_count
        loaded_count += 1
        return _FakeTokenizer(), _FakeModel()

    translator = model_host.AuxiliaryHost(
        query_translation.MODEL,
        "cpu",
        model_host.TRANSLATOR,
        loader=fake_loader,
        size_of=lambda: 300 * MB,
        clock=clock,
    )
    model_host._aux_hosts[(model_host.TRANSLATOR, query_translation.MODEL, "cpu")] = translator
    query_translation.to_english.cache_clear()

    # Short memory refuses load without caching an empty string.
    state["available"] = 100 * MB
    assert query_translation.to_english("cachorro") == ""
    assert loaded_count == 0

    # Once memory is available, the same query translates and loads on demand.
    state["available"] = 8 * 1024 * MB
    assert query_translation.to_english("cachorro") == "en:cachorro"
    assert loaded_count == 1
    assert model_host.TRANSLATOR in translator.loaded()

    # Unload frees it; a new query reloads on demand.
    model_host.unload_all()
    assert translator.loaded() == {}
    assert query_translation.to_english("gato") == "en:gato"
    assert loaded_count == 2


def test_audio_search_uses_clap_host_and_propagates_memory_refusal(world):
    import numpy as np
    import torch

    from core.search import search_engine
    from core.search.search_types import IndexRecord

    _host, clock, _loads, state = world

    class _FakeInputs(dict):
        def to(self, _device):
            return self

    class _FakeProcessor:
        def __call__(self, text, **_kw):
            return _FakeInputs(text=text)

    class _FakeClap:
        def get_text_features(self, **_inputs):
            return torch.tensor([[1.0, 0.0]])

    class _FakeAudioIndex:
        def search(self, _vec, _k):
            return np.array([[0.9]], dtype=np.float32), np.array([[0]], dtype=np.int64)

    clap = model_host.AuxiliaryHost(
        model_host.CLAP_MODEL,
        "cpu",
        model_host.AUDIO,
        loader=lambda: (_FakeProcessor(), _FakeClap()),
        size_of=lambda: 600 * MB,
        clock=clock,
    )
    model_host._aux_hosts[(model_host.AUDIO, model_host.CLAP_MODEL, "cpu")] = clap

    from types import SimpleNamespace

    class _FakeRecords(list):
        audio = SimpleNamespace(index=_FakeAudioIndex(), positions=[0])

    engine = search_engine.IrisEngine.__new__(search_engine.IrisEngine)
    engine.device = "cpu"
    engine._clap_model = None
    engine.records = _FakeRecords(
        [
            IndexRecord(
                index=0,
                arquivo="song.mp3",
                caminho="song.mp3",
                resolved_path="song.mp3",
                embedding=np.zeros(2, dtype=np.float32),
                desc_embedding=None,
            )
        ]
    )
    engine.prefetch_records = lambda _indices: None

    # Refused when memory is short.
    state["available"] = 100 * MB
    with pytest.raises(ModelUnavailable) as refused:
        engine.search_audio_text("guitar")
    assert refused.value.reason == "memory"

    # Works when memory is available, and is released by unload_all().
    state["available"] = 8 * 1024 * MB
    results = engine.search_audio_text("guitar")
    assert len(results) == 1 and results[0].arquivo == "song.mp3"
    assert model_host.AUDIO in clap.loaded()

    model_host.unload_all()
    assert clap.loaded() == {}
