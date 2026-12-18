"""Run SDK calls off a host app's main thread, and get results back on it.

Host apps (Blender, Unreal's Python, Maya, a Qt tool) run their UI on one
main thread, and most of their API may only be touched from it. A Comfy run
takes seconds to minutes, so it must not block that thread, and its result
must come back to it before the app's API can use it.

:class:`HostBridge` does both with plain threads and a queue, so it works in
any host:

* :meth:`HostBridge.submit` runs a call on a worker thread.
* Its callbacks (``on_done``, ``on_error``, and anything a worker passes to
  :meth:`HostBridge.call_on_main`) are queued, not run.
* The host calls :meth:`HostBridge.pump` from its main loop, for example a
  Blender timer, and the queued callbacks run there, on the main thread.

Nothing here schedules into the host from a worker thread, because most hosts'
scheduling calls are not thread-safe either; the host pulls, the bridge never
pushes.
"""

from __future__ import annotations

import queue
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Generic, TypeVar

_T = TypeVar("_T")


class Task(Generic[_T]):
    """One call running on the bridge's worker thread."""

    def __init__(self, future: Future[_T]) -> None:
        self._future = future
        self._cancel = threading.Event()

    @property
    def done(self) -> bool:
        """Whether the call has finished, failed or was cancelled before starting."""
        return self._future.done()

    @property
    def cancel_requested(self) -> bool:
        """Whether :meth:`cancel` was called. A long call can check it to stop early."""
        return self._cancel.is_set()

    def cancel(self) -> bool:
        """Ask the call to stop.

        A call that hasn't started yet never runs (returns ``True``). One that
        is running keeps going unless it checks :attr:`cancel_requested`; to
        stop a Comfy job, also cancel the job itself.
        """
        self._cancel.set()
        return self._future.cancel()

    def result(self, timeout: float | None = None) -> _T:
        """Block until the call ends and return its value, or raise its error.

        Don't call this on the host's main thread while the call is running:
        that blocks the UI, which the bridge exists to avoid.
        """
        return self._future.result(timeout=timeout)

    def __repr__(self) -> str:
        state = "done" if self.done else "running"
        return f"Task({state}, cancel_requested={self.cancel_requested})"


class HostBridge:
    """A worker thread for SDK calls, and a queue of callbacks for the main thread.

    Create it on the host's main thread, and call :meth:`pump` from that
    thread regularly (every 0.1 s is plenty). In Blender::

        bridge = HostBridge()

        def tick():
            bridge.pump()
            return 0.1  # seconds until Blender calls tick again

        bpy.app.timers.register(tick, persistent=True)
        bridge.submit(session.run, wf, on_done=import_result, on_error=report)
    """

    def __init__(self, *, max_workers: int = 1, name: str = "comfy-host-bridge") -> None:
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=name)
        self._queue: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._main = threading.get_ident()
        self._closed = False

    @property
    def on_main_thread(self) -> bool:
        """Whether the calling thread is the one that created the bridge."""
        return threading.get_ident() == self._main

    def call_on_main(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        """Queue ``fn(*args, **kwargs)`` to run on the main thread at the next :meth:`pump`.

        Safe from any thread. Use it from a worker to report progress.
        """
        self._queue.put(lambda: fn(*args, **kwargs))

    def submit(
        self,
        fn: Callable[..., _T],
        *args: Any,
        on_done: Callable[[_T], Any] | None = None,
        on_error: Callable[[BaseException], Any] | None = None,
        **kwargs: Any,
    ) -> Task[_T]:
        """Run ``fn(*args, **kwargs)`` on the worker thread.

        When it returns, ``on_done(value)`` is queued for the main thread;
        when it raises, ``on_error(exception)``. With no ``on_error``, the
        error stays in the :class:`Task` for :meth:`Task.result` to raise.
        Neither runs for a call cancelled before it started.
        """
        if self._closed:
            raise RuntimeError("this HostBridge has been shut down")
        future = self._executor.submit(fn, *args, **kwargs)
        task: Task[_T] = Task(future)

        def finished(f: Future[_T]) -> None:
            if f.cancelled():
                return
            error = f.exception()
            if error is not None:
                if on_error is not None:
                    self.call_on_main(on_error, error)
            elif on_done is not None:
                self.call_on_main(on_done, f.result())

        future.add_done_callback(finished)
        return task

    def pump(self, max_calls: int | None = None) -> int:
        """Run queued callbacks on this thread; returns how many ran.

        Call it from the host's main loop. ``max_calls`` bounds one pump so a
        burst of progress callbacks can't stall a frame. A callback that
        raises doesn't stop the others; the first such error is raised after
        the rest of this pump has run.
        """
        if not self.on_main_thread:
            raise RuntimeError("pump() must be called on the thread that created the bridge")
        ran = 0
        first_error: BaseException | None = None
        while max_calls is None or ran < max_calls:
            try:
                callback = self._queue.get_nowait()
            except queue.Empty:
                break
            ran += 1
            try:
                callback()
            except Exception as exc:  # noqa: BLE001 - re-raised below
                first_error = first_error or exc
        if first_error is not None:
            raise first_error
        return ran

    def shutdown(self, *, wait: bool = False, cancel_pending: bool = True) -> None:
        """Stop accepting calls. Pending calls are cancelled unless ``cancel_pending=False``.

        With ``wait=True``, blocks until running calls end. Call it when the
        host unloads your add-on or plugin.
        """
        self._closed = True
        self._executor.shutdown(wait=wait, cancel_futures=cancel_pending)

    def __enter__(self) -> HostBridge:
        return self

    def __exit__(self, *exc: object) -> None:
        self.shutdown()

    def __repr__(self) -> str:
        return f"HostBridge(closed={self._closed})"


__all__ = ["HostBridge", "Task"]
