"""Isolated onboarding/auth review gates. No app import or production DB use."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import secrets
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from flask import Flask
from werkzeug.security import generate_password_hash

from src.db.distribution import DistributionError, connect, migrate, read_connection, transaction, rate_limit
from src.routes.agent_routes import init_distribution
from src.services.agent_auth_service import authenticate_agent, change_password, digest_token, login_agent, logout_agent
from src.services.domain_service import normalize_hostname, request_hostname, resolve_host
from src.services.tenant_service import get_agent, register_agent, update_contact


class DistributionIdentityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pan-distribution-")
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "test.db")
        sqlite3.connect(self.path).close()
        migrate(self.path, "main.test")
        self.secret = "isolated-distribution-secret-" + "a" * 40
        self.hash_patch = patch("src.services.tenant_service.generate_password_hash",
                                side_effect=lambda value: generate_password_hash(value, method="pbkdf2:sha256:1000"))
        self.hash_patch.start()
        self.addCleanup(self.hash_patch.stop)
        self.app = Flask(__name__, template_folder="../templates", static_folder="../static")
        self.app.config.update(TESTING=True, DISTRIBUTION_ENABLED=True,
                               DISTRIBUTION_DB_PATH=self.path,
                               DISTRIBUTION_SECRET=self.secret,
                               DISTRIBUTION_MANAGED_DOMAIN="shops.test",
                               DISTRIBUTION_COOKIE_SECURE=False)
        init_distribution(self.app)
        self.client = self.app.test_client()

    def register(self, login="agent.one", key=None, ready=False):
        return register_agent(login, "test-password-2026", key or secrets.token_hex(16),
                              "shops.test", self.secret, ready, self.path)

    def counts(self):
        with read_connection(self.path) as conn:
            return {name: conn.execute("SELECT count(*) FROM " + name).fetchone()[0]
                    for name in ("tenants", "agent_users", "wallets", "point_accounts", "tenant_domains", "agent_registrations")}

    def request(self, method, route, **kwargs):
        return self.client.open(route, method=method, base_url="https://main.test", **kwargs)

    def api_register(self, **extra):
        return self.request("POST", "/agent-api/v1/registrations",
                            json={"login_name": "agent.one", "password": "test-password-2026", **extra},
                            headers={"Idempotency-Key": "registration-key-123456"})

    def assertCode(self, code, function, *args, **kwargs):
        with self.assertRaises(DistributionError) as caught:
            function(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)

    def retry_password_busy(self, function, **kwargs):
        # These fast synthetic hashes test eventual idempotency/uniqueness, not
        # unlimited hash concurrency. Retry only the new transient overload.
        deadline = time.monotonic() + 5
        while True:
            try:
                return function(**kwargs)
            except DistributionError as exc:
                if exc.code != "AUTH_BUSY" or time.monotonic() >= deadline:
                    raise
                time.sleep(.01)

    def test_migration_idempotence_and_foreign_keys(self):
        before = self.counts()
        migrate(self.path, "main.test")
        self.assertEqual(before, self.counts())
        with read_connection(self.path) as conn:
            self.assertEqual(1, conn.execute("PRAGMA foreign_keys").fetchone()[0])
            self.assertEqual(2, conn.execute("PRAGMA synchronous").fetchone()[0])
        self.assertCode("MAIN_DOMAIN_CONFLICT", migrate, self.path, "other.test")
        self.assertEqual(before, self.counts())

    def test_read_does_not_create_missing_database(self):
        missing = str(Path(self.directory.name) / "missing.db")
        with self.assertRaises(sqlite3.OperationalError):
            connect(missing)
        self.assertFalse(Path(missing).exists())

    def test_registration_complete_zero_wallet(self):
        user = self.register()
        self.assertEqual({"tenants": 2, "agent_users": 1, "wallets": 1, "point_accounts": 5,
                          "tenant_domains": 2, "agent_registrations": 1}, self.counts())
        self.assertEqual("provisioning", user["domain_status"])
        self.assertEqual("active", user["status"])
        self.assertNotIn("password_hash", user)
        with read_connection(self.path) as conn:
            self.assertEqual([0, 0], [r[0] for r in conn.execute("SELECT balance_points FROM point_accounts WHERE tenant_id=?", (user["tenant_id"],))])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_same_registration_replays_same_shop(self):
        key = secrets.token_hex(16)
        a = self.register(key=key)
        before = self.counts()
        for _ in range(10):
            self.assertEqual(a, self.register(key=key))
        self.assertEqual(before, self.counts())
        self.assertEqual(1, before["wallets"])

    def test_same_key_different_payload_conflicts(self):
        key = secrets.token_hex(16)
        self.register(key=key)
        self.assertCode("IDEMPOTENCY_CONFLICT", self.register, "agent.two", key)
        self.assertEqual(1, self.counts()["wallets"])

    def test_duplicate_login_rolls_back_whole_shop(self):
        self.register()
        before = self.counts()
        self.assertCode("USERNAME_IN_USE", self.register)
        self.assertEqual(before, self.counts())

    def test_registration_database_failure_is_atomic(self):
        before = self.counts()
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_wallet BEFORE INSERT ON wallets BEGIN SELECT RAISE(ABORT,'test failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.register()
        self.assertEqual(before, self.counts())

    def test_concurrent_idempotent_registration(self):
        key = secrets.token_hex(16)
        with ThreadPoolExecutor(max_workers=5) as executor:
            users = list(executor.map(lambda _: self.retry_password_busy(self.register, key=key), range(12)))
        self.assertEqual(1, len({u["tenant_id"] for u in users}))
        self.assertEqual(1, self.counts()["wallets"])

    def test_concurrent_login_collision_no_orphans(self):
        def attempt(_):
            try:
                self.retry_password_busy(self.register)
                return "ok"
            except DistributionError as exc:
                return exc.code
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(attempt, range(8)))
        self.assertEqual(1, results.count("ok"))
        self.assertEqual(7, results.count("USERNAME_IN_USE"))
        self.assertEqual(1, self.counts()["wallets"])

    def registration_state(self):
        with read_connection(self.path) as conn:
            return {name:[tuple(row) for row in conn.execute("SELECT * FROM " + name + " ORDER BY rowid")]
                    for name in ("tenants", "agent_users", "wallets", "point_accounts", "tenant_domains",
                                 "domain_checks", "agent_registrations", "distribution_audit")}

    def test_slug_collisions_retry_and_fifth_candidate_creates_one_complete_shop(self):
        original = secrets.token_hex
        with patch("src.services.tenant_service.secrets.token_hex", side_effect=lambda n: "a"*12 if n == 6 else original(n)):
            first = self.register("collision.first", key="collision-first-key-2026")
        candidates = iter(["a"*12]*4 + ["b"*12])
        with patch("src.services.tenant_service.secrets.token_hex", side_effect=lambda n: next(candidates) if n == 6 else original(n)) as tokens:
            second = self.register("collision.second", key="collision-second-key-2026")
        self.assertEqual(5, sum(call.args == (6,) for call in tokens.call_args_list))
        self.assertEqual("s" + "b"*12 + ".shops.test", second["hostname"])
        self.assertNotEqual(first["tenant_id"], second["tenant_id"])
        self.assertEqual(2, self.counts()["wallets"])
        with read_connection(self.path) as conn:
            self.assertEqual(2, conn.execute("SELECT count(*) FROM domain_checks").fetchone()[0])
            self.assertEqual(2, conn.execute("SELECT count(*) FROM distribution_audit WHERE action='shop.created'").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_slug_retry_exhaustion_rolls_back_and_same_key_can_later_succeed(self):
        original = secrets.token_hex
        with patch("src.services.tenant_service.secrets.token_hex", side_effect=lambda n: "a"*12 if n == 6 else original(n)):
            self.register("collision.first", key="collision-first-key-2026")
        before = self.registration_state()
        key = "collision-retry-key-2026"
        with patch("src.services.tenant_service.secrets.token_hex", side_effect=lambda n: "a"*12 if n == 6 else original(n)) as tokens:
            with self.assertRaises(DistributionError) as caught:
                self.register("collision.second", key=key)
        self.assertEqual(("SLUG_EXHAUSTED",503), (caught.exception.code,caught.exception.status))
        self.assertEqual(5, sum(call.args == (6,) for call in tokens.call_args_list))
        self.assertEqual(before, self.registration_state())
        result = self.register("collision.second", key=key)
        self.assertEqual(result, self.register("collision.second", key=key))
        self.assertEqual(2, self.counts()["wallets"])

    def test_tenant_primary_key_collision_is_not_retried_as_slug_conflict(self):
        first = self.register()
        before = self.registration_state()
        original = secrets.token_hex
        identities = iter([first["tenant_id"], original(16)])
        with patch("src.services.tenant_service.secrets.token_hex", side_effect=lambda n: next(identities) if n == 16 else original(n)) as tokens:
            with self.assertRaises(sqlite3.IntegrityError) as caught:
                self.register("collision.second", key="collision-primary-key-2026")
        self.assertEqual(sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY, caught.exception.sqlite_errorcode)
        self.assertEqual(1, sum(call.args == (6,) for call in tokens.call_args_list))
        self.assertEqual(before, self.registration_state())

    def test_trigger_error_mentioning_slug_is_not_misreported_or_retried(self):
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER reject_registration BEFORE INSERT ON tenants WHEN NEW.kind='agent' BEGIN SELECT RAISE(ABORT,'UNIQUE constraint failed: tenants.slug'); END")
        before = self.registration_state()
        with patch("src.services.tenant_service.secrets.token_hex", wraps=secrets.token_hex) as tokens:
            with self.assertRaises(sqlite3.IntegrityError) as caught:
                self.register("collision.second", key="collision-trigger-key-2026")
        self.assertEqual(sqlite3.SQLITE_CONSTRAINT_TRIGGER, caught.exception.sqlite_errorcode)
        self.assertEqual(1, sum(call.args == (6,) for call in tokens.call_args_list))
        self.assertEqual(before, self.registration_state())

    def test_trigger_error_mentioning_login_does_not_claim_username_is_taken(self):
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER reject_user BEFORE INSERT ON agent_users BEGIN SELECT RAISE(ABORT,'UNIQUE constraint failed: agent_users.login_name'); END")
        before = self.registration_state()
        with self.assertRaises(sqlite3.IntegrityError) as caught:
            self.register("collision.second", key="collision-login-trigger-2026")
        self.assertEqual(sqlite3.SQLITE_CONSTRAINT_TRIGGER, caught.exception.sqlite_errorcode)
        self.assertEqual(before, self.registration_state())

    def test_two_concurrent_shops_compete_for_same_slug_without_orphans(self):
        original = secrets.token_hex
        local = threading.local()
        attempts = {}
        lock = threading.Lock()
        barrier = threading.Barrier(2)

        def token(size):
            if size != 6:
                return original(size)
            count = getattr(local, "count", 0) + 1
            local.count = count
            with lock:
                attempts[threading.get_ident()] = count
            return "c"*12 if count == 1 else original(size)

        def password(value):
            barrier.wait(5)
            return generate_password_hash(value, method="pbkdf2:sha256:1000")

        with patch("src.services.tenant_service.secrets.token_hex", side_effect=token), patch(
                "src.services.tenant_service.generate_password_hash", side_effect=password), ThreadPoolExecutor(max_workers=2) as executor:
            users = list(executor.map(lambda i:self.register("collision.agent."+str(i), key="collision-concurrent-key-"+str(i)), range(2)))
        self.assertEqual([1,2], sorted(attempts.values()))
        self.assertEqual(2, len({user["tenant_id"] for user in users}))
        self.assertEqual(2, len({user["hostname"] for user in users}))
        self.assertEqual({"tenants":3,"agent_users":2,"wallets":2,"point_accounts":7,
                          "tenant_domains":3,"agent_registrations":2}, self.counts())
        with read_connection(self.path) as conn:
            self.assertEqual(2, conn.execute("SELECT count(*) FROM domain_checks").fetchone()[0])
            self.assertEqual(2, conn.execute("SELECT count(*) FROM distribution_audit WHERE action='shop.created'").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_invalid_registration_inputs(self):
        for login in ("a", " bad", "x\n", "中文", "a' OR 1=1 --", None, True):
            with self.subTest(login=login):
                self.assertCode("INVALID_ARGUMENT", self.register, login)
        self.assertCode("INVALID_ARGUMENT", register_agent, "valid", "short", "a" * 16, "shops.test", self.secret, path=self.path)
        self.assertCode("INVALID_ARGUMENT", self.register, key="short")
        self.assertCode("INSECURE_CONFIGURATION", register_agent, "valid", "password123456", "a" * 16, "shops.test", "short", path=self.path)
        self.assertEqual(0, self.counts()["agent_users"])

    def test_session_is_hashed_and_revocable(self):
        user = self.register()
        raw = login_agent("AGENT.ONE", "test-password-2026", self.path, now=100)
        self.assertEqual(user["tenant_id"], authenticate_agent(raw, self.path, now=101)["tenant_id"])
        with read_connection(self.path) as conn:
            self.assertEqual(digest_token(raw), conn.execute("SELECT token_hash FROM agent_sessions").fetchone()[0])
        logout_agent(raw, self.path)
        self.assertCode("AUTH_REQUIRED", authenticate_agent, raw, self.path, now=101)

    def test_wrong_password_and_unknown_login(self):
        self.register()
        self.assertCode("AUTH_FAILED", login_agent, "agent.one", "incorrect", self.path)
        self.assertCode("AUTH_FAILED", login_agent, "missing", "incorrect", self.path)

    def test_session_expiry_and_auth_version(self):
        user = self.register()
        raw = login_agent("agent.one", "test-password-2026", self.path, now=100)
        self.assertCode("AUTH_REQUIRED", authenticate_agent, raw, self.path, now=86500)
        with transaction(self.path) as conn:
            conn.execute("UPDATE agent_users SET auth_version='revoked' WHERE id=?", (user["id"],))
        self.assertCode("AUTH_REQUIRED", authenticate_agent, raw, self.path, now=101)

    def test_disabled_user_cannot_use_session_or_login(self):
        user = self.register()
        raw = login_agent("agent.one", "test-password-2026", self.path)
        with transaction(self.path) as conn:
            conn.execute("UPDATE agent_users SET status='disabled' WHERE id=?", (user["id"],))
        self.assertCode("AUTH_REQUIRED", authenticate_agent, raw, self.path)
        self.assertCode("AUTH_FAILED", login_agent, "agent.one", "test-password-2026", self.path)

    def test_session_count_bounded(self):
        self.register()
        for i in range(8):
            login_agent("agent.one", "test-password-2026", self.path, now=100+i)
        with read_connection(self.path) as conn:
            self.assertEqual(5, conn.execute("SELECT count(*) FROM agent_sessions").fetchone()[0])

    def test_contact_enforces_actor_and_field_whitelist(self):
        a, b = self.register(), self.register("agent.two")
        update_contact(a["tenant_id"], {"contact": "hello"}, a["id"], self.path)
        self.assertEqual("hello", get_agent(a["id"], self.path)["contact"])
        self.assertCode("FORBIDDEN", update_contact, b["tenant_id"], {"contact": "hijack"}, a["id"], self.path)
        self.assertCode("INVALID_ARGUMENT", update_contact, a["tenant_id"], {"contact": "", "theme": "other"}, a["id"], self.path)

    def test_domain_normalization_rejects_non_hostname(self):
        self.assertEqual("shop.example.com", normalize_hostname("SHOP.example.com."))
        for domain in ("https://example.com", "a.com/path", "x.com:80", "127.0.0.1", "a..com", " a.com", "-a.com", "a_.com", "a.com@evil.test", "a.com\\evil", "a.com%2f", "localhost"):
            with self.subTest(domain=domain):
                self.assertCode("INVALID_DOMAIN", normalize_hostname, domain)

    def test_host_exact_match_and_unknown_host(self):
        self.assertEqual("main.test", request_hostname("MAIN.test:443"))
        self.assertEqual("MAIN", resolve_host("main.test", self.path).tenant_id)
        self.assertCode("UNKNOWN_DOMAIN", resolve_host, "main.test.evil.test", self.path)
        for host in ("main.test:99999", "main.test@evil.test", "main.test/other", "main.test\\other"):
            self.assertCode("INVALID_HOST", request_hostname, host)

    def test_provisioning_and_suspended_shop_cannot_resolve(self):
        user = self.register()
        self.assertCode("UNKNOWN_DOMAIN", resolve_host, user["hostname"], self.path)
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenant_domains SET status='active' WHERE tenant_id=?", (user["tenant_id"],))
        self.assertEqual(user["tenant_id"], resolve_host(user["hostname"], self.path).tenant_id)
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenants SET status='suspended' WHERE id=?", (user["tenant_id"],))
        self.assertCode("TENANT_SUSPENDED", resolve_host, user["hostname"], self.path)

    def test_api_registration_and_csrf(self):
        response = self.api_register()
        self.assertEqual(201, response.status_code, response.json)
        self.assertNotIn("token=", response.headers.get("Set-Cookie", ""))
        self.assertIn("HttpOnly", response.headers["Set-Cookie"])
        csrf = response.json["data"]["csrf_token"]
        profile = self.request("GET", "/agent-api/v1/me")
        self.assertEqual(200, profile.status_code)
        self.assertEqual(csrf, profile.json["data"]["csrf_token"])
        self.assertEqual("no-store", profile.headers["Cache-Control"])
        route = "/agent-api/v1/contact"
        self.assertEqual(403, self.request("PUT", route, json={"contact": "hello"}).status_code)
        self.assertEqual(200, self.request("PUT", route, json={"contact": "hello"}, headers={"X-Agent-CSRF": csrf}).status_code)
        self.assertEqual(403, self.request("PUT", route, json={"contact": "hello"}, headers={"X-Agent-CSRF": csrf, "Origin": "https://evil.test"}).status_code)
        self.assertEqual(200, self.request("DELETE", "/agent-api/v1/session", headers={"X-Agent-CSRF": csrf}).status_code)
        self.assertEqual(401, self.request("GET", "/agent-api/v1/me").status_code)

    def test_api_rejects_hidden_permission_fields(self):
        response = self.api_register(tenant_id="MAIN")
        self.assertEqual(400, response.status_code)
        self.assertEqual(0, self.counts()["agent_users"])

    def test_profile_promotes_only_an_accessible_managed_storefront(self):
        self.api_register()
        hostname = self.request("GET", "/agent-api/v1/me").json["data"]["hostname"]
        with patch("src.services.system_config_service.is_frontend_enabled", return_value=True):
            self.app.config["DISTRIBUTION_SHOPS_READY"] = True
            self.assertIsNone(self.request("GET", "/agent-api/v1/me").json["data"]["shop_url"])
            with transaction(self.path) as conn:
                conn.execute("UPDATE tenant_domains SET status='active' WHERE hostname=?", (hostname,))
            self.assertEqual("https://" + hostname + "/", self.request("GET", "/agent-api/v1/me").json["data"]["shop_url"])
            with transaction(self.path) as conn:
                conn.execute("UPDATE tenants SET status='suspended' WHERE id<>'MAIN'")
            self.assertIsNone(self.request("GET", "/agent-api/v1/me").json["data"]["shop_url"])

    def test_api_registration_cross_origin_and_non_json(self):
        response = self.request("POST", "/agent-api/v1/registrations", json={"login_name": "valid", "password": "test-password-2026"}, headers={"Origin": "https://evil.test"})
        self.assertEqual(403, response.status_code)
        response = self.request("POST", "/agent-api/v1/registrations", data={"login_name": "valid"})
        self.assertEqual(400, response.status_code)

    def test_rate_limits_persist_and_expire(self):
        rate_limit("test", "ip", 1, 10, 100, self.path)
        self.assertCode("RATE_LIMITED", rate_limit, "test", "ip", 1, 10, 101, self.path)
        rate_limit("test", "ip", 1, 10, 110, self.path)

    def test_login_brute_force_limit(self):
        for _ in range(10):
            response = self.request("POST", "/agent-api/v1/sessions", json={"login_name": "missing", "password": "wrong"})
            self.assertEqual(401, response.status_code)
        self.assertEqual(429, self.request("POST", "/agent-api/v1/sessions", json={"login_name": "missing", "password": "wrong"}).status_code)

    def test_agent_host_blocks_legacy_routes(self):
        user = self.register(ready=True)
        for route in ("/", "/admin/api/accounts", "/api", "/api/search_stream", "/agent-api/v1/me", "/readyz"):
            response = self.client.get(route, base_url="https://" + user["hostname"])
            self.assertEqual(503, response.status_code, route)
            self.assertEqual("SHOP_NOT_READY", response.json["code"])

    def test_unknown_host_and_spoofed_forwarded_host(self):
        response = self.client.get("/agent", base_url="https://evil.test", headers={"X-Forwarded-Host": "main.test"})
        self.assertEqual(404, response.status_code)
        self.assertEqual("UNKNOWN_DOMAIN", response.json["code"])

    def test_disabled_feature_requires_no_migration(self):
        self.app.config["DISTRIBUTION_ENABLED"] = False
        self.app.config["DISTRIBUTION_DB_PATH"] = str(Path(self.directory.name) / "missing.db")
        self.assertEqual(404, self.request("GET", "/agent").status_code)
        self.assertFalse(Path(self.app.config["DISTRIBUTION_DB_PATH"]).exists())

    def test_enabled_feature_without_migration_fails_closed(self):
        self.app.config["DISTRIBUTION_DB_PATH"] = str(Path(self.directory.name) / "missing.db")
        response = self.request("GET", "/agent")
        self.assertEqual(503, response.status_code)
        self.assertEqual("DISTRIBUTION_NOT_INITIALIZED", response.json["code"])

    def test_api_response_never_contains_password_or_session(self):
        response = self.api_register()
        profile = self.request("GET", "/agent-api/v1/me")
        for text in (response.get_data(as_text=True), profile.get_data(as_text=True)):
            self.assertNotIn("test-password-2026", text)
            self.assertNotIn("password_hash", text)
            self.assertNotIn("auth_version", text)

    def test_review_malformed_password_does_not_crash(self):
        self.assertCode("INVALID_ARGUMENT", register_agent, "valid", "a" * 12 + "\ud800", "a" * 16, "shops.test", self.secret, path=self.path)
        self.assertCode("AUTH_FAILED", login_agent, "valid", "\ud800", self.path)

    def test_review_non_ascii_csrf_does_not_crash(self):
        self.api_register()
        response = self.request("PUT", "/agent-api/v1/contact", json={"contact": "x"}, headers={"X-Agent-CSRF": "é"})
        self.assertEqual(403, response.status_code)

    def test_review_payload_size_and_json_shapes(self):
        response = self.request("POST", "/agent-api/v1/sessions", data=b"{" * 32769, content_type="application/json")
        self.assertEqual(413, response.status_code)
        for value in ("null", "[]", "not-json", '"string"'):
            response = self.request("POST", "/agent-api/v1/sessions", data=value, content_type="application/json")
            self.assertEqual(400, response.status_code)

    def test_review_domain_empty_labels_and_ports(self):
        self.assertCode("INVALID_DOMAIN", normalize_hostname, "example.com..")
        self.assertCode("INVALID_HOST", request_hostname, "main.test:")

    def test_review_wallet_foreign_owner_constraint(self):
        a, b = self.register(), self.register("agent.two")
        with self.assertRaises(sqlite3.IntegrityError), transaction(self.path) as conn:
            conn.execute("UPDATE wallets SET available_account_id=? WHERE tenant_id=?", (b["tenant_id"] + ":available", a["tenant_id"]))

    def test_review_contact_rejects_html(self):
        a = self.register()
        self.assertCode("INVALID_ARGUMENT", update_contact, a["tenant_id"], {"contact": "<script>bad</script>"}, a["id"], self.path)

    def test_password_change_revokes_all_devices(self):
        user = self.register()
        tokens = [login_agent("agent.one", "test-password-2026", self.path) for _ in range(2)]
        self.assertCode("AUTH_FAILED", change_password, user["id"], "incorrect", "replacement-password-2026", self.path)
        change_password(user["id"], "test-password-2026", "replacement-password-2026", self.path)
        for raw in tokens:
            self.assertCode("AUTH_REQUIRED", authenticate_agent, raw, self.path)
        self.assertCode("AUTH_FAILED", login_agent, "agent.one", "test-password-2026", self.path)
        raw = login_agent("agent.one", "replacement-password-2026", self.path)
        self.assertEqual(user["tenant_id"], authenticate_agent(raw, self.path)["tenant_id"])

    def test_password_api_requires_csrf_and_logs_out(self):
        csrf = self.api_register().json["data"]["csrf_token"]
        response = self.request("POST", "/agent-api/v1/password",
                                json={"old_password": "test-password-2026", "new_password": "replacement-password-2026"},
                                headers={"X-Agent-CSRF": csrf})
        self.assertEqual(200, response.status_code)
        self.assertEqual(401, self.request("GET", "/agent-api/v1/me").status_code)

    def test_recovery_rotates_code_and_revokes_every_device(self):
        csrf = self.api_register().json["data"]["csrf_token"]
        old_phone = login_agent("agent.one", "test-password-2026", self.path)
        issue = "/agent-api/v1/password/recovery-code"
        reset = "/agent-api/v1/password/recovery"
        current = {"password": "test-password-2026"}
        self.assertEqual(403, self.request("POST", issue, json=current).status_code)
        old_code, code = (self.request("POST", issue, json=current, headers={"X-Agent-CSRF": csrf})
                          .json["data"]["code"] for _ in range(2))
        self.assertNotEqual(old_code, code)
        with read_connection(self.path) as conn:
            self.assertNotEqual(code, conn.execute("SELECT token_hash FROM agent_password_recovery").fetchone()[0])
        attempt = {"login_name": "agent.one", "recovery_code": old_code, "new_password": "new-recovery-password-2026"}
        self.assertEqual(401, self.request("POST", reset, json=attempt).status_code)
        attempt["recovery_code"] = code
        self.assertEqual(401, self.request("POST", reset, json={**attempt, "login_name": "agent.two"}).status_code)
        self.assertEqual(200, self.request("POST", reset, json=attempt).status_code)
        self.assertEqual(401, self.request("POST", reset, json=attempt).status_code)
        self.assertEqual(401, self.request("GET", "/agent-api/v1/me").status_code)
        self.assertCode("AUTH_REQUIRED", authenticate_agent, old_phone, self.path)
        self.assertCode("AUTH_FAILED", login_agent, "agent.one", current["password"], self.path)
        self.assertTrue(login_agent("agent.one", attempt["new_password"], self.path))

    def test_review_wallet_api_scope_and_no_credit_endpoint(self):
        self.api_register()
        response = self.request("GET", "/agent-api/v1/wallet")
        self.assertEqual(200, response.status_code)
        self.assertEqual(0, response.json["data"]["available"])
        self.assertEqual([], self.request("GET", "/agent-api/v1/wallet/entries").json["data"]["items"])
        self.assertEqual(405, self.request("POST", "/agent-api/v1/wallet", json={"available": 9999}).status_code)
        self.assertEqual(400, self.request("GET", "/agent-api/v1/wallet/entries?limit=9999").status_code)


if __name__ == "__main__":
    unittest.main()
