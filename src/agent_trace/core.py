"""Bounded in-process ingestion. Agent and event-source lifetimes stay with the caller."""
import threading
import time
from collections import Counter
from copy import deepcopy
from queue import Empty, Full, Queue
from typing import Callable

from .content import limits
from .engines import AGENTS, ENGINES
from .native import decode
from .state import Change, Event, Reducer


def _wait(queue, deadline):
    # Queue.join() has no timeout. Waiting on the same condition also counts in-flight work.
    with queue.all_tasks_done:
        while queue.unfinished_tasks:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            queue.all_tasks_done.wait(remaining)
        return queue.unfinished_tasks


class _Worker:
    def __init__(self, capacity, consume, error):
        self.queue = Queue(capacity)
        self.stop = threading.Event()

        def loop():
            while not self.stop.is_set() or not self.queue.empty():
                try:
                    value = self.queue.get(timeout=.1)
                except Empty:
                    continue
                try:
                    consume(value)
                except Exception:
                    error()
                finally:
                    self.queue.task_done()

        self.thread = threading.Thread(target=loop, name="agent-trace", daemon=True)
        self.thread.start()


class TraceSDK:
    def __init__(self, project: str, capture: str = "metadata", *, capacity: int = 4096, content_limits: dict | None = None):
        if not project or capture not in ("metadata", "content") or capacity < 1:
            raise ValueError("provide a project, positive capacity and metadata or content capture")
        self._policy = limits(content_limits) if capture == "content" else None
        self._state = Reducer(project)
        self._capacity = capacity
        self._lock = threading.RLock()
        self._data_lock = threading.RLock()
        self._listeners = {}
        self._sources = set()
        self._closed = False
        self._diagnostics = Counter()
        self._loss = False
        self._worker = _Worker(capacity, self._accept, lambda: self._error("decode_failed"))

    def _error(self, reason):
        with self._lock:
            self._diagnostics[reason] += 1

    def _accept(self, batch):
        for fact in batch:
            with self._data_lock:
                event, changes = self._state.apply(fact)
            if event is None:
                continue
            with self._lock:
                listeners = list(self._listeners.items())
            for worker, kind in listeners:
                for value in changes if kind == "change" else [event]:
                    try:
                        worker.queue.put_nowait(deepcopy(value))
                    except Full:
                        self._error("subscriber_overflow")

    def ingest(self, agent: str, event: dict, *, stream: str = "default") -> bool:
        """Copy safe fields before returning. False indicates failure, not a business exception."""
        try:
            batch = decode(agent, event, stream=stream, policy=self._policy)
            with self._lock:
                if self._closed:
                    return False
                if not batch:
                    return True
                if self._loss:
                    batch.append(dict(batch[0], op="gap", reason="ingest_overflow", status=None))
                self._worker.queue.put_nowait(batch)
                self._loss = False
            return True
        except Full:
            with self._lock:
                self._loss = True
                self._diagnostics["ingest_overflow"] += 1
        except Exception:
            self._error("invalid_event")
        return False

    def attach(self, agent: str, source, *, stream: str = "default") -> Callable:
        """A push source must implement subscribe(callback) -> unsubscribe."""
        enabled = threading.Event()
        enabled.set()

        def receive(raw):
            if enabled.is_set():
                self.ingest(agent, raw, stream=stream)

        def detach():
            with self._lock:
                if not enabled.is_set():
                    return
                enabled.clear()
                self._sources.discard(detach)
            try:
                release()
            except Exception:
                self._error("detach_failed")

        if agent not in AGENTS or not callable(getattr(source, "subscribe", None)):
            raise ValueError("expected an agent and a subscribable source")
        with self._lock:
            if self._closed:
                raise RuntimeError("closed")
        try:
            release = source.subscribe(receive)
            if not callable(release):
                raise TypeError("subscribe must return an unsubscribe function")
        except Exception:
            enabled.clear()
            self._error("attach_failed")
            return lambda: None
        with self._lock:
            if not self._closed:
                self._sources.add(detach)
                return detach
        detach()
        return detach

    def _listen(self, kind, callback):
        with self._lock:
            if self._closed:
                raise RuntimeError("closed")
            worker = _Worker(self._capacity, callback, lambda: self._error(kind + "_failed"))
            self._listeners[worker] = kind

        def unsubscribe():
            with self._lock:
                self._listeners.pop(worker, None)
                worker.stop.set()

        return unsubscribe

    def on_event(self, callback: Callable[[Event], None]) -> Callable:
        return self._listen("event", callback)

    def on_change(self, callback: Callable[[Change], None]) -> Callable:
        return self._listen("change", callback)

    def add_exporter(self, exporter: Callable[[Event], None]) -> Callable:
        """Exporters should be idempotent by event_id."""
        def send(event):
            for delay in (0, .02, .1):
                if delay:
                    time.sleep(delay)
                try:
                    exporter(event)
                    return
                except Exception:
                    if delay == .1:
                        raise
        return self._listen("export", send)

    def snapshot(self, trace_id: str | None = None):
        with self._data_lock:
            return self._state.snapshot(trace_id)

    def export(self, *, trace_id: str | None = None, session_id: str | None = None) -> dict:
        """Export one turn or the retained turns of one session after flush()."""
        from .export import document
        if bool(trace_id) == bool(session_id):
            raise ValueError("provide exactly one trace_id or session_id")
        with self._data_lock:
            snapshots = [self._state.snapshot(tid) for tid, t in self._state.traces.items()
                         if tid == trace_id or t["session_id"] == session_id]
        return document("trace" if trace_id else "session", snapshots)

    @staticmethod
    def capabilities() -> dict:
        return {name: {"capture": "metadata", "channel": adapter.channel,
                       "loaded": "unverified", "tool_start": adapter.tool_start,
                       "usage": "when_provided", "subagents": "when_linked"}
                for name, adapter in ENGINES.items()}

    def flush(self, timeout_ms: int = 1000) -> dict:
        deadline = time.monotonic() + max(0, timeout_ms) / 1000
        pending = _wait(self._worker.queue, deadline)
        with self._lock:
            workers = list(self._listeners)
        pending += sum(_wait(w.queue, deadline) for w in workers)
        with self._lock:
            return {"pending": pending, "diagnostics": dict(self._diagnostics)}

    def close(self, timeout_ms: int = 1000) -> dict:
        with self._lock:
            self._closed = True
            sources = list(self._sources)
        for detach in sources:
            detach()
        report = self.flush(timeout_ms)
        with self._lock:
            self._worker.stop.set()
            for w in self._listeners:
                w.stop.set()
            self._listeners.clear()
        return report

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
