"""Explicit private CSV worker; no app import, database creation or migration."""
import argparse
import logging
import os
import signal
import threading
import time
from src.utils.worker_health import WorkerHealth


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if os.getenv("DISTRIBUTION_ENABLED", "false").lower() != "true" or os.getenv("DISTRIBUTION_REPORT_EXPORT_ENABLED", "false").lower() != "true":
        raise SystemExit("Report export worker is not enabled")
    # Legacy database package imports configuration; this CLI accepts injected env only.
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    from src.db.distribution import require_initialized
    from src.utils.sqlite_runtime import require_wal_reset_fix
    from src.services.report_export_service import cleanup, run_one
    require_wal_reset_fix()
    require_initialized(args.database)
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    next_cleanup = 0
    with WorkerHealth("reports") as health:
        while not stopped.is_set():
            health.pulse("busy")
            try:
                worked = run_one(args.database, stopped=stopped.is_set)
                if not stopped.is_set() and time.monotonic() >= next_cleanup:
                    cleanup(args.database)
                    next_cleanup = time.monotonic() + 60
            except Exception:
                logging.getLogger(__name__).error("Report export operation failed; durable state retained")
                worked = False
                next_cleanup = time.monotonic() + 60
                health.pulse("degraded")
            else:
                health.pulse("idle")
            if args.once:
                break
            stopped.wait(1 if worked else 3)


if __name__ == "__main__":
    main()
