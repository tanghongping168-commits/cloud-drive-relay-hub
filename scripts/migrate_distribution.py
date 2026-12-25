"""Explicit distribution migration with mandatory SQLite online backup."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.db.distribution import migrate
from src.services.domain_service import normalize_hostname


def backup_database(source, target):
    source, target = Path(source).resolve(), Path(target).resolve()
    if not source.is_file() or source == target:
        raise ValueError("Backup requires an existing source and a distinct destination")
    # Exclusive creation prevents accidentally overwriting an existing backup.
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
        with closing(sqlite3.connect(str(target))) as destination:
            original.backup(destination)
            if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Backup integrity check failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--main-host", required=True)
    parser.add_argument("--backup", required=True, help="New backup file; must not exist")
    args = parser.parse_args()
    main_host = normalize_hostname(args.main_host, allow_local=True)
    backup_database(args.database, args.backup)
    migrate(args.database, main_host)
    from src.db.distribution import SCHEMA_VERSION
    print(json.dumps({"status": "migrated", "version": SCHEMA_VERSION, "backup": str(Path(args.backup).resolve())}))


if __name__ == "__main__":
    main()
