"""Linux release launcher with explicit file secrets and read-only startup gates."""
import argparse
import json
import os
from pathlib import Path
import runpy
import signal
import sys

ROOT = Path(__file__).resolve().parent


def run_role(role, config):
    if role == "preflight":
        from src.services.distribution_preflight_service import inspect_release
        report = inspect_release(config["database"], config["main_host"], dict(os.environ), require_main_encryption=True)
        print(json.dumps(report, ensure_ascii=True), flush=True)
        return 0 if report["static_ok"] else 2
    if role == "web":
        from app import app
        from waitress import serve
        from src.services.distribution_release_service import release_http_app, web_options
        app.config["ADMIN_COOKIE_SECURE"] = True
        serve(release_http_app(app, config), **web_options(config))
        return 0
    scripts = {"delivery": "run_delivery_worker.py", "maintenance": "run_agent_maintenance.py",
               "notifications": "run_notification_worker.py", "domains": "run_domain_worker.py",
               "permission": "run_domain_worker.py", "cleanup": "run_agent_cleanup_worker.py",
               "reports": "run_report_export_worker.py", "scheduler": "run_scheduler.py"}
    # Only the explicit release entrypoint enables persistent loop receipts.
    # Existing standalone entrypoints remain opt-in and do not create files.
    script = ROOT / scripts[role]
    sys.argv = [str(script)]
    if role in {"notifications", "domains", "permission", "cleanup", "reports"}:
        sys.argv += ["--database", config["database"]]
    if role == "permission":
        sys.argv += ["--permission-port", str(config["permission_port"])]
    previous_health = os.environ.get("DISTRIBUTION_WORKER_HEALTH_DIR")
    os.environ["DISTRIBUTION_WORKER_HEALTH_DIR"] = str(Path(config["database"]).parent / "worker-health")
    try:
        runpy.run_path(str(script), run_name="__main__")
    finally:
        if previous_health is None:
            os.environ.pop("DISTRIBUTION_WORKER_HEALTH_DIR", None)
        else:
            os.environ["DISTRIBUTION_WORKER_HEALTH_DIR"] = previous_health
    return 0


def main(argv=None):
    from src.services.distribution_release_service import ROLES, read_runtime_file, validate_release
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=ROLES)
    parser.add_argument("--runtime-file", default="/run/secrets/pan_relay_runtime")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        values = read_runtime_file(args.runtime_file)
        settings = {**os.environ, **values}
        os.environ.update(values)
        config = validate_release(args.role, settings)
        if args.check_only:
            print(json.dumps({"configuration_ok": True, "release_approved": False, "role": args.role}), flush=True)
            return 0
        if sys.platform != "linux" or os.getuid() == 0:
            raise RuntimeError("Release runtime must be non-root Linux")
        if args.role != "preflight":
            from src.db.distribution import read_connection
            from src.services.credential_vault import CredentialVault
            from src.services.distribution_preflight_service import main_credentials_ready
            with read_connection(config["database"]) as conn:
                if not main_credentials_ready(conn, CredentialVault.configured()):
                    raise RuntimeError("MAIN credential migration required")
            os.environ["PAN_RELAY_RELEASE_CREDENTIALS"] = "1"
        def stop_http(*_):
            raise KeyboardInterrupt()
        previous = signal.signal(signal.SIGTERM, stop_http)
        try:
            return run_role(args.role, config)
        finally:
            signal.signal(signal.SIGTERM, previous)
    except Exception:
        print(json.dumps({"configuration_ok": False, "release_approved": False, "code": "RELEASE_START_REFUSED"}), flush=True)
        return 78


if __name__ == "__main__":
    raise SystemExit(main())
