"""Bounded process-wide pools, shared by all incoming searches."""
from concurrent.futures import ThreadPoolExecutor
import os
import threading


class SearchExecutor:
    def __init__(self, workers, queue_size=None):
        self._slots = threading.BoundedSemaphore(queue_size or workers * 4)
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="search-source")

    def submit(self, function, *args, **kwargs):
        if not self._slots.acquire(blocking=False):
            return None
        try:
            future = self._pool.submit(function, *args, **kwargs)
        except Exception:
            self._slots.release()
            raise
        future.add_done_callback(lambda _: self._slots.release())
        return future

    def shutdown(self):
        self._pool.shutdown(wait=True, cancel_futures=True)


def _workers(name, default):
    try:
        return min(64, max(1, int(os.getenv(name, default))))
    except ValueError:
        return default


POOLS = {
    "api": SearchExecutor(_workers("API_SEARCH_GLOBAL_WORKERS", 8)),
    "tg": SearchExecutor(_workers("TG_SEARCH_GLOBAL_WORKERS", 4)),
    "plugin": SearchExecutor(_workers("PLUGIN_SEARCH_GLOBAL_WORKERS", 6)),
}
