"""Typed, non-blocking, thread-safe pub/sub for Board plugins.

Design (all stdlib, importable at no cost: no thread starts until the first subscription):

- **Typed topics.** A :class:`Topic` names a channel and the payload type it carries; ``publish`` refuses a payload of
  the wrong type at the publisher, where the bug is, not in some subscriber later. Plain string topics work too.
- **Publishers never wait and never run callbacks.** ``publish`` looks up the matching subscriptions in a
  copy-on-write routing table (no lock on the hot path), appends the event to each subscription's bounded queue under
  that subscription's own short lock, and hands a subscription that was idle to the dispatch workers through a
  C-implemented ``queue.SimpleQueue``. The publisher's cost is O(matching subscribers) appends, whatever the callbacks do.
- **Bounded queues and backpressure.** Every subscription has a ``max_queue`` bound and an overflow policy:
  ``drop_oldest`` (default: a slow consumer sees the newest events), ``drop_newest`` (keeps the backlog, refuses the
  new event). Drops are counted per subscription. A producer that prefers to be slowed down instead calls
  :meth:`EventBus.publish_wait`, which blocks (with a timeout) until the full queues have room: backpressure is the
  producer's choice, so the host's own lifecycle events can never be stalled by a plugin.
- **Callbacks off the publisher's thread.** A pool of dispatch workers drains queues in batches. One subscription's
  events are delivered in publish order and never concurrently (its callback needs no lock of its own); different
  subscriptions run in parallel. ``async def`` callbacks run on one private asyncio loop thread; the worker waits
  for each one, so they keep the same per-subscriber order, bound and flush guarantees as sync callbacks. A callback that
  raises (``SystemExit`` included) is counted and logged once per subscription; it never reaches the publisher, the
  dispatch workers, the async loop or other subscribers. Slow
  callbacks (over ``slow_callback_s``) are counted, so a plugin hogging a worker is visible in :meth:`EventBus.stats`.
- **Measured.** Every delivery records its dispatch latency (publish to callback start, ``perf_counter_ns``) in a
  bounded ring; :meth:`EventBus.stats` reports p50/p99/max and throughput counters.
"""
from __future__ import annotations

import asyncio
import collections
import enum
import inspect
import itertools
import queue
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

T = TypeVar("T")
TOPIC_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,127}$")
PATTERN_RE = re.compile(r"^(\*|[a-z0-9][a-z0-9_.:-]{0,127}(\.\*)?)$")
DEFAULT_MAX_QUEUE = 1024
DEFAULT_WORKERS = 2
DISPATCH_BATCH = 64
LATENCY_SAMPLES = 8192


class OverflowPolicy(enum.StrEnum):
    DROP_OLDEST = "drop_oldest"
    DROP_NEWEST = "drop_newest"


class BackpressureTimeout(TimeoutError):
    """``publish_wait`` gave up: a subscriber's queue stayed full for the whole timeout."""


class BusClosed(RuntimeError):
    """The bus was closed: it accepts no more subscriptions or events."""


@dataclass(frozen=True)
class Topic(Generic[T]):
    """A named channel carrying payloads of ``payload_type`` (checked with ``isinstance`` at publish time)."""

    name: str
    payload_type: type | tuple[type, ...] = object
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not TOPIC_RE.match(self.name):
            raise ValueError(f"invalid topic name: {self.name!r}")


@dataclass(frozen=True)
class Event(Generic[T]):
    topic: str
    payload: T
    seq: int
    published_ns: int


Callback = Callable[[Event[Any]], Any]


