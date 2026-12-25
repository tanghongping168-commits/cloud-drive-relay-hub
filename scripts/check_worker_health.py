"""Read-only container probe. No app, dotenv, credentials or business DB import."""
import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.utils.worker_health import ROLES, inspect_worker


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", required=True, choices=ROLES)
    parser.add_argument("--directory")
    args = parser.parse_args(argv)
    directory = args.directory or os.getenv("DISTRIBUTION_WORKER_HEALTH_DIR")
    if not directory and os.getenv("DISTRIBUTION_DB_PATH"):
        directory = str(Path(os.environ["DISTRIBUTION_DB_PATH"]).parent / "worker-health")
    result = inspect_worker(args.role, directory)
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["healthy"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
