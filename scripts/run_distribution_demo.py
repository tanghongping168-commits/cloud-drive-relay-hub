"""Run the implemented agent module with a disposable DB, never the live DB."""
import argparse
import atexit
import base64
from contextlib import closing
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=5006)
    parser.add_argument("--domain-ui-demo", action="store_true", help="Enable domain UI only; no DNS/TLS worker or external network")
    parser.add_argument("--notifications", action="store_true", help="Consume in-app events in the disposable DB only")
    parser.add_argument("--history-demo", action="store_true", help="Seed 35 original-link receipts in the disposable DB, no cloud I/O")
    args = parser.parse_args()
    from flask import Flask, redirect
    from waitress import serve
    from src.db.distribution import migrate
    from src.routes.agent_routes import init_distribution

    directory = tempfile.TemporaryDirectory(prefix="pan-agent-demo-")
    atexit.register(directory.cleanup)
    database = str(Path(directory.name) / "demo.db")
    with closing(sqlite3.connect(database)) as conn:
        conn.executescript((ROOT / "schema_sqlite.sql").read_text(encoding="utf-8"))
    migrate(database, "127.0.0.1")
    app = Flask(__name__, root_path=str(ROOT))
    app.config.update(DISTRIBUTION_ENABLED=True, DISTRIBUTION_DB_PATH=database,
                      DISTRIBUTION_SECRET=secrets.token_hex(32),
                      DISTRIBUTION_MANAGED_DOMAIN="shops.example.com" if args.domain_ui_demo else "shops.localhost",
                      DISTRIBUTION_INGRESS_IPS="8.8.8.8" if args.domain_ui_demo else "",
                      DISTRIBUTION_CREDENTIAL_KEYS={"demo": base64.b64encode(secrets.token_bytes(32)).decode()},
                      DISTRIBUTION_CREDENTIAL_ACTIVE_KEY="demo",
                      DISTRIBUTION_COOKIE_SECURE=False)
    init_distribution(app)
    app.context_processor(lambda: {"site_name": "Pan-Relay 开发验收"})
    app.add_url_rule("/", "home", lambda: redirect("/agent"))
    if args.history_demo:
        from src.services.tenant_service import register_agent
        from src.services.shop_ticket_service import create_visitor,issue_tickets
        from src.services.delivery_service import request_delivery
        owner=register_agent("history.review","History-Isolated-Review-2026",secrets.token_hex(16),app.config["DISTRIBUTION_MANAGED_DOMAIN"],app.config["DISTRIBUTION_SECRET"],path=database)["tenant_id"]
        visitor=create_visitor(owner,database)
        ticket=issue_tickets(owner,visitor,[{"source_url":"https://pan.quark.cn/s/demo-source-only","title":"隔离验收记录","cloud_name":"夸克网盘"}],database)[0]["result_id"]
        for _ in range(35):
            request_delivery(owner,visitor,ticket,secrets.token_hex(16),database)
        print("HISTORY DEMO ONLY: history.review / History-Isolated-Review-2026; fake source link, never opened.",flush=True)
    print(f"Agent module preview: http://127.0.0.1:{args.port}/agent", flush=True)
    print("Disposable database; not a production shop or payment environment.", flush=True)
    if args.domain_ui_demo:
        print("Domain UI DEMO: example host/IP only, no DNS/TLS worker. Never copy these into DNS.", flush=True)
    if args.notifications:
        from src.services.notification_service import publish_batch
        stop = threading.Event()
        atexit.register(stop.set)
        def notifications():
            while not stop.wait(0.5):
                publish_batch(database)
        threading.Thread(target=notifications, daemon=True).start()
    serve(app, host="127.0.0.1", port=args.port, threads=4)


if __name__ == "__main__":
    main()
