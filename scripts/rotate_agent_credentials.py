"""Local credential re-encryption. Dry-run by default, no cloud requests."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.migrate_distribution import backup_database
from src.db.distribution import DistributionError, require_initialized
from src.services.credential_rotation_service import purge_migrated_cookie_table, rotate_page


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--after", type=int, default=0)
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--actor", default="credential-audit")
    parser.add_argument("--backup", help="New backup filename, required for --apply; never overwritten")
    parser.add_argument("--include-main", action="store_true", help="Also seal or rotate MAIN credentials")
    parser.add_argument("--purge-legacy-cookies", action="store_true", help="Remove the duplicate legacy table contents after migration")
    args = parser.parse_args(argv)
    if args.apply and (not args.backup or args.actor == "credential-audit"):
        parser.error("--apply requires --backup and an explicit --actor")
    if args.purge_legacy_cookies and not (args.apply and args.include_main):
        parser.error("--purge-legacy-cookies requires --apply and --include-main")
    try:
        require_initialized(args.database)
        # Resolve keys before taking a backup; no keys are accepted on the CLI.
        from src.services.credential_vault import CredentialVault
        vault = CredentialVault.configured()
        if args.apply:
            backup_database(args.database, args.backup)
        report = rotate_page(args.database, actor=args.actor, after=args.after, batch_size=args.batch_size,
                             apply=args.apply, vault=vault, include_main=args.include_main)
        if args.purge_legacy_cookies and report["ok"] and report["next_after"] is None:
            purge_migrated_cookie_table(args.database)
        print(json.dumps(report, ensure_ascii=True))
        return 0 if report["ok"] else 2
    except (DistributionError, ValueError, OSError, sqlite3.Error):
        print(json.dumps({"ok": False, "message": "Rotation refused; verify keys, backup and database"}))
        return 1


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    raise SystemExit(main())
