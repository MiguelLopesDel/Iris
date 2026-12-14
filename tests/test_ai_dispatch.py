"""Handing AI work out on learned deadlines (core/ai/ai_dispatch.py, ADR 0003).

Every test runs on a fake clock: no deadline here is a number of seconds
written in the test, each comes from what the fake worker was measured doing.
"""
from __future__ import annotations

import asyncio
import threading

import pytest

from core.ai import ai_dispatch
from core.ai.ai_dispatch import Dispatcher, Estimate


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def revoked():
    return []


@pytest.fixture
def dispatcher(clock, revoked):
    return Dispatcher(revoke=lambda job, device: revoked.append((job, device)), clock=clock)


def job(n: int, filename: str = "IMG_0001.jpg", size: int = 2**20, model: str = "clip") -> dict:
    return {"id": f"1.{n}", "filename": filename, "size": size, "model_name": model}


def connect(dispatcher: Dispatcher, device: str = "pc", serves=(1,)) -> None:
    dispatcher.seen(device, dispatch=True, serves=serves, paused="")
    dispatcher.poll_started(device)


def teach(dispatcher: Dispatcher, clock: Clock, *, download: float, processing: float,
          rounds: int = 6, device: str = "pc", filename: str = "IMG_0001.jpg") -> None:
    """Run ``rounds`` single-item batches that took these times, so the worker's pace is known."""
    for n in range(rounds):
        item = job(900 + n, filename)
        connect(dispatcher, device)
        dispatcher.poll_ended(device, handed_work=True)
        dispatcher.handed(device, [item])
        clock.advance(download)
        dispatcher.acked(device, [item["id"]], rtt=0.05)
        clock.advance(processing)
        dispatcher.heartbeat(device, [item["id"]], rtt=0.05, processed=[item["id"]], seconds=processing)
        dispatcher.finished(item["id"])


# -- the estimator ------------------------------------------------------------------


def test_estimate_has_no_bound_before_a_measurement():
    assert Estimate().bound() is None


def test_estimate_follows_the_measurements_and_their_spread():
    steady, noisy = Estimate(), Estimate()
    for value in (4.0,) * 20:
        steady.observe(value)
    for value in (2.0, 6.0) * 10:
        noisy.observe(value)
    assert steady.bound() == pytest.approx(4.0, abs=0.5)
    # Same mean, more spread: more margin.
    assert noisy.bound() > steady.bound() + 4


def test_estimate_adapts_when_the_pace_changes():
    estimate = Estimate()
    for _ in range(20):
        estimate.observe(1.0)
    fast = estimate.bound()
    for _ in range(20):
        estimate.observe(8.0)  # another model, or a loaded GPU
    assert estimate.bound() > 4 * fast


# -- who can take work ----------------------------------------------------------------


def test_no_worker_means_nobody_is_available(dispatcher):
    assert dispatcher.available(1) is False


def test_a_polling_worker_is_available_for_the_libraries_it_serves(dispatcher):
    connect(dispatcher, serves=(1,))
    assert dispatcher.available(1) is True
    assert dispatcher.available(2) is False


def test_a_paused_worker_is_not_available(dispatcher):
    dispatcher.seen("pc", dispatch=True, serves=(1,), paused="computer")
    dispatcher.poll_started("pc")
    assert dispatcher.available(1) is False


def test_an_old_worker_is_never_counted(dispatcher):
    """One that does not speak the protocol keeps the 15-minute lease it always had."""
    dispatcher.seen("old", dispatch=False, serves=(1,), paused="")
    dispatcher.handed("old", [job(1)])
    assert dispatcher.available(1) is False


def test_a_dropped_connection_returns_after_the_learned_repoll_grace(dispatcher, clock):
    # The worker re-polls within a fraction of a second, every time.
    for _ in range(8):
        connect(dispatcher)
        clock.advance(25)
        dispatcher.poll_ended("pc", handed_work=False)
        clock.advance(0.2)
    connect(dispatcher)
    dispatcher.poll_ended("pc", handed_work=False)
    assert dispatcher.available(1) is True
    clock.advance(ai_dispatch.REPOLL_GRACE_FLOOR_S + 0.1)
    assert dispatcher.available(1) is False


def test_goodbye_removes_the_worker_at_once(dispatcher):
    connect(dispatcher)
    dispatcher.gone("pc")
    assert dispatcher.available(1) is False


