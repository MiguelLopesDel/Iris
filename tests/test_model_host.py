"""The search model in memory: loaded by halves when needed, given back when not."""
from __future__ import annotations

import pytest

from core import model_host
from core.model_host import IMAGE, TEXT, ModelHost, ModelUnavailable, Policy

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
