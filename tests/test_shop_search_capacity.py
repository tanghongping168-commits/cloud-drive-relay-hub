"""Shared Web search admission and WSGI close paths, with disposable state."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
import threading
import unittest
from unittest.mock import patch

from werkzeug.test import EnvironBuilder

import test_distribution_deliveries as fixtures
import test_distribution_shop_api as shop_fixtures
from src.db.distribution import DistributionError, read_connection, transaction
from src.services import shop_search_capacity as capacity, shop_search_service as search


class CapacityConfigurationTests(unittest.TestCase):
    def test_explicit_defaults_ranges_and_thread_reserve(self):
        self.assertEqual(2, capacity.configured_workers({}))
        for workers, threads in ((1, 3), (2, 4), (8, 10), (8, 64)):
            self.assertEqual(workers, capacity.configured_workers({capacity.CONFIG_KEY: workers, "WEB_THREADS": threads}))
            self.assertEqual(workers, capacity.configured_workers({capacity.CONFIG_KEY: str(workers), "WEB_THREADS": str(threads)}))
        for value in (True, False, None, 0, 9, 1.0, "0", "9", "", " ", "+1", "1.5", "１", "NaN", "private-invalid-value"):
            with self.subTest(value=value), self.assertRaises(DistributionError) as caught:
                capacity.configured_workers({capacity.CONFIG_KEY: value})
            self.assertEqual("INSECURE_CONFIGURATION", caught.exception.code)
            self.assertNotIn("private-invalid-value", str(caught.exception))
        for settings in ({"WEB_THREADS": 1}, {"WEB_THREADS": 2}, {"WEB_THREADS": 3},
                         {capacity.CONFIG_KEY: 8, "WEB_THREADS": 9}, {"WEB_THREADS": 65}, {"WEB_THREADS": True}):
            with self.subTest(settings=settings), self.assertRaises(DistributionError):
                capacity.configured_workers(settings)

    def test_app_config_overrides_environment_without_changing_other_app_limits(self):
        from flask import Flask
        app = Flask(__name__)
        with patch.dict(os.environ, {capacity.CONFIG_KEY: "2", "WEB_THREADS": "8"}):
            self.assertEqual(2, capacity.configured_workers())
            with app.app_context(), patch.dict(app.config, {capacity.CONFIG_KEY: 1, "WEB_THREADS": 4}):
                self.assertEqual(1, capacity.configured_workers())
            self.assertEqual(2, capacity.configured_workers())

    def test_real_thread_race_admits_only_two_without_waiting(self):
        barrier = threading.Barrier(17)
        condition = threading.Condition()
        release = threading.Event()
        attempts = []
        def enter():
            barrier.wait(timeout=5)
            lease = None
            try:
                try:
                    lease = capacity.acquire()
                    result = "accepted"
                except DistributionError as exc:
                    result = exc.code
                    self.assertEqual(503, exc.status)
                    self.assertEqual(2, exc.retry_after)
                with condition:
                    attempts.append(result)
                    condition.notify_all()
                if lease:
                    self.assertTrue(release.wait(5))
                return result
            finally:
                if lease:
                    lease.close()
        with patch.dict(os.environ, {capacity.CONFIG_KEY: "2", "WEB_THREADS": "8"}), ThreadPoolExecutor(max_workers=16) as pool:
            work = [pool.submit(enter) for _ in range(16)]
            try:
                barrier.wait(timeout=5)
                with condition:
                    self.assertTrue(condition.wait_for(lambda: len(attempts) == 16, timeout=4))
                self.assertEqual(2, attempts.count("accepted"))
                self.assertEqual(14, attempts.count("SEARCH_BUSY"))
            finally:
                release.set()
            self.assertEqual(2, [future.result(timeout=5) for future in work].count("accepted"))
            with capacity.search_work():
                pass

    def test_lower_limit_keeps_existing_work_and_repeated_concurrent_close_is_safe(self):
        with patch.dict(os.environ, {capacity.CONFIG_KEY: "2", "WEB_THREADS": "8"}), ExitStack() as cleanup:
            first, second = capacity.acquire(), capacity.acquire()
            cleanup.callback(first.close); cleanup.callback(second.close)
            with patch.dict(os.environ, {capacity.CONFIG_KEY: "1"}):
                with self.assertRaises(DistributionError): capacity.acquire()
                first.close()
                with self.assertRaises(DistributionError): capacity.acquire()
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda _: first.close(), range(32)))
            third = capacity.acquire(); cleanup.callback(third.close)
            with self.assertRaises(DistributionError): capacity.acquire()
            second.close(); third.close()


class CapacityServiceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DistributionDeliveryTests("test_tokens_are_random_opaque_and_scoped")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.path, self.owner, self.visitor = self.fixture.path, self.fixture.owner, self.fixture.visitor
        guards = ExitStack(); self.addCleanup(guards.close)
        guards.enter_context(patch.dict(os.environ, {capacity.CONFIG_KEY: "1", "WEB_THREADS": "8"}))
        self.advanced = []
        def batches(*args, **kwargs):
            self.advanced.append(True)
            yield from ()
        self.discovery = guards.enter_context(patch.object(search, "discover_batches", side_effect=batches))

    def stream(self):
        result = search.stream_shop(self.owner, self.visitor, "test", self.path, now=1000)
        self.addCleanup(result.close)
        return result

    def usage(self):
        with read_connection(self.path) as conn:
            return conn.execute("SELECT COALESCE(sum(hits),0) FROM distribution_limits WHERE scope='public-search-day'").fetchone()[0]

    def test_never_started_stream_close_releases_eager_lease_without_extra_budget(self):
        first = self.stream()
        with self.assertRaises(DistributionError) as caught: self.stream()
        self.assertEqual("SEARCH_BUSY", caught.exception.code)
        self.assertEqual(1, self.usage())
        first.close(); first.close()
        second = self.stream()
        first.close()
        with self.assertRaises(DistributionError): self.stream()
        second.close()
        self.assertEqual(2, self.usage())
        self.assertEqual([], self.advanced)
        self.assertEqual((10, 0), self.fixture.balance())

    def test_stream_eof_releases_without_waiting_for_explicit_response_close(self):
        self.assertEqual([], list(self.stream()))
        self.assertEqual([], list(self.stream()))
        self.assertEqual(2, self.usage())

    def test_admission_rejection_and_discovery_creation_error_release_the_slot(self):
        with patch.dict(os.environ, DISTRIBUTION_PUBLIC_SEARCHES_PER_UTC_DAY="0"):
            with self.assertRaises(DistributionError): self.stream()
        self.assertEqual(0, self.usage())
        with patch.object(search, "discover_batches", side_effect=RuntimeError("private-upstream")):
            with self.assertRaises(RuntimeError): self.stream()
        self.assertEqual([], list(self.stream()))

    def test_stream_next_and_upstream_close_exceptions_still_release(self):
        for on_close in (False, True):
            with self.subTest(on_close=on_close):
                def failing():
                    try:
                        if not on_close: raise RuntimeError("failed next")
                        yield None
                    finally:
                        if on_close: raise RuntimeError("failed close")
                with patch.object(search, "discover_batches", side_effect=lambda *a, **kw: failing()):
                    current = self.stream()
                    if on_close:
                        self.assertIsNone(next(current))
                        self.assertRaises(RuntimeError, current.close)
                    else:
                        self.assertRaises(RuntimeError, next, current)
                self.assertEqual([], list(self.stream()))

    def test_sync_and_stream_share_slot_and_never_hold_db_lock_during_discovery(self):
        entered, finish = threading.Event(), threading.Event()
        def blocked(*args):
            entered.set()
            if not finish.wait(5): raise AssertionError("test did not release discovery")
            return []
        with patch.object(search, "discover", side_effect=blocked), ThreadPoolExecutor(max_workers=2) as pool:
            work = pool.submit(search.search_shop, self.owner, self.visitor, "test", self.path, now=1000)
            try:
                self.assertTrue(entered.wait(3))
                with self.assertRaises(DistributionError) as caught: self.stream()
                self.assertEqual("SEARCH_BUSY", caught.exception.code)
                def write():
                    with transaction(self.path) as conn:
                        conn.execute("UPDATE tenants SET contact='test@example.test' WHERE id=?", (self.owner,))
                pool.submit(write).result(timeout=3)
                self.assertEqual(1, self.usage())
            finally:
                finish.set()
            self.assertEqual([], work.result(timeout=3))
        stream = self.stream()
        with patch.object(search, "discover") as upstream:
            with self.assertRaises(DistributionError):
                search.search_shop(self.owner, self.visitor, "test", self.path, now=1000)
            upstream.assert_not_called()
        stream.close()
        self.assertEqual((10, 0), self.fixture.balance())

    def test_sync_error_and_invalid_keyword_do_not_leak_capacity(self):
        with patch.object(search, "discover", side_effect=RuntimeError("upstream unavailable")):
            self.assertRaises(RuntimeError, search.search_shop, self.owner, self.visitor, "test", self.path, now=1000)
        self.assertRaises(DistributionError, search.stream_shop, self.owner, self.visitor, "x", self.path, now=1000)
        self.assertEqual([], list(self.stream()))


class CapacityHttpTests(unittest.TestCase):
    def setUp(self):
        self.fixture = shop_fixtures.DistributionShopApiTests("test_session_host_only_http_only_and_stable")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fixture.session()
        guards = ExitStack(); self.addCleanup(guards.close)
        guards.enter_context(patch.dict(os.environ, {capacity.CONFIG_KEY: "1", "WEB_THREADS": "8"}))
        guards.enter_context(patch.dict(self.fixture.app.config, {capacity.CONFIG_KEY: 1, "WEB_THREADS": 8}))
        self.advanced = []
        def batches(*args, **kwargs):
            self.advanced.append(True)
            yield from ()
        self.discovery = guards.enter_context(patch.object(search, "discover_batches", side_effect=batches))

    def test_busy_returns_json_503_and_retry_after_before_sse_or_budget(self):
        lease = capacity.acquire(); self.addCleanup(lease.close)
        for route in ("/shop-api/v1/search/stream?q=test", "/shop-api/v1/search?q=test"):
            result = self.fixture.request("GET", route)
            self.assertEqual(503, result.status_code)
            self.assertEqual("application/json", result.mimetype)
            self.assertEqual("SEARCH_BUSY", result.json["code"])
            self.assertEqual("2", result.headers["Retry-After"])
            result.close()
        self.assertEqual([], self.advanced)
        with read_connection(self.fixture.path) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM distribution_limits WHERE scope='public-search-day'").fetchone())
        lease.close()
        result = self.fixture.request("GET", "/shop-api/v1/search/stream?q=test")
        self.assertEqual(200, result.status_code)
        result.get_data(); result.close()

    def test_head_response_and_unconsumed_wsgi_iterable_close_release_reservation(self):
        result = self.fixture.request("HEAD", "/shop-api/v1/search/stream?q=test")
        self.assertEqual(200, result.status_code)
        self.assertEqual(b"", result.get_data())
        result.close()
        with capacity.search_work(): pass
        builder = EnvironBuilder(path="/shop-api/v1/search/stream?q=test", base_url=self.fixture.host,
                                 headers={"Cookie": "shop_visitor=" + self.fixture.visitor})
        self.addCleanup(builder.close)
        statuses = []
        output = self.fixture.app.wsgi_app(builder.get_environ(), lambda status, headers, exc_info=None: statuses.append(status))
        try:
            self.assertTrue(statuses[0].startswith("200"))
            with self.assertRaises(DistributionError): capacity.acquire()
        finally:
            output.close()
        with capacity.search_work(): pass
        self.assertEqual([], self.advanced)


if __name__ == "__main__":
    unittest.main()