# -- the two confirmations ------------------------------------------------------------


def test_ack_and_timely_result_keep_the_item(dispatcher, clock, revoked):
    teach(dispatcher, clock, download=0.5, processing=3.0)
    connect(dispatcher)
    dispatcher.handed("pc", [job(1)])
    clock.advance(0.5)
    dispatcher.acked("pc", ["1.1"], rtt=0.05)
    clock.advance(3.0)
    dispatcher.heartbeat("pc", ["1.1"], rtt=0.05)
    assert dispatcher.sweep() == []
    dispatcher.finished("1.1")
    assert revoked == [] and dispatcher.describe()["held"] == {}


def test_without_measurements_there_is_no_deadline_only_liveness(dispatcher, clock, revoked):
    connect(dispatcher)
    dispatcher.poll_ended("pc", handed_work=True)
    dispatcher.handed("pc", [job(1)])
    assert dispatcher.next_deadline() is not None  # silence still bounds it
    # Hours of work, but heartbeats keep coming: nothing is taken back.
    for _ in range(2000):
        clock.advance(dispatcher.interval("pc"))
        dispatcher.heartbeat("pc", ["1.1"], rtt=0.05)
        assert dispatcher.sweep() == []
    assert revoked == []


def test_no_ack_takes_the_item_back_on_the_learned_download_deadline(dispatcher, clock, revoked):
    teach(dispatcher, clock, download=0.5, processing=3.0)
    connect(dispatcher)
    dispatcher.poll_ended("pc", handed_work=True)
    dispatcher.handed("pc", [job(1)])
    # The worker is gone without a word: neither ack nor heartbeat.
    for _ in range(100):
        clock.advance(0.5)
        if dispatcher.sweep():
            break
    assert revoked == [("1.1", "pc")]
    assert dispatcher.taken_from("1.1") == "pc"
    assert dispatcher.available(1) is False  # suspect until it shows life


def test_a_silent_worker_loses_its_items(dispatcher, clock, revoked):
    connect(dispatcher)
    dispatcher.poll_ended("pc", handed_work=True)
    dispatcher.handed("pc", [job(1), job(2)])
    dispatcher.acked("pc", ["1.1", "1.2"], rtt=0.05)
    interval = dispatcher.interval("pc")
    clock.advance(interval * (ai_dispatch.MISSED_HEARTBEATS - 1))
    assert dispatcher.sweep() == []
    clock.advance(interval * 2)
    assert sorted(dispatcher.sweep()) == [("1.1", "pc"), ("1.2", "pc")]
    assert dispatcher.available(1) is False
    # It shows life again: counted on once more.
    dispatcher.heartbeat("pc", [], rtt=0.05)
    connect(dispatcher)
    assert dispatcher.available(1) is True


def test_a_slow_but_heartbeating_worker_keeps_its_items(dispatcher, clock, revoked):
    teach(dispatcher, clock, download=0.2, processing=2.0)
    connect(dispatcher)
    dispatcher.poll_ended("pc", handed_work=True)
    dispatcher.handed("pc", [job(1)])
    clock.advance(0.2)
    dispatcher.acked("pc", ["1.1"], rtt=0.05)
    # Ten times slower than it was ever measured (a game started on the GPU).
    for _ in range(int(20 / 0.5)):
        clock.advance(0.5)
        dispatcher.heartbeat("pc", ["1.1"], rtt=0.05)
        dispatcher.sweep()
    assert revoked == []
    # Behind: new work goes elsewhere meanwhile.
    assert dispatcher.available(1) is False
    mine, _interval = dispatcher.heartbeat("pc", ["1.1"], rtt=0.05)
    assert mine == ["1.1"]
    dispatcher.finished("1.1")
    connect(dispatcher)
    assert dispatcher.available(1) is True


