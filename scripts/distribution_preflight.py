"""Inspect configuration and DB without importing the app or mutating data."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from src.db.distribution import DistributionError
from src.services.distribution_preflight_service import inspect_release


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",required=True)
    parser.add_argument("--main-host",required=True)
    args=parser.parse_args(argv)
    try:
        report=inspect_release(args.database,args.main_host,dict(os.environ),require_main_encryption=True)
    except (DistributionError,sqlite3.Error,OSError,ValueError,TypeError):
        print(json.dumps({"static_ok":False,"release_approved":False,"error":"CHECK_UNAVAILABLE"}))
        return 1
    print(json.dumps(report,ensure_ascii=True))
    return 0 if report["static_ok"] else 2


if __name__=="__main__":
    raise SystemExit(main())
