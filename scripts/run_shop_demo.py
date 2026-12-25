"""Three-theme QA server: disposable DB and simulated cloud transport only."""
import argparse
import atexit
import base64
from contextlib import closing, contextmanager, ExitStack
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def install_delivery_response_review(app, owners):
    """Lose one committed response per synthetic owner; never retry a mutation."""
    from flask import g, jsonify, request
    owners = frozenset(owners)
    failed = set()
    lock = threading.Lock()

    @app.after_request
    def fail_first_committed_delivery(response):
        if (request.method != "POST" or request.path != "/shop-api/v1/deliveries"
                or response.status_code not in {200, 201, 202}):
            return response
        owner = getattr(getattr(g, "distribution_context", None), "tenant_id", None)
        body = response.get_json(silent=True)
        if (owner not in owners or not isinstance(body, dict) or body.get("success") is not True
                or not isinstance(body.get("data"), dict)
                or not isinstance(body["data"].get("delivery_id"), str) or not body["data"]["delivery_id"]):
            return response
        with lock:
            if owner in failed:
                return response
            failed.add(owner)
        print("DELIVERY REVIEW: committed synthetic receipt; injecting one HTTP 503", flush=True)
        failure = jsonify(success=False, code="DEMO_RESPONSE_FAILURE",
                          message="隔离验收：模拟领取响应失败，请恢复原请求")
        failure.status_code = 503
        failure.headers["Cache-Control"] = "no-store"
        failure.headers["X-Demo-Fault"] = "committed-delivery-response"
        return failure


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=5006)
    parser.add_argument("--search-delay", type=float, default=2, help="Simulated seconds between result batches (0-10)")
    parser.add_argument("--response-loss-review", action="store_true", help="Fail one committed delivery response per synthetic shop, no real cloud I/O")
    parser.add_argument("--workflow-review", action="store_true", help="Allow synthetic agent credential entry in the disposable database")
    args = parser.parse_args()
    if not 0 <= args.search_delay <= 10:
        parser.error("search-delay must be between 0 and 10")
    directory = tempfile.TemporaryDirectory(prefix="pan-shop-demo-")
    atexit.register(directory.cleanup)
    database = str(Path(directory.name) / "demo.db")
    os.environ.update(SQLITE_DB_PATH=database, SECRET_KEY=secrets.token_hex(32),
                      ADMIN_USERNAME="isolated-qa", ADMIN_PASSWORD=secrets.token_hex(32),
                      ADMIN_RESET_PASSWORD="", FORCE_RESET_PASSWORD="", WERKZEUG_RUN_MAIN="false",
                      DISTRIBUTION_ENABLED="false", DISTRIBUTION_COOKIE_SECURE="false")
    guards = ExitStack()
    atexit.register(guards.close)
    guards.enter_context(patch("dotenv.load_dotenv"))
    guards.enter_context(patch("src.configs.logging_setup.setup_logging"))
    guards.enter_context(patch("src.services.scheduler_service.start_scheduler"))
    import requests
    guards.enter_context(patch("requests.sessions.Session.request", side_effect=requests.ConnectionError("QA blocks outbound network")))
    guards.enter_context(patch("curl_cffi.requests.Session.request", side_effect=requests.ConnectionError("QA blocks outbound network")))
    from flask import Flask, g
    from jinja2 import ChoiceLoader, FileSystemLoader
    from waitress import serve
    from src.db.distribution import migrate, transaction
    from src.db.wallets import credit_points
    from src.routes.agent_routes import init_distribution
    from src.services.tenant_service import register_agent
    from src.services.theme_service import theme_static_bp
    from src.services.transfer_worker_service import run_one

    with closing(sqlite3.connect(database)) as conn:
        conn.executescript((ROOT / "schema_sqlite.sql").read_text(encoding="utf-8"))
    migrate(database, "127.0.0.1")
    themes = {}
    secret = secrets.token_hex(32)
    for theme in ("classic", "aurora", "cinema"):
        user = register_agent("demo." + theme, "Shop-Isolated-Review-2026", secrets.token_hex(16), "shops.localhost", secret, True, database)
        owner = user["tenant_id"]
        themes[owner] = theme
        with transaction(database) as conn:
            conn.execute("UPDATE tenant_domains SET hostname=? WHERE tenant_id=?", (theme + ".shops.localhost", owner))
            conn.execute("UPDATE tenants SET contact='demo@example.test' WHERE id=?", (owner,))
            conn.execute("INSERT INTO cloud_accounts(tenant_id,cloud_name,account_name,credential) VALUES(?,'夸克网盘','QA simulated account','not-a-real-credential')", (owner,))
        credit_points(owner, 20, "qa-seed", "local-demo", path=database)

    @contextmanager
    def fake_client(owner, account, *, path):
        token = secrets.token_hex(24)
        with transaction(path) as conn:
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)", (account, owner, token, int(time.time()) + 300))
        class Client:
            def store(self, url, target):
                time.sleep(.2)
                suffix = "-2" if url.endswith("qa-source002") else ""
                return "demo-file" + suffix, "开发验收资源", "https://pan.quark.cn/s/qa-owned-" + str(account) + suffix
        try:
            yield SimpleNamespace(tenant_id=owner, account_id=account, generation=1, lease=token, client=Client())
        finally:
            with transaction(path) as conn:
                conn.execute("DELETE FROM agent_account_leases WHERE token=?", (token,))

    app = Flask(__name__, root_path=str(ROOT))
    app.jinja_loader = ChoiceLoader([app.jinja_loader, FileSystemLoader(str(ROOT / "themes"))])
    app.config.update(DISTRIBUTION_ENABLED=True, DISTRIBUTION_SHOPS_READY=True, DISTRIBUTION_DB_PATH=database,
                      DISTRIBUTION_SECRET=secret, DISTRIBUTION_COOKIE_SECURE=False, WEB_THREADS=6)
    if args.workflow_review:
        app.config.update(DISTRIBUTION_CREDENTIAL_KEYS={"demo": base64.b64encode(secrets.token_bytes(32)).decode()},
                          DISTRIBUTION_CREDENTIAL_ACTIVE_KEY="demo")
    app.register_blueprint(theme_static_bp)
    init_distribution(app)
    app.context_processor(lambda: {"site_name": "Pan-Relay", "site_logo": "/static/images/search_logo.png",
                                    "enable_frontend_github": False, "enable_frontend_footer_text": False,
                                    "enable_frontend_copyright": False, "frontend_friend_links": {"enabled": False},
                                    "frontend_announcement": {"enabled": False}})
    app.add_url_rule("/", "qa_index", lambda: {"warning": "SIMULATED transport; disposable DB; no real cloud sharing or payments",
        "shops": {theme: f"http://{theme}.shops.localhost:{args.port}/?q=开发验收" for theme in themes.values()}})
    # Operational QA state is available only on the isolated main host.
    def state():
        with closing(sqlite3.connect(database)) as conn:
            conn.execute("BEGIN")
            wallets = {}
            for owner, theme in themes.items():
                balance = conn.execute("""SELECT a.balance_points,r.balance_points FROM wallets w
                    JOIN point_accounts a ON a.id=w.available_account_id
                    JOIN point_accounts r ON r.id=w.reserved_account_id WHERE w.tenant_id=?""", (owner,)).fetchone()
                wallets[theme] = {"available": balance[0], "reserved": balance[1]}
            return {"deliveries": conn.execute("SELECT count(*) FROM deliveries").fetchone()[0],
                    "captures": conn.execute("SELECT count(*) FROM point_journals WHERE kind='capture'").fetchone()[0],
                    "searches": conn.execute("SELECT COALESCE(sum(hits),0) FROM distribution_limits WHERE scope='public-search-day'").fetchone()[0],
                    "wallets": wallets, "response_loss_review": args.response_loss_review}
    app.add_url_rule("/qa-state", "qa_state", state)
    if args.response_loss_review:
        install_delivery_response_review(app, themes)
    config = "src.services.system_config_service."
    stopped = threading.Event()
    def worker():
        while not stopped.is_set():
            run_one(database, client_context=fake_client, checker=lambda _: {"state": "ok", "file_count": 1})
            stopped.wait(.1)
    with ExitStack() as stack:
        for name, value in {"is_frontend_enabled": True, "is_pc_qr_code_enabled": True, "is_resource_request_enabled": True,
                            "is_hot_searches_enabled": True, "get_hot_search_words": ["开发验收", "学习资料"],
                            "get_frontend_display_netdisk_config": {"enabled_netdisks": ["夸克网盘", "百度网盘", "阿里云盘"]},
                            "build_frontend_seo_meta": {"title": "Pan-Relay", "description": "QA", "keywords": "", "robots": "noindex,nofollow"}}.items():
            stack.enter_context(patch(config + name, return_value=value))
        stack.enter_context(patch(config + "get_active_theme", side_effect=lambda: themes[g.distribution_context.tenant_id]))
        demo_items = [
            {"source_url": "https://pan.quark.cn/s/qa-source001", "cloud_name": "夸克网盘", "title": "开发验收：多租户积分与资源交付闭环"},
            {"source_url": "https://pan.quark.cn/s/qa-source002", "cloud_name": "夸克网盘", "title": "较长标题边界测试LongResourceNameWithoutSpaces2026AndMoreCharactersForMobileLayout"},
        ]
        def demo_batches(keyword, *, heartbeat=False):
            if args.workflow_review and keyword == "隔离无结果":
                return
            yield demo_items[:1]
            if args.search_delay:
                time.sleep(args.search_delay)
            yield demo_items[1:]
        stack.enter_context(patch("src.services.shop_search_service.discover_batches", side_effect=demo_batches))
        thread = threading.Thread(target=worker, name="simulated-cloud-qa", daemon=True)
        thread.start()
        print(json.dumps({"preview": f"http://127.0.0.1:{args.port}/", "simulated": True}), flush=True)
        try:
            serve(app, host="127.0.0.1", port=args.port, threads=6)
        finally:
            stopped.set()
            thread.join(12)


if __name__ == "__main__":
    main()
