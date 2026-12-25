"""Read-only cleanup planning, or explicitly record a trusted operator's finding."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from src.db.distribution import DistributionError,read_connection,require_initialized
from src.services.agent_cleanup_service import ID_CLOUDS,inspect_candidates,resolve


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",required=True)
    commands=parser.add_subparsers(dest="command",required=True)
    listing=commands.add_parser("plan")
    listing.add_argument("--after",type=int,default=0)
    listing.add_argument("--limit",type=int,default=50)
    commands.add_parser("uncertain")
    fixing=commands.add_parser("resolve")
    fixing.add_argument("--resource",type=int,required=True)
    fixing.add_argument("--actor",required=True)
    fixing.add_argument("--apply",required=True,action="store_true")
    outcome=fixing.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--confirmed-deleted",action="store_true")
    outcome.add_argument("--confirmed-not-deleted",action="store_true")
    args=parser.parse_args(argv)
    try:
        require_initialized(args.database)
        if args.command=='plan':
            report=inspect_candidates(args.database,ID_CLOUDS,args.limit,after=args.after)
        elif args.command=='uncertain':
            with read_connection(args.database) as conn:
                report={"items":[dict(r) for r in conn.execute("SELECT resource_id,tenant_id,stage,error_code,updated_at FROM resource_cleanup_jobs WHERE status='reconciliation' ORDER BY updated_at,resource_id LIMIT 100")]}
        else:
            report=resolve(args.resource,args.actor,args.confirmed_deleted,args.database)
        print(json.dumps(report,ensure_ascii=True));return 0
    except (DistributionError,sqlite3.Error,ValueError,OSError):
        print(json.dumps({"error":"CLEANUP_OPERATION_REFUSED"}));return 1


if __name__=="__main__":raise SystemExit(main())
