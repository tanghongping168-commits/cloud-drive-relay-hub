"""Bound costly agent password work per process, without queued requests."""
from contextlib import contextmanager
import os
import threading

from flask import current_app, has_app_context

from src.db.distribution import DistributionError

CONFIG_KEY = "DISTRIBUTION_PASSWORD_HASH_WORKERS"
DEFAULT_WORKERS = 2
_lock = threading.Lock()
_active = 0


def configured_workers(settings=None):
    if settings is not None:
        raw = settings.get(CONFIG_KEY, DEFAULT_WORKERS)
    elif has_app_context() and CONFIG_KEY in current_app.config:
        raw = current_app.config[CONFIG_KEY]
    else:
        raw = os.getenv(CONFIG_KEY, DEFAULT_WORKERS)
    if type(raw) is int and 1 <= raw <= 8:
        return raw
    if type(raw) is str and len(raw) == 1 and raw in "12345678":
        return int(raw)
    raise DistributionError("INSECURE_CONFIGURATION", "密码服务容量配置无效", 503)


@contextmanager
def password_work():
    global _active
    limit = configured_workers()
    # All three identity operations share this counter; never hold this lock
    # (or a SQLite writer lock) while running the original password algorithm.
    with _lock:
        if _active >= limit:
            error = DistributionError("AUTH_BUSY", "账号服务繁忙，请稍后重试", 503)
            error.retry_after = 2
            raise error
        _active += 1
    try:
        yield
    finally:
        with _lock:
            _active -= 1
