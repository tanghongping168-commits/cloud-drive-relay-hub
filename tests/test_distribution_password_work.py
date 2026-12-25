"""Password workload and malformed identity checks against isolated SQLite."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from flask import Flask

import test_distribution_identity as fixtures
from src.db.distribution import DistributionError, read_connection, transaction
from src.services import agent_auth_service as auth
from src.services import tenant_service as tenants


class PasswordImportTests(unittest.TestCase):
    def test_fresh_auth_import_does_not_run_password_work(self):
        probe = r'''
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
with patch('werkzeug.security.generate_password_hash', side_effect=AssertionError('Import generated a password hash')), \
     patch('werkzeug.security.check_password_hash', side_effect=AssertionError('Import verified a password hash')), \
     patch('hashlib.scrypt', side_effect=AssertionError('Import ran scrypt')):
    from src.services import agent_auth_service
assert agent_auth_service._DUMMY_HASH.startswith('scrypt:32768:8:1$')
print('auth_import_without_password_work')
'''
        environment = {key: value for key, value in os.environ.items()
                       if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "TMPDIR", "LD_LIBRARY_PATH"}}
        environment["PYTHON_DOTENV_DISABLED"] = "1"
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", probe, str(Path(__file__).resolve().parents[1])],
                                env=environment, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("auth_import_without_password_work", result.stdout)

    def test_dummy_hash_keeps_pinned_werkzeug_cost_and_real_verification(self):
        from werkzeug.security import check_password_hash, generate_password_hash
        generated = generate_password_hash("synthetic-password-comparison")
        self.assertEqual(generated.split("$", 1)[0], auth._DUMMY_HASH.split("$", 1)[0])
        self.assertEqual(16, len(auth._DUMMY_HASH.split("$")[1]))
        self.assertTrue(check_password_hash(auth._DUMMY_HASH, "not-a-real-account-password"))
        self.assertFalse(check_password_hash(auth._DUMMY_HASH, "incorrect"))


class PasswordWorkTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.DistributionIdentityTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.path = fixture.path
        self.user = fixture.register()
        env = patch.dict(os.environ, DISTRIBUTION_PASSWORD_HASH_WORKERS="1")
        env.start()
        self.addCleanup(env.stop)

    def assert_code(self, code, function, *args, **kwargs):
        with self.assertRaises(DistributionError) as caught:
            function(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)
        return caught.exception

    def login(self):
        return auth.login_agent("agent.one", "test-password-2026", self.path)

    def register(self):
        return tenants.register_agent("agent.two", "test-password-2026", secrets.token_hex(16),
                                      "shops.test", self.fixture.secret, path=self.path)

    def change(self):
        return auth.change_password(self.user["id"], "test-password-2026", "replacement-password-2026", self.path)

    @contextmanager
    def holding_hash(self, target="src.services.agent_auth_service.check_password_hash", operation=None):
        started, release = threading.Event(), threading.Event()
        with read_connection(self.path) as conn:
            saved_hash = conn.execute("SELECT password_hash FROM agent_users WHERE id=?", (self.user["id"],)).fetchone()[0]

        def work(*args):
            if not started.is_set():
                started.set()
                if not release.wait(8):
                    raise AssertionError("Isolated hash release timed out")
            return saved_hash if target.endswith("generate_password_hash") else True

        with patch(target, side_effect=work) as hasher, ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(operation or self.login)
            try:
                self.assertTrue(started.wait(3), "Password work did not start")
                yield future, hasher
            finally:
                release.set()
        # The caller inspects future.result(), including deliberate revocation races.

    def test_login_capacity_rejects_before_a_second_hash_and_recovers(self):
        with self.holding_hash() as (first, hasher):
            error = self.assert_code("AUTH_BUSY", self.login)
            self.assertEqual((503, 2), (error.status, error.retry_after))
            self.assertEqual(1, hasher.call_count)
        self.assertTrue(first.result())
        self.assertTrue(self.login())

    def test_login_registration_and_password_change_share_one_capacity(self):
        before = self.fixture.counts()
        with self.holding_hash() as (first, hasher), patch("src.services.tenant_service.generate_password_hash") as generate:
            self.assert_code("AUTH_BUSY", self.register)
            self.assert_code("AUTH_BUSY", self.change)
            generate.assert_not_called()
            self.assertEqual(1, hasher.call_count)
            self.assertEqual(before, self.fixture.counts())
        first.result()
        self.register()
        self.change()
        self.assert_code("AUTH_FAILED", self.login)

    def test_registration_itself_occupies_the_shared_capacity(self):
        with self.holding_hash("src.services.tenant_service.generate_password_hash", self.register) as (first, hasher):
            self.assert_code("AUTH_BUSY", self.login)
            self.assertEqual(1, hasher.call_count)
        self.assertEqual("agent.two", first.result()["login_name"])

    def test_password_change_holds_capacity_through_generation(self):
        with self.holding_hash("src.services.agent_auth_service.generate_password_hash", self.change) as (first, hasher):
            self.assert_code("AUTH_BUSY", self.login)
            self.assertEqual(1, hasher.call_count)
        self.assertIsNone(first.result())

    def test_hash_exception_releases_capacity_and_does_not_write(self):
        before = self.fixture.counts()
        for target, operation in (("src.services.agent_auth_service.check_password_hash", self.login),
                                  ("src.services.tenant_service.generate_password_hash", self.register),
                                  ("src.services.agent_auth_service.generate_password_hash", self.change)):
            with self.subTest(target=target), patch(target, side_effect=RuntimeError("synthetic hashing failure")):
                self.assertRaises(RuntimeError, operation)
            self.assertTrue(self.login())
            self.assertEqual(before, self.fixture.counts())

    def test_hash_runs_without_database_writer_lock_and_revocation_wins(self):
        with self.holding_hash() as (first, _):
            with ThreadPoolExecutor(max_workers=1) as pool:
                def revoke():
                    with transaction(self.path) as conn:
                        conn.execute("UPDATE agent_users SET auth_version='revoked' WHERE id=?", (self.user["id"],))
                pool.submit(revoke).result(timeout=3)
        self.assert_code("AUTH_FAILED", first.result)
        self.assertTrue(self.login())

    def test_malformed_login_is_rejected_before_database_and_password_work(self):
        with patch.object(auth, "read_connection", side_effect=AssertionError("Invalid login reached SQLite")), \
                patch.object(auth, "check_password_hash") as hasher:
            for login in ("", "ab", "a\ud800b", "\u4e2d\u6587\u7528\u6237\u540d", "x\nname", "has space", "a" * 65, None, True):
                with self.subTest(login=repr(login)):
                    self.assert_code("AUTH_FAILED", auth.login_agent, login, "test-password-2026", self.path)
            hasher.assert_not_called()

    def test_malformed_session_tokens_fail_closed_without_database(self):
        with patch.object(auth, "read_connection", side_effect=AssertionError("Invalid token reached SQLite")), \
                patch.object(auth, "transaction", side_effect=AssertionError("Invalid token reached writer")):
            for token in ("a" * 31, "a" * 129, "\ud800" * 40, "\u4e2d" * 40, "a/" * 20, None, True):
                with self.subTest(token=repr(token)):
                    self.assert_code("AUTH_REQUIRED", auth.authenticate_agent, token, self.path)
                    self.assertIsNone(auth.logout_agent(token, self.path))

    def test_unknown_valid_login_keeps_dummy_password_verification(self):
        with patch.object(auth, "check_password_hash", return_value=False) as hasher:
            self.assert_code("AUTH_FAILED", auth.login_agent, "missing.agent", "incorrect", self.path)
        hasher.assert_called_once_with(auth._DUMMY_HASH, "incorrect")

    def test_unknown_login_runs_real_scrypt_inside_shared_capacity(self):
        import hashlib
        from src.services import password_work_service as work
        original = hashlib.scrypt
        calls = []

        def bounded_scrypt(*args, **kwargs):
            self.assertEqual(1, work._active)
            calls.append((kwargs["n"], kwargs["r"], kwargs["p"]))
            return original(*args, **kwargs)

        before = self.fixture.counts()
        with patch("hashlib.scrypt", side_effect=bounded_scrypt):
            self.assert_code("AUTH_FAILED", auth.login_agent, "missing.agent", "incorrect", self.path)
        self.assertEqual([(32768, 8, 1)], calls)
        self.assertEqual(0, work._active)
        self.assertEqual(before, self.fixture.counts())

    def test_matching_dummy_cannot_create_an_unknown_user_session(self):
        before = self.fixture.counts()
        self.assert_code("AUTH_FAILED", auth.login_agent, "missing.agent", "not-a-real-account-password", self.path)
        self.assertEqual(before, self.fixture.counts())

    def test_invalid_capacity_configuration_is_closed_before_hashing(self):
        for raw in ("0", "9", "-1", "1.0", "true", " 1", "\uff11", "1" * 10000):
            with self.subTest(raw=raw[:20]), patch.dict(os.environ, DISTRIBUTION_PASSWORD_HASH_WORKERS=raw), \
                    patch.object(auth, "check_password_hash") as hasher:
                self.assert_code("INSECURE_CONFIGURATION", self.login)
                hasher.assert_not_called()

    def test_http_capacity_is_retryable_without_cookie_or_partial_account(self):
        token = self.login()
        self.fixture.client.set_cookie("agent_session", token, domain="main.test")
        headers = {"X-Agent-CSRF": auth.csrf_token(token, self.fixture.secret)}
        before = self.fixture.counts()
        with self.holding_hash() as (first, _):
            cases = (("/agent-api/v1/sessions", {"login_name": "agent.one", "password": "test-password-2026"}, {}),
                     ("/agent-api/v1/registrations", {"login_name": "agent.two", "password": "test-password-2026"}, {"Idempotency-Key": secrets.token_hex(16)}),
                     ("/agent-api/v1/password", {"old_password": "test-password-2026", "new_password": "replacement-password-2026"}, headers))
            for url, data, supplied in cases:
                with self.subTest(url=url):
                    response = self.fixture.request("POST", url, json=data, headers=supplied)
                    self.assertEqual(503, response.status_code)
                    self.assertEqual("AUTH_BUSY", response.json["code"])
                    self.assertEqual("2", response.headers.get("Retry-After"))
                    self.assertNotIn("Set-Cookie", response.headers)
                    self.assertEqual("no-store", response.headers.get("Cache-Control"))
            self.assertEqual(before, self.fixture.counts())
        first.result()
        self.assertEqual(200, self.fixture.request("GET", "/agent-api/v1/me").status_code)

    def test_http_lone_surrogate_login_returns_401_not_encoding_error(self):
        response = self.fixture.request("POST", "/agent-api/v1/sessions", json={"login_name": "a\ud800b", "password": "test-password-2026"})
        self.assertEqual(401, response.status_code)
        self.assertEqual("AUTH_FAILED", response.json["code"])

    def test_context_releases_on_base_exception_and_limit_reduction_does_not_cancel_work(self):
        from src.services import password_work_service as work
        with patch.dict(os.environ, DISTRIBUTION_PASSWORD_HASH_WORKERS="2"):
            with work.password_work(), work.password_work():
                with patch.dict(os.environ, DISTRIBUTION_PASSWORD_HASH_WORKERS="1"):
                    with self.assertRaises(DistributionError) as caught, work.password_work():
                        self.fail("Lowered capacity admitted more password work")
                    self.assertEqual("AUTH_BUSY", caught.exception.code)
            with self.assertRaises(KeyboardInterrupt), work.password_work():
                raise KeyboardInterrupt()
            with work.password_work(), work.password_work():
                pass

    def test_configuration_default_flask_override_and_non_integer_inputs(self):
        from src.services import password_work_service as work
        self.assertEqual(2, work.configured_workers({}))
        for raw in (1, "1", 8, "8"):
            self.assertEqual(int(raw), work.configured_workers({work.CONFIG_KEY: raw}))
        for raw in (True, False, None, 1.0, "", "1" * 10000, 10**5000):
            self.assert_code("INSECURE_CONFIGURATION", work.configured_workers, {work.CONFIG_KEY: raw})
        app = Flask(__name__)
        app.config[work.CONFIG_KEY] = 2
        with app.app_context():
            self.assertEqual(2, work.configured_workers())

    def test_preflight_rejects_invalid_password_capacity(self):
        from src.services.distribution_preflight_service import inspect_release
        report = inspect_release(self.path, "main.test", {"DISTRIBUTION_PASSWORD_HASH_WORKERS": "0"}, 1000)
        self.assertEqual("FAIL", next(row["status"] for row in report["checks"] if row["check"] == "password_hash_capacity"))

    def test_existing_registration_normalization_remains_compatible(self):
        user = self.fixture.register("\u212aab")
        self.assertEqual("kab", user["login_name"])
        for login in ("kab", "KAB", "\u212aab"):
            token = auth.login_agent(login, "test-password-2026", self.path)
            self.assertEqual(user["id"], auth.authenticate_agent(token, self.path)["id"])

    def test_registration_login_overload_after_commit_replays_one_shop(self):
        from src.routes import agent_routes
        from src.services.password_work_service import password_work
        original = agent_routes.register_agent
        data = {"login_name": "agent.two", "password": "test-password-2026"}
        headers = {"Idempotency-Key": secrets.token_hex(16)}
        with ExitStack() as stack:
            def committed_then_busy(*args, **kwargs):
                result = original(*args, **kwargs)
                stack.enter_context(password_work())
                return result
            stack.enter_context(patch.object(agent_routes, "register_agent", side_effect=committed_then_busy))
            first = self.fixture.request("POST", "/agent-api/v1/registrations", json=data, headers=headers)
            self.assertEqual((503, "AUTH_BUSY"), (first.status_code, first.json["code"]))
            self.assertNotIn("Set-Cookie", first.headers)
            after = self.fixture.counts()
            self.assertEqual(2, after["agent_users"])
        replay = self.fixture.request("POST", "/agent-api/v1/registrations", json=data, headers=headers)
        self.assertEqual(201, replay.status_code)
        self.assertEqual(after, self.fixture.counts())
        self.assertEqual("agent.two", self.fixture.request("GET", "/agent-api/v1/me").json["data"]["login_name"])

    def test_parallel_wave_never_admits_a_third_worker_and_recovers(self):
        from src.services.password_work_service import password_work
        ready, release = threading.Barrier(3), threading.Event()
        def hold():
            with password_work():
                ready.wait(timeout=3)
                if not release.wait(8):
                    raise AssertionError("Capacity wave release timed out")
        def attempt(_):
            with password_work():
                return "unexpected"
        with patch.dict(os.environ, DISTRIBUTION_PASSWORD_HASH_WORKERS="2"), ThreadPoolExecutor(max_workers=2) as pool:
            holders = [pool.submit(hold) for _ in range(2)]
            try:
                ready.wait(timeout=3)
                with ThreadPoolExecutor(max_workers=8) as arrivals:
                    results = [arrivals.submit(attempt, n) for n in range(32)]
                    for result in results:
                        self.assert_code("AUTH_BUSY", result.result, timeout=3)
            finally:
                release.set()
            for holder in holders:
                holder.result(timeout=3)
            with password_work():
                pass


if __name__ == "__main__":
    unittest.main()
