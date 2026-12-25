"""Read-only monitoring JSON. Uses injected environment; never loads .env."""
import argparse
import json
import os
from pathlib import Path
import sys

# Disable indirect legacy configuration loading before any project import.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    args = parser.parse_args(argv)
    from src.services.distribution_monitor_service import inspect_operations
    result = inspect_operations(args.database, dict(os.environ))
    print(json.dumps(result, ensure_ascii=True))
    return {"ok": 0, "warning": 1, "critical": 2, "unavailable": 3}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
