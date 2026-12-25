"""Bound synchronous/SSE shop searches without queuing Web work or DB locks."""
from contextlib import contextmanager
import os
import threading

from flask import current_app, has_app_context

from src.db.distribution import DistributionError

CONFIG_KEY = "DISTRIBUTION_SHOP_SEARCH_WORKERS"
DEFAULT_WORKERS = 2
_lock = threading.Lock()
_active = 0


def _setting(name, default, settings):
    if settings is not None:
        return settings.get(name, default)
    if has_app_context() and name in current_app.config:
        return current_app.config[name]
    return os.getenv(name, default)


def _integer(value, low, high):
    if type(value) is int and low <= value <= high:
        return value
    if type(value) is str and value.isascii() and value.isdigit() and len(value) <= 2 and low <= int(value) <= high:
        return int(value)
    raise DistributionError("INSECURE_CONFIGURATION", "店铺搜索容量配置无效", 503)


def configured_workers(settings=None):
    workers = _integer(_setting(CONFIG_KEY, DEFAULT_WORKERS, settings), 1, 8)
    threads = _integer(_setting("WEB_THREADS", 8, settings), 1, 64)
    if workers > threads - 2:
        raise DistributionError("INSECURE_CONFIGURATION", "店铺搜索须预留至少两个 Web 线程", 503)
    return workers


class _Lease:
    def __init__(self):
        self.closed = False

    def close(self):
        global _active
        with _lock:
            if not self.closed:
                self.closed = True
                _active -= 1


def acquire():
    global _active
    limit = configured_workers()
    lease = _Lease()
    with _lock:
        if _active >= limit:
            error = DistributionError("SEARCH_BUSY", "搜索服务繁忙，请稍后重试", 503)
            error.retry_after = 2
            raise error
        _active += 1
    return lease


@contextmanager
def search_work():
    lease = acquire()
    try:
        yield
    finally:
        lease.close()
