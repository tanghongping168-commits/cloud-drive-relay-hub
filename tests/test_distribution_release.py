"""Release guards, original route proxy behavior and isolated launch dispatch."""
import base64
import copy
from contextlib import closing, ExitStack, redirect_stdout
import hashlib
import io
import json
import os
import shlex
from pathlib import Path
import secrets
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from flask import Flask, request
from werkzeug.security import generate_password_hash
from werkzeug.test import Client
from werkzeug.wrappers import Response
from waitress.proxy_headers import proxy_headers_middleware

import run_distribution_release as launcher
from src.db.distribution import DistributionError, SCHEMA_VERSION, migrate, transaction
from src.services import distribution_release_service as release
from scripts.validate_distribution_manifest import EXPECTED, inspect_manifest

ROOT = Path(__file__).resolve().parents[1]


class ReleaseGuardTests(unittest.TestCase):
    def setUp(self):
        # Other gates use a supported-runtime fixture; dedicated tests deny the real old runtime.
        native = patch("src.utils.sqlite_runtime.require_wal_reset_fix")
        native.start()
        self.addCleanup(native.stop)
        directory = tempfile.TemporaryDirectory(prefix="pan-release-guard-")
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.database = self.folder / "state.db"
        with closing(sqlite3.connect(self.database)) as conn:
            conn.executescript((ROOT / "schema_sqlite.sql").read_text(encoding="utf-8"))
        migrate(self.database, "main.customer.net")
        self.settings = {"RELEASE_IMAGE": "registry.invalid/app@sha256:" + hashlib.sha256(b"synthetic-image-not-published").hexdigest(),
                         "SQLITE_DB_PATH": str(self.database), "DISTRIBUTION_DB_PATH": str(self.database),
                         "SECRET_KEY": secrets.token_hex(32), "DISTRIBUTION_SECRET": secrets.token_hex(32),
                         "DISTRIBUTION_CREDENTIAL_KEYS": json.dumps({"v1": base64.b64encode(secrets.token_bytes(32)).decode()}),
                         "DISTRIBUTION_CREDENTIAL_ACTIVE_KEY": "v1", "RELEASE_MAIN_HOST": "main.customer.net",
                         "DISTRIBUTION_MANAGED_DOMAIN": "shops.customer.net", "DISTRIBUTION_INGRESS_IPS": "8.8.8.8",
                         "DISTRIBUTION_ENABLED": "true", "DISTRIBUTION_COOKIE_SECURE": "true"}
        self.admin = {"username": "operator", "password_hash": generate_password_hash("test-only-strong-password", method="pbkdf2:sha256:1000"),
                      "auth_version": secrets.token_hex(16), "is_default_password": False}
        with transaction(self.database) as conn:
            conn.execute("INSERT INTO system_config(config_key,config_value) VALUES('admin_auth_config',?)", (json.dumps(self.admin),))

    def check(self, role="web", **overrides):
        return release.validate_release(role, {**self.settings, **overrides})

    def write_runtime(self, content):
        path = self.folder / "runtime.env"
        path.write_text(content, encoding="utf-8")
        if os.name == "posix": path.chmod(0o600)
        return path

    def test_configuration_guard_is_read_only_and_closed_store_can_be_staged(self):
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        with patch("socket.create_connection", side_effect=AssertionError("network forbidden")):
            result = self.check(DISTRIBUTION_SHOPS_READY="false", DISTRIBUTION_REGISTRATION_ENABLED="false")
        self.assertEqual(self.database.resolve(), Path(result["database"]))
        self.assertEqual(before, hashlib.sha256(self.database.read_bytes()).hexdigest())

    def test_unpatched_sqlite_is_rejected_before_database_access(self):
        error = DistributionError("SQLITE_RUNTIME_UNSAFE", "unsupported runtime", 503)
        with patch("src.utils.sqlite_runtime.require_wal_reset_fix", side_effect=error), self.assertRaises(DistributionError) as caught:
            self.check()
        self.assertEqual("SQLITE_RUNTIME_UNSAFE", caught.exception.code)

    def test_enabled_export_requires_wal_without_switching_database_mode(self):
        with self.assertRaises(release.ReleaseConfigurationError):
            self.check("reports", DISTRIBUTION_REPORT_EXPORT_ENABLED="true")
        with closing(sqlite3.connect(self.database)) as conn:
            self.assertEqual("delete", conn.execute("PRAGMA journal_mode").fetchone()[0])
            conn.execute("PRAGMA journal_mode=WAL")
        self.assertTrue(self.check("reports", DISTRIBUTION_REPORT_EXPORT_ENABLED="true"))

    def test_missing_or_different_database_is_not_created(self):
        missing = self.folder / "absent.db"
        for change in ({"SQLITE_DB_PATH": str(missing)}, {"DISTRIBUTION_DB_PATH": str(missing)},
                       {"SQLITE_DB_PATH": "relative.db"}):
            with self.assertRaises(release.ReleaseConfigurationError): self.check(**change)
        self.assertFalse(missing.exists())

    def test_schema_is_not_implicitly_migrated(self):
        with transaction(self.database) as conn: conn.execute("DELETE FROM distribution_migrations WHERE version=?", (SCHEMA_VERSION,))
        with self.assertRaises(DistributionError): self.check()
        with closing(sqlite3.connect(self.database)) as conn:
            self.assertEqual(SCHEMA_VERSION - 1, conn.execute("SELECT count(*) FROM distribution_migrations").fetchone()[0])

    def test_immutable_image_is_required(self):
        for image in ("pan-relay:latest", "pan-relay:v1", "", "app@sha256:bad"):
            with self.subTest(image=image), self.assertRaises(release.ReleaseConfigurationError): self.check(RELEASE_IMAGE=image)

    def test_default_identical_or_template_secrets_fail_closed(self):
        for values in ({"SECRET_KEY": "pan-relay-secret-key-default"}, {"DISTRIBUTION_SECRET": self.settings["SECRET_KEY"]},
                       {"DISTRIBUTION_SECRET": "REPLACE_WITH_DISTINCT_RANDOM_SECRET"}, {"DISTRIBUTION_CREDENTIAL_KEYS": "not-json"}):
            with self.assertRaises((release.ReleaseConfigurationError, DistributionError)): self.check(**values)

    def test_debug_reset_insecure_cookies_and_disabled_distribution_refused(self):
        for values in ({"DEBUG": "true"}, {"FLASK_DEBUG": "1"}, {"FLASK_ENV": "development"},
                       {"ADMIN_RESET_PASSWORD": "do-not-print-this"}, {"FORCE_RESET_PASSWORD": "do-not-print-this"},
                       {"DISTRIBUTION_COOKIE_SECURE": "false"}, {"DISTRIBUTION_ENABLED": "false"},
                       {"DISTRIBUTION_SHOPS_READY": "yes"}):
            with self.assertRaises(release.ReleaseConfigurationError): self.check(**values)

    def test_role_specific_switches_are_required(self):
        for role, switch in release.ROLE_SWITCHES.items():
            with self.subTest(role=role), self.assertRaises(release.ReleaseConfigurationError): self.check(role)
            if role == "reports":
                with closing(sqlite3.connect(self.database)) as conn:
                    conn.execute("PRAGMA journal_mode=WAL")
            if role != "cleanup": self.assertTrue(self.check(role, **{switch: "true"}))

    def test_cleanup_requires_real_approval_and_cannot_silently_enable(self):
        for values in ({"DISTRIBUTION_CLEANUP_ENABLED": "true"},
                       {"DISTRIBUTION_CLEANUP_APPROVED_CLOUDS": "夸克网盘"},
                       {"DISTRIBUTION_CLEANUP_ENABLED": "true", "DISTRIBUTION_CLEANUP_APPROVED_CLOUDS": "百度网盘"}):
            with self.assertRaises(release.ReleaseConfigurationError): self.check(**values)
        self.assertTrue(self.check("cleanup", DISTRIBUTION_CLEANUP_ENABLED="true", DISTRIBUTION_CLEANUP_APPROVED_CLOUDS="夸克网盘"))

    def test_main_binding_and_public_ingress_must_match_database(self):
        for values in ({"RELEASE_MAIN_HOST": "other.customer.net"}, {"RELEASE_MAIN_HOST": "localhost"},
                       {"DISTRIBUTION_INGRESS_IPS": "127.0.0.1"}):
            with self.assertRaises((release.ReleaseConfigurationError, DistributionError)): self.check(**values)

    def test_special_ingress_addresses_refuse_startup_before_dispatch(self):
        for address in ("224.0.0.1", "ff02::1", "::ffff:8.8.8.8", "fec0::1", "2606:4700:4700::1111%eth0", "192.88.99.2"):
            with self.subTest(address=address), self.assertRaises(DistributionError):
                self.check(DISTRIBUTION_INGRESS_IPS=address)

    def test_default_or_missing_admin_is_not_bootstrapped(self):
        with transaction(self.database) as conn: conn.execute("DELETE FROM system_config WHERE config_key='admin_auth_config'")
        with self.assertRaises(release.ReleaseConfigurationError): self.check()
        with closing(sqlite3.connect(self.database)) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM system_config WHERE config_key='admin_auth_config'").fetchone()[0])

    def test_ports_limits_and_runtime_policy_are_validated(self):
        for values in ({"RELEASE_WEB_PORT": "0"}, {"RELEASE_PERMISSION_PORT": "5004"}, {"WEB_THREADS": "1000"},
                       {"DISTRIBUTION_RUNNING_GLOBAL": "0"}, {"DISTRIBUTION_PUBLIC_SEARCHES_PER_UTC_DAY": "-1"},
                       {"DISTRIBUTION_PASSWORD_HASH_WORKERS": "0"}, {"DISTRIBUTION_PASSWORD_HASH_WORKERS": "9"}):
            with self.assertRaises((release.ReleaseConfigurationError, DistributionError)): self.check(**values)
        with transaction(self.database) as conn:
            conn.execute("INSERT INTO system_config(config_key,config_value) VALUES('distribution_capacity_policy','broken')")
        with self.assertRaises(DistributionError): self.check()

    def test_shop_search_capacity_reserves_web_threads_before_startup(self):
        for values in ({"DISTRIBUTION_SHOP_SEARCH_WORKERS":"0"}, {"DISTRIBUTION_SHOP_SEARCH_WORKERS":"9"},
                       {"WEB_THREADS":"2"}, {"WEB_THREADS":"3"},
                       {"DISTRIBUTION_SHOP_SEARCH_WORKERS":"8", "WEB_THREADS":"9"}):
            with self.assertRaises(DistributionError): self.check(**values)
        self.assertEqual(3, self.check(DISTRIBUTION_SHOP_SEARCH_WORKERS="1", WEB_THREADS="3")["threads"])

    def test_runtime_file_has_no_interpolation_and_preserves_quoted_json(self):
        path = self.write_runtime("# test\nSECRET_KEY='literal-${NOT_EXPANDED}'\nDISTRIBUTION_CREDENTIAL_KEYS='{\"v1\":\"abc\"}'\n")
        values = release.read_runtime_file(path)
        self.assertEqual("literal-${NOT_EXPANDED}", values["SECRET_KEY"])
        self.assertEqual('{"v1":"abc"}', values["DISTRIBUTION_CREDENTIAL_KEYS"])

    def test_runtime_file_rejects_duplicate_missing_malformed_reserved_and_oversize_data(self):
        for content in ("A=x\nA=y", "A", "A='unfinished", "SQLITE_DB_PATH=/other.db", "B=" + "x" * 65537):
            with self.subTest(content=content[:30]), self.assertRaises(release.ReleaseConfigurationError):
                release.read_runtime_file(self.write_runtime(content))
        with self.assertRaises(release.ReleaseConfigurationError): release.read_runtime_file(self.folder / "missing.env")

    def test_posix_private_mode_policy_does_not_depend_on_host_acl(self):
        for mode in (0o600, 0o640, 0o400, 0o440): self.assertTrue(release.private_file_mode(mode))
        for mode in (0o644, 0o666, 0o660, 0o650, 0o700, 0o777): self.assertFalse(release.private_file_mode(mode))

    def test_launcher_check_does_not_dispatch_or_print_secrets(self):
        path = self.write_runtime("\n".join(key + "='" + value + "'" for key, value in self.settings.items() if key not in release.FIXED_SETTINGS))
        output = io.StringIO()
        with patch.dict(os.environ, self.settings, clear=True), patch.object(launcher, "run_role") as dispatch, redirect_stdout(output):
            self.assertEqual(0, launcher.main(["web", "--runtime-file", str(path), "--check-only"]))
            dispatch.assert_not_called()
        self.assertNotIn(self.settings["SECRET_KEY"], output.getvalue())
        self.assertFalse(json.loads(output.getvalue())["release_approved"])

    def test_launcher_refusal_is_redacted(self):
        path = self.write_runtime("SECRET_KEY=do-not-print-this\n")
        output = io.StringIO()
        with patch.dict(os.environ, self.settings, clear=True), redirect_stdout(output):
            self.assertEqual(78, launcher.main(["web", "--runtime-file", str(path), "--check-only"]))
        self.assertNotIn("do-not-print-this", output.getvalue())
        self.assertEqual("RELEASE_START_REFUSED", json.loads(output.getvalue())["code"])

    def test_non_linux_or_root_runtime_never_dispatches(self):
        path = self.write_runtime("\n".join(key + "='" + value + "'" for key, value in self.settings.items() if key not in release.FIXED_SETTINGS))
        for platform, uid in (("win32", 10001), ("linux", 0)):
            with patch.dict(os.environ, self.settings, clear=True), patch.object(sys, "platform", platform), patch.object(os, "getuid", return_value=uid, create=True), patch.object(launcher, "run_role") as dispatch, redirect_stdout(io.StringIO()):
                self.assertEqual(78, launcher.main(["web", "--runtime-file", str(path)]))
                dispatch.assert_not_called()

    def test_launcher_http_sigterm_uses_waitress_stop_path_and_restores_handler(self):
        path = self.write_runtime("\n".join(key + "='" + value + "'" for key, value in self.settings.items() if key not in release.FIXED_SETTINGS))
        original = object()
        def dispatch(*args):
            handler = install.call_args_list[0].args[1]
            with self.assertRaises(KeyboardInterrupt): handler(signal.SIGTERM, None)
            return 0
        with patch.dict(os.environ, self.settings, clear=True), patch.object(sys, "platform", "linux"), patch.object(os, "getuid", return_value=10001, create=True), patch.object(launcher.signal, "signal", return_value=original) as install, patch.object(launcher, "run_role", side_effect=dispatch):
            self.assertEqual(0, launcher.main(["web", "--runtime-file", str(path)]))
        self.assertEqual((signal.SIGTERM, original), install.call_args_list[-1].args)

    def test_worker_dispatch_preserves_original_entrypoints_and_database(self):
        config = self.check()
        for role, switch in release.ROLE_SWITCHES.items():
            with patch.object(launcher.runpy, "run_path") as dispatch, patch.object(sys, "argv", []):
                launcher.run_role(role, config)
                self.assertEqual("__main__", dispatch.call_args.kwargs["run_name"])
                if role != "maintenance": self.assertIn(config["database"], sys.argv)
                if role == "permission": self.assertIn("5008", sys.argv)

    def test_module_import_never_loads_app_or_implicit_dotenv(self):
        code = "import sys;from unittest.mock import patch\np=patch('dotenv.load_dotenv',side_effect=AssertionError('implicit dotenv'));p.start()\nimport src.services.distribution_release_service\nassert 'app' not in sys.modules and 'src.configs.app_config' not in sys.modules\n"
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, timeout=20)
        self.assertEqual(0, result.returncode, result.stderr.decode(errors="replace"))

    def test_loopback_readiness_uses_real_main_route_without_bypassing_public_host_validation(self):
        from flask import abort
        app=Flask(__name__)
        @app.before_request
        def host_gate():
            if request.host!="main.customer.net":abort(404)
        @app.get("/readyz")
        def ready():return {"status":"ready"}
        client=Client(release.release_http_app(app,{"main_host":"main.customer.net"}),Response)
        local={"REMOTE_ADDR":"127.0.0.1"}
        self.assertEqual(200,client.get("/internal/readyz",environ_overrides=local).status_code)
        self.assertEqual(404,client.get("/readyz",environ_overrides=local).status_code)
        self.assertEqual(404,client.get("/other",environ_overrides=local).status_code)
        denied=client.get("/internal/readyz",environ_overrides={"REMOTE_ADDR":"198.51.100.5"})
        self.assertEqual(403,denied.status_code)
        self.assertNotIn("main.customer.net",denied.text)
        self.assertEqual(403,client.post("/internal/readyz",environ_overrides=local).status_code)

    def test_readiness_does_not_trust_forwarded_loopback_from_an_external_client(self):
        app=Flask(__name__)
        @app.get("/readyz")
        def ready():return {"status":"ready"}
        wrapped=proxy_headers_middleware(release.release_http_app(app,{"main_host":"main.customer.net"}),
            trusted_proxy="127.0.0.1",trusted_proxy_count=1,
            trusted_proxy_headers={"x-forwarded-for","x-forwarded-proto"},clear_untrusted=True)
        client=Client(wrapped,Response)
        self.assertEqual(403,client.get("/internal/readyz",headers={"X-Forwarded-For":"127.0.0.1"},
            environ_overrides={"REMOTE_ADDR":"198.51.100.5"}).status_code)
        self.assertEqual(403,client.get("/internal/readyz",headers={"X-Forwarded-For":"198.51.100.5"},
            environ_overrides={"REMOTE_ADDR":"127.0.0.1"}).status_code)

    def test_https_origin_passes_real_agent_route_only_from_trusted_proxy(self):
        from src.routes.agent_routes import init_distribution
        app = Flask(__name__)
        app.config.update(DISTRIBUTION_ENABLED=True, DISTRIBUTION_DB_PATH=str(self.database),
                          DISTRIBUTION_SECRET=self.settings["DISTRIBUTION_SECRET"], DISTRIBUTION_COOKIE_SECURE=True)
        init_distribution(app)
        options = release.web_options({"web_port": 5004, "threads": 8})
        middleware = proxy_headers_middleware(app, trusted_proxy=options["trusted_proxy"],
            trusted_proxy_count=options["trusted_proxy_count"], trusted_proxy_headers=options["trusted_proxy_headers"], clear_untrusted=True)
        client = Client(middleware, Response)
        headers = {"Host": "main.customer.net", "Origin": "https://main.customer.net", "X-Forwarded-Proto": "https"}
        with patch("src.routes.agent_routes.login_agent", return_value="test-visitor-token"):
            result = client.post("/agent-api/v1/sessions", json={"login_name": "test", "password": "test"}, headers=headers,
                                 environ_overrides={"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(200, result.status_code)
            self.assertIn("Secure", result.headers["Set-Cookie"])
            result = client.post("/agent-api/v1/sessions", json={"login_name": "test", "password": "test"}, headers=headers,
                                 environ_overrides={"REMOTE_ADDR": "198.51.100.5"})
            self.assertEqual(403, result.status_code)


class ReleaseManifestTests(unittest.TestCase):
    def setUp(self):
        image = "registry.invalid/app@sha256:" + hashlib.sha256(b"synthetic-not-published").hexdigest()
        services = {}
        for name, (role, profile) in EXPECTED.items():
            services[name] = {"image": image, "command": [role], "user": "10001:10001", "init": True,
                "read_only": True, "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"],
                "environment": {"RELEASE_IMAGE": image, "SQLITE_DB_PATH": "/app/data/pan_relay.db", "DISTRIBUTION_DB_PATH": "/app/data/pan_relay.db", "RELEASE_WEB_PORT": "5004", "RELEASE_PERMISSION_PORT": "5008"},
                "volumes": [{"type": "bind", "source": "/srv/pan/state", "target": "/app/data", "bind": {"create_host_path": False}},
                            {"type": "bind", "source": "/srv/pan/logs", "target": "/app/logs", "bind": {"create_host_path": False}}],
                "secrets": [{"source": "pan_relay_runtime", "target": "/run/secrets/pan_relay_runtime"}]}
            if name in {"web", "tls-permission"}: services[name]["network_mode"] = "host"
            if profile: services[name]["profiles"] = [profile]
            if name != "web":
                services[name]["depends_on"] = {"web": {"condition": "service_healthy"}}
                probe = ["CMD", "python", "scripts/check_worker_health.py", "--role", role]
                if role == "permission":
                    probe = ["CMD", "python", "-c", "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('RELEASE_PERMISSION_PORT','5008')+'/healthz',timeout=3).close()"]
                services[name]["healthcheck"] = {"test": probe, "disable": False}
        services["web"]["volumes"].append({"type": "bind", "source": "/srv/pan/uploads", "target": "/app/static/uploads", "bind": {"create_host_path": False}})
        services["web"]["healthcheck"] = {"test": ["CMD", "python", "-c", "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('RELEASE_WEB_PORT','5004')+'/internal/readyz',timeout=3).close()"]}
        self.manifest = {"services": services, "secrets": {"pan_relay_runtime": {"file": "/srv/pan/private/runtime.env"}}}

    def test_complete_manifest_passes_static_checks_not_release_approval(self):
        result = inspect_manifest(self.manifest)
        self.assertTrue(result["static_ok"], result)
        self.assertFalse(result["release_approved"])

    def test_missing_worker_changed_entrypoint_mutable_image_and_public_port_rejected(self):
        mutations = [lambda m: m["services"].pop("delivery"),
                     lambda m: m["services"]["web"].update(entrypoint=["python", "app.py"]),
                     lambda m: m["services"]["web"].update(image="app:latest"),
                     lambda m: m["services"]["web"].update(ports=[{"published": "5004"}])]
        for mutate in mutations:
            value = copy.deepcopy(self.manifest); mutate(value)
            self.assertFalse(inspect_manifest(value)["static_ok"])

    def test_secret_environment_mismatched_db_and_worker_using_web_health_rejected(self):
        mutations = [lambda m: m["services"]["web"]["environment"].update(SECRET_KEY="do-not-print-this"),
                     lambda m: m["services"]["delivery"]["environment"].update(DISTRIBUTION_DB_PATH="/other.db"),
                     lambda m: m["services"]["delivery"].update(healthcheck={"test": ["CMD", "curl", "http://web/healthz"]})]
        for mutate in mutations:
            value = copy.deepcopy(self.manifest); mutate(value)
            result = inspect_manifest(value)
            self.assertFalse(result["static_ok"])
            self.assertNotIn("do-not-print-this", json.dumps(result))

    def test_each_role_requires_its_own_enabled_health_probe(self):
        for service in self.manifest["services"]:
            for wrong in ({"disable": True}, {"test": ["CMD", "python", "scripts/check_worker_health.py", "--role", "other"]}):
                with self.subTest(service=service,wrong=wrong):
                    value=copy.deepcopy(self.manifest)
                    value["services"][service]["healthcheck"]=wrong
                    self.assertFalse(inspect_manifest(value)["static_ok"])

    def test_secret_under_public_uploads_or_overlapping_state_is_rejected(self):
        for file in ("/srv/pan/uploads/runtime.env", "/srv/pan/state/runtime.env"):
            value = copy.deepcopy(self.manifest)
            value["secrets"]["pan_relay_runtime"]["file"] = file
            self.assertFalse(inspect_manifest(value)["static_ok"])
        value = copy.deepcopy(self.manifest)
        value["services"]["web"]["volumes"][-1]["source"] = "/srv/pan/state"
        self.assertFalse(inspect_manifest(value)["static_ok"])

    def test_sources_must_be_shared_and_existing_directories_not_auto_created(self):
        value = copy.deepcopy(self.manifest)
        value["services"]["delivery"]["volumes"][0]["source"] = "/srv/other/state"
        self.assertFalse(inspect_manifest(value)["static_ok"])
        value = copy.deepcopy(self.manifest)
        value["services"]["web"]["volumes"][0]["bind"]["create_host_path"] = True
        self.assertFalse(inspect_manifest(value)["static_ok"])

    def test_added_capabilities_host_pid_or_readonly_database_are_rejected(self):
        for changes in ({"cap_add": ["SYS_ADMIN"]}, {"pid": "host"}, {"volumes_from": ["other"]}):
            value = copy.deepcopy(self.manifest)
            value["services"]["web"].update(changes)
            self.assertFalse(inspect_manifest(value)["static_ok"])
        value = copy.deepcopy(self.manifest)
        value["services"]["web"]["volumes"][0]["read_only"] = True
        self.assertFalse(inspect_manifest(value)["static_ok"])

    def test_malformed_manifest_never_echoes_input(self):
        for value in ([], None, {"services": "do-not-print-this"}, {"services": {}}):
            result = inspect_manifest(value)
            self.assertFalse(result["static_ok"])
            self.assertNotIn("do-not-print-this", json.dumps(result))

    def test_release_image_copies_source_closure_and_licenses_not_runtime_data(self):
        dockerfile = (ROOT / "deploy/Dockerfile.distribution").read_text(encoding="utf-8")
        copied = []
        for line in dockerfile.splitlines():
            if line.startswith("COPY "):
                sources = shlex.split(line)[1:-1]
                if sources and sources[0].startswith("--from="):
                    if sources[0]=="--from=runtime-root":
                        self.assertEqual(["/opt/pan-runtime-root"],sources[1:])
                    else:
                        self.assertEqual("--from=sqlite-native", sources[0])
                        self.assertIn(sources[1:], [["/opt/pan-sqlite/lib/"], ["/opt/pan-sqlite/runtime-receipt.json"]])
                else:
                    copied += sources
        self.assertNotIn(".", copied)
        self.assertTrue({"src/", "templates/", "themes/", "static/css/", "static/js/", "static/images/", "static/vendor/", "run_*.py", "LICENSE", "THIRD-PARTY-NOTICES.md"} <= set(copied))
        for source in copied:
            self.assertTrue(list(ROOT.glob(source)), source)
        self.assertFalse(set(copied) & {"data/", "logs/", "static/uploads/", "deploy/", ".env", "reports/", "output/"})
        self.assertIn('ENTRYPOINT ["python", "run_distribution_release.py"]', dockerfile)
        self.assertIn("USER 10001:10001", dockerfile)
        self.assertIn("tzdata", dockerfile)


class ReleaseProxyAndCookieTests(unittest.TestCase):
    def middleware(self, app):
        options = release.web_options({"web_port": 5004, "threads": 8})
        return proxy_headers_middleware(app, trusted_proxy=options["trusted_proxy"],
                                        trusted_proxy_count=options["trusted_proxy_count"],
                                        trusted_proxy_headers=options["trusted_proxy_headers"], clear_untrusted=True)

    def test_loopback_proxy_keeps_real_host_and_last_trusted_client_ip(self):
        app = Flask(__name__)
        @app.get("/")
        def index(): return {"scheme": request.scheme, "host": request.host, "ip": request.remote_addr, "xff": request.headers.get("X-Forwarded-For")}
        client = Client(self.middleware(app), Response)
        headers = {"Host": "main.customer.net", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "evil.invalid",
                   "X-Forwarded-For": "198.51.100.2, 203.0.113.10"}
        result = client.get("/", headers=headers, environ_overrides={"REMOTE_ADDR": "127.0.0.1"}).json
        self.assertEqual({"scheme": "https", "host": "main.customer.net", "ip": "203.0.113.10", "xff": "203.0.113.10"}, result)
        result = client.get("/", headers=headers, environ_overrides={"REMOTE_ADDR": "198.51.100.4"}).json
        self.assertEqual("http", result["scheme"])
        self.assertEqual("198.51.100.4", result["ip"])
        self.assertIsNone(result["xff"])

    def test_web_options_never_bind_public_or_trust_wildcard(self):
        options = release.web_options({"web_port": 5039, "threads": 8})
        self.assertEqual("127.0.0.1", options["host"])
        self.assertEqual("127.0.0.1", options["trusted_proxy"])
        self.assertNotIn("x-forwarded-host", options["trusted_proxy_headers"])
        self.assertFalse(options["expose_tracebacks"])

    def test_release_boundary_removes_legacy_spoofable_ip_headers_after_waitress(self):
        from src.services.log_service import get_current_client_ip
        app = Flask(__name__)
        @app.get("/")
        def index(): return {"ip": get_current_client_ip(), "scheme": request.scheme}
        client = Client(self.middleware(release.release_http_app(app)), Response)
        headers = {"Host": "main.customer.net", "X-Forwarded-Proto": "https", "X-Real-IP": "192.0.2.99",
                   "CF-Connecting-IP": "192.0.2.98", "True-Client-IP": "192.0.2.97", "X-Forwarded-For": "192.0.2.1, 203.0.113.10"}
        result = client.get("/", headers=headers, environ_overrides={"REMOTE_ADDR": "127.0.0.1"}).json
        self.assertEqual({"ip": "203.0.113.10", "scheme": "https"}, result)
        result = client.get("/", headers=headers, environ_overrides={"REMOTE_ADDR": "198.51.100.4"}).json
        self.assertEqual({"ip": "198.51.100.4", "scheme": "http"}, result)

    def test_original_login_and_logout_secure_cookie_is_release_opt_in(self):
        from src.routes.auth_routes import auth_bp
        from src.utils.auth_utils import admin_request_csrf
        app = Flask(__name__)
        app.register_blueprint(auth_bp)
        app.add_url_rule("/home", "search_index", lambda: "home")
        app.add_url_rule("/dashboard", "dashboard.dashboard_page", lambda: "dashboard")
        client = app.test_client()
        for secure in (False, True):
            app.config["ADMIN_COOKIE_SECURE"] = secure
            with patch("src.routes.auth_routes.verify_admin_credentials", return_value=(True, "")), patch("src.routes.auth_routes.create_jwt_token", return_value="test-token"), patch("src.routes.auth_routes.insert_system_log"):
                result = client.post("/login", data={"username": "operator", "password": "not-a-real-password"},
                                     headers={"Origin": "http://localhost"})
            cookie = result.headers["Set-Cookie"]
            self.assertEqual(secure, "; Secure" in cookie)
            self.assertIn("HttpOnly", cookie)
            self.assertIn("SameSite=Lax", cookie)
            with patch("src.utils.auth_utils.validate_jwt_token"), patch("src.routes.auth_routes.validate_jwt_token", return_value={"ver": "test"}), patch("src.routes.auth_routes.revoke_admin_sessions"):
                logged_out = client.post("/logout", data={"admin_csrf": admin_request_csrf("test-token")})
            self.assertEqual(secure, "; Secure" in logged_out.headers["Set-Cookie"])

    def test_password_change_reissues_cookie_with_release_security(self):
        from src.routes.auth_routes import auth_bp
        from src.utils.auth_utils import admin_request_csrf
        app = Flask(__name__)
        app.config["ADMIN_COOKIE_SECURE"] = True
        app.register_blueprint(auth_bp)
        client = app.test_client()
        client.set_cookie("token", "test-token")
        with patch("src.utils.auth_utils.validate_jwt_token"), patch("src.routes.auth_routes.change_admin_password", return_value=(True, "")), patch("src.routes.auth_routes.get_admin_username", return_value="operator"), patch("src.routes.auth_routes.insert_system_log"), patch("src.routes.auth_routes.create_jwt_token", return_value="test-new-token"):
            response = client.post("/admin/api/change-password",
                                   json={"old_password": "old-test", "new_password": "new-test-password", "confirm_password": "new-test-password"},
                                   headers={"X-Admin-CSRF": admin_request_csrf("test-token")})
        self.assertEqual(200, response.status_code)
        self.assertIn("; Secure", response.headers["Set-Cookie"])
        self.assertIn("HttpOnly", response.headers["Set-Cookie"])
        self.assertIn("SameSite=Lax", response.headers["Set-Cookie"])


class WorkerStopTests(unittest.TestCase):
    def worker(self, role, *, failure=False, once=False):
        import run_domain_worker, run_notification_worker, run_agent_cleanup_worker
        modules = {"domains": run_domain_worker, "notifications": run_notification_worker, "cleanup": run_agent_cleanup_worker}
        module = modules[role]
        event = threading.Event()
        handlers = {}
        event.wait = MagicMock(wraps=event.wait)
        def install(signum, handler): handlers[signum] = handler
        def work(*args, **kwargs):
            if not once: handlers[signal.SIGTERM](None, None)
            if failure: raise RuntimeError("synthetic unknown remote operation")
            return {"id": 1, "result": "ACTIVE"} if role == "domains" else {"published": 0} if role == "notifications" else True
        target = {"domains": "src.services.domain_lifecycle_service.run_one",
                  "notifications": "src.services.notification_service.publish_batch",
                  "cleanup": "src.services.agent_cleanup_service.run_one"}[role]
        with ExitStack() as stack:
            stack.enter_context(patch("dotenv.load_dotenv"))
            stack.enter_context(patch("src.db.distribution.require_initialized"))
            stack.enter_context(patch("src.services.domain_lifecycle_service.DomainPolicy.configured", return_value=object()))
            stack.enter_context(patch("src.services.notification_service.sweep_alerts", return_value={}))
            stack.enter_context(patch.object(module.signal, "signal", side_effect=install))
            stack.enter_context(patch.object(module.threading, "Event", return_value=event))
            stack.enter_context(patch.dict(os.environ, {"DISTRIBUTION_ENABLED": "true", "DISTRIBUTION_DOMAIN_WORKER_ENABLED": "true",
                "DISTRIBUTION_NOTIFICATION_WORKER_ENABLED": "true", "DISTRIBUTION_CLEANUP_ENABLED": "true", "DISTRIBUTION_CLEANUP_APPROVED_CLOUDS": "夸克网盘"}))
            stack.enter_context(patch.object(sys, "argv", ["worker", "--database", "synthetic-only.db", *(["--once"] if once else [])]))
            probe = stack.enter_context(patch(target, side_effect=work))
            stack.enter_context(redirect_stdout(io.StringIO()))
            result = module.main()
            self.assertEqual(1, probe.call_count)
        return result, event

    def test_workers_finish_current_work_and_do_not_take_another_job_after_sigterm(self):
        for role in ("domains", "notifications", "cleanup"):
            with self.subTest(role=role):
                _, event = self.worker(role)
                self.assertTrue(event.is_set())
                event.wait.assert_called_once()

    def test_cleanup_failure_after_stop_keeps_failure_state_and_exits(self):
        _, event = self.worker("cleanup", failure=True)
        self.assertTrue(event.is_set())
        event.wait.assert_called_once_with(10)

    def test_once_mode_never_sleeps_or_processes_second_job(self):
        for role in ("domains", "notifications", "cleanup"):
            with self.subTest(role=role):
                _, event = self.worker(role, once=True)
                event.wait.assert_not_called()
