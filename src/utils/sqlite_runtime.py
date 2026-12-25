"""Fail closed for the official SQLite WAL-reset fix, not a general CVE scanner."""
import sqlite3


def wal_reset_fixed(version=None):
    version = sqlite3.sqlite_version_info if version is None else version
    if (not isinstance(version, tuple) or len(version) != 3
            or any(type(part) is not int or part < 0 for part in version)):
        return False
    return version >= (3, 51, 3) or version[:2] == (3, 50) and version[2] >= 7 or version[:2] == (3, 44) and version[2] >= 6


def require_wal_reset_fix():
    if not wal_reset_fixed():
        from src.db.distribution import DistributionError
        raise DistributionError("SQLITE_RUNTIME_UNSAFE", "SQLite 运行库未满足 WAL 修复门禁", 503)