class Subscription:
    """One subscriber: a pattern, a callback, and its own bounded queue."""

    def __init__(self, bus: EventBus, sub_id: int, pattern: str, callback: Callback, *, max_queue: int,
                 policy: OverflowPolicy, name: str) -> None:
        self.bus = bus
        self.id = sub_id
        self.pattern = pattern
        self.callback = callback
        self.name = name
        self.is_async = inspect.iscoroutinefunction(callback)
        self.max_queue = max_queue
        self.policy = policy
        self.active = True
        self._q: collections.deque[Event[Any]] = collections.deque()
        self._lock = threading.Lock()
        self._room = threading.Condition(self._lock)     # publish_wait sleeps here while the queue is full
        self._scheduled = False                          # handed to the workers and not yet drained
        self.delivered = 0
        self.dropped = 0
        self.errors = 0
        self.slow = 0
        self.last_error = ""

    @property
    def pending(self) -> int:
        return len(self._q)

    def matches(self, topic: str) -> bool:
        p = self.pattern
        if p == "*" or p == topic:
            return True
        return p.endswith(".*") and topic.startswith(p[:-1])

    def cancel(self) -> None:
        self.bus.unsubscribe(self)

    # publisher side -------------------------------------------------------------------------------------------------
    def _offer(self, ev: Event[Any], deadline: float | None) -> int:
        """Enqueue under the subscription lock: 0 refused, 1 queued, 2 queued and the workers must be woken for it."""
        with self._lock:
            if not self.active:
                return 0
            if len(self._q) >= self.max_queue:
                if deadline is not None:
                    while self.active and len(self._q) >= self.max_queue:
                        left = deadline - time.monotonic()
                        if left <= 0:
                            raise BackpressureTimeout(f"subscriber {self.name} stayed full ({self.max_queue} events)")
                        self._room.wait(left)
                    if not self.active:
                        return 0
                elif self.policy is OverflowPolicy.DROP_NEWEST:
                    self.dropped += 1
                    return 0
                else:
                    self._q.popleft()
                    self.dropped += 1
            self._q.append(ev)
            if self._scheduled:
                return 1
            self._scheduled = True
            return 2

    # worker side ----------------------------------------------------------------------------------------------------
    def _take(self, limit: int) -> list[Event[Any]]:
        with self._lock:
            n = min(limit, len(self._q))
            batch = [self._q.popleft() for _ in range(n)]
            if n:
                self._room.notify_all()
            else:
                self._scheduled = False
            return batch

    def _finish_batch(self) -> bool:
        """After a batch: True when more events wait (re-queue the subscription), else mark it idle."""
        with self._lock:
            if self._q and self.active:
                return True
            self._scheduled = False
            return False

    def snapshot(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "pattern": self.pattern, "async": self.is_async,
                "maxQueue": self.max_queue, "policy": self.policy.value, "pending": self.pending,
                "delivered": self.delivered, "dropped": self.dropped, "errors": self.errors, "slow": self.slow,
                "lastError": self.last_error}


_STOP = object()


class _Escaped(Exception):
    """Carries a SystemExit/KeyboardInterrupt out of an async callback as an ordinary exception."""

    def __init__(self, original: BaseException) -> None:
        super().__init__(str(original))
        self.original = original


async def _contained(coro: Any) -> Any:
    """Await one async callback so that SystemExit or KeyboardInterrupt cannot escape into the shared loop.

    asyncio re-raises those two out of ``run_forever``: without this, one plugin coroutine calling ``sys.exit()`` stops
    the bus loop thread, and the worker waiting on its future (and every async subscriber after it) hangs for good."""
    try:
        return await coro
    except (SystemExit, KeyboardInterrupt) as exc:
        raise _Escaped(exc) from None


