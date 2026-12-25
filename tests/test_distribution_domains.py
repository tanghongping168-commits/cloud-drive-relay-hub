"""Domain lifecycle review gates. No real DNS, certificate, or live DB access."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

from flask import Flask
from werkzeug.security import generate_password_hash

from src.db.distribution import DistributionError, migrate, read_connection, transaction
from src.routes.agent_routes import init_distribution
from src.services import domain_lifecycle_service as domains
from src.services.domain_service import resolve_host
from src.services.tenant_service import register_agent
from run_domain_worker import create_permission_app


class DomainTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pan-domain-tests-")
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "test.db")
        sqlite3.connect(self.path).close()
        migrate(self.path, "main.test")
        self.secret = "domain-tests-" + "s" * 50
        self.policy = domains.DomainPolicy("shops.example.com", ("8.8.8.8",))
        self.hash_patch = patch("src.services.tenant_service.generate_password_hash", side_effect=lambda v: generate_password_hash(v, method="pbkdf2:sha256:1000"))
        self.hash_patch.start()
        self.addCleanup(self.hash_patch.stop)
        self.a = self.register("agent.one")
        self.b = self.register("agent.two")
        self.now = 100000

    def register(self, name, ready=True):
        return register_agent(name, "test-password-2026", secrets.token_hex(16), "shops.example.com", self.secret, ready, self.path)

    def add(self, host="shop.customer.com", user=None):
        u = user or self.a
        return domains.add_domain(u["tenant_id"], u["id"], host, self.secret, self.policy, self.path, self.now)

    def code(self, expected, function, *args, **kwargs):
        with self.assertRaises(DistributionError) as caught:
            function(*args, **kwargs)
        self.assertEqual(expected, caught.exception.code)

    def worker(self, domain, proof=None, ips=None, probe=None, now=None):
        proof = domain["txt_value"] if proof is None else proof
        ips = ["8.8.8.8"] if ips is None else ips
        dns = Mock()
        dns.records.side_effect = lambda host, kind: [proof] if kind == "TXT" else ips if kind == "A" else []
        return domains.run_one(self.policy, self.path, self.now if now is None else now, dns, probe or (lambda *_: self.now + 1000000))

    def get(self, domain):
        with read_connection(self.path) as conn:
            return dict(domains._row(conn, self.a["tenant_id"], domain["id"]))

    def schedule(self, domain, now=None):
        return domains.schedule_check(self.a["tenant_id"], self.a["id"], domain["id"], self.path, self.now if now is None else now)

    def test_binding_is_idempotent_and_only_digest_persisted(self):
        domain = self.add()
        self.assertEqual(domain, self.add("SHOP.CUSTOMER.COM."))
        self.assertEqual("pending_verification", domain["status"])
        row = self.get(domain)
        self.assertNotEqual(domain["txt_value"], row["verification_digest"])
        self.assertNotIn(domain["txt_value"], str(row))
        self.assertFalse(domains.tls_permission(domain["hostname"], self.path, self.now))
        self.code("UNKNOWN_DOMAIN", resolve_host, domain["hostname"], self.path, self.now)

    def test_other_tenant_cannot_enumerate_change_verify_or_detach(self):
        d = self.add()
        self.code("DOMAIN_IN_USE", self.add, d["hostname"], self.b)
        self.code("NOT_FOUND", domains.schedule_check, self.b["tenant_id"], self.b["id"], d["id"], self.path)
        self.code("NOT_FOUND", domains.detach_domain, self.b["tenant_id"], self.b["id"], d["id"], self.path)
        self.code("FORBIDDEN", domains.list_domains, self.a["tenant_id"], self.b["id"], self.secret, self.path)

    def test_limit_reserved_hosts_and_inputs(self):
        for host in ("localhost", "a.local", "a.test", "127.0.0.1", "https://a.com", "a.com:443", "*.a.com", "a.internal", "a.home.arpa", "a.onion", "a\n.com"):
            self.code("INVALID_DOMAIN", self.add, host)
        for host in ("shops.example.com", "x.shops.example.com"):
            self.code("RESERVED_DOMAIN", self.add, host)
        for n in range(5):
            self.add(f"s{n}.customer.com")
        self.code("DOMAIN_LIMIT", self.add)

    def test_dns_and_tls_close_full_loop(self):
        d = self.add()
        def probe(host, ip):
            self.assertTrue(domains.tls_permission(host, self.path, self.now))
            self.assertEqual("8.8.8.8", ip)
            self.code("UNKNOWN_DOMAIN", resolve_host, host, self.path, self.now)
            return self.now + 1000000
        self.assertEqual("ACTIVE", self.worker(d, probe=probe)["result"])
        self.assertEqual(self.a["tenant_id"], resolve_host(d["hostname"], self.path, self.now).tenant_id)
        self.assertTrue(domains.tls_permission(d["hostname"], self.path, self.now))

    def test_wrong_txt_and_wrong_target_never_probe(self):
        d = self.add()
        probe = Mock()
        self.assertEqual("TXT_MISMATCH", self.worker(d, proof="old-proof", probe=probe)["result"])
        self.schedule(d)
        for ip in ("127.0.0.1", "169.254.169.254", "10.0.0.1", "1.1.1.1", "::1"):
            self.assertEqual("DNS_TARGET_MISMATCH", self.worker(d, ips=[ip], probe=probe)["result"])
            self.schedule(d)
        probe.assert_not_called()
        self.assertFalse(domains.tls_permission(d["hostname"], self.path, self.now))

    def test_tls_failure_authorizes_issuance_not_business_access(self):
        d = self.add()
        self.assertEqual("TLS_PENDING", self.worker(d, probe=Mock(side_effect=OSError("private error")))["result"])
        self.assertTrue(domains.tls_permission(d["hostname"], self.path, self.now))
        self.code("UNKNOWN_DOMAIN", resolve_host, d["hostname"], self.path, self.now)
        self.assertNotIn("private error", str(self.get(d)))

    def test_expired_proof_and_certificate_fail_closed(self):
        d = self.add()
        self.worker(d)
        self.assertFalse(domains.tls_permission(d["hostname"], self.path, self.now + domains.PROOF_SECONDS))
        self.code("DOMAIN_NOT_READY", resolve_host, d["hostname"], self.path, self.now + domains.PROOF_SECONDS)
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenant_domains SET cert_expires_at=? WHERE id=?", (self.now, d["id"]))
        self.code("DOMAIN_NOT_READY", resolve_host, d["hostname"], self.path, self.now)

    def test_positive_dns_loss_revokes_existing_active_binding(self):
        d = self.add()
        self.worker(d)
        self.schedule(d)
        self.worker(d, proof="changed")
        self.assertEqual("failed", self.get(d)["status"])
        self.assertFalse(domains.tls_permission(d["hostname"], self.path, self.now))

    def test_dns_outage_does_not_extend_proof_or_erase_last_cert(self):
        d = self.add()
        self.worker(d)
        before = self.get(d)
        self.schedule(d)
        dns = Mock()
        dns.records.side_effect = domains.DNSUnavailable()
        domains.run_one(self.policy, self.path, self.now + 10, dns)
        after = self.get(d)
        self.assertEqual(before["proof_valid_until"], after["proof_valid_until"])
        self.assertEqual(before["cert_expires_at"], after["cert_expires_at"])
        self.assertEqual("active", after["status"])

    def test_detach_revokes_cached_cert_and_stale_result(self):
        d = self.add()
        def probe(*_):
            domains.detach_domain(self.a["tenant_id"], self.a["id"], d["id"], self.path)
            return self.now + 1000000
        self.assertEqual("STALE_CHECK", self.worker(d, probe=probe)["result"])
        self.assertEqual("detached", self.get(d)["status"])
        self.assertFalse(domains.tls_permission(d["hostname"], self.path, self.now))
        domains.detach_domain(self.a["tenant_id"], self.a["id"], d["id"], self.path)
        renewed = self.add()
        self.assertNotEqual(d["txt_value"], renewed["txt_value"])
        self.assertEqual("TXT_MISMATCH", self.worker(renewed, proof=d["txt_value"])["result"])

    def test_reset_during_probe_fences_old_result(self):
        d = self.add()
        def probe(*_):
            domains.reset_challenge(self.a["tenant_id"], self.a["id"], d["id"], self.secret, self.path, self.now)
            return self.now + 1000000
        self.assertEqual("STALE_CHECK", self.worker(d, probe=probe)["result"])
        self.assertEqual("pending_verification", self.get(d)["status"])

    def test_suspended_tenant_and_expired_lease_cannot_activate(self):
        d = self.add()
        def probe(*_):
            with transaction(self.path) as conn:
                conn.execute("UPDATE tenants SET status='suspended' WHERE id=?", (self.a["tenant_id"],))
            return self.now + 1000000
        self.assertEqual("STALE_CHECK", self.worker(d, probe=probe)["result"])
        self.assertFalse(domains.tls_permission(d["hostname"], self.path, self.now))
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenants SET status='active' WHERE id=?", (self.a["tenant_id"],))
            conn.execute("UPDATE domain_checks SET lease_until=0,next_check_at=0 WHERE domain_id=?", (d["id"],))
        def expire(*_):
            with transaction(self.path) as conn:
                conn.execute("UPDATE domain_checks SET lease_until=? WHERE domain_id=?", (self.now, d["id"]))
            return self.now + 1000000
        self.assertEqual("STALE_CHECK", self.worker(d, probe=expire)["result"])

    def test_cannot_remove_default_domain(self):
        with read_connection(self.path) as conn:
            domain_id = conn.execute("SELECT id FROM tenant_domains WHERE tenant_id=?", (self.a["tenant_id"],)).fetchone()[0]
        self.code("FORBIDDEN", domains.detach_domain, self.a["tenant_id"], self.a["id"], domain_id, self.path)

    def test_multi_address_all_certificates_are_checked(self):
        d = self.add()
        self.policy = domains.DomainPolicy(self.policy.managed_root, ("8.8.8.8", "1.1.1.1"))
        probe = Mock(side_effect=[self.now + 1000000, OSError()])
        self.assertEqual("TLS_PENDING", self.worker(d, ips=["8.8.8.8", "1.1.1.1"], probe=probe)["result"])
        self.assertEqual(2, probe.call_count)

    def test_recheck_does_not_interrupt_an_existing_valid_certificate(self):
        d = self.add()
        self.worker(d)
        self.schedule(d)
        def probe(*_):
            self.assertEqual(self.a["tenant_id"], resolve_host(d["hostname"], self.path, self.now).tenant_id)
            raise OSError()
        self.worker(d, probe=probe)
        self.assertEqual("active", self.get(d)["status"])

    def test_managed_pending_domain_automatically_activates_with_wildcard_tls(self):
        user = self.register("agent.pending", ready=False)
        dns = Mock()
        dns.records.side_effect = lambda host, kind: ["8.8.8.8"] if kind == "A" else []
        result = domains.run_one(self.policy, self.path, self.now, dns, lambda *_: self.now + 1000000)
        self.assertEqual("ACTIVE", result["result"])
        self.assertEqual(user["tenant_id"], resolve_host(user["hostname"], self.path, self.now).tenant_id)
        self.assertFalse(any(call.args[1] == "TXT" for call in dns.records.call_args_list))

    def test_concurrent_add_creates_one_binding_and_audit(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: self.add(), range(8)))
        self.assertEqual(1, len({r["id"] for r in results}))
        with read_connection(self.path) as conn:
            self.assertEqual(1, conn.execute("SELECT count(*) FROM distribution_audit WHERE action='domain.added'").fetchone()[0])

    def test_lease_contention_claims_only_once(self):
        import threading
        d, started, release = self.add(), threading.Event(), threading.Event()
        def probe(*_):
            started.set()
            release.wait(5)
            return self.now + 1000000
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(self.worker, d, probe=probe)
            self.assertTrue(started.wait(5))
            self.assertIsNone(self.worker(d))
            self.code("DOMAIN_BUSY", self.schedule, d)
            release.set()
            self.assertEqual("ACTIVE", first.result()["result"])

    def test_write_and_audit_are_atomic(self):
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_domain_audit BEFORE INSERT ON distribution_audit WHEN NEW.action='domain.added' BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.add()
        with read_connection(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM tenant_domains WHERE kind='custom'").fetchone()[0])

    def test_policy_rejects_private_and_empty_configuration(self):
        for ips in ("", "127.0.0.1", "169.254.169.254", "8.8.8.8,10.0.0.1", None):
            self.code("DOMAIN_CONFIGURATION", domains.DomainPolicy.configured, {"DISTRIBUTION_MANAGED_DOMAIN":"shops.example.com", "DISTRIBUTION_INGRESS_IPS":ips})

    def test_policy_rejects_multicast_mapped_transition_and_scoped_addresses(self):
        for address in ("224.0.0.1", "ff02::1", "::ffff:8.8.8.8", "2002:0808:0808::1",
                        "2606:4700:4700::1111%eth0", "fec0::1", "192.88.99.1", "192.88.99.2"):
            with self.subTest(address=address):
                self.code("DOMAIN_CONFIGURATION", domains.DomainPolicy.configured,
                          {"DISTRIBUTION_MANAGED_DOMAIN":"shops.example.com", "DISTRIBUTION_INGRESS_IPS":address})

    def test_special_address_never_reaches_tls_socket(self):
        for address in ("224.0.0.1", "ff02::1", "::ffff:8.8.8.8", "2002:0808:0808::1",
                        "2606:4700:4700::1111%eth0", "fec0::1", "192.88.99.1", "192.88.99.2"):
            with self.subTest(address=address), patch.object(domains.socket, "create_connection", side_effect=AssertionError("Socket must not open")) as connect:
                with self.assertRaises(ValueError): domains.certificate_expiry("shop.customer.com", address)
                connect.assert_not_called()

    def test_worker_rejects_special_dns_even_if_old_policy_allowlist_contains_it(self):
        d = self.add()
        self.policy = domains.DomainPolicy(self.policy.managed_root, ("224.0.0.1",))
        probe = Mock(return_value=self.now + 1000000)
        self.assertEqual("DNS_TARGET_MISMATCH", self.worker(d, ips=["224.0.0.1"], probe=probe)["result"])
        probe.assert_not_called()
        self.assertFalse(domains.tls_permission(d["hostname"], self.path, self.now))

    def test_detach_between_tls_addresses_prevents_next_probe(self):
        d = self.add()
        self.policy = domains.DomainPolicy(self.policy.managed_root, ("8.8.8.8", "1.1.1.1"))
        def first(*_):
            domains.detach_domain(self.a["tenant_id"], self.a["id"], d["id"], self.path)
            return self.now + 1000000
        probe = Mock(side_effect=first)
        self.assertEqual("STALE_CHECK", self.worker(d, ips=["8.8.8.8", "1.1.1.1"], probe=probe)["result"])
        self.assertEqual(1, probe.call_count)

    def test_expired_lease_between_tls_addresses_prevents_next_probe(self):
        d = self.add()
        self.policy = domains.DomainPolicy(self.policy.managed_root, ("8.8.8.8", "1.1.1.1"))
        def first(*_):
            with transaction(self.path) as conn:
                conn.execute("UPDATE domain_checks SET lease_until=? WHERE domain_id=?", (self.now, d["id"]))
            return self.now + 1000000
        probe = Mock(side_effect=first)
        self.assertEqual("STALE_CHECK", self.worker(d, ips=["8.8.8.8", "1.1.1.1"], probe=probe)["result"])
        self.assertEqual(1, probe.call_count)

    def test_pause_between_tls_addresses_prevents_next_probe(self):
        d = self.add()
        self.policy = domains.DomainPolicy(self.policy.managed_root, ("8.8.8.8", "1.1.1.1"))
        def first(*_):
            with transaction(self.path) as conn:
                conn.execute("UPDATE tenants SET status='suspended' WHERE id=?", (self.a["tenant_id"],))
            return self.now + 1000000
        probe = Mock(side_effect=first)
        self.assertEqual("STALE_CHECK", self.worker(d, ips=["8.8.8.8", "1.1.1.1"], probe=probe)["result"])
        self.assertEqual(1, probe.call_count)

    def test_challenge_reset_between_tls_addresses_prevents_next_probe(self):
        d = self.add()
        self.policy = domains.DomainPolicy(self.policy.managed_root, ("8.8.8.8", "1.1.1.1"))
        def first(*_):
            domains.reset_challenge(self.a["tenant_id"], self.a["id"], d["id"], self.secret, self.path, self.now)
            return self.now + 1000000
        probe = Mock(side_effect=first)
        self.assertEqual("STALE_CHECK", self.worker(d, ips=["8.8.8.8", "1.1.1.1"], probe=probe)["result"])
        self.assertEqual(1, probe.call_count)
        self.assertEqual("pending_verification", self.get(d)["status"])

    def test_proof_revocation_between_tls_addresses_prevents_next_probe(self):
        d = self.add()
        self.policy = domains.DomainPolicy(self.policy.managed_root, ("8.8.8.8", "1.1.1.1"))
        def first(*_):
            with transaction(self.path) as conn:
                conn.execute("UPDATE domain_checks SET proof_valid_until=? WHERE domain_id=?", (self.now, d["id"]))
            return self.now + 1000000
        probe = Mock(side_effect=first)
        self.assertEqual("STALE_CHECK", self.worker(d, ips=["8.8.8.8", "1.1.1.1"], probe=probe)["result"])
        self.assertEqual(1, probe.call_count)
        self.assertFalse(domains.tls_permission(d["hostname"], self.path, self.now))

    def test_reset_during_dns_prevents_first_tls_probe(self):
        d = self.add()
        def records(host, kind):
            if kind == "TXT":
                domains.reset_challenge(self.a["tenant_id"], self.a["id"], d["id"], self.secret, self.path, self.now)
                return [d["txt_value"]]
            return ["8.8.8.8"] if kind == "A" else []
        probe = Mock(return_value=self.now + 1000000)
        dns = Mock()
        dns.records.side_effect = records
        self.assertEqual("STALE_CHECK", domains.run_one(self.policy, self.path, self.now, dns, probe)["result"])
        probe.assert_not_called()

    def test_tls_probe_holds_no_database_read_or_write_lock(self):
        d = self.add()
        active_readers = []

        @contextmanager
        def observed_read(path):
            with read_connection(path) as conn:
                active_readers.append(conn)
                try:
                    yield conn
                finally:
                    active_readers.remove(conn)

        def probe(*_):
            self.assertEqual([], active_readers)
            added = self.add("second.customer.com")
            self.assertIsNotNone(added["id"])
            return self.now + 1000000

        with patch.object(domains, "read_connection", side_effect=observed_read):
            self.assertEqual("ACTIVE", self.worker(d, probe=probe)["result"])

    def test_normal_dual_stack_ingress_policy_remains_supported(self):
        policy = domains.DomainPolicy.configured({"DISTRIBUTION_MANAGED_DOMAIN": "shops.example.com",
            "DISTRIBUTION_INGRESS_IPS": "8.8.8.8,2606:4700:4700:0:0:0:0:1111"})
        self.assertEqual({"8.8.8.8", "2606:4700:4700::1111"}, set(policy.ingress_ips))
        d = self.add()
        self.policy = policy
        dns = Mock()
        dns.records.side_effect = lambda host, kind: [d["txt_value"]] if kind == "TXT" else ["8.8.8.8"] if kind == "A" else ["2606:4700:4700::1111"]
        probe = Mock(return_value=self.now + 1000000)
        self.assertEqual("ACTIVE", domains.run_one(policy, self.path, self.now, dns, probe)["result"])
        self.assertEqual(2, probe.call_count)

    def test_mixed_valid_and_special_dns_revokes_previous_proof(self):
        d = self.add()
        self.worker(d)
        self.schedule(d)
        probe = Mock(return_value=self.now + 1000000)
        self.assertEqual("DNS_TARGET_MISMATCH", self.worker(d, ips=["8.8.8.8", "224.0.0.1"], probe=probe)["result"])
        probe.assert_not_called()
        self.assertIsNone(self.get(d)["proof_valid_until"])
        self.assertFalse(domains.tls_permission(d["hostname"], self.path, self.now))

    def test_dns_mismatch_after_revocation_reports_stale_not_unsaved_failure(self):
        d = self.add()
        dns, probe = Mock(), Mock()

        def revoked_answer(host, kind):
            domains.detach_domain(self.a["tenant_id"], self.a["id"], d["id"], self.path)
            return ["old-txt-value"]

        dns.records.side_effect = revoked_answer
        result = domains.run_one(self.policy, self.path, self.now, dns, probe)
        self.assertEqual("STALE_CHECK", result["result"])
        self.assertEqual("detached", self.get(d)["status"])
        probe.assert_not_called()

    def test_dns_outage_after_revocation_reports_stale_not_unsaved_error(self):
        d = self.add()
        dns, probe = Mock(), Mock()

        def revoked_query(host, kind):
            domains.detach_domain(self.a["tenant_id"], self.a["id"], d["id"], self.path)
            raise domains.DNSUnavailable()

        dns.records.side_effect = revoked_query
        result = domains.run_one(self.policy, self.path, self.now, dns, probe)
        self.assertEqual("STALE_CHECK", result["result"])
        self.assertEqual("detached", self.get(d)["status"])
        probe.assert_not_called()

    def test_tls_error_after_revocation_reports_stale_not_pending_issuance(self):
        d = self.add()

        def revoked_probe(host, address):
            domains.detach_domain(self.a["tenant_id"], self.a["id"], d["id"], self.path)
            raise OSError("Synthetic TLS failure, no network")

        result = self.worker(d, probe=revoked_probe)
        self.assertEqual("STALE_CHECK", result["result"])
        self.assertEqual("detached", self.get(d)["status"])
        self.assertFalse(domains.tls_permission(d["hostname"], self.path, self.now))

    def test_dns_adapter_reassembles_txt_chunks_and_bounds_queries(self):
        import dns.rrset
        import dns.resolver
        record = dns.rrset.from_text("_pan-relay.customer.com", 300, "IN", "TXT", '"pan-" "verify=abc"')
        resolver = Mock()
        resolver.resolve.return_value = record
        with patch("dns.resolver.Resolver", return_value=resolver):
            self.assertEqual(["pan-verify=abc"], domains.PublicDNS().records("_pan-relay.customer.com", "TXT"))
            resolver.resolve.assert_called_with("_pan-relay.customer.com.", "TXT", search=False)
            self.assertEqual(5, resolver.lifetime)
            resolver.resolve.side_effect = dns.resolver.NXDOMAIN()
            self.assertEqual([], domains.PublicDNS().records("customer.com", "A"))
            resolver.resolve.side_effect = dns.resolver.LifetimeTimeout()
            with self.assertRaises(domains.DNSUnavailable):
                domains.PublicDNS().records("customer.com", "A")

    def test_tls_probe_uses_only_pinned_ip_and_hostname_validation(self):
        connection = MagicMock()
        tls = Mock()
        tls.getpeercert.return_value = {"notAfter":"Oct 20 12:00:00 2027 GMT"}
        context = MagicMock()
        context.wrap_socket.return_value.__enter__.return_value = tls
        with patch("src.services.domain_lifecycle_service.socket.create_connection", return_value=connection) as connect:
            with patch("src.services.domain_lifecycle_service.ssl.create_default_context", return_value=context):
                self.assertGreater(domains.certificate_expiry("shop.customer.com", "8.8.8.8"), 0)
                connect.assert_called_once_with(("8.8.8.8",443), timeout=8)
                context.wrap_socket.assert_called_once_with(connection.__enter__.return_value, server_hostname="shop.customer.com")
        with self.assertRaises(ValueError):
            domains.certificate_expiry("shop.customer.com", "127.0.0.1")

    def test_expired_certificate_never_becomes_active(self):
        d = self.add()
        for expiry in (self.now - 1, self.now + 100, True, "2099"):
            self.worker(d, probe=lambda *_: expiry)
            self.assertNotEqual("active", self.get(d)["status"])
            self.schedule(d)

    def test_secret_rotation_requires_explicit_challenge_reset(self):
        d = self.add()
        items = domains.list_domains(self.a["tenant_id"], self.a["id"], "rotated-" + self.secret, self.path)
        self.assertIsNone(next(item for item in items if item["id"] == d["id"])["txt_value"])
        new = domains.reset_challenge(self.a["tenant_id"], self.a["id"], d["id"], "rotated-" + self.secret, self.path, self.now)
        self.assertNotEqual(d["txt_value"], new["txt_value"])

    def test_domain_migration_required_and_idempotent(self):
        from src.db.distribution import require_initialized
        with transaction(self.path) as conn:
            conn.execute("DELETE FROM distribution_migrations WHERE version=5")
        self.code("DISTRIBUTION_NOT_INITIALIZED", require_initialized, self.path)
        migrate(self.path,"main.test")
        require_initialized(self.path)
        migrate(self.path,"main.test")
        with read_connection(self.path) as conn:
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_permission_http_loopback_only_and_fail_closed(self):
        d = self.add()
        self.worker(d)
        client = create_permission_app(self.path).test_client()
        with patch("src.services.domain_lifecycle_service.time.time", return_value=self.now):
            self.assertEqual(200, client.get("/internal/tls/permission", query_string={"domain":d["hostname"]}).status_code)
            self.assertEqual(403, client.get("/internal/tls/permission", query_string={"domain":d["hostname"]}, environ_overrides={"REMOTE_ADDR":"8.8.8.8"}).status_code)
            self.assertEqual(403, client.get("/internal/tls/permission?domain=a&domain=b").status_code)
            self.assertEqual(403, client.get("/internal/tls/permission?domain=unknown.com").status_code)
        with patch("src.services.domain_lifecycle_service.tls_permission", side_effect=sqlite3.OperationalError()):
            self.assertEqual(403, client.get("/internal/tls/permission?domain=anything.com").status_code)

    def test_agent_api_real_routes_csrf_scope_and_async_check(self):
        app = Flask(__name__)
        app.config.update(TESTING=True,DISTRIBUTION_ENABLED=True,DISTRIBUTION_DB_PATH=self.path,
                          DISTRIBUTION_SECRET=self.secret,DISTRIBUTION_MANAGED_DOMAIN=self.policy.managed_root,
                          DISTRIBUTION_INGRESS_IPS="8.8.8.8",DISTRIBUTION_COOKIE_SECURE=False)
        init_distribution(app)
        client = app.test_client()
        def request(method, route, **kw):
            return client.open("/agent-api/v1/" + route, method=method, base_url="https://main.test", **kw)
        response = request("POST", "sessions", json={"login_name":"agent.one","password":"test-password-2026"})
        csrf = response.json["data"]["csrf_token"]
        self.assertEqual(403, request("POST","domains",json={"hostname":"shop.customer.com"}).status_code)
        response = request("POST","domains",json={"hostname":"shop.customer.com"},headers={"X-Agent-CSRF":csrf})
        self.assertEqual(201, response.status_code)
        domain_id = response.json["data"]["id"]
        self.assertEqual(202, request("POST",f"domains/{domain_id}/verify",json={},headers={"X-Agent-CSRF":csrf}).status_code)
        self.assertEqual(200, request("GET","domains").status_code)
        self.assertEqual(200, request("DELETE",f"domains/{domain_id}",json={},headers={"X-Agent-CSRF":csrf}).status_code)
        self.assertEqual(404, client.get("/internal/tls/permission?domain=shop.customer.com",base_url="https://main.test").status_code)


if __name__ == "__main__":
    unittest.main()
