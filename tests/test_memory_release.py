"""A released model's heap pages go back to the system, not stay on glibc's free lists."""
from __future__ import annotations

import platform
import re
import sys
import threading
from pathlib import Path

import pytest

from core.ai import memory_release, model_host
from core.ai.model_host import TEXT, AuxiliaryHost, ModelHost
from core.search import annotation_translation


class FakeTrim:
    def __init__(self, result: int = 1, error: Exception | None = None) -> None:
        self.calls: list[int] = []
        self.result = result
        self.error = error

    def __call__(self, pad: int) -> int:
        self.calls.append(pad)
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture
def trim(monkeypatch):
    fake = FakeTrim()
    monkeypatch.setattr(memory_release, "_trim_function", lambda: fake)
    return fake


def test_trimming_asks_the_allocator_to_return_every_free_page(trim):
    assert memory_release.trim_heap() is True
    assert trim.calls == [0]


def test_trimming_is_a_no_op_without_malloc_trim(monkeypatch):
    monkeypatch.setattr(memory_release, "_trim_function", lambda: None)
    assert memory_release.trim_heap() is False


def test_trimming_never_raises(monkeypatch):
    monkeypatch.setattr(memory_release, "_trim_function", lambda: FakeTrim(error=OSError("boom")))
    assert memory_release.trim_heap() is False

    def broken():
        raise RuntimeError("no libc")

    monkeypatch.setattr(memory_release, "_trim_function", broken)
    assert memory_release.trim_heap() is False


def test_releasing_freed_memory_trims_the_heap(trim):
    memory_release.release_freed_memory()
    assert trim.calls == [0]


def test_the_lookup_finds_malloc_trim_only_where_the_c_library_has_it():
    memory_release._trim_function.cache_clear()
    try:
        found = memory_release._trim_function()
    finally:
        memory_release._trim_function.cache_clear()
    if sys.platform.startswith("linux") and platform.libc_ver()[0] == "glibc":
        assert found is not None
    elif sys.platform == "darwin":
        assert found is None


def test_a_search_tower_let_go_trims_the_heap(trim):
    host = ModelHost("m", "cpu", loader=lambda tower: f"{tower}-encoder", size_of=lambda _t: 1, split=True)
    host.get(TEXT)
    assert trim.calls == []

    assert host.unload() == [TEXT]
    assert trim.calls == [0]

    assert host.unload() == []  # nothing loaded: nothing to hand back
    assert trim.calls == [0]


def test_an_auxiliary_model_let_go_trims_the_heap(trim):
    aux = AuxiliaryHost("t", "cpu", "translator", loader=lambda: "model", size_of=lambda: 1)
    aux.get()
    assert aux.unload() is True
    assert trim.calls == [0]


def test_a_translator_let_go_trims_the_heap_once_it_held_a_model(trim):
    translator = annotation_translation.Translator()
    translator.unload()
    assert trim.calls == []

    translator._model, translator._tokenizer = object(), object()
    translator.unload()
    assert not translator.loaded
    assert trim.calls == [0]


def test_free_memory_of_model_host_goes_through_the_helper(monkeypatch):
    calls = []
    monkeypatch.setattr(memory_release, "release_freed_memory", lambda: calls.append(1))
    model_host.free_memory()
    assert calls == [1]


def _rss_anon_bytes() -> int:
    match = re.search(r"^RssAnon:\s+(\d+) kB", Path("/proc/self/status").read_text(), re.MULTILINE)
    assert match is not None
    return int(match.group(1)) * 1024


@pytest.mark.skipif(
    not (sys.platform.startswith("linux") and platform.libc_ver()[0] == "glibc"),
    reason="malloc_trim and /proc/self/status are glibc/Linux only",
)
def test_memory_freed_by_several_threads_leaves_the_process_after_trimming():
    """Small blocks freed below a live one stay resident in each thread's arena until trimmed."""
    if memory_release._trim_function() is None:
        pytest.skip("malloc_trim not found")
    block = 16 * 1024  # below glibc's mmap threshold: served from the arena's heap
    per_thread = 32 * 1024 * 1024
    survivors: list[bytes] = []
    lock = threading.Lock()

    def allocate() -> None:
        blocks = [bytearray(block) for _ in range(per_thread // block)]
        for item in blocks:
            item[::4096] = b"x" * len(item[::4096])  # touch every page: make it resident
        last = bytes(bytearray(block))  # allocated after the rest: pins the arena's top, so free() cannot shrink it
        blocks.clear()
        with lock:
            survivors.append(last)

    threads = [threading.Thread(target=allocate) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    before = _rss_anon_bytes()
    memory_release.trim_heap()
    after = _rss_anon_bytes()
    assert before - after >= per_thread  # at least one thread's worth came back
    assert survivors
