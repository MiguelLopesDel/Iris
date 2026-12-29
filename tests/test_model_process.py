"""Models run in a child process, so letting one go gives all its memory back (core/ai/model_process)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from core.ai import ai_pipeline, model_host, model_process
from core.search import annotation_translation

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def doubler():
    child = model_process.Child("tests.fake_model:Doubler", factor=3.0)
    yield child
    child.close()


def _ended(pid: int, within: float = 30.0) -> bool:
    """Whether ``pid`` ended, waiting up to ``within`` seconds.

    A child forked by the template closes its socket a moment before it is
    gone; its parent is the template, so it cannot be waited for here.
    """
    deadline = time.monotonic() + within
    while not _gone(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    # A zombie still answers kill(0): ended unless it is still running.
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().split(")")[-1].split()[0] == "Z"
    except (FileNotFoundError, ProcessLookupError):  # gone before the open, or before the read
        return True


def test_calls_run_in_another_process_and_return_their_results(doubler):
    assert doubler.call("pid") == doubler.pid != os.getpid()
    assert np.array_equal(doubler.encode([1.0, 2.0]), np.array([3.0, 6.0], dtype=np.float32))


def test_texts_encoded_while_a_call_runs_go_to_the_process_as_one_list(tmp_path):
    import threading

    child = model_process.BatchingChild("tests.fake_model:GatedTextEncoder", str(tmp_path))
    try:
        answers: dict[str, float] = {}

        def search(text: str) -> None:
            answers[text] = float(child.encode(text)[0])

        first = threading.Thread(target=search, args=("a",))
        first.start()
        deadline = time.monotonic() + 30
        while not (tmp_path / "started").exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        others = [threading.Thread(target=search, args=("b" * n,)) for n in (2, 3, 4, 5)]
        for thread in others:
            thread.start()
        while len(child._queue) < len(others):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        (tmp_path / "go").touch()
        for thread in [first, *others]:
            thread.join(30)
        # Each caller gets its own row; the four that waited went in one call.
        assert answers == {"a": 1.0, "bb": 2.0, "bbb": 3.0, "bbbb": 4.0, "bbbbb": 5.0}
        assert child.call("batch_sizes") == [1, 4]
        # Anything else is passed as it is.
        assert child.encode(["xy", "z"]).tolist() == [[2.0], [1.0]]
    finally:
        child.close()


def test_a_model_process_is_told_how_many_threads_torch_uses(doubler):
    doubler.set_threads(1)
    assert doubler.set_threads(2) == 1
    assert doubler.encode([1.0]).tolist() == [3.0]


def test_the_text_tower_and_the_translator_share_the_cpus(monkeypatch):
    monkeypatch.setattr(model_host.os, "cpu_count", lambda: 8)
    assert model_host.search_model_threads() == 4
    monkeypatch.setattr(model_host.os, "cpu_count", lambda: 1)
    assert model_host.search_model_threads() == 1


def test_an_exception_in_the_model_reaches_the_caller(doubler):
    with pytest.raises(ValueError, match="no such input"):
        doubler.boom()
    assert doubler.encode([1.0])[0] == 3.0  # the process goes on serving


def test_a_model_that_cannot_be_built_raises_at_start():
    with pytest.raises(OSError, match="weights missing"):
        model_process.Child("tests.fake_model:Broken")


def test_closing_ends_the_process(doubler):
    pid = doubler.pid
    doubler.close()
    doubler._process.wait(timeout=30)
    assert _ended(pid)
    assert not doubler.alive
    with pytest.raises(model_process.ChildDied):
        doubler.encode([1.0])


def test_a_process_that_died_is_reported_not_waited_for(doubler):
    doubler._process.kill()
    doubler._process.wait(timeout=30)
    with pytest.raises(model_process.ChildDied):
        doubler.encode([1.0])
    assert not doubler.alive


def test_the_server_process_never_imports_what_the_model_imports():
    pytest.importorskip("torch")
    script = (
        "import sys\n"
        "from core.ai import model_process\n"
        "child = model_process.Child('tests.fake_model:TorchUser')\n"
        "assert child.has_torch()\n"
        "assert 'torch' not in sys.modules, 'torch was imported by the server process'\n"
        "child.close()\n"
        "print('ok')\n"
    )
    done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True,
                          env=dict(os.environ, PYTHONPATH=str(ROOT)), timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]


# -- the hosts end the process when they let a model go ----------------------------------------


class _FakeChild:
    def __init__(self) -> None:
        self.alive = True
        self.closed = 0

    def close(self) -> None:
        self.closed += 1
        self.alive = False

    def encode(self, _value):
        return np.ones(2, dtype=np.float32)

    def translate(self, sentences, _language):
        return [s.upper() for s in sentences]


@pytest.fixture
def roomy(monkeypatch):
    monkeypatch.setattr(model_host, "available_bytes", lambda: None)
    monkeypatch.setattr(model_host, "policy", lambda: model_host.Policy("auto"))


def test_letting_a_tower_go_ends_its_process(roomy, monkeypatch):
    children: list[_FakeChild] = []
    monkeypatch.setattr(model_process, "Child", _FakeChild)  # isinstance check in model_host._close
    host = model_host.ModelHost("m", "cpu", loader=lambda _t: children.append(_FakeChild()) or children[-1],
                                size_of=lambda _t: None, split=True)
    host.get(model_host.TEXT)
    assert host.unload(model_host.TEXT) == [model_host.TEXT]
    assert children[0].closed == 1


def test_a_tower_whose_process_died_is_loaded_again(roomy):
    children: list[_FakeChild] = []
    host = model_host.ModelHost("m", "cpu", loader=lambda _t: children.append(_FakeChild()) or children[-1],
                                size_of=lambda _t: None, split=True)
    first = host.get(model_host.TEXT)
    first.alive = False  # killed for memory
    assert host.get(model_host.TEXT) is not first
    assert len(children) == 2


def test_an_auxiliary_model_whose_process_died_is_loaded_again_and_let_go_ends_it(roomy, monkeypatch):
    monkeypatch.setattr(model_process, "Child", _FakeChild)
    children: list[_FakeChild] = []
    aux = model_host.AuxiliaryHost("t", "cpu", "translator",
                                   loader=lambda: children.append(_FakeChild()) or children[-1],
                                   size_of=lambda: None)
    first = aux.get()
    first.alive = False
    second = aux.get()
    assert second is not first
    assert aux.unload()
    assert second.closed == 1


def test_the_pipeline_process_starts_on_first_use_and_unload_ends_it():
    started: list[_FakeChild] = []

    class _Pipeline(_FakeChild):
        def configure(self, **kwargs):
            self.settings = kwargs

        def process_batch(self, files, *_args, **_kwargs):
            return {str(f): {} for f in files}

    pipeline = ai_pipeline.PipelineProcess(start=lambda: started.append(_Pipeline()) or started[-1])
    assert not pipeline.loaded and not started
    pipeline.configure(florence_ocr=False, captions=True)
    assert pipeline.process_batch(["a.jpg"], "m", Path(".")) == {"a.jpg": {}}
    assert pipeline.loaded and len(started) == 1 and started[0].settings == {"florence_ocr": False, "captions": True}
    pipeline.unload()
    assert started[0].closed == 1 and not pipeline.loaded
    pipeline.process_batch(["b.jpg"], "m", Path("."))
    assert len(started) == 2


def test_the_annotation_translator_pauses_in_the_server_between_chunks():
    pauses: list[int] = []
    child = _FakeChild()
    calls: list[list[str]] = []
    original = child.translate
    child.translate = lambda sentences, language: calls.append(list(sentences)) or original(sentences, language)
    translator = annotation_translation.TranslatorProcess(
        annotation_translation.MARIAN, pause=lambda: pauses.append(1), chunk=2, start=lambda: child)
    language = sorted(annotation_translation.TARGETS[annotation_translation.MARIAN])[0]

    out = translator.translate(["a cat. a big dog.", "sun", "a cat."], language)

    assert out == ["A CAT. A BIG DOG.", "SUN", "A CAT."]
    assert [len(chunk) for chunk in calls] == [2, 1]  # shortest first, two at a time
    assert len(pauses) == 1
    translator.unload()
    assert child.closed == 1 and not translator.loaded


def test_a_search_is_tried_again_once_when_the_tower_process_ended(monkeypatch):
    from core.search import search_engine

    calls = []

    def encode():
        calls.append(1)
        if len(calls) == 1:
            raise model_process.ChildDied("ended")
        return "vector"

    assert search_engine._once_more_if_ended(encode) == "vector"
    assert len(calls) == 2


def test_letting_models_go_does_not_import_torch_into_the_server():
    script = (
        "import sys\n"
        "from core.ai import model_host\n"
        "model_host.free_memory()\n"
        "assert 'torch' not in sys.modules\n"
        "print('ok')\n"
    )
    done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True,
                          env=dict(os.environ, PYTHONPATH=str(ROOT)), timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]


def test_choosing_the_device_does_not_import_torch_into_the_server():
    script = (
        "import sys\n"
        "from core.ai import compute_device\n"
        "assert compute_device.resolve('auto') in ('cpu', 'cuda', 'mps')\n"
        "assert 'torch' not in sys.modules\n"
        "print('ok')\n"
    )
    done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True,
                          env=dict(os.environ, PYTHONPATH=str(ROOT)), timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]


# -- the template the children are forked from -----------------------------------------------

forking = pytest.mark.skipif(not model_process._can_fork(), reason="the template needs fork (Linux)")


@pytest.fixture
def template(monkeypatch):
    """A fresh template that imports nothing, ended afterwards."""
    model_process.end_template()
    monkeypatch.setattr(model_process, "_template_modules", ())
    monkeypatch.setattr(model_process, "_template_broken", False)
    monkeypatch.setattr(model_process, "_on_template_start", None)
    monkeypatch.setattr(model_process, "_template_kept_out", ())
    monkeypatch.setattr(model_process, "_template_files", None)
    yield
    model_process.end_template()


def _template_running(pid: int) -> bool:
    return not _gone(pid)


@forking
def test_a_child_is_forked_from_the_template_and_closing_it_ends_only_the_child(template):
    child = model_process.Child("tests.fake_model:Doubler", factor=3.0)
    other = model_process.Child("tests.fake_model:Doubler", factor=2.0)
    template_pid = model_process.template_pid()
    assert isinstance(child._process, model_process._Forked)
    assert template_pid is not None and child.pid != template_pid != os.getpid()
    assert child.call("pid") == child.pid
    assert child.encode([1.0])[0] == 3.0
    child.close()
    assert _ended(child.pid)
    assert not child.alive
    assert model_process.template_pid() == template_pid and _template_running(template_pid)
    assert other.encode([1.0])[0] == 2.0  # its sibling goes on
    other.close()


@forking
def test_the_kernel_kills_the_template_first_then_a_model_then_the_server(template):
    child = model_process.Child("tests.fake_model:Doubler")
    own = Path("/proc/self/oom_score_adj").read_text().strip()
    template_pid = model_process.template_pid()
    assert Path(f"/proc/{template_pid}/oom_score_adj").read_text().strip() == "1000"
    # A model is killed before the server, after the template.
    assert Path(f"/proc/{child.pid}/oom_score_adj").read_text().strip() == str(max(int(own), 500))
    child.close()


@forking
def test_a_killed_child_is_reported_and_reaped_by_the_template(template):
    child = model_process.Child("tests.fake_model:Doubler")
    child._process.kill()
    child._process.wait(timeout=30)
    assert not child.alive
    with pytest.raises(model_process.ChildDied):
        child.encode([1.0])
    assert _ended(child.pid)  # not left as a zombie


@forking
def test_after_the_template_ends_or_dies_the_next_child_still_starts(template):
    first = model_process.Child("tests.fake_model:Doubler")
    ended = model_process.template_pid()
    assert model_process.end_template()
    assert _ended(ended)
    assert first.encode([1.0])[0] == 2.0  # a child outlives its template
    second = model_process.Child("tests.fake_model:Doubler")
    killed = model_process.template_pid()
    assert killed not in (None, ended)
    os.kill(killed, 9)
    assert _ended(killed)
    third = model_process.Child("tests.fake_model:Doubler")
    assert third.encode([1.0])[0] == 2.0
    for child in (first, second, third):
        child.close()


@forking
def test_a_template_that_cannot_start_falls_back_to_starting_the_child(template, monkeypatch):
    monkeypatch.setattr(model_process, "_template_modules", ("tests.fake_template_crash",))
    child = model_process.Child("tests.fake_model:Doubler")
    assert isinstance(child._process, subprocess.Popen)
    assert child.encode([1.0])[0] == 2.0
    assert model_process._template_broken  # not tried again for every model
    assert isinstance(model_process.Child("tests.fake_model:Doubler")._process, subprocess.Popen)
    child.close()


def test_without_fork_the_child_is_started_directly(template, monkeypatch):
    monkeypatch.setattr(model_process, "_can_fork", lambda: False)
    child = model_process.Child("tests.fake_model:Doubler")
    assert isinstance(child._process, subprocess.Popen)
    assert model_process.template_pid() is None
    assert child.encode([1.0])[0] == 2.0
    child.close()


@forking
def test_the_template_imports_for_its_children_and_the_server_still_never_imports_torch():
    pytest.importorskip("torch")
    script = (
        "import sys\n"
        "from core.ai import model_process\n"
        "model_process.warm_in_template(['torch', 'transformers'])\n"
        "child = model_process.Child('tests.fake_model:Doubler')\n"
        "assert isinstance(child._process, model_process._Forked)\n"
        "assert 'torch' in child.modules(), 'the child was not forked from a warm template'\n"
        "assert 'torch' not in sys.modules and 'transformers' not in sys.modules\n"
        "child.close()\n"
        "print('ok')\n"
    )
    done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True,
                          env=dict(os.environ, PYTHONPATH=str(ROOT)), timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]


@forking
def test_short_memory_ends_the_models_but_keeps_the_template_until_unload_all_or_off(template, monkeypatch):
    # Ending the template lets its libraries' file pages go from memory: on a
    # hard disk under memory pressure the next import read them back in about
    # a minute. It costs little memory idle, and the kernel kills it first.
    monkeypatch.setattr(model_host, "_hosts", {})
    monkeypatch.setattr(model_host, "_aux_hosts", {})
    chosen = [model_host.Policy("auto")]
    monkeypatch.setattr(model_host, "_policy_provider", lambda: chosen[0])
    monkeypatch.setattr(model_host, "memory_is_short", lambda: True)
    now = [1000.0]
    monkeypatch.setattr(model_process, "_clock", lambda: now[0])
    model_process.Child("tests.fake_model:Doubler").close()
    pid = model_process.template_pid()
    now[0] += 24 * 3600
    model_host.reap()
    assert model_process.template_pid() == pid  # memory is short and it is idle: it stays
    child = model_process.Child("tests.fake_model:Doubler")
    model_host.unload_all()
    assert model_process.template_pid() is None and _ended(pid)
    assert child.encode([1.0])[0] == 2.0  # a child it forked goes on
    child.close()

    model_process.Child("tests.fake_model:Doubler").close()  # a new template
    pid = model_process.template_pid()
    chosen[0] = model_host.Policy("off")
    model_host.reap()
    assert model_process.template_pid() is None and _ended(pid)


_IOPRIO_GET = {"x86_64": 252, "aarch64": 31}


def _io_class(pid: int) -> int:
    import ctypes
    import platform

    value = ctypes.CDLL(None, use_errno=True).syscall(_IOPRIO_GET[platform.machine()], 1, pid)
    assert value >= 0
    return value >> 13


@forking
@pytest.mark.skipif(__import__("platform").machine() not in _IOPRIO_GET, reason="ioprio_get number unknown here")
def test_a_template_started_ahead_imports_idle_until_a_child_waits_on_it(template, monkeypatch):
    # Started with the server, its imports (most of a minute cold on a hard
    # disk) give way to everything else; the first search takes that back.
    chosen = [model_host.Policy("auto")]
    monkeypatch.setattr(model_host, "_policy_provider", lambda: chosen[0])
    assert model_host.warm_template_in_background()
    pid = model_process.template_pid()
    assert pid is not None and _io_class(pid) == 3  # idle
    assert not model_host.warm_template_in_background()  # one is running already

    child = model_process.Child("tests.fake_model:Doubler")
    assert model_process.template_pid() == pid  # forked from the one started ahead
    assert _io_class(pid) != 3 and _io_class(child.pid) != 3
    assert child.encode([1.0])[0] == 2.0
    child.close()

    model_process.end_template()
    chosen[0] = model_host.Policy("off")
    assert not model_host.warm_template_in_background()
    assert model_process.template_pid() is None


@forking
def test_the_template_keeps_packages_out_and_lists_its_files_with_their_disk_positions(template, monkeypatch, tmp_path):
    listed = tmp_path / "template_files.json"
    model_process.keep_out_of_template(["fractions"])  # stdlib, not imported at start
    model_process.remember_template_files(listed)
    monkeypatch.setattr(model_process, "_template_modules", ("tests.fake_model",))
    child = model_process.Child("tests.fake_model:Doubler")
    try:
        assert not child.call("importable", "fractions")  # inherited from the template
        assert child.call("importable", "decimal")
    finally:
        child.close()
    entries = json.loads(listed.read_text())
    paths = [path for path, _ in entries]
    assert any(path.endswith(("fake_model.py", ".pyc")) and "fake_model" in path for path in paths)
    assert all(isinstance(position, int) and position >= 0 for _, position in entries)
    assert model_process._read_list(listed) == [tuple(entry) for entry in entries]


def test_the_listed_files_are_asked_for_in_disk_order_and_missing_ones_skipped(tmp_path, monkeypatch):
    files = {name: tmp_path / name for name in ("a", "b", "c")}
    for file in files.values():
        file.write_bytes(b"x")
    asked = []
    monkeypatch.setattr(model_process.os, "posix_fadvise",
                        lambda fd, offset, length, advice: asked.append(Path(os.readlink(f"/proc/self/fd/{fd}")).name))
    model_process._read_ahead([(str(files["a"]), 30), (str(tmp_path / "gone"), 5),
                               (str(files["b"]), 10), (str(files["c"]), 20)])
    assert asked == ["b", "c", "a"]


def test_a_damaged_file_list_reads_as_empty(tmp_path):
    listed = tmp_path / "template_files.json"
    for text in ("not json", '{"a": 1}', '[["ok", 3], ["no position"], [4, 5]]'):
        listed.write_text(text)
        assert model_process._read_list(listed) in ([], [("ok", 3)])
    assert model_process._read_list(tmp_path / "missing.json") == []


def test_model_processes_never_ask_the_hub_for_a_safetensors_conversion():
    child = model_process.Child("tests.fake_model:Environment")
    try:
        assert child.get("DISABLE_SAFETENSORS_CONVERSION") == "1"
    finally:
        child.close()


# -- the phrase encoder runs in a model process too ---------------------------------------------


class _FakePhrases:
    def __init__(self) -> None:
        self.alive = True
        self.closed = 0
        self.calls: list[tuple[list[str], bool]] = []

    def close(self) -> None:
        self.closed += 1
        self.alive = False

    def encode(self, texts, polite=False):
        self.calls.append((list(texts), polite))
        return np.ones((len(texts), 384), dtype=np.float32)


def test_phrases_go_a_batch_per_call_so_a_search_waits_one_batch_at_most():
    from core.search import phrase_encoder

    fake = _FakePhrases()
    encoder = model_host.PhraseEncoderProcess(start=lambda: fake)
    texts = [f"t{i}" for i in range(phrase_encoder.BATCH * 2 + 1)]

    vectors = encoder.encode(texts)

    assert vectors.shape == (len(texts), 384)
    assert [len(batch) for batch, _polite in fake.calls] == [phrase_encoder.BATCH, phrase_encoder.BATCH, 1]
    assert encoder.encode([]).shape == (0, 384)


def test_background_phrase_work_is_served_politely():
    import threading

    fake = _FakePhrases()
    encoder = model_host.PhraseEncoderProcess(start=lambda: fake)

    def background():
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        encoder.encode(["indexed in the background"])

    thread = threading.Thread(target=background)
    thread.start()
    thread.join()
    encoder.encode(["a search"])

    assert [polite for _texts, polite in fake.calls] == [True, False]


def test_the_phrase_encoder_process_is_started_again_and_ended_on_unload():
    started: list[_FakePhrases] = []
    encoder = model_host.PhraseEncoderProcess(start=lambda: started.append(_FakePhrases()) or started[-1])
    assert not encoder.loaded
    encoder.encode(["a"])
    started[0].alive = False  # killed for memory
    encoder.encode(["b"])
    assert len(started) == 2 and encoder.loaded
    encoder.unload()
    assert started[1].closed == 1 and not encoder.loaded


def test_the_phrase_encoder_service_runs_background_work_on_a_polite_thread(monkeypatch):
    import threading

    from core.search import phrase_encoder

    class _Encoder:
        def encode(self, texts):
            return os.getpriority(os.PRIO_PROCESS, threading.get_native_id())

    monkeypatch.setattr(phrase_encoder, "PhraseEncoder", _Encoder)
    service = model_host.PhraseEncoderService()

    assert service.encode(["x"], polite=False) == os.getpriority(os.PRIO_PROCESS, threading.get_native_id())
    assert service.encode(["x"], polite=True) > 0
