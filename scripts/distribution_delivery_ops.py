"""Explicit local operations. No app import, automatic migration or remote I/O."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.db.distribution import DistributionError, read_connection, require_initialized
from src.db.transfer_jobs import recover_jobs, resolve_uncertain
from src.services.delivery_audit_service import audit_deliveries


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("audit", help="Read-only ledger/delivery/outbox audit")
    listing = commands.add_parser("list", help="List uncertain jobs without URLs or credentials")
    listing.add_argument("--limit", type=int, default=50)
    recovery = commands.add_parser("recover", help="Recover leases and expire frozen deliveries")
    recovery.add_argument("--apply", action="store_true", required=True)
    resolve = commands.add_parser("resolve", help="Record a manually verified remote outcome")
    resolve.add_argument("--job", required=True)
    resolve.add_argument("--actor", required=True)
    resolve.add_argument("--apply", action="store_true", required=True)
    choice = resolve.add_mutually_exclusive_group(required=True)
    choice.add_argument("--confirmed-failure", action="store_true")
    choice.add_argument("--result-file", help="JSON: file_id, name, share_link, credential_generation")
    args = parser.parse_args(argv)
    try:
        require_initialized(args.database)
        if args.command == "audit":
            result = audit_deliveries(args.database)
            code = 0 if result["ok"] else 2
        elif args.command == "list":
            if not 1 <= args.limit <= 100:
                parser.error("--limit must be 1..100")
            with read_connection(args.database) as conn:
                result = {"items": [dict(row) for row in conn.execute("""SELECT id,owner_tenant_id,cloud_name,
                    account_id,credential_generation,stage,error_code,deadline,created_at,updated_at
                    FROM transfer_jobs WHERE status='reconciliation' ORDER BY created_at,id LIMIT ?""", (args.limit,))]}
            code = 0
        elif args.command == "recover":
            recover_jobs(args.database)
            result, code = {"status": "recovered"}, 0
        else:
            result = None
            if args.result_file:
                with open(args.result_file, "rb") as stream:
                    raw = stream.read(65537)
                if len(raw) > 65536:
                    parser.error("result file exceeds 64 KiB")
                result = json.loads(raw)
            resolve_uncertain(args.job, args.actor, confirmed_failure=args.confirmed_failure,
                              result=result, path=args.database)
            result, code = {"status": "reconciled", "job_id": args.job}, 0
        print(json.dumps(result, ensure_ascii=True))
        return code
    except (DistributionError, ValueError, OSError, sqlite3.Error):
        # Never echo an operator's input URL, extraction code or provider payload.
        print(json.dumps({"status": "failed", "message": "Operation refused; verify configuration and evidence"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
