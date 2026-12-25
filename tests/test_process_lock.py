"""First-use and contention checks for the shared MAIN operation lock."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from src.utils.process_lock import resource_lock


class ProcessLockTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pan-lock-tests-")
        self.addCleanup(self.directory.cleanup)
        self.patch = patch("src.db.connection.SQLITE_DB_PATH", str(Path(self.directory.name) / "isolated.db"))
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_first_openers_serialize_and_initialize_once(self):
        for attempt in range(6):
            gate = threading.Barrier(8)
            guard = threading.Lock()
            active = 0
            peak = 0
            def worker(_):
                nonlocal active, peak
                gate.wait(timeout=10)
                with resource_lock("first-" + str(attempt), timeout=10):
                    with guard:
                        active += 1
                        peak = max(peak, active)
                    time.sleep(.002)
                    with guard:
                        active -= 1
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(worker, range(8)))
            self.assertEqual(1, peak)
        files = list((Path(self.directory.name) / "operation-locks").glob("*.lock"))
        self.assertEqual(6, len(files))
        self.assertTrue(all(path.read_bytes() == b"0" for path in files))

    def test_timeout_then_release_after_business_exception(self):
        with self.assertRaises(RuntimeError):
            with resource_lock("same"):
                with self.assertRaises(TimeoutError):
                    with resource_lock("same", timeout=.01):
                        self.fail("Nested lock must not acquire")
                raise RuntimeError("isolated failure")
        with resource_lock("same", timeout=.1):
            pass

    def test_different_keys_do_not_wait_for_each_other(self):
        with resource_lock("one"):
            with resource_lock("two", timeout=.01):
                pass
