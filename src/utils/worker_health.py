"""Opt-in process-local loop receipts. No database, app, dotenv or network import."""
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import stat
import time
import uuid


# A busy loop has a separate, conservative deadline. These are observation
# limits, not cancellation timers or proof that a provider operation succeeded.
ROLES = {"delivery": (30, 900), "maintenance": (60, 600),
         "notifications": (30, 120), "domains": (30, 300),
         "cleanup": (60, 900), "reports": (30, 900), "scheduler": (30, 30)}
STATES = {"starting", "busy", "idle", "degraded", "stopped", "failed"}
KEYS = {"version", "role", "instance", "pid", "state", "started_at", "updated_at", "last_ok_at", "failures"}


def _folder(value, *, create=False):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or path.is_symlink():
        raise ValueError("WORKER_HEALTH_DIRECTORY_INVALID")
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    if not path.is_dir() or path.is_symlink():
        raise ValueError("WORKER_HEALTH_DIRECTORY_UNAVAILABLE")
    if os.name == "posix" and stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError("WORKER_HEALTH_DIRECTORY_NOT_PRIVATE")
    return path


def _open_regular(path, flags, mode=0o600):
    if path.is_symlink():
        raise ValueError("WORKER_HEALTH_LINK_FORBIDDEN")
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), mode)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("WORKER_HEALTH_FILE_INVALID")
    return fd


@contextmanager
def _exclusive(path):
    """One monitored process per release role; the OS releases this on kill."""
    with os.fdopen(_open_regular(path, os.O_CREAT | os.O_RDWR), "r+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("WORKER_HEALTH_ROLE_ALREADY_RUNNING") from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class WorkerHealth:
    def __init__(self, role, *, directory=None, clock=None):
        if role not in ROLES:
            raise ValueError("WORKER_HEALTH_ROLE_INVALID")
        self.role = role
        self.directory = directory if directory is not None else os.getenv("DISTRIBUTION_WORKER_HEALTH_DIR", "")
        self.clock = clock or time.time
        self.record = None
        self.lock = None
        self.warned = False

    def __enter__(self):
        if not self.directory:
            return self
        self.folder = _folder(self.directory, create=True)
        self.lock = _exclusive(self.folder / (self.role + ".lock"))
        self.lock.__enter__()
        now = int(self.clock())
        self.record = dict(version=1, role=self.role, instance=uuid.uuid4().hex,
                           pid=os.getpid(), state="starting", started_at=now,
                           updated_at=now, last_ok_at=0, failures=0)
        self.pulse("starting", required=True)
        return self

    def pulse(self, state, *, required=False):
        if state not in STATES:
            raise ValueError("WORKER_HEALTH_STATE_INVALID")
        if self.record is None:
            return
        now = int(self.clock())
        self.record.update(state=state, updated_at=now)
        if state == "idle":
            self.record["last_ok_at"] = now
        elif state in {"degraded", "failed"}:
            self.record["failures"] += 1
        temporary = self.folder / (self.role + "." + uuid.uuid4().hex + ".tmp")
        try:
            target = self.folder / (self.role + ".json")
            if target.is_symlink():
                raise ValueError("WORKER_HEALTH_LINK_FORBIDDEN")
            with os.fdopen(_open_regular(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY), "w", encoding="utf-8") as handle:
                json.dump(self.record, handle, separators=(",", ":"))
                handle.flush()
            os.replace(temporary, target)
            self.warned = False
        except (OSError, ValueError):
            # A monitoring disk failure must not interrupt an in-flight cloud
            # operation or erase its persisted uncertainty/settlement state.
            if required:
                self.lock.__exit__(None, None, None)
                self.lock = None
                raise RuntimeError("WORKER_HEALTH_START_FAILED") from None
            if not self.warned:
                logging.getLogger(__name__).error("Worker health receipt unavailable; inspect the role and storage")
                self.warned = True
        finally:
            # Only this exact, newly allocated temporary receipt is removable.
            try:
                if temporary.is_file() and not temporary.is_symlink():
                    temporary.unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).error("Worker health temporary receipt cleanup unavailable")

    def __exit__(self, kind, value, trace):
        if self.lock is not None:
            try:
                normal = kind is None or issubclass(kind, KeyboardInterrupt) or (
                    issubclass(kind, SystemExit) and value.code in {None, 0})
                self.pulse("stopped" if normal else "failed")
            finally:
                self.lock.__exit__(kind, value, trace)
                self.lock = None


def inspect_worker(role, directory, *, now=None):
    """Read a small, fixed-name receipt. Never create a directory or a DB."""
    if role not in ROLES:
        raise ValueError("WORKER_HEALTH_ROLE_INVALID")
    result = {"role": role, "healthy": False, "status": "not_configured"}
    if not directory:
        return result
    try:
        folder = _folder(directory)
        with os.fdopen(_open_regular(folder / (role + ".json"), os.O_RDONLY), "rb") as handle:
            raw = handle.read(2049)
        if len(raw) > 2048:
            raise ValueError("WORKER_HEALTH_FILE_TOO_LARGE")
        record = json.loads(raw)
        if (not isinstance(record, dict) or set(record) != KEYS or record["version"] != 1
                or record["role"] != role or record["state"] not in STATES
                or not isinstance(record["instance"], str) or len(record["instance"]) != 32
                or any(c not in "0123456789abcdef" for c in record["instance"])
                or any(type(record[k]) is not int or record[k] < 0 for k in
                       ("started_at", "updated_at", "last_ok_at", "failures", "pid"))):
            raise ValueError("WORKER_HEALTH_FILE_INVALID")
        current = int(time.time() if now is None else now)
        age = current - record["updated_at"]
        if age < 0 or not record["started_at"] <= record["updated_at"] or record["last_ok_at"] > record["updated_at"]:
            raise ValueError("WORKER_HEALTH_CLOCK_INVALID")
        ttl = ROLES[role][1 if record["state"] == "busy" else 0]
        status = "stale" if age > ttl else record["state"]
        result.update(status=status, healthy=status in {"idle", "busy"}, age_seconds=age,
                      last_ok_at=record["last_ok_at"], failures=record["failures"])
    except FileNotFoundError:
        result["status"] = "missing"
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        result["status"] = "unavailable"
    return result
