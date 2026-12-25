"""Single-leader background scheduler entrypoint."""
import signal
import threading
from src.utils.worker_health import WorkerHealth


if __name__ == "__main__":
    from src.configs.logging_setup import setup_logging
    from src.db.connection import init_sqlite_db
    from src.services.scheduler_service import start_scheduler, stop_scheduler
    setup_logging()
    init_sqlite_db()
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    try:
        scheduler = start_scheduler()
        if scheduler is None:
            raise SystemExit("定时任务已有运行进程")
        with WorkerHealth("scheduler") as health:
            while not stopped.is_set():
                health.pulse("idle" if scheduler.running else "degraded")
                stopped.wait(10)
    finally:
        stop_scheduler()
