"""Local file locks coordinate transfer/cleanup across threads and app workers."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import time


def object_lock_key(cloud_name, account_id, file_id):
    if isinstance(file_id, str) and file_id.startswith('['):
        try:
            file_id = json.loads(file_id)
        except ValueError:
            pass
    if isinstance(file_id, list):
        file_id = sorted(str(value) for value in file_id)
    return "cloud-object:" + json.dumps([cloud_name, account_id, file_id], ensure_ascii=False)


@contextmanager
def resource_lock(key: str, timeout: float = 120):
    from src.db.connection import SQLITE_DB_PATH

    folder = Path(SQLITE_DB_PATH).resolve().parent / "operation-locks"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (hashlib.sha256(key.encode("utf-8")).hexdigest() + ".lock")
    with path.open("a+b") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, OSError):
                if time.monotonic() >= deadline:
                    raise TimeoutError("资源操作仍在执行，请稍后重试")
                time.sleep(0.05)
        try:
            # Windows can lock beyond EOF. Initialize only after ownership,
            # otherwise a concurrent first opener may write into a locked byte.
            handle.seek(0, os.SEEK_END)
            if not handle.tell():
                handle.write(b"0")
                handle.flush()
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
