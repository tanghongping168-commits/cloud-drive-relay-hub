"""Explicit agent health worker; never imported into the web process."""
import logging
import os
import signal
import threading
from src.utils.worker_health import WorkerHealth


def main():
    from dotenv import load_dotenv
    load_dotenv()
    if (os.getenv("DISTRIBUTION_ENABLED", "false").lower() != "true"
            or os.getenv("DISTRIBUTION_ACCOUNT_MAINTENANCE_ENABLED", "false").lower() != "true"):
        raise SystemExit("Agent maintenance is not enabled")
    from src.db.distribution import require_initialized
    from src.services.agent_maintenance_service import run_one
    require_initialized()
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    with WorkerHealth("maintenance") as health:
        while not stopped.is_set():
            health.pulse("busy")
            try:
                worked = run_one()
            except Exception:
                logging.getLogger(__name__).error("Agent maintenance failed; persisted state retained")
                worked = None
                health.pulse("degraded")
            else:
                health.pulse("idle")
            stopped.wait(2 if worked else 10)


if __name__ == "__main__":
    main()
