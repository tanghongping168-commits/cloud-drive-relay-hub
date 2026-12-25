"""Explicit domain checker and loopback-only Caddy authorization service."""
import argparse
import json
import os
import signal
import threading
from src.utils.worker_health import WorkerHealth


def create_permission_app(path):
    from flask import Flask, request
    from src.services.domain_lifecycle_service import tls_permission
    app = Flask("domain-permission")

    @app.get("/internal/tls/permission")
    def permission():
        if request.remote_addr not in {"127.0.0.1", "::1"} or set(request.args) != {"domain"} or len(request.args.getlist("domain")) != 1:
            return "", 403
        try:
            allowed = tls_permission(request.args["domain"], path)
        except Exception:
            # No exception strings: fail closed without exposing schema/paths.
            allowed = False
        return "", 200 if allowed else 403

    @app.get("/healthz")
    def healthz():
        if request.remote_addr not in {"127.0.0.1", "::1"}:
            return {"status": "unavailable"}, 403
        try:
            from src.db.distribution import require_initialized
            require_initialized(path)
            return {"status": "ready"}
        except Exception:
            return {"status": "unavailable"}, 503
    return app


def main():
    from dotenv import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--permission-port", type=int, help="Run only the loopback TLS permission service")
    args = parser.parse_args()
    from src.db.distribution import require_initialized
    from src.services.domain_lifecycle_service import DomainPolicy, run_one
    if os.getenv("DISTRIBUTION_ENABLED", "").lower() != "true" or os.getenv("DISTRIBUTION_DOMAIN_WORKER_ENABLED", "").lower() != "true":
        parser.error("Distribution and domain worker must be explicitly enabled")
    require_initialized(args.database)
    policy = DomainPolicy.configured(os.environ)
    if args.permission_port:
        if not 1024 <= args.permission_port <= 65535:
            parser.error("Permission port must be 1024..65535")
        from waitress import serve
        serve(create_permission_app(args.database), host="127.0.0.1", port=args.permission_port, threads=2)
        return
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    with WorkerHealth("domains") as health:
        while not stopped.is_set():
            health.pulse("busy")
            result = run_one(policy, args.database)
            health.pulse("idle")
            if result:
                print(json.dumps(result), flush=True)
            if args.once:
                return
            stopped.wait(1 if result else 5)


if __name__ == "__main__":
    main()