def test_processing_deadline_follows_the_kind_and_the_model(dispatcher, clock):
    teach(dispatcher, clock, download=0.2, processing=1.0, filename="IMG_0001.jpg")
    teach(dispatcher, clock, download=0.2, processing=30.0, filename="VID_0001.mp4")

    def deadline_for(filename: str, model: str = "clip") -> float | None:
        connect(dispatcher)
        dispatcher.poll_ended("pc", handed_work=True)
        item = job(50, filename, model=model)
        dispatcher.handed("pc", [item])
        dispatcher.acked("pc", [item["id"]], rtt=0.05)
        left = dispatcher.next_deadline()
        silence = 3 * dispatcher.interval("pc") + 1
        dispatcher.finished(item["id"])
        return None if left is None or left > silence * 100 else left

    picture, video = deadline_for("IMG_0002.jpg"), deadline_for("VID_0002.mp4")
    assert picture is not None and video is not None and video > 10 * picture
    # Another model was never measured here: no processing deadline for it, only liveness.
    connect(dispatcher)
    dispatcher.poll_ended("pc", handed_work=True)
    dispatcher.handed("pc", [job(60, model="siglip")])
    dispatcher.acked("pc", ["1.60"], rtt=0.05)
    worker = dispatcher._workers["pc"]
    assert dispatcher.next_deadline() == pytest.approx(worker.silence_bound())
    assert dispatcher._items["1.60"].deadline is None
    clock.advance(1000)
    dispatcher.heartbeat("pc", ["1.60"], rtt=0.05)  # keeps it alive
    assert dispatcher.sweep() == []


def test_a_mixed_batch_teaches_the_one_unknown_kind(dispatcher, clock):
    teach(dispatcher, clock, download=0.1, processing=2.0, filename="IMG_0001.jpg")
    connect(dispatcher)
    dispatcher.handed("pc", [job(1, "IMG_0002.jpg"), job(2, "VID_0001.mp4")])
    dispatcher.acked("pc", ["1.1", "1.2"])
    dispatcher.heartbeat("pc", ["1.1", "1.2"], processed=["1.1", "1.2"], seconds=12.0)
    worker = dispatcher._workers["pc"]
    assert worker.processing[("clip", "video")].mean == pytest.approx(10.0, rel=0.05)


def test_heartbeat_interval_derives_from_the_round_trip(dispatcher):
    connect(dispatcher, "near")
    connect(dispatcher, "far")
    for _ in range(10):
        dispatcher.heartbeat("near", [], rtt=0.01)
        dispatcher.heartbeat("far", [], rtt=0.6)
    near, far = dispatcher.interval("near"), dispatcher.interval("far")
    assert ai_dispatch.HEARTBEAT_MIN_S <= near < far <= ai_dispatch.HEARTBEAT_MAX_S


def test_still_mine_lists_only_what_was_not_taken_back(dispatcher, clock):
    connect(dispatcher)
    dispatcher.poll_ended("pc", handed_work=True)
    dispatcher.handed("pc", [job(1), job(2)])
    clock.advance(1000)
    dispatcher.sweep()  # silent: both taken back
    dispatcher.handed("pc", [job(3)])
    mine, _ = dispatcher.heartbeat("pc", ["1.1", "1.2", "1.3"], rtt=0.05)
    assert mine == ["1.3"]


def test_a_finished_item_is_not_taken_back(dispatcher, clock, revoked):
    connect(dispatcher)
    dispatcher.handed("pc", [job(1)])
    dispatcher.finished("1.1")
    clock.advance(10_000)
    assert dispatcher.sweep() == [] and revoked == []


def test_finished_from_another_device_does_not_drop_the_holder(dispatcher):
    connect(dispatcher, "a")
    dispatcher.handed("a", [job(1)])
    dispatcher.finished("1.1", "b")
    assert dispatcher.describe()["held"] == {"a": 1}


# -- waking ---------------------------------------------------------------------------


def test_notify_wakes_a_held_claim():
    dispatcher = Dispatcher()

    async def scenario() -> bool:
        loop = asyncio.get_running_loop()
        waiting = asyncio.ensure_future(dispatcher.wait_for_work(5))
        await asyncio.sleep(0)
        started = loop.time()
        threading.Thread(target=dispatcher.notify).start()
        await waiting
        return loop.time() - started < 2

    assert asyncio.run(scenario())


def test_notify_wakes_the_server_thread():
    dispatcher = Dispatcher()
    woke = threading.Event()

    def server() -> None:
        dispatcher.wait(5)
        woke.set()

    thread = threading.Thread(target=server)
    thread.start()
    for _ in range(50):
        dispatcher.notify()
        if woke.wait(0.05):
            break
    thread.join(timeout=5)
    assert woke.is_set()
