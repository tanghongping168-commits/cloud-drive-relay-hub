"""Explicit opt-in seven-day cleanup. Provider approval is separate from payment."""
import argparse
import json
import os
import signal
import threading
from src.utils.worker_health import WorkerHealth


def main():
    from dotenv import load_dotenv
    load_dotenv()
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",required=True)
    parser.add_argument("--once",action="store_true")
    args=parser.parse_args()
    from src.db.distribution import require_initialized
    from src.services.agent_cleanup_service import ID_CLOUDS,run_one
    from src.services.orphan_cleanup_service import run_one as run_orphan
    approved={v.strip() for v in os.getenv("DISTRIBUTION_CLEANUP_APPROVED_CLOUDS","").split(",") if v.strip()}
    if (os.getenv("DISTRIBUTION_ENABLED","").lower()!="true" or os.getenv("DISTRIBUTION_CLEANUP_ENABLED","").lower()!="true"
            or not approved or not approved<=ID_CLOUDS):
        parser.error("Cleanup requires explicit switches and tested stable-ID providers")
    require_initialized(args.database)
    stopped=threading.Event()
    signal.signal(signal.SIGTERM,lambda *_:stopped.set())
    signal.signal(signal.SIGINT,lambda *_:stopped.set())
    with WorkerHealth("cleanup") as health:
        while not stopped.is_set():
            health.pulse("busy")
            try:
                worked=run_one(args.database,approved)
                if not worked and not stopped.is_set():
                    worked=run_orphan(args.database,approved)
            except Exception:
                health.pulse("degraded")
                print(json.dumps({"error":"CLEANUP_UNAVAILABLE","persisted_state_retained":True}),flush=True)
                if args.once:return 1
                stopped.wait(10)
                continue
            health.pulse("idle")
            if args.once:
                print(json.dumps({"worked":worked}),flush=True)
                return 0
            stopped.wait(2 if worked else 10)


if __name__=="__main__":raise SystemExit(main())
