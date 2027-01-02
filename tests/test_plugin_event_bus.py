"""The plugin event bus (board/plugins/event_bus.py): typed topics, ordering, bounded queues, backpressure, isolation of
failing and slow subscribers, async subscribers, thread safety under many publishers, and a measured benchmark of
publish throughput and dispatch latency (numbers printed as BENCH lines; run with -s to see them).

Run:  uv run pytest tests/test_plugin_event_bus.py -q -s
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import statistics
import threading
import time
import unittest

from board.plugins.event_bus import (
    BackpressureTimeout,
    BusClosed,
    Event,
    EventBus,
    OverflowPolicy,
    Topic,
    emit,
    get_bus,
    reset_bus,
)


class BusCase(unittest.TestCase):
    def setUp(self) -> None:
        self.bus = EventBus(workers=2, default_max_queue=4096)
        self.addCleanup(self.bus.close, 2.0)


class TypedTopicsAndRouting(BusCase):
    def test_typed_topic_refuses_a_wrong_payload_at_the_publisher(self) -> None:
        t: Topic[int] = Topic("jobs.count", int)
        self.bus.subscribe(t, lambda e: None)
        self.assertEqual(self.bus.publish(t, 3), 1)
        with self.assertRaises(TypeError):
            self.bus.publish(t, "three")

    def test_invalid_topic_names_and_patterns_are_refused(self) -> None:
        for bad in ("", "Upper", "has space", "-lead"):
            with self.assertRaises(ValueError):
                Topic(bad)
        with self.assertRaises(ValueError):
            self.bus.subscribe("a.*.b", lambda e: None)
        with self.assertRaises(ValueError):
            self.bus.publish("Bad Topic", 1)

    def test_exact_prefix_and_wildcard_subscriptions_each_get_their_events(self) -> None:
        got: dict[str, list[str]] = {"exact": [], "prefix": [], "all": []}
        self.bus.subscribe("plugin.started", lambda e: got["exact"].append(e.topic))
        self.bus.subscribe("plugin.*", lambda e: got["prefix"].append(e.topic))
        self.bus.subscribe("*", lambda e: got["all"].append(e.topic))
        self.bus.publish("plugin.started", {})
        self.bus.publish("plugin.stopped", {})
        self.bus.publish("storage.sample", {})
        self.assertTrue(self.bus.flush())
        self.assertEqual(got["exact"], ["plugin.started"])
        self.assertEqual(got["prefix"], ["plugin.started", "plugin.stopped"])
        self.assertEqual(got["all"], ["plugin.started", "plugin.stopped", "storage.sample"])

    def test_publish_without_subscribers_is_counted_and_starts_no_thread(self) -> None:
        bus = EventBus()
        before = threading.active_count()
        self.assertEqual(bus.publish("nobody.listens", 1), 0)
        self.assertEqual(bus.stats()["unrouted"], 1)
        self.assertEqual(bus.stats()["workers"], 0)
        self.assertEqual(threading.active_count(), before)
        bus.close()

    def test_one_subscriber_sees_events_in_publish_order(self) -> None:
        seen: list[int] = []
        # Test ordering independently of worker scheduling and the default drop-oldest policy.
        self.bus.subscribe("seq", lambda e: seen.append(e.payload), max_queue=5000)
        for i in range(5000):
            self.bus.publish("seq", i)
            if i % 500 == 499:
                self.assertTrue(self.bus.flush())     # the subscriber queue is bounded (drop-oldest, 1024): stay under it on a loaded host
        self.assertTrue(self.bus.flush())
        self.assertEqual(seen, list(range(5000)))

    def test_unsubscribe_stops_delivery_and_drops_the_backlog(self) -> None:
        gate = threading.Event()
        seen: list[int] = []

        def slow(e: Event[int]) -> None:
            gate.wait(2)
            seen.append(e.payload)

        sub = self.bus.subscribe("x", slow)
        for i in range(100):
            self.bus.publish("x", i)
        sub.cancel()
        gate.set()
        self.assertTrue(self.bus.flush())
        self.assertLessEqual(len(seen), 1)              # at most the one already in its callback
        self.assertEqual(self.bus.publish("x", 1), 0)


class BoundedQueuesAndBackpressure(BusCase):
    def _blocked(self, policy: OverflowPolicy, max_queue: int = 10) -> tuple[threading.Event, list[int]]:
        gate = threading.Event()
        seen: list[int] = []

        def cb(e: Event[int]) -> None:
            gate.wait(5)
            seen.append(e.payload)

        self.bus.subscribe("q", cb, max_queue=max_queue, policy=policy)
        self.bus.publish("q", -1)                        # occupies the callback
        deadline = time.monotonic() + 2
        while self.bus.stats()["subscriptions"][0]["pending"] and time.monotonic() < deadline:
            time.sleep(0.001)
        return gate, seen

    def test_drop_oldest_keeps_the_newest_events_and_counts_the_drops(self) -> None:
        gate, seen = self._blocked(OverflowPolicy.DROP_OLDEST)
        for i in range(100):
            self.bus.publish("q", i)
        gate.set()
        self.assertTrue(self.bus.flush())
        self.assertEqual(seen, [-1, *range(90, 100)])
        self.assertEqual(self.bus.stats()["dropped"], 90)

    def test_drop_newest_keeps_the_backlog_and_refuses_new_events(self) -> None:
        gate, seen = self._blocked(OverflowPolicy.DROP_NEWEST)
        taken = [self.bus.publish("q", i) for i in range(100)]
        gate.set()
        self.assertTrue(self.bus.flush())
        self.assertEqual(seen, [-1, *range(10)])
        self.assertEqual(taken, [1] * 10 + [0] * 90)
        self.assertEqual(self.bus.stats()["dropped"], 90)

    def test_publish_wait_blocks_until_room_then_delivers_everything(self) -> None:
        seen: list[int] = []

        def cb(e: Event[int]) -> None:
            time.sleep(0.0005)
            seen.append(e.payload)

        self.bus.subscribe("bp", cb, max_queue=4)
        for i in range(200):
            self.assertEqual(self.bus.publish_wait("bp", i, timeout=5), 1)
        self.assertTrue(self.bus.flush())
        self.assertEqual(seen, list(range(200)))
        self.assertEqual(self.bus.stats()["dropped"], 0)

    def test_publish_wait_times_out_on_a_stuck_subscriber(self) -> None:
        gate, _ = self._blocked(OverflowPolicy.DROP_OLDEST, max_queue=2)
        self.bus.publish("q", 1)
        self.bus.publish("q", 2)
        t0 = time.perf_counter()
        with self.assertRaises(BackpressureTimeout):
            self.bus.publish_wait("q", 3, timeout=0.05)
        self.assertLess(time.perf_counter() - t0, 1.0)
        gate.set()


class IsolationAndAsync(BusCase):
    def test_hung_subscribers_cannot_starve_the_others(self) -> None:
        bus = EventBus(workers=2, stall_s=0.1, spare_idle_s=0.2, max_workers=4, name="stall-bus")
        gate = threading.Event()
        self.addCleanup(bus.close, 2.0)
        self.addCleanup(gate.set)
        got = threading.Event()
        bus.subscribe("hang.a", lambda e: gate.wait(), name="hang-a")
        bus.subscribe("hang.b", lambda e: gate.wait(), name="hang-b")
        bus.subscribe("healthy", lambda e: got.set(), name="healthy")
        bus.publish("hang.a")
        bus.publish("hang.b")
        time.sleep(0.05)                               # both base workers are now inside the hung callbacks
        bus.publish("healthy")
        self.assertTrue(got.wait(3.0), "a healthy subscriber waited behind two hung plugin callbacks")
        stats = bus.stats()
        self.assertEqual(stats["stalledWorkers"], 2)
        self.assertGreaterEqual(stats["sparesStarted"], 1)
        self.assertLessEqual(stats["workers"], 4)
        gate.set()
        self.assertTrue(bus.flush(2.0))
        deadline = time.monotonic() + 3.0              # idle spares retire back to the base pool
        while bus.stats()["workers"] > 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(bus.stats()["workers"], 2)
        self.assertEqual(bus.stats()["stalledWorkers"], 0)

    def test_spare_workers_stay_within_the_cap(self) -> None:
        bus = EventBus(workers=1, stall_s=0.05, max_workers=3, name="cap-bus")
        gate = threading.Event()
        self.addCleanup(bus.close, 2.0)
        self.addCleanup(gate.set)
        for i in range(6):
            bus.subscribe(f"hang.{i}", lambda e: gate.wait(), name=f"hang-{i}")
            bus.publish(f"hang.{i}")
        time.sleep(1.0)
        self.assertEqual(bus.stats()["workers"], 3)
        self.assertEqual(bus.stats()["stalledWorkers"], 3)
        gate.set()
        self.assertTrue(bus.flush(3.0))
        self.assertEqual(sum(s["delivered"] for s in bus.stats()["subscriptions"]), 6)

    def test_a_failing_subscriber_never_reaches_the_publisher_or_the_others(self) -> None:
        good: list[int] = []

        def bad(e: Event[int]) -> None:
            raise RuntimeError("plugin bug")

        self.bus.subscribe("e", bad, name="bad")
        self.bus.subscribe("e", lambda e: good.append(e.payload), name="good")
        for i in range(50):
            self.bus.publish("e", i)
        self.assertTrue(self.bus.flush())
        self.assertEqual(good, list(range(50)))
        subs = {s["name"]: s for s in self.bus.stats()["subscriptions"]}
        self.assertEqual(subs["bad"]["errors"], 50)
        self.assertEqual(subs["bad"]["lastError"], "RuntimeError")

    def test_worker_and_loop_survive_callback_exit_and_unprintable_errors(self) -> None:
        class BrokenError(Exception):
            def __str__(self) -> str:
                raise RuntimeError("formatting failed")

        def callback(event: Event[int]) -> None:
            if event.payload == 0:
                raise BrokenError()
            if event.payload == 1:
                raise SystemExit("private value")
            if event.payload == 2:
                raise asyncio.CancelledError()

        class AsyncCallback:
            async def __call__(self, event: Event[int]) -> None:
                await asyncio.sleep(0)
                callback(event)

        bus = EventBus(workers=1)
        self.addCleanup(bus.close, 1)
        seen: list[int] = []
        sync = bus.subscribe("e", callback)
        async_sub = bus.subscribe("e", AsyncCallback())
        bus.subscribe("e", lambda e: seen.append(e.payload))
        with contextlib.redirect_stderr(io.StringIO()) as log:
            for i in range(4):
                bus.publish("e", i)
            self.assertTrue(bus.flush(2))
        self.assertEqual(seen, list(range(4)))
        for sub in (sync, async_sub):
            self.assertEqual((sub.errors, sub.delivered), (3, 1))
            self.assertEqual(sub.last_error, "CancelledError")
        self.assertEqual(log.getvalue().count("BrokenError"), 2)
        self.assertNotIn("private value", log.getvalue())

    def test_a_slow_subscriber_does_not_slow_the_publisher_or_a_fast_subscriber(self) -> None:
        entered, release, drained = threading.Event(), threading.Event(), threading.Event()
        seen: list[int] = []

        finished = threading.Event()

        async def slow(e: Event[int]) -> None:
            if e.payload == 0:
                entered.set()
                await asyncio.to_thread(release.wait, 10)
                finished.set()

        def fast(e: Event[int]) -> None:
            seen.append(e.payload)
            if e.payload == 1999:
                drained.set()

        self.bus.subscribe("s", slow)
        self.bus.subscribe("s", fast)
        try:
            self.bus.publish("s", 0)
            self.assertTrue(entered.wait(5))
            start = time.perf_counter()
            for i in range(1, 2000):
                self.bus.publish("s", i)
            self.assertTrue(drained.wait(5))
            self.assertFalse(finished.is_set())
            self.assertEqual(seen, list(range(2000)))
            print(f"BENCH fast subscriber drained during async wait in {1000 * (time.perf_counter() - start):.2f} ms")
        finally:
            release.set()
        self.assertTrue(self.bus.flush(timeout=10))

    def test_async_subscribers_run_on_the_bus_loop(self) -> None:
        seen: list[tuple[int, bool]] = []
        done = threading.Event()

        async def acb(e: Event[int]) -> None:
            await asyncio.sleep(0)
            seen.append((e.payload, threading.current_thread().name.endswith("-async")))
            if len(seen) == 20:
                done.set()

        self.bus.subscribe("a", acb)
        for i in range(20):
            self.bus.publish("a", i)
        self.assertTrue(done.wait(5))
        self.assertEqual([p for p, _ in seen], list(range(20)))
        self.assertTrue(all(on_loop for _, on_loop in seen))

    def test_close_delivers_the_backlog_then_refuses(self) -> None:
        bus = EventBus()
        seen: list[int] = []
        bus.subscribe("c", lambda e: seen.append(e.payload))
        for i in range(1000):
            bus.publish("c", i)
        bus.close(timeout=5)
        self.assertEqual(seen, list(range(1000)))
        with self.assertRaises(BusClosed):
            bus.publish("c", 1)
        with self.assertRaises(BusClosed):
            bus.subscribe("c", lambda e: None)

    def test_board_wide_bus_is_created_on_first_use_and_emit_is_free_before(self) -> None:
        reset_bus()
        self.addCleanup(reset_bus)
        self.assertEqual(emit("plugin.started", {"id": "x"}), 0)   # no bus yet: nothing created
        from board.plugins import event_bus as eb
        self.assertIsNone(eb._BUS)
        seen: list[str] = []
        get_bus().subscribe("plugin.*", lambda e: seen.append(e.payload["id"]))
        self.assertEqual(emit(eb.PLUGIN_STARTED, {"id": "x"}), 1)
        self.assertEqual(emit(eb.PLUGIN_STARTED, "not a mapping"), 0)   # a typed topic refuses, emit never raises
        self.assertTrue(get_bus().flush())
        self.assertEqual(seen, ["x"])


class ThreadSafety(BusCase):
    def test_many_publishers_and_subscribers_lose_nothing_and_keep_per_publisher_order(self) -> None:
        publishers, per_pub, n_subs = 8, 5000, 4
        lock = threading.Lock()
        got: list[list[tuple[int, int]]] = [[] for _ in range(n_subs)]
        for k in range(n_subs):
            def cb(e: Event[tuple[int, int]], k: int = k) -> None:
                got[k].append(e.payload)                 # one subscription's callback never runs concurrently
            self.bus.subscribe("load", cb, max_queue=publishers * per_pub)
        start = threading.Barrier(publishers)

        def pub(p: int) -> None:
            start.wait()
            for i in range(per_pub):
                self.bus.publish("load", (p, i))

        threads = [threading.Thread(target=pub, args=(p,)) for p in range(publishers)]
        t0 = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(self.bus.flush(30))
        took = time.perf_counter() - t0
        total = publishers * per_pub
        with lock:
            for k in range(n_subs):
                self.assertEqual(len(got[k]), total)
                for p in range(publishers):
                    self.assertEqual([i for q, i in got[k] if q == p], list(range(per_pub)))
        st = self.bus.stats()
        self.assertEqual(st["published"], total)
        self.assertEqual(st["delivered"], total * n_subs)
        self.assertEqual(st["dropped"], 0)
        print(f"\nBENCH concurrency: {publishers} publishers x {per_pub} events -> {n_subs} subscribers, "
              f"{total * n_subs} deliveries in {took:.3f} s ({total * n_subs / took:,.0f} deliveries/s)")

    def test_subscribe_and_unsubscribe_while_publishing(self) -> None:
        stop = threading.Event()
        errors: list[BaseException] = []

        def churn() -> None:
            try:
                while not stop.is_set():
                    s = self.bus.subscribe("churn", lambda e: None, max_queue=16)
                    s.cancel()
            except BaseException as exc:
                errors.append(exc)

        def publish() -> None:
            try:
                while not stop.is_set():
                    self.bus.publish("churn", 1)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=churn) for _ in range(3)] + [threading.Thread(target=publish) for _ in range(3)]
        for t in threads:
            t.start()
        time.sleep(0.5)
        stop.set()
        for t in threads:
            t.join(5)
        self.assertEqual(errors, [])
        self.assertTrue(self.bus.flush())


class Benchmark(unittest.TestCase):
    """Quantitative receipts. Thresholds are conservative for shared CI machines; the printed numbers are the receipt."""

    def test_publish_throughput(self) -> None:
        bus = EventBus(workers=2, default_max_queue=1_000_000)
        self.addCleanup(bus.close, 5.0)
        n = 200_000
        bus.subscribe("bench.tp", lambda e: None)
        t0 = time.perf_counter()
        for i in range(n):
            bus.publish("bench.tp", i)
        pub_s = time.perf_counter() - t0
        self.assertTrue(bus.flush(60))
        end_s = time.perf_counter() - t0
        st = bus.stats()
        self.assertEqual(st["delivered"], n)
        pub_rate, e2e_rate = n / pub_s, n / end_s
        print(f"\nBENCH throughput: publish {pub_rate:,.0f} events/s ({pub_s / n * 1e6:.2f} us/publish), "
              f"end-to-end {e2e_rate:,.0f} events/s delivered")
        self.assertGreater(pub_rate, 50_000)
        self.assertGreater(e2e_rate, 25_000)

    def test_dispatch_latency_is_sub_millisecond(self) -> None:
        bus = EventBus(workers=2)
        self.addCleanup(bus.close, 5.0)
        arrived = threading.Event()
        lat: list[float] = []

        def cb(e: Event[int]) -> None:
            lat.append((time.perf_counter_ns() - e.published_ns) / 1e6)
            arrived.set()

        bus.subscribe("bench.lat", cb)
        for _ in range(200):                             # warm-up
            arrived.clear()
            bus.publish("bench.lat", 0)
            arrived.wait(1)
        lat.clear()
        for i in range(3000):
            arrived.clear()
            bus.publish("bench.lat", i)
            self.assertTrue(arrived.wait(1))
        lat.sort()
        p50, p99 = lat[len(lat) // 2], lat[int(len(lat) * 0.99)]
        print(f"\nBENCH dispatch latency (publish -> callback, n={len(lat)}): p50 {p50:.3f} ms, p99 {p99:.3f} ms, "
              f"mean {statistics.fmean(lat):.3f} ms, max {lat[-1]:.3f} ms")
        self.assertLess(p50, 1.0, "median dispatch latency must be sub-millisecond")
        self.assertLess(p99, 10.0)
        internal = bus.latency_percentiles()
        self.assertLess(internal["p50Ms"], 1.0)

    def test_publish_cost_is_independent_of_callback_cost(self) -> None:
        bus = EventBus(workers=2, default_max_queue=100_000)
        self.addCleanup(bus.close, 10.0)
        n = 20_000
        bus.subscribe("cheap", lambda e: None)
        t0 = time.perf_counter()
        for i in range(n):
            bus.publish("cheap", i)
        cheap = time.perf_counter() - t0
        bus.flush(30)
        bus.subscribe("costly", lambda e: sum(range(2000)))   # ~tens of us of pure-Python work per event
        t0 = time.perf_counter()
        for i in range(n):
            bus.publish("costly", i)
        costly = time.perf_counter() - t0
        print(f"\nBENCH publisher cost: {cheap / n * 1e6:.2f} us/publish (no-op callback) vs "
              f"{costly / n * 1e6:.2f} us/publish (CPU-heavy callback)")
        self.assertLess(costly / n, 0.0005, "a publish stays well under 0.5 ms however heavy the callback")


if __name__ == "__main__":
    unittest.main()
