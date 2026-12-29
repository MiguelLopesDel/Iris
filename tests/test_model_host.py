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
    state = {"policy": Policy("auto"), "available": 8 * 1024 * MB, "short": False}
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
    monkeypatch.setattr(model_host, "_translator_dropped_at", float("-inf"))
    # "always" loads the translator ahead: a fake one, never the real model.
    from core.search import query_translation

    model_host._aux_hosts[(model_host.TRANSLATOR, query_translation.MODEL, "cpu")] = model_host.AuxiliaryHost(
        query_translation.MODEL, "cpu", model_host.TRANSLATOR,
        loader=lambda: _English(), size_of=lambda: 300 * MB, clock=clock,
    )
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


def test_an_idle_tower_stays_while_memory_is_free(world):
    host, clock, _loads, _state = world
    host.get(TEXT)

    clock.now += 24 * 3600  # a day without a search
    model_host.reap()
    assert TEXT in host.loaded()


def test_idle_limit_is_forever_while_memory_is_free_and_half_a_minute_when_short(world):
    _host, _clock, _loads, state = world
    assert model_host.idle_limit() == float("inf")
    state["short"] = True
    assert model_host.idle_limit() == model_host.PRESSURE_IDLE_SECONDS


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
    state["policy"] = Policy("always")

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


def test_always_ready_keeps_the_rest_a_search_needs_unless_memory_is_short(world, monkeypatch):
    _host, _clock, _loads, state = world
    runs: list[str] = []
    monkeypatch.setattr(model_host, "_ready_upkeep", lambda: runs.append("kept"))
    model_host.keep_ready()
    assert runs == []  # "auto" keeps nothing ready
    state["policy"] = Policy("always")
    model_host.keep_ready()
    assert runs == ["kept"]
    state["short"] = True
    model_host.keep_ready()
    assert runs == ["kept"]