class EventBus:
    """Thread-safe, non-blocking pub/sub with bounded per-subscriber queues (see the module docstring)."""

    def __init__(self, *, workers: int = DEFAULT_WORKERS, default_max_queue: int = DEFAULT_MAX_QUEUE,
                 slow_callback_s: float = 0.1, name: str = "board-bus") -> None:
        if workers < 1:
            raise ValueError("workers must be >= 1")
        if default_max_queue < 1:
            raise ValueError("default_max_queue must be >= 1")
        self.name = name
        self.default_max_queue = default_max_queue
        self.slow_callback_s = slow_callback_s
        self._n_workers = workers
        self._lock = threading.Lock()                     # subscribe/unsubscribe/start/close only: never on publish
        self._subs: tuple[Subscription, ...] = ()
        self._routes: dict[str, tuple[Subscription, ...]] = {}   # copy-on-write topic -> matching subscriptions
        self._ready: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self._workers: list[threading.Thread] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._ids = itertools.count(1)
        self._seq = itertools.count(1)
        self._closed = False
        self._latency_ns: collections.deque[int] = collections.deque(maxlen=LATENCY_SAMPLES)
        self.unrouted = 0           # approximate under concurrent publishers (plain int +=)

    # ---- subscriptions ------------------------------------------------------------------------------------------------
    def subscribe(self, topic: Topic[Any] | str, callback: Callback, *, max_queue: int | None = None,
                  policy: OverflowPolicy | str = OverflowPolicy.DROP_OLDEST, name: str = "") -> Subscription:
        """Subscribe ``callback`` to a topic, a ``prefix.*`` pattern or ``*``. Starts the workers on first use."""
        pattern = topic.name if isinstance(topic, Topic) else str(topic)
        if not PATTERN_RE.match(pattern):
            raise ValueError(f"invalid topic pattern: {pattern!r}")
        if not callable(callback):
            raise TypeError("callback must be callable")
        bound = self.default_max_queue if max_queue is None else int(max_queue)
        if bound < 1:
            raise ValueError("max_queue must be >= 1")
        pol = OverflowPolicy(policy)
        with self._lock:
            if self._closed:
                raise BusClosed(self.name)
            sid = next(self._ids)
            sub = Subscription(self, sid, pattern, callback, max_queue=bound, policy=pol,
                               name=name or getattr(callback, "__qualname__", f"sub-{sid}"))
            self._subs = (*self._subs, sub)
            self._routes = {}
            self._ensure_workers_locked()
            if sub.is_async:
                self._ensure_loop_locked()
        return sub

    def unsubscribe(self, sub: Subscription) -> bool:
        with self._lock:
            if sub not in self._subs:
                return False
            self._subs = tuple(s for s in self._subs if s is not sub)
            self._routes = {}
        with sub._lock:
            sub.active = False
            sub._q.clear()
            sub._room.notify_all()
        return True

    def _route(self, topic: str) -> tuple[Subscription, ...]:
        routes = self._routes                           # one atomic read of the current table
        subs = routes.get(topic)
        if subs is None:
            subs = tuple(s for s in self._subs if s.matches(topic))
            if len(routes) < 4096:
                routes[topic] = subs                    # a stale table only loses this memo, never correctness
        return subs

    # ---- publishing ---------------------------------------------------------------------------------------------------
    def _event(self, topic: Topic[Any] | str, payload: Any) -> Event[Any]:
        if isinstance(topic, Topic):
            if not isinstance(payload, topic.payload_type):
                raise TypeError(f"topic {topic.name} carries {topic.payload_type}, got {type(payload).__name__}")
            name = topic.name
        else:
            name = topic
            if not TOPIC_RE.match(name):
                raise ValueError(f"invalid topic name: {name!r}")
        return Event(name, payload, next(self._seq), time.perf_counter_ns())

    def publish(self, topic: Topic[Any] | str, payload: Any = None) -> int:
        """Queue ``payload`` for every matching subscriber and return how many took it. Never blocks."""
        return self._publish(topic, payload, None)

    def publish_wait(self, topic: Topic[Any] | str, payload: Any = None, *, timeout: float = 1.0) -> int:
        """Like :meth:`publish`, but wait (up to ``timeout`` s) for room in full queues instead of dropping."""
        return self._publish(topic, payload, time.monotonic() + max(0.0, timeout))

    def _publish(self, topic: Topic[Any] | str, payload: Any, deadline: float | None) -> int:
        if self._closed:
            raise BusClosed(self.name)
        ev = self._event(topic, payload)
        subs = self._route(ev.topic)
        if not subs:
            self.unrouted += 1
            return 0
        taken = 0
        for sub in subs:
            code = sub._offer(ev, deadline)
            if code:
                taken += 1
                if code == 2:
                    self._ready.put(sub)
        return taken

    # ---- dispatch -----------------------------------------------------------------------------------------------------
    def _ensure_workers_locked(self) -> None:
        while len(self._workers) < self._n_workers:
            t = threading.Thread(target=self._worker, name=f"{self.name}-dispatch-{len(self._workers)}", daemon=True)
            self._workers.append(t)
            t.start()

    def _ensure_loop_locked(self) -> None:
        if self._loop is not None:
            return
        loop = asyncio.new_event_loop()
        started = threading.Event()

        def run() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(started.set)
            loop.run_forever()

        self._loop = loop
        self._loop_thread = threading.Thread(target=run, name=f"{self.name}-async", daemon=True)
        self._loop_thread.start()
        started.wait(5)

    def _worker(self) -> None:
        ready = self._ready
        lat = self._latency_ns
        slow_ns = int(self.slow_callback_s * 1e9)
        while True:
            sub = ready.get()
            if sub is _STOP:
                return
            for ev in sub._take(DISPATCH_BATCH):
                if not sub.active:
                    break
                start = time.perf_counter_ns()
                lat.append(start - ev.published_ns)
                if sub.is_async:
                    self._run_async(sub, ev)
                    if time.perf_counter_ns() - start > slow_ns:
                        sub.slow += 1
                    continue
                try:
                    sub.callback(ev)
                    sub.delivered += 1
                except BaseException as exc:            # even SystemExit: a plugin must not kill a shared worker
                    self._callback_failed(sub, exc)
                if time.perf_counter_ns() - start > slow_ns:
                    sub.slow += 1
            if sub._finish_batch():
                ready.put(sub)                          # more waiting: back of the line, so others get a turn

    def _run_async(self, sub: Subscription, ev: Event[Any]) -> None:
        """Run one ``async def`` callback on the bus loop and wait for it on this worker.

        Waiting keeps async subscribers under the same rules as sync ones: one event at a time per subscriber, in
        order, bounded by its queue (a blocked coroutine holds back its own queue, which then drops or pushes back,
        instead of piling up unbounded tasks on the loop), and ``flush``/``close`` return only after it finished."""
        loop = self._loop
        if loop is None:
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(_contained(sub.callback(ev)), loop)
        except BaseException as exc:                    # loop closed during shutdown, or the call itself raised
            self._callback_failed(sub, exc)
            return
        try:
            fut.result()
            sub.delivered += 1
        except _Escaped as exc:
            self._callback_failed(sub, exc.original)
        except BaseException as exc:
            self._callback_failed(sub, exc)

    def _callback_failed(self, sub: Subscription, exc: BaseException) -> None:
        sub.errors += 1
        first = not sub.last_error
        sub.last_error = f"{type(exc).__name__}: {exc}"[:300]
        if first:
            print(f"event bus: subscriber {sub.name} failed: {sub.last_error}", file=sys.stderr, flush=True)

    # ---- introspection & lifecycle ------------------------------------------------------------------------------------
    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until every queued event has been handed to its callback; False on timeout."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if all(not s._scheduled and not s._q for s in self._subs):
                return True
            time.sleep(0.0005)
        return False

    def latency_percentiles(self) -> dict[str, float]:
        samples = sorted(self._latency_ns)
        if not samples:
            return {"samples": 0, "p50Ms": 0.0, "p99Ms": 0.0, "maxMs": 0.0}

        def pct(p: float) -> float:
            return samples[min(len(samples) - 1, int(p * len(samples)))] / 1e6

        return {"samples": len(samples), "p50Ms": pct(0.50), "p99Ms": pct(0.99), "maxMs": samples[-1] / 1e6}

    def stats(self) -> dict[str, Any]:
        subs = self._subs
        return {
            "name": self.name,
            "workers": len(self._workers),
            "published": self.published,
            "unrouted": self.unrouted,
            "delivered": sum(s.delivered for s in subs),
            "dropped": sum(s.dropped for s in subs),
            "errors": sum(s.errors for s in subs),
            "latency": self.latency_percentiles(),
            "subscriptions": [s.snapshot() for s in subs],
        }

    def close(self, timeout: float = 5.0) -> None:
        """Deliver what is queued (up to ``timeout``), then stop the workers and the async loop."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self.flush(timeout)
        with self._lock:
            workers, self._workers = self._workers, []
            subs, self._subs, self._routes = self._subs, (), {}
        for s in subs:
            with s._lock:
                s.active = False
                s._room.notify_all()
        loop = self._loop
        if loop is not None and loop.is_running():       # a coroutine still running after the flush: cancel it,
            def _cancel_all() -> None:                   # so the worker waiting on it returns
                for task in asyncio.all_tasks(loop):
                    task.cancel()
            loop.call_soon_threadsafe(_cancel_all)
        for _ in workers:
            self._ready.put(_STOP)
        for t in workers:
            t.join(timeout)
        loop, self._loop = self._loop, None
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)
            if self._loop_thread is not None:
                self._loop_thread.join(timeout)
            if not loop.is_running():
                loop.close()

    @property
    def published(self) -> int:
        """Events published so far: exact, read from the sequence counter without taking a lock."""
        return int(repr(self._seq)[6:-1]) - 1

    @property
    def closed(self) -> bool:
        return self._closed


# ---- the host's typed topics ------------------------------------------------------------------------------------------
PLUGIN_LOADED: Topic[Mapping[str, Any]] = Topic("plugin.loaded", Mapping, "a lazy plugin was imported on first use")
PLUGIN_STARTED: Topic[Mapping[str, Any]] = Topic("plugin.started", Mapping, "a plugin's start() succeeded")
PLUGIN_STOPPED: Topic[Mapping[str, Any]] = Topic("plugin.stopped", Mapping, "a plugin's stop() ran")
PLUGIN_TOGGLED: Topic[Mapping[str, Any]] = Topic("plugin.toggled", Mapping, "a plugin was enabled or disabled")
PLUGIN_TICKED: Topic[Mapping[str, Any]] = Topic("plugin.ticked", Mapping, "a plugin's tick() ran (ok or error)")
PLUGIN_ACTION: Topic[Mapping[str, Any]] = Topic("plugin.action", Mapping, "a user action ran on a plugin")
HOST_TOPICS = (PLUGIN_LOADED, PLUGIN_STARTED, PLUGIN_STOPPED, PLUGIN_TOGGLED, PLUGIN_TICKED, PLUGIN_ACTION)

_BUS: EventBus | None = None
_BUS_LOCK = threading.Lock()


def get_bus() -> EventBus:
    """The board-wide bus, created on first use."""
    global _BUS
    bus = _BUS
    if bus is not None and not bus.closed:
        return bus
    with _BUS_LOCK:
        if _BUS is None or _BUS.closed:
            _BUS = EventBus(name="board-plugins")
        return _BUS


def emit(topic: Topic[Any] | str, payload: Any = None) -> int:
    """Publish on the board-wide bus if anyone ever created it; costs one global read otherwise. Never raises."""
    bus = _BUS
    if bus is None or bus.closed:
        return 0
    try:
        return bus.publish(topic, payload)
    except (BusClosed, TypeError, ValueError):
        return 0


def reset_bus() -> None:
    """Close and forget the board-wide bus (tests, shutdown)."""
    global _BUS
    with _BUS_LOCK:
        bus, _BUS = _BUS, None
    if bus is not None:
        bus.close(timeout=1.0)
