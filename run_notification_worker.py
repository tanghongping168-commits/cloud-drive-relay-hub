"""Publish durable in-app notifications; no email/SMS/webhook integration implied."""
import argparse
import json
import os
import signal
import threading
from src.utils.worker_health import WorkerHealth


def main():
    from dotenv import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",required=True)
    parser.add_argument("--once",action="store_true")
    args = parser.parse_args()
    from src.db.distribution import require_initialized
    from src.services.notification_service import publish_batch,sweep_alerts
    if os.getenv("DISTRIBUTION_ENABLED","").lower()!="true" or os.getenv("DISTRIBUTION_NOTIFICATION_WORKER_ENABLED","").lower()!="true":
        parser.error("Distribution and notification worker must be explicitly enabled")
    require_initialized(args.database)
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    with WorkerHealth("notifications") as health:
        while not stopped.is_set():
            health.pulse("busy")
            alerts = sweep_alerts(args.database)
            report = publish_batch(args.database)
            health.pulse("idle")
            if args.once or any(report.values()) or any(alerts.values()):
                print(json.dumps({"alerts":alerts,**report}),flush=True)
            if args.once:
                return
            stopped.wait(1 if report["published"]==100 else 5)


if __name__=="__main__":
    main()