def test_off_refuses_to_load_and_lets_go_of_what_is_loaded(world):
    host, _clock, loads, state = world
    host.get(TEXT)
    state["policy"] = Policy("off")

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

    # "always" keeps the text tower and the translator ready, never CLAP.
    state["policy"] = Policy("always")
    model_host.reap()
    _settled()
    assert aux_loads == ["translator"]
    aux_loads.clear()

    # Loaded on demand and reported in status().
    assert clap.get() == ("proc", "clap")
    assert translator.get() == ("tok", "marian")
    towers = {entry["tower"]: entry["bytes"] for entry in model_host.status()}
    assert towers[model_host.AUDIO] == 600 * MB
    assert towers[model_host.TRANSLATOR] == 300 * MB

    # Kept however long they sit idle while memory is free.
    clock.now += 24 * 3600
    model_host.reap()
    assert model_host.AUDIO in clap.loaded() and model_host.TRANSLATOR in translator.loaded()
    assert model_host.TEXT in host.loaded()
    translator.unload()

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
    state["policy"] = Policy("off")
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

    class _FakeTranslator:
        def translate(self, text):
            return f"en:{text}"

    def fake_loader():
        nonlocal loaded_count
        loaded_count += 1
        return _FakeTranslator()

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

    from core.search import search_engine
    from core.search.search_types import IndexRecord

    _host, clock, _loads, state = world

    class _FakeClap:
        def encode_text(self, _query):
            return np.array([[1.0, 0.0]], dtype=np.float32)

    class _FakeAudioIndex:
        def search(self, _vec, _k):
            return np.array([[0.9]], dtype=np.float32), np.array([[0]], dtype=np.int64)

    clap = model_host.AuxiliaryHost(
        model_host.CLAP_MODEL,
        "cpu",
        model_host.AUDIO,
        loader=lambda: _FakeClap(),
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


# -- loading ahead of the search --------------------------------------------------------------


def _translator(world, loader):
    from core.search import query_translation

    _host, clock, _loads, _state = world
    translator = model_host.AuxiliaryHost(
        query_translation.MODEL, "cpu", model_host.TRANSLATOR,
        loader=loader, size_of=lambda: 300 * MB, clock=clock,
    )
    model_host._aux_hosts[(model_host.TRANSLATOR, query_translation.MODEL, "cpu")] = translator
    query_translation.to_english.cache_clear()
    return translator


class _English:
    def translate(self, text):
        return f"en:{text}"


def _settled(*_hosts) -> None:
    """Wait for the loads running in the background."""
    import threading

    for thread in threading.enumerate():
        if thread.name.startswith("iris-model-ahead"):
            thread.join(30)


def test_the_translator_loads_while_the_tower_loads_not_after_it(world):
    import threading

    host, _clock, _loads, _state = world
    translator_started = threading.Event()
    tower_done = threading.Event()

    def translator_loader():
        translator_started.set()
        tower_done.wait(30)
        return _English()

    translator = _translator(world, translator_loader)
    seen = []

    def tower_loader(tower):
        # The tower is still loading: the translator must be loading already.
        seen.append(translator_started.wait(30))
        tower_done.set()
        return f"{tower}-encoder"

    host._loader = tower_loader
    assert model_host.prefetch_query_translator(host, "gato preto")
    assert host.get(TEXT) == "text-encoder"
    _settled(translator)
    assert seen == [True]
    assert model_host.TRANSLATOR in translator.loaded()


def test_the_translator_waits_for_the_tower_when_memory_holds_only_one(world):
    host, _clock, _loads, state = world
    loads = []
    translator = _translator(world, lambda: loads.append(1) or _English())
    # Enough for the tower (500 MB) or the translator (300 MB), not both.
    state["available"] = int(700 * MB * model_host.LOAD_FACTOR) + model_host.RESERVE_BYTES
    assert not model_host.prefetch_query_translator(host, "gato")
    assert loads == [] and translator.loaded() == {}


def test_no_translator_is_loaded_ahead_when_the_query_is_translated_already_or_it_is_loaded(world, monkeypatch):
    from core.search import query_translation

    host, _clock, _loads, _state = world
    loads = []
    translator = _translator(world, lambda: loads.append(1) or _English())
    monkeypatch.setattr(query_translation, "_local_cache", query_translation.OrderedDict({"gato": "cat"}))
    assert not model_host.prefetch_query_translator(host, "gato")
    assert model_host.prefetch_query_translator(host, "cachorro")
    _settled(translator)
    assert not model_host.prefetch_query_translator(host, "peixe")
    assert loads == [1]


def test_warming_up_loads_the_text_tower_and_the_translator_in_the_background(world):
    host, _clock, loads, _state = world
    translator = _translator(world, _English)
    assert model_host.warm_text_search(host)
    _settled()
    assert loads == [TEXT]
    assert model_host.TRANSLATOR in translator.loaded()
    assert not model_host.warm_text_search(host)  # everything is loaded: nothing to do


class _Ended:
    """A model whose process ended (killed for memory, or by hand)."""

    alive = False

    def translate(self, text):
        raise AssertionError("an ended process is never asked")


def test_warming_up_reloads_a_model_whose_process_ended(world):
    host, _clock, loads, _state = world
    translator = _translator(world, _English)
    host._slots[TEXT].encoder = _Ended()
    translator._slot.encoder = _Ended()
    assert host.loaded() == {} and translator.loaded() == {}
    assert model_host.warm_text_search(host)
    _settled()
    assert loads == [TEXT]
    assert model_host.TRANSLATOR in translator.loaded()


def test_warming_up_does_nothing_when_off_or_memory_is_short(world):
    host, _clock, loads, state = world
    translator = _translator(world, _English)
    state["policy"] = Policy("off")
    assert not model_host.warm_text_search(host)
    state["policy"] = Policy("auto")
    state["short"] = True
    assert not model_host.warm_text_search(host)
    assert loads == [] and translator.loaded() == {}


def test_warming_up_never_raises_when_the_load_is_refused(world):
    host, _clock, loads, state = world
    _translator(world, _English)
    state["available"] = 100 * MB  # the tower's own check refuses it, in the background
    assert model_host.warm_text_search(host, translate=False)
    _settled()
    assert loads == [] and host.loaded() == {}


def test_a_text_search_starts_the_translator_before_it_waits_for_the_tower(world):
    import threading

    import numpy as np

    from core.search.search_engine import IrisEngine

    host, _clock, _loads, _state = world
    translator_started = threading.Event()
    _translator(world, lambda: translator_started.set() or _English())
    seen = []

    class Tower:
        def encode(self, text):
            return np.array([1.0, 0.0] if text.startswith("en:") else [0.0, 1.0], dtype=np.float32)

    def tower_loader(_tower):
        seen.append(translator_started.wait(30))
        return Tower()

    host._loader = tower_loader
    engine = IrisEngine.__new__(IrisEngine)
    engine._load_model, engine._host, engine.model_name = True, host, "google/siglip2-base-patch16-224"
    vector, shown = engine._encode_text("gato", True)
    assert seen == [True]
    assert shown == "en:gato"
    assert np.allclose(vector, np.array([[1.0, 1.0]]) / np.sqrt(2))  # typed and English, averaged


def _fake_memory_files(monkeypatch, files: dict[str, str]) -> None:
    monkeypatch.setattr(model_host, "_read", lambda path: files.get(path, ""))


def test_container_page_cache_counts_as_available(monkeypatch):
    # 6 GiB limit, 4.5 GiB charged, of which 2 GiB is inactive page cache.
    _fake_memory_files(monkeypatch, {
        "/proc/meminfo": f"MemAvailable: {8 * 1024 * 1024} kB\n",
        "/sys/fs/cgroup/memory.max": str(6144 * MB),
        "/sys/fs/cgroup/memory.current": str(4608 * MB),
        "/sys/fs/cgroup/memory.stat": f"anon {900 * MB}\nactive_file {1600 * MB}\ninactive_file {2048 * MB}\n",
    })
    assert model_host.available_bytes() == (6144 - 4608 + 2048) * MB


def test_machine_memory_still_bounds_the_container(monkeypatch):
    _fake_memory_files(monkeypatch, {
        "/proc/meminfo": "MemAvailable: 1024 kB\n",
        "/sys/fs/cgroup/memory.max": str(6144 * MB),
        "/sys/fs/cgroup/memory.current": str(1024 * MB),
    })
    assert model_host.available_bytes() == 1024 * 1024


def test_unlimited_container_uses_the_machine(monkeypatch):
    _fake_memory_files(monkeypatch, {
        "/proc/meminfo": "MemAvailable: 2048 kB\n",
        "/sys/fs/cgroup/memory.max": "max",
        "/sys/fs/cgroup/memory.current": str(1024 * MB),
    })
    assert model_host.available_bytes() == 2048 * 1024


def test_always_ready_keeps_the_translator_warm_and_backs_off_after_a_memory_drop(world):
    _host, clock, _loads, state = world
    runs: list[str] = []

    class _Counting:
        def translate(self, text):
            runs.append(text)
            return f"en:{text}"

    translator = _translator(world, _Counting)

    model_host.reap()
    _settled()
    assert translator.loaded() == {}  # "auto" loads nothing ahead

    state["policy"] = Policy("always")
    model_host.reap()
    _settled()
    assert model_host.TRANSLATOR in translator.loaded()
    assert len(runs) == 1  # run once, so the first search does not pay for its first run
    model_host.reap()
    _settled()
    assert len(runs) == 1  # loaded already: left alone

    state["short"] = True
    clock.now += model_host.PRESSURE_IDLE_SECONDS
    model_host.reap()
    assert translator.loaded() == {}
    state["short"] = False
    clock.now += 60
    model_host.reap()
    _settled()
    assert translator.loaded() == {}  # not loaded straight back into a tight machine
    clock.now += model_host.RELOAD_BACKOFF_SECONDS
    model_host.reap()
    _settled()
    assert model_host.TRANSLATOR in translator.loaded()


def test_a_tower_loaded_ahead_is_run_once_so_the_first_search_does_not_pay_for_it(world, monkeypatch):
    _host, clock, _loads, state = world
    runs: list[str] = []

    class _Tower:
        def encode(self, text):
            runs.append(text)

    warm = ModelHost("w", "cpu", loader=lambda _tower: _Tower(), size_of=lambda _t: 10 * MB, split=True, clock=clock)
    monkeypatch.setattr(model_host, "_hosts", {("w", "cpu"): warm})
    state["policy"] = Policy("always")

    model_host.reap()
    assert runs == [model_host.WARM_UP_TEXT]
    model_host.reap()
    assert runs == [model_host.WARM_UP_TEXT]  # loaded already: left alone


def test_a_failed_warm_up_run_keeps_the_tower_loaded(world, monkeypatch):
    _host, clock, _loads, _state = world

    class _Broken:
        def encode(self, _text):
            raise RuntimeError("boom")

    warm = ModelHost("w", "cpu", loader=lambda _tower: _Broken(), size_of=lambda _t: 10 * MB, split=True, clock=clock)
    model_host.load_text_tower_warm(warm)
    assert TEXT in warm.loaded()
