"""HostBridge with a fake host: a main loop that pumps, and a thread-checking API.

The fake host mimics what makes real hosts awkward: its API raises when
touched off the main thread, and it only runs code when its loop pumps.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest
from conftest import _output_json

from comfy_sdk import Comfy
from comfy_sdk.integrations import BoundWorkflow, HostBridge, Session, Task


class FakeHost:
    """A host app whose API is main-thread-only, like Blender's."""

    def __init__(self) -> None:
        self.main = threading.get_ident()
        self.images: list[str] = []
        self.status: list[str] = []

    def _check(self) -> None:
        if threading.get_ident() != self.main:
            raise RuntimeError("host API used off the main thread")

    def add_image(self, name: str) -> None:
        self._check()
        self.images.append(name)

    def set_status(self, text: str) -> None:
        self._check()
        self.status.append(text)


def _loop(bridge: HostBridge, until: Any, timeout: float = 10.0) -> None:
    """The host's main loop: pump until ``until()`` is true."""
    deadline = time.monotonic() + timeout
    while not until():
        bridge.pump()
        if time.monotonic() > deadline:
            raise TimeoutError("the fake host loop timed out")
        time.sleep(0.01)
    bridge.pump()


def test_result_and_progress_arrive_on_the_main_thread() -> None:
    host = FakeHost()
    with HostBridge() as bridge:

        def work(n: int) -> str:
            assert not bridge.on_main_thread
            for i in range(n):
                bridge.call_on_main(host.set_status, f"step {i + 1}/{n}")
            return "corgi.png"

        task = bridge.submit(work, 3, on_done=host.add_image)
        _loop(bridge, lambda: bool(host.images))
    assert host.images == ["corgi.png"]
    assert host.status == ["step 1/3", "step 2/3", "step 3/3"]
    assert task.done and task.result() == "corgi.png"


def test_errors_go_to_on_error_on_the_main_thread() -> None:
    host = FakeHost()
    errors: list[BaseException] = []

    def on_error(exc: BaseException) -> None:
        host.set_status("failed")
        errors.append(exc)

    with HostBridge() as bridge:
        task = bridge.submit(lambda: 1 / 0, on_error=on_error)
        _loop(bridge, lambda: bool(errors))
    assert isinstance(errors[0], ZeroDivisionError) and host.status == ["failed"]
    with pytest.raises(ZeroDivisionError):
        task.result()


def test_nothing_runs_until_pumped() -> None:
    host = FakeHost()
    with HostBridge() as bridge:
        task = bridge.submit(lambda: "x", on_done=host.add_image)
        task.result(timeout=5)
        time.sleep(0.05)
        assert host.images == []  # queued, not run
        assert bridge.pump() == 1 and host.images == ["x"]


def test_pump_is_main_thread_only_and_bounded() -> None:
    bridge = HostBridge()
    for i in range(5):
        bridge.call_on_main(lambda: None)
    errors: list[BaseException] = []
    worker = threading.Thread(target=lambda: _capture(errors, bridge.pump))
    worker.start()
    worker.join()
    assert isinstance(errors[0], RuntimeError)
    assert bridge.pump(max_calls=2) == 2 and bridge.pump() == 3
    bridge.shutdown()


def _capture(errors: list[BaseException], fn: Any) -> None:
    try:
        fn()
    except BaseException as exc:  # noqa: BLE001
        errors.append(exc)


def test_a_failing_callback_does_not_stop_the_others() -> None:
    bridge = HostBridge()
    ran: list[int] = []
    bridge.call_on_main(lambda: 1 / 0)
    bridge.call_on_main(ran.append, 2)
    with pytest.raises(ZeroDivisionError):
        bridge.pump()
    assert ran == [2]
    bridge.shutdown()


def test_cancel_before_start_and_cooperative_cancel() -> None:
    started = threading.Event()
    release = threading.Event()
    with HostBridge() as bridge:
        first: Task[str] = bridge.submit(lambda: (started.set(), release.wait(5), "a")[2])
        started.wait(5)
        done: list[str] = []
        queued = bridge.submit(lambda: "b", on_done=done.append)
        assert queued.cancel() is True  # never started: one worker, busy
        assert first.cancel() is False and first.cancel_requested
        release.set()
        assert first.result(timeout=5) == "a"
        bridge.pump()
        assert done == []


def test_shutdown_refuses_new_work() -> None:
    bridge = HostBridge()
    bridge.shutdown(wait=True)
    with pytest.raises(RuntimeError, match="shut down"):
        bridge.submit(lambda: None)


def test_a_session_run_through_the_bridge(server: Any) -> None:
    """The real path: a Session run on the worker, the result imported on main."""
    server.state.job_outputs = [_output_json("9", "asset_a")]
    host = FakeHost()
    wf = BoundWorkflow.from_file("tests/fixtures/interface/txt2img_api.json")
    with Comfy() as client, HostBridge() as bridge:
        session = Session(client)
        bridge.submit(session.run, wf, on_done=lambda job: host.add_image(job.output("albedo").id))
        _loop(bridge, lambda: bool(host.images))
    assert host.images == ["asset_a"]
