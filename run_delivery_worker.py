"""Explicit delivery worker. Does not import app or initialize/migrate databases."""
import logging
import os
import signal
import threading
import time
from src.utils.worker_health import WorkerHealth


def main():
    from dotenv import load_dotenv
    load_dotenv()
    if os.getenv("DISTRIBUTION_ENABLED", "false").lower() != "true":
        raise SystemExit("DISTRIBUTION_ENABLED is not enabled")
    from src.db.distribution import require_initialized
    from src.services.transfer_worker_service import run_one
    from src.services.shop_metadata_service import INTERVAL_SECONDS, prune_expired
    from src.services.remote_transfer_recovery_service import configured, run_one as recover_one, INTERVAL_SECONDS as RECOVERY_INTERVAL
    recover_enabled = configured()
    require_initialized()
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    next_metadata_sweep = time.monotonic() + INTERVAL_SECONDS
    next_recovery = time.monotonic() + RECOVERY_INTERVAL if recover_enabled else None
    with WorkerHealth("delivery") as health:
        while not stopped.is_set():
            health.pulse("busy")
            failed = False
            try:
                worked = run_one()
            except Exception:
                # Database/transport errors never include credentials in worker logs.
                logging.getLogger(__name__).error("Delivery worker operation failed; persisted state retained")
                worked = False
                failed = True
            if not stopped.is_set() and time.monotonic() >= next_metadata_sweep:
                try:
                    counts = prune_expired()
                    if counts["tickets_deleted"] or counts["visitors_deleted"]:
                        logging.getLogger(__name__).info("Shop metadata reclaimed: tickets=%d visitors=%d",
                            counts["tickets_deleted"], counts["visitors_deleted"])
                except Exception:
                    logging.getLogger(__name__).error("Shop metadata batch failed; transaction rolled back")
                    failed = True
                next_metadata_sweep = time.monotonic() + INTERVAL_SECONDS
            if recover_enabled and not stopped.is_set() and time.monotonic() >= next_recovery:
                try:
                    recover_one()
                except Exception:
                    logging.getLogger(__name__).error("Remote query failed; persisted evidence retained")
                    failed = True
                next_recovery = time.monotonic() + RECOVERY_INTERVAL
            health.pulse("degraded" if failed else "idle")
            stopped.wait(1 if worked else 3)


if __name__ == "__main__":
    main()
