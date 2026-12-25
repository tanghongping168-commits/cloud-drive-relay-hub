"""HTTP storefront authorization and discovery privacy; no full app import."""
from contextlib import ExitStack
import hashlib
import json
import secrets
import unittest
from unittest.mock import patch

from flask import Flask
from jinja2 import ChoiceLoader, FileSystemLoader

import test_distribution_deliveries as fixtures
from test_distribution_deliveries import SOURCE, SHARE, CLOUD
from src.db.distribution import read_connection, transaction
from src.routes.agent_routes import init_distribution
from src.services.shop_ticket_service import issue_tickets
from src.services.shop_search_service import discover


class DistributionShopApiTests(unittest.TestCase):
    ticket_for = fixtures.DistributionDeliveryTests.ticket_for
    receive = fixtures.DistributionDeliveryTests.receive
    row = fixtures.DistributionDeliveryTests.row
    count = fixtures.DistributionDeliveryTests.count
    balance = fixtures.DistributionDeliveryTests.balance
    register_resource = fixtures.DistributionDeliveryTests.register

    def setUp(self):
        fixtures.DistributionDeliveryTests.setUp(self)
        self.app = Flask(__name__)
        self.app.context_processor(lambda: {"frontend_announcement": {"enabled": False}, "frontend_friend_links": {"enabled": False}})
        self.app.config.update(TESTING=True, DISTRIBUTION_ENABLED=True, DISTRIBUTION_SHOPS_READY=True,
                               DISTRIBUTION_DB_PATH=self.path, DISTRIBUTION_SECRET="test-secret-" + "a" * 40,
                               DISTRIBUTION_COOKIE_SECURE=False)
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenant_domains SET status='active'")
        init_distribution(self.app)
        self.client = self.app.test_client()
        self.host = "https://" + self.users[0]["hostname"]
        patcher = patch("src.routes.shop_routes.time.time", return_value=1000)
        patcher.start()
        self.addCleanup(patcher.stop)

    def request(self, method, route, **kwargs):
        return self.client.open(route, method=method, base_url=self.host, **kwargs)

    def session(self):
        response = self.request("POST", "/shop-api/v1/session", json={})
        self.assertEqual(200, response.status_code)
        self.csrf = response.json["data"]["csrf_token"]
        self.visitor = self.client.get_cookie("shop_visitor", domain=self.users[0]["hostname"]).value
        self.ticket = self.ticket_for()
        return response

    def submit(self, key=None, **data):
        return self.request("POST", "/shop-api/v1/deliveries", json={"action": "receive", "result_id": self.ticket, **data},
                            headers={"X-CSRF-Token": self.csrf, "Idempotency-Key": key or secrets.token_hex(16)})

    def test_session_host_only_http_only_and_stable(self):
        response = self.session()
        cookie = response.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Domain=", cookie)
        old = self.visitor
        self.session()
        self.assertEqual(old, self.visitor)
        self.assertEqual("no-store", response.headers["Cache-Control"])

    def test_request_replay_admin_scope_and_agent_views(self):
        from src.db.resource_requests import get_resource_requests, update_resource_request_status
        self.session()
        headers = {"X-CSRF-Token": self.csrf, "Idempotency-Key": secrets.token_hex(16)}
        route = "/shop-api/v1/requests"
        data = {"resource_name": "隔离店铺求片", "contact": "private-contact", "note": "private-note"}
        with (patch("src.services.system_config_service.is_frontend_enabled", return_value=True),
              patch("src.services.system_config_service.is_resource_request_enabled", return_value=True)):
            self.assertEqual(403, self.request("POST", route, json=data).status_code)
            self.assertEqual(400, self.request("POST", route, headers=headers, json={**data, "tenant_id": self.other}).status_code)
            self.assertEqual(201, self.request("POST", route, headers=headers, json=data).status_code)
            self.assertEqual(200, self.request("POST", route, headers=headers, json=data).status_code)
            self.assertEqual(409, self.request("POST", route, headers=headers, json={**data, "note": "changed"}).status_code)
        with (patch("src.services.system_config_service.is_frontend_enabled", return_value=True),
              patch("src.services.system_config_service.is_resource_request_enabled", return_value=False)):
            self.assertEqual(403, self.request("POST", route, headers=headers, json=data).status_code)
        self.assertEqual(404, self.request("GET", "/api/request_resource").status_code)
        with transaction(self.path) as conn:
            user_rows = conn.execute("SELECT id,tenant_id,auth_version FROM agent_users").fetchall()
            inspectors = {}
            for row in user_rows:
                token = secrets.token_hex(32)
                conn.execute("INSERT INTO agent_sessions(token_hash,user_id,auth_version,expires_at,created_at) VALUES(?,?,?,2000,1000)",
                             (hashlib.sha256(token.encode()).hexdigest(), row["id"], row["auth_version"]))
                inspector = self.app.test_client()
                inspector.set_cookie("agent_session", token, domain="main.test")
                inspectors[row["tenant_id"]] = inspector
        agent, other = (inspectors[owner] for owner in (self.owner, self.other))
        self.register_resource()
        self.register_resource(self.other)
        with patch("src.db.connection.SQLITE_DB_PATH", self.path), patch("src.db.connection._db_initialized", True):
            self.assertEqual(0, get_resource_requests()[1])
            own_rows, self_total = get_resource_requests(tenant_id=self.owner)
            self.assertEqual(1, self_total)
            self.assertEqual("private-contact", own_rows[0]["contact"])
            self.assertFalse(update_resource_request_status(own_rows[0]["id"], "completed", tenant_id=self.other))
            self.assertTrue(update_resource_request_status(own_rows[0]["id"], "completed", tenant_id=self.owner))
        base = "http://main.test"
        requests = agent.get("/agent-api/v1/requests", base_url=base).json["data"]["items"]
        self.assertEqual(["隔离店铺求片"], [row["resource_name"] for row in requests])
        self.assertEqual("completed", requests[0]["status"])
        self.assertTrue({"tenant_id", "note", "contact", "visitor_ref"}.isdisjoint(requests[0]))
        for status, expected in (("pending", []), ("completed", requests), ("ignored", [])):
            result = agent.get("/agent-api/v1/requests?status=" + status, base_url=base)
            self.assertEqual(expected, result.json["data"]["items"])
        for path in ("requests?status=all", "requests?status=pending&status=ignored", "resources?status=pending"):
            self.assertEqual(400, agent.get("/agent-api/v1/" + path, base_url=base).status_code)
        self.assertEqual([], other.get("/agent-api/v1/requests", base_url=base).json["data"]["items"])
        resources = agent.get("/agent-api/v1/resources", base_url=base).json["data"]["items"]
        self.assertEqual(1, len(resources))
        self.assertTrue({"account_id", "file_id", "share_link", "tenant_id"}.isdisjoint(resources[0]))
        self.assertEqual(400, agent.get("/agent-api/v1/resources?before=1&before=2", base_url=base).status_code)
        self.assertEqual(400, agent.get("/agent-api/v1/dashboard?tenant_id=" + self.other, base_url=base).status_code)
        dashboard = agent.get("/agent-api/v1/dashboard", base_url=base)
        self.assertEqual("2", dashboard.json["data"]["visitor_sessions_started"])

    def test_visitor_recovery_list_is_read_only_and_contains_no_links_or_request_keys(self):
        self.session()
        self.register_resource()
        receipt_ids = [self.submit().json["data"]["delivery_id"] for _ in range(2)]
        route = "/shop-api/v1/deliveries"
        with patch("src.services.system_config_service.is_frontend_enabled", return_value=True):
            for _ in range(2):
                response = self.request("GET", route)
                self.assertEqual(200, response.status_code)
                self.assertEqual("no-store", response.headers["Cache-Control"])
                items = response.json["data"]["items"]
                self.assertEqual(receipt_ids[::-1], [item["delivery_id"] for item in items])
                self.assertEqual({"delivery_id", "title", "cloud_name", "status", "created_at", "replay_until"}, set(items[0]))
                self.assertNotIn("pan.quark", response.get_data(as_text=True))
                for item in items:
                    self.assertEqual(SHARE, self.request("GET", route + "/" + item["delivery_id"]).json["data"]["url"])
            self.assertEqual(2, self.count("deliveries"))
            self.assertEqual((8, 0), self.balance())
            with patch("src.routes.shop_routes.time.time", return_value=1300):
                self.assertEqual([], self.request("GET", route).json["data"]["items"])
            self.client.delete_cookie("shop_visitor", domain=self.users[0]["hostname"])
            self.session()
            self.assertEqual([], self.request("GET", route).json["data"]["items"])

    def test_visitor_history_is_scoped_bounded_and_feature_gated(self):
        from src.db.resource_requests import submit_shop_request, update_resource_request_status
        from src.services.shop_ticket_service import create_visitor
        requests = "/shop-api/v1/requests"
        deliveries = "/shop-api/v1/deliveries"
        for route in (requests, deliveries):
            self.assertEqual(403, self.request("GET", route).status_code)
        self.session()
        with (patch("src.services.system_config_service.is_frontend_enabled", return_value=True),
              patch("src.services.system_config_service.is_resource_request_enabled", return_value=True)):
            for route in (requests, deliveries):
                self.assertEqual(400, self.request("GET", route + "?visitor_ref=test").status_code)
                self.assertEqual(404, self.client.get(route, base_url="http://main.test").status_code)
                self.assertEqual(403, self.client.get(route, base_url="https://" + self.users[1]["hostname"]).status_code)
            data = {"resource_name": "private", "contact": "test@example.test", "note": "private"}
            other = create_visitor(self.owner, self.path, now=1000)
            for index in range(21):
                submit_shop_request(self.owner, self.visitor, secrets.token_hex(16),
                                    {**data, "resource_name": "求片" + str(index)}, self.path)
            submit_shop_request(self.owner, other, secrets.token_hex(16), data, self.path)
            submit_shop_request(self.other, self.other_visitor, secrets.token_hex(16), data, self.path)
            with read_connection(self.path) as conn:
                identity = conn.execute("SELECT id FROM resource_requests WHERE resource_name='求片20'").fetchone()[0]
            with self.app.app_context():
                self.assertTrue(update_resource_request_status(identity, "completed", tenant_id=self.owner))
            result = self.request("GET", requests)
            self.assertEqual("no-store", result.headers["Cache-Control"])
            items = result.json["data"]["items"]
            self.assertEqual(["求片" + str(i) for i in range(20, 0, -1)], [row["resource_name"] for row in items])
            self.assertEqual({"resource_name", "status", "created_at", "updated_at"}, set(items[0]))
            self.assertEqual("completed", items[0]["status"])
            with patch("src.services.system_config_service.is_resource_request_enabled", return_value=False):
                self.assertEqual(403, self.request("GET", requests).status_code)
            with patch("src.services.system_config_service.is_frontend_enabled", return_value=False):
                self.assertEqual(403, self.request("GET", requests).status_code)
                self.assertEqual(503, self.request("GET", deliveries).status_code)
            with patch("src.routes.shop_routes.time.time", return_value=87400):
                for route in (requests, deliveries):
                    self.assertEqual(403, self.request("GET", route).status_code)

    def test_pending_shop_queue_is_main_admin_only_and_excludes_contacts_and_main(self):
        from src.db.resource_requests import submit_shop_request
        route = "/admin/api/distribution/request-shops"
        self.assertEqual(404, self.request("GET", route).status_code)
        main = "http://main.test"
        self.assertEqual(401, self.client.get(route, base_url=main).status_code)
        for owner, visitor in ((self.owner, self.visitor), (self.owner, self.visitor), (self.other, self.other_visitor)):
            submit_shop_request(owner, visitor, secrets.token_hex(16),
                                {"resource_name": "private", "note": "private", "contact": "private"}, self.path)
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO resource_requests(resource_name) VALUES('main')")
            conn.execute("UPDATE resource_requests SET created_at='2020-01-01 00:00:00' WHERE tenant_id=?", (self.other,))
        with patch("src.utils.auth_utils.validate_jwt_token", return_value={"sub": "fixture"}):
            response = self.client.get(route, base_url=main)
            rows = response.json["data"]["items"]
            self.assertEqual([(self.other, 1), (self.owner, 2)], [(r["shop"], r["pending"]) for r in rows])
            self.assertEqual({"shop", "slug", "pending", "oldest"}, set(rows[0]))
            self.assertNotIn("private", response.get_data(as_text=True))
            for suffix in ("?page=0", "?page=1&page=2", "?shop=MAIN"):
                self.assertEqual(400, self.client.get(route + suffix, base_url=main).status_code)

    def test_missing_session_cannot_search_create_or_poll(self):
        for method, path in (("GET", "/shop-api/v1/search?q=test"), ("POST", "/shop-api/v1/deliveries"), ("GET", "/shop-api/v1/deliveries/" + "a" * 32)):
            response = self.request(method, path, json={})
            self.assertEqual(403, response.status_code)
        self.assertEqual(0, self.count("deliveries"))

    def test_csrf_origin_and_untrusted_fields_rejected(self):
        self.session()
        for headers in ({}, {"X-CSRF-Token": "中" * 64}, {"X-CSRF-Token": self.csrf, "Origin": "https://evil.test"},
                        {"X-CSRF-Token": self.csrf, "Sec-Fetch-Site": "cross-site"}):
            response = self.request("POST", "/shop-api/v1/deliveries", json={"action": "receive", "result_id": self.ticket}, headers=headers)
            self.assertEqual(403, response.status_code)
        for field in ("url", "tenant_id", "account_id", "cost_points", "beneficiary_tenant_id"):
            self.assertEqual(400, self.submit(**{field: "forged"}).status_code)
        self.assertEqual(0, self.count("deliveries"))

    def test_receive_poll_and_same_key_recovery_bill_once(self):
        self.session()
        self.register_resource()
        key = secrets.token_hex(16)
        first = self.submit(key)
        self.assertEqual(200, first.status_code)
        self.assertEqual(SHARE, first.json["data"]["url"])
        self.assertEqual(first.json, self.submit(key).json)
        delivery_id = first.json["data"]["delivery_id"]
        polled = self.request("GET", "/shop-api/v1/deliveries/" + delivery_id)
        self.assertEqual(first.json, polled.json)
        self.assertEqual((9, 0), self.balance())

    def test_pending_response_202_contains_no_link_or_owner(self):
        self.session()
        response = self.submit()
        self.assertEqual(202, response.status_code)
        self.assertEqual({"delivery_id", "status", "poll_after_ms"}, set(response.json["data"]))
        self.assertNotIn("source001", response.get_data(as_text=True))

    def test_other_visitor_or_tenant_cannot_poll_paid_receipt(self):
        self.session()
        receipt = self.submit().json["data"]["delivery_id"]
        self.client.delete_cookie("shop_visitor", domain=self.users[0]["hostname"])
        self.session()
        self.assertEqual(404, self.request("GET", "/shop-api/v1/deliveries/" + receipt).status_code)
        other_host = "https://" + self.users[1]["hostname"]
        self.assertEqual(403, self.client.get("/shop-api/v1/deliveries/" + receipt, base_url=other_host).status_code)

    def test_agent_host_can_never_use_main_routes(self):
        for path in ("/api?q=test", "/api/search_stream?keyword=test", "/api/v1/resources", "/resources", "/agent", "/agent-api/v1/me", "/admin", "/login", "/create_share"):
            self.assertEqual(404, self.request("GET", path).status_code)
        self.assertEqual(404, self.client.post("/shop-api/v1/session", base_url="https://main.test", json={}).status_code)

    def test_feature_disabled_and_unknown_hosts_fail_closed(self):
        self.app.config["DISTRIBUTION_SHOPS_READY"] = False
        self.assertEqual(503, self.request("POST", "/shop-api/v1/session", json={}).status_code)
        self.assertEqual(404, self.client.post("/shop-api/v1/session", base_url="https://unknown.test", json={}).status_code)

    def test_receive_limits_hold_and_release_not_bypassed_by_new_key(self):
        self.app.config["DISTRIBUTION_PENDING_PER_SHOP"] = 100  # Isolate HTTP request-rate coverage from queue admission.
        self.session()
        for _ in range(60):
            self.assertIn(self.submit().status_code, (200, 202))
        response = self.submit()
        self.assertEqual(429, response.status_code)
        self.assertEqual("300", response.headers["Retry-After"])
        self.assertEqual(60, self.count("deliveries"))
        self.assertEqual((0, 10), self.balance())

    def test_live_session_and_receive_renew_same_visitor_in_database_and_cookie(self):
        self.session()
        raw = self.visitor
        with patch("src.routes.shop_routes.time.time", return_value=2000):
            response = self.request("POST", "/shop-api/v1/session", json={})
        self.assertEqual(raw, self.client.get_cookie("shop_visitor", domain=self.users[0]["hostname"]).value)
        self.assertEqual(200, response.status_code)
        with patch("src.routes.shop_routes.time.time", return_value=2100):
            response = self.submit()
        self.assertEqual(410, response.status_code)  # Old search ticket expired, but visitor remains the same.
        self.assertIn("Max-Age=86400", response.headers["Set-Cookie"])
        with read_connection(self.path) as conn:
            expiry = conn.execute("SELECT expires_at FROM shop_visitors WHERE token_hash=?", (hashlib.sha256(raw.encode()).hexdigest(),)).fetchone()[0]
        self.assertEqual(88500, expiry)

    def test_expired_visitor_is_not_revived_by_session_renewal(self):
        self.session()
        old = self.visitor
        with patch("src.routes.shop_routes.time.time", return_value=87400):
            self.assertEqual(200, self.request("POST", "/shop-api/v1/session", json={}).status_code)
        new = self.client.get_cookie("shop_visitor", domain=self.users[0]["hostname"]).value
        self.assertNotEqual(old, new)

    def test_search_only_ticket_projection_and_strict_query(self):
        self.session()
        with patch("src.services.shop_search_service.discover", return_value=[{"source_url": SOURCE, "title": "test", "cloud_name": CLOUD}]):
            response = self.request("GET", "/shop-api/v1/search?q=test")
        self.assertEqual(200, response.status_code)
        item = response.json["data"]["items"][0]
        self.assertEqual({"title", "result_id", "cloud_name", "expires_at"}, set(item))
        self.assertNotIn("source001", response.get_data(as_text=True))
        for path in ("/shop-api/v1/search", "/shop-api/v1/search?q=test&tenant_id=MAIN", "/shop-api/v1/search?q=a&q=b"):
            self.assertEqual(400, self.request("GET", path).status_code)

    def events(self, response):
        return [json.loads(line[6:]) for line in response.get_data(as_text=True).splitlines() if line.startswith("data: ")]

    def test_bootstrap_is_public_minimal_stable_and_uses_page_configuration(self):
        visitors_before = self.count("shop_visitors")
        with patch("src.services.system_config_service.is_frontend_enabled", return_value=True), \
             patch("src.services.system_config_service.get_active_theme", return_value="aurora"), \
             patch("src.services.system_config_service.is_pc_qr_code_enabled", return_value=True):
            first = self.request("GET", "/shop-api/v1/bootstrap")
            self.assertEqual(200, first.status_code)
            data = first.json["data"]
            self.assertEqual({"theme", "contact", "main_entry", "pc_qr_code", "search", "version"}, set(data))
            self.assertEqual("aurora", data["theme"])
            self.assertEqual({"stream": True, "max_results": 50}, data["search"])
            self.assertIsNone(data["main_entry"])
            self.assertEqual(data, self.request("GET", "/shop-api/v1/bootstrap").json["data"])
            with transaction(self.path) as conn:
                conn.execute("UPDATE tenants SET contact='store@example.test' WHERE id=?", (self.owner,))
            changed = self.request("GET", "/shop-api/v1/bootstrap").json["data"]
            self.assertNotEqual(data["version"], changed["version"])
            self.assertEqual("store@example.test", changed["contact"])
        self.assertEqual("no-store", first.headers["Cache-Control"])
        self.assertEqual(visitors_before, self.count("shop_visitors"))
        self.assertEqual(0, self.count("deliveries"))
        self.assertEqual((10, 0), self.balance())

    def test_bootstrap_rejects_other_hosts_disabled_frontend_and_extra_fields(self):
        self.assertEqual(400, self.request("GET", "/shop-api/v1/bootstrap?tenant_id=MAIN").status_code)
        self.assertEqual(404, self.client.get("/shop-api/v1/bootstrap", base_url="https://main.test").status_code)
        with patch("src.services.system_config_service.is_frontend_enabled", return_value=False):
            self.assertEqual(503, self.request("GET", "/shop-api/v1/bootstrap").status_code)

    def test_bootstrap_projects_only_notice_and_handles_missing_main_host(self):
        with patch("src.services.system_config_service.is_frontend_enabled", return_value=True), \
             patch("src.routes.shop_routes.wallet_summary", return_value={"show_main_entry": True, "available": 999, "locked_reason": "private"}):
            response = self.request("GET", "/shop-api/v1/bootstrap")
            self.assertEqual("http://main.test/", response.json["data"]["main_entry"])
            self.assertNotIn("private", response.get_data(as_text=True))
            self.assertNotIn("available", response.get_data(as_text=True))
            with transaction(self.path) as conn:
                conn.execute("UPDATE tenant_domains SET status='suspended' WHERE kind='main'")
            response = self.request("GET", "/shop-api/v1/bootstrap")
            self.assertEqual(503, response.status_code)
            self.assertEqual("SHOP_UNAVAILABLE", response.json["code"])

    def test_stream_auth_strict_query_and_budget_fail_before_sse_headers(self):
        self.assertEqual(403, self.request("GET", "/shop-api/v1/search/stream?q=test").status_code)
        self.session()
        for query in ("", "?q=x", "?q=test&url=evil", "?q=one&q=two"):
            self.assertEqual(400, self.request("GET", "/shop-api/v1/search/stream" + query).status_code)
        for headers in ({"Origin": "https://evil.test"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(403, self.request("GET", "/shop-api/v1/search/stream?q=test", headers=headers).status_code)
        with patch.dict(self.app.config, DISTRIBUTION_PUBLIC_SEARCHES_PER_UTC_DAY=0), \
             patch("src.services.shop_search_service.discover_batches") as upstream:
            response = self.request("GET", "/shop-api/v1/search/stream?q=test")
        self.assertEqual(429, response.status_code)
        self.assertEqual("application/json", response.mimetype)
        self.assertIn("Retry-After", response.headers)
        upstream.assert_not_called()

    def test_stream_and_sync_share_budget_and_neither_bills_points(self):
        self.session()
        with patch.dict(self.app.config, DISTRIBUTION_PUBLIC_SEARCHES_PER_UTC_DAY=1), \
             patch("src.services.shop_search_service.discover_batches", return_value=iter([])):
            response = self.request("GET", "/shop-api/v1/search/stream?q=test")
            self.assertEqual(["start", "complete"], [e["type"] for e in self.events(response)])
            self.assertEqual(429, self.request("GET", "/shop-api/v1/search?q=test").status_code)
        self.assertEqual(0, self.count("deliveries"))
        self.assertEqual((10, 0), self.balance())

    def test_stream_projects_incremental_tickets_with_heartbeat_and_no_private_fields(self):
        self.session()
        batches = iter([[{"source_url": SOURCE, "title": "first", "cloud_name": CLOUD}], None,
                        [{"source_url": SOURCE + "2", "title": "second", "cloud_name": CLOUD}]])
        with patch("src.services.shop_search_service.discover_batches", return_value=batches):
            response = self.request("GET", "/shop-api/v1/search/stream?q=test")
            events = self.events(response)
        self.assertEqual("text/event-stream", response.mimetype)
        self.assertEqual("no", response.headers["X-Accel-Buffering"])
        self.assertEqual("no-store", response.headers["Cache-Control"])
        self.assertIn(": ping\n\n", response.get_data(as_text=True))
        self.assertEqual(["start", "update", "update", "complete"], [event["type"] for event in events])
        self.assertEqual(2, events[-1]["count"])
        for event in events[1:3]:
            self.assertEqual({"title", "result_id", "cloud_name", "expires_at"}, set(event["items"][0]))
        self.assertNotIn("source001", response.get_data(as_text=True))
        self.ticket = events[1]["items"][0]["result_id"]
        self.assertIn(self.submit().status_code, (200, 202))

    def test_stream_disconnect_closes_discovery_without_reading_later_sources(self):
        self.session()
        stages = []
        def chunks():
            try:
                stages.append("first")
                yield [{"source_url": SOURCE, "title": "first", "cloud_name": CLOUD}]
                stages.append("second")
                yield [{"source_url": SOURCE + "2", "title": "second", "cloud_name": CLOUD}]
            finally:
                stages.append("closed")
        with patch("src.services.shop_search_service.discover_batches", side_effect=lambda *a, **kw: chunks()):
            response = self.request("GET", "/shop-api/v1/search/stream?q=test", buffered=False)
            iterator = iter(response.response)
            self.assertIn(b'"start"', next(iterator))
            self.assertIn(b'"update"', next(iterator))
            response.close()
        self.assertEqual(["first", "closed"], stages)
        self.assertEqual(0, self.count("deliveries"))
        self.assertEqual((10, 0), self.balance())

    def test_stream_partial_failure_is_generic_not_false_complete(self):
        self.session()
        def chunks():
            yield [{"source_url": SOURCE, "title": "first", "cloud_name": CLOUD}]
            raise RuntimeError("cookie=private-secret " + SOURCE)
        with patch("src.services.shop_search_service.discover_batches", side_effect=lambda *a, **kw: chunks()):
            response = self.request("GET", "/shop-api/v1/search/stream?q=test")
            events = self.events(response)
        self.assertEqual(["start", "update", "error"], [event["type"] for event in events])
        self.assertEqual("SEARCH_FAILED", events[-1]["code"])
        self.assertNotIn("private-secret", response.get_data(as_text=True))
        self.assertNotIn(SOURCE, response.get_data(as_text=True))

    def test_stream_rechecks_expired_or_suspended_identity_between_batches(self):
        self.session()
        for expired in (True, False):
            with self.subTest(expired=expired):
                def chunks():
                    yield [{"source_url": SOURCE, "title": "first", "cloud_name": CLOUD}]
                    with transaction(self.path) as conn:
                        if expired:
                            conn.execute("UPDATE shop_visitors SET expires_at=999")
                        else:
                            conn.execute("UPDATE tenants SET status='suspended' WHERE id=?", (self.owner,))
                    yield None
                    raise AssertionError("revoked stream must stop")
                with patch("src.services.shop_search_service.discover_batches", side_effect=lambda *a, **kw: chunks()):
                    response = self.request("GET", "/shop-api/v1/search/stream?q=test")
                    events = self.events(response)
                self.assertEqual(["start", "update", "error"], [event["type"] for event in events])
                self.assertEqual("VISITOR_EXPIRED" if expired else "SHOP_UNAVAILABLE", events[-1]["code"])
                with transaction(self.path) as conn:
                    conn.execute("UPDATE shop_visitors SET expires_at=87400")
                    conn.execute("UPDATE tenants SET status='active' WHERE id=?", (self.owner,))

    def test_p2p_original_is_not_dropped_or_billed(self):
        self.session()
        magnet = "magnet:?xt=urn:btih:" + "a" * 40
        self.ticket = issue_tickets(self.owner, self.visitor, [{"source_url": magnet, "title": "test"}], self.path, now=1000)[0]["result_id"]
        response = self.submit()
        self.assertEqual(magnet, response.json["data"]["url"])
        self.assertEqual((10, 0), self.balance())

    def test_json_size_type_and_database_errors_are_generic(self):
        self.session()
        self.assertEqual(400, self.request("POST", "/shop-api/v1/session", json=[]).status_code)
        response = self.request("POST", "/shop-api/v1/session", data='{"x":"' + "a" * 40000 + '"}', content_type="application/json")
        self.assertEqual(413, response.status_code)
        with patch("src.services.shop_search_service.search_shop", side_effect=__import__("sqlite3").OperationalError("password=secret")):
            response = self.request("GET", "/shop-api/v1/search?q=test")
        self.assertEqual(503, response.status_code)
        self.assertNotIn("secret", response.get_data(as_text=True))

    def test_all_three_templates_render_shared_delivery_without_legacy_request_scripts(self):
        from src.services.theme_service import theme_static_bp
        self.app.jinja_loader = ChoiceLoader([FileSystemLoader(str(fixtures.ROOT / "templates")), FileSystemLoader(str(fixtures.ROOT / "themes"))])
        self.app.register_blueprint(theme_static_bp)
        config = "src.services.system_config_service."
        with ExitStack() as stack:
            for name, value in {"is_frontend_enabled": True, "is_pc_qr_code_enabled": True, "is_hot_searches_enabled": False,
                                "is_resource_request_enabled": True,
                                "get_hot_search_words": [], "get_frontend_display_netdisk_config": {"enabled_netdisks": [CLOUD]},
                                "build_frontend_seo_meta": {"title": "test", "description": "test", "keywords": "", "robots": "noindex"}}.items():
                stack.enter_context(patch(config + name, return_value=value))
            for theme in ("classic", "aurora", "cinema"):
                with self.subTest(theme=theme), patch(config + "get_active_theme", return_value=theme):
                    response = self.request("GET", "/?q=test")
                    self.assertEqual(200, response.status_code)
                    body = response.get_data(as_text=True)
                    self.assertIn("delivery_client.js", body)
                    self.assertIn("vendor/qrcode-generator/qrcode.js", body)
                    self.assertEqual(1, body.count('id="shopRequestOpen"'))
                    self.assertIn('id="shopRequestDialog"', body)
                    self.assertEqual(1, body.count('id="shopHistoryOpen"'))
                    self.assertIn('id="shopHistoryRequests"', body)
                    self.assertNotIn("/js/search.js", body)
                    self.assertNotIn("/js/index.js", body)
                    self.assertNotIn("/js/theme_aurora.js", body)
                    self.assertEqual("no-store", response.headers["Cache-Control"])


class DistributionShopDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        prefix = "src.services.search_service."
        self.patches.enter_context(patch(prefix + "check_input_keyword", return_value=(False, None)))
        self.patches.enter_context(patch(prefix + "get_cached_search_items", return_value=None))
        self.cache_write = self.patches.enter_context(patch(prefix + "set_cached_search_items"))
        for name in ("filter_results_by_frontend_netdisks", "filter_results_by_title", "filter_search_results"):
            self.patches.enter_context(patch(prefix + name, side_effect=lambda items, *args: items))
        self.private = self.patches.enter_context(patch(prefix + "search_in_database", side_effect=AssertionError("MAIN private database must never be searched")))

    def test_upstream_only_filters_invalid_internal_metadata_and_url_fields(self):
        raw = [
            {"source": "hot", "title": "private", "share_link": SOURCE, "cloud_name": CLOUD},
            {"source": "other", "title": "test", "share_link": SOURCE, "cloud_name": CLOUD, "description": "secret-source", "metadata": {"cookie": "secret"}},
            {"source": "other", "title": "duplicate", "share_link": SOURCE, "cloud_name": CLOUD},
            {"source": "other", "title": "evil", "share_link": "https://evil.test/pan.quark.cn/s/123", "cloud_name": CLOUD},
        ]
        with patch("src.services.search_service.iter_upstream_search_results", return_value=iter([raw])):
            result = discover("test")
        self.assertEqual([{"source_url": SOURCE, "title": "test", "cloud_name": CLOUD}], result)
        self.private.assert_not_called()

    def test_discovery_rejects_bad_keyword_before_any_upstream_call(self):
        with patch("src.services.search_service.iter_upstream_search_results", side_effect=AssertionError("must not search")):
            for value in ("", "x", "a" * 81, "a\nb", None, "\ud800x"):
                with self.assertRaises(Exception):
                    discover(value)

    def test_batches_arrive_early_dedupe_across_sources_and_close_on_disconnect(self):
        from src.services.shop_search_service import discover_batches
        stages = []
        def upstream():
            try:
                yield [{"source": "other", "title": "first", "share_link": SOURCE, "cloud_name": CLOUD}]
                stages.append("later")
                yield [{"source": "other", "title": "duplicate", "share_link": SOURCE, "cloud_name": CLOUD},
                       {"source": "other", "title": "second", "share_link": SOURCE + "2", "cloud_name": CLOUD}]
            finally:
                stages.append("closed")
        with patch("src.services.search_service.iter_upstream_search_results", side_effect=lambda *a, **kw: upstream()):
            batches = discover_batches("test", heartbeat=True)
            self.assertEqual("first", next(batches)[0]["title"])
            self.assertEqual([], stages)
            self.assertEqual(["second"], [item["title"] for item in next(batches)])
            self.assertRaises(StopIteration, next, batches)
        self.assertEqual(["later", "closed"], stages)
        self.cache_write.assert_called_once()

    def test_disconnected_partial_search_is_not_cached_as_complete(self):
        from src.services.shop_search_service import discover_batches
        closed = []
        def upstream():
            try:
                yield [{"source": "other", "title": "first", "share_link": SOURCE, "cloud_name": CLOUD}]
                raise AssertionError("must not read ahead")
            finally:
                closed.append(True)
        with patch("src.services.search_service.iter_upstream_search_results", side_effect=lambda *a, **kw: upstream()):
            batches = discover_batches("test", heartbeat=True)
            next(batches)
            batches.close()
        self.assertEqual([True], closed)
        self.cache_write.assert_not_called()

    def test_result_cap_closes_upstream_and_invalid_unicode_cannot_break_tickets(self):
        rows = [{"source": "other", "title": "\ud800", "share_link": SOURCE + "bad", "cloud_name": CLOUD}]
        rows += [{"source": "other", "title": str(i), "share_link": SOURCE + str(i), "cloud_name": CLOUD} for i in range(70)]
        closed = []
        def upstream():
            try:
                yield rows
                raise AssertionError("cap must stop discovery")
            finally:
                closed.append(True)
        with patch("src.services.search_service.iter_upstream_search_results", side_effect=lambda *a, **kw: upstream()):
            items = discover("test")
        self.assertEqual(50, len(items))
        self.assertEqual("0", items[0]["title"])
        self.assertEqual([True], closed)

    def test_cache_is_revalidated_and_never_uses_private_database(self):
        rows = [{"source": "hot", "title": "private", "share_link": SOURCE, "cloud_name": CLOUD},
                {"source": "other", "title": "cached", "share_link": SOURCE + "2", "cloud_name": CLOUD}]
        with patch("src.services.search_service.get_cached_search_items", return_value=rows), \
             patch("src.services.search_service.iter_upstream_search_results") as upstream:
            self.assertEqual(["cached"], [item["title"] for item in discover("test")])
        upstream.assert_not_called()
        self.private.assert_not_called()

    def test_native_upstream_heartbeat_is_opt_in_and_disconnect_cancels_queued_work(self):
        from concurrent.futures import Future
        from unittest.mock import Mock
        from src.services.search_service import iter_upstream_search_results
        for heartbeat in (False, True):
            with self.subTest(heartbeat=heartbeat), ExitStack() as stack:
                future = Future()
                pool = Mock()
                pool.submit.return_value = future
                clock = [0]
                def wait(*args, **kwargs):
                    clock[0] += 5
                    return set(), {future}
                prefix = "src.services.search_service."
                stack.enter_context(patch("src.services.system_config_service.get_search_scheduler_config", return_value={
                    "api": {"timeout": 10, "max_workers": 1}, "tg": {"timeout": 10, "max_workers": 1, "enabled": False},
                    "plugin": {"timeout": 10, "max_workers": 1}}))
                stack.enter_context(patch(prefix + "read_all_api_configs_from_db", return_value=[{"is_enabled": True}]))
                stack.enter_context(patch(prefix + "replace_keyword_in_config", side_effect=lambda configs, *args: configs))
                stack.enter_context(patch(prefix + "plugin_manager.get_enabled_plugins", return_value=[]))
                stack.enter_context(patch(prefix + "time.monotonic", side_effect=lambda: clock[0]))
                stack.enter_context(patch(prefix + "concurrent.futures.wait", side_effect=wait))
                stack.enter_context(patch.dict("os.environ", SEARCH_BUDGET_SECONDS="30"))
                stack.enter_context(patch.dict("src.services.search_executor.POOLS", {"api": pool}))
                iterator = iter_upstream_search_results("test", heartbeat=heartbeat)
                if heartbeat:
                    self.assertIsNone(next(iterator))
                    self.assertEqual(5, clock[0])
                    iterator.close()
                else:
                    self.assertEqual([], list(iterator))
                    self.assertEqual(30, clock[0])
                self.assertTrue(future.cancelled())


if __name__ == "__main__":
    unittest.main()
