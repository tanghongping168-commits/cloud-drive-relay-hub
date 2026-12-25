"""Offline copy/restore must never overwrite the source or start remote work."""
from contextlib import closing
import base64
import hashlib
import importlib.util
from pathlib import Path
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from src.db.distribution import DistributionError,migrate,transaction
from src.db.wallets import credit_points,wallet_summary
from src.services.tenant_service import register_agent
from src.services.credential_vault import CredentialVault

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location("restore_rehearsal",ROOT/"scripts/distribution_restore_rehearsal.py")
restore=importlib.util.module_from_spec(spec);spec.loader.exec_module(restore)


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory(prefix="pan-restore-");self.addCleanup(self.directory.cleanup)
        self.source=Path(self.directory.name)/"backup.db"
        self.target=Path(self.directory.name)/"restored.db"
        with closing(sqlite3.connect(self.source)) as conn:
            conn.executescript((ROOT/"schema_sqlite.sql").read_text(encoding="utf-8"))
        migrate(self.source,"main.test")

    def test_restores_ledger_and_retains_source_without_launching_work(self):
        with patch("src.services.tenant_service.generate_password_hash",return_value="unused"):
            tenant=register_agent("restore.agent","isolated-pass-2026",secrets.token_hex(16),"shops.test","s"*50,path=self.source)["tenant_id"]
        credit_points(tenant,100,"restore-test","operator",path=self.source)
        digest=hashlib.sha256(self.source.read_bytes()).hexdigest()
        with patch("socket.create_connection",side_effect=AssertionError("no network")):
            report=restore.rehearse_restore(self.source,self.target)
        self.assertTrue(report["ok"])
        self.assertFalse(report["workers_started"])
        self.assertEqual(100,wallet_summary(tenant,self.target)["available"])
        self.assertEqual(digest,hashlib.sha256(self.source.read_bytes()).hexdigest())

    def test_existing_destination_and_in_place_source_refused(self):
        self.target.write_bytes(b"preserve me")
        with self.assertRaises(FileExistsError):restore.rehearse_restore(self.source,self.target)
        self.assertEqual(b"preserve me",self.target.read_bytes())
        with self.assertRaises(ValueError):restore.rehearse_restore(self.source,self.source)

    def test_missing_or_wrong_schema_source_not_created(self):
        absent=Path(self.directory.name)/"absent.db"
        with self.assertRaises(DistributionError):restore.rehearse_restore(absent,self.target)
        self.assertFalse(absent.exists());self.assertFalse(self.target.exists())
        with transaction(self.source) as conn:conn.execute("DELETE FROM distribution_migrations WHERE version=6")
        with self.assertRaises(DistributionError):restore.rehearse_restore(self.source,self.target)
        self.assertFalse(self.target.exists())

    def test_integrity_does_not_hide_foreign_key_damage(self):
        with closing(sqlite3.connect(self.source)) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("INSERT INTO distribution_outbox(id,tenant_id,event_type,aggregate_id,payload,created_at) VALUES('invalid','missing','shop.created','invalid','{}',1)")
            conn.commit()
        report=restore.rehearse_restore(self.source,self.target)
        self.assertFalse(report["ok"]);self.assertFalse(report["foreign_keys_ok"])
        self.assertTrue(self.target.exists())

    def test_only_retired_key_can_authenticate_restored_main_and_agent_credentials(self):
        keys = {version: base64.b64encode(secrets.token_bytes(32)).decode() for version in ("old", "new")}
        old_vault = CredentialVault(keys, "old")
        with patch("src.services.tenant_service.generate_password_hash", return_value="unused"):
            tenant = register_agent("restore.keys", "isolated-pass-2026", secrets.token_hex(16),
                                    "shops.test", "s" * 50, path=self.source)["tenant_id"]
        with transaction(self.source) as conn:
            for owner in ("MAIN", tenant):
                identity = conn.execute("""INSERT INTO cloud_accounts(tenant_id,cloud_name,account_name,credential)
                    VALUES(?,'夸克网盘','test account','')""", (owner,)).lastrowid
                cipher, version = old_vault.encrypt(owner, identity, 1, {"credential": "private-test", "extra_data": None})
                conn.execute("UPDATE cloud_accounts SET credential=?,credential_key_version=? WHERE id=?",
                             (cipher, version, identity))
        with patch.dict("os.environ", DISTRIBUTION_CREDENTIAL_ACTIVE_KEY="", DISTRIBUTION_CREDENTIAL_KEYS=""):
            unavailable = restore.rehearse_restore(self.source, self.target)
        self.assertEqual("keys_unavailable", unavailable["credential_status"])
        self.assertFalse(unavailable["ok"])
        missing_old_key = CredentialVault({"new": keys["new"]}, "new")
        bad = restore.rehearse_restore(self.source, self.target.with_name("bad-key.db"), vault=missing_old_key)
        self.assertTrue(bad["accounting_ok"])
        self.assertFalse(bad["ok"])
        self.assertEqual("authentication_failed", bad["credential_status"])
        verified = restore.rehearse_restore(self.source, self.target.with_name("verified.db"),
                                            vault=CredentialVault(keys, "new"))
        self.assertTrue(verified["ok"])
        self.assertEqual("verified", verified["credential_status"])
        self.assertNotIn("private-test", str(verified))

    def test_active_qr_envelope_must_authenticate_even_when_no_cloud_accounts_exist(self):
        import test_distribution_qr as fixtures
        fixture = fixtures.QRTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        qr = fixture.create()
        report = restore.rehearse_restore(fixture.path, self.target, vault=fixture.vault, clock=lambda: fixture.now)
        self.assertTrue(report["ok"])
        self.assertEqual("verified", report["credential_status"])
        for index, envelope in enumerate(("ag1:invalid", None)):
            with self.subTest(envelope=envelope):
                with transaction(fixture.path) as conn:
                    conn.execute("UPDATE agent_qr_authorizations SET sealed_state=? WHERE id=?", (envelope, qr["id"]))
                report = restore.rehearse_restore(fixture.path, self.target.with_name(f"corrupt-qr-{index}.db"),
                                                vault=fixture.vault, clock=lambda: fixture.now)
                self.assertFalse(report["ok"])
                self.assertEqual("authentication_failed", report["credential_status"])

    def test_legacy_main_account_requires_sealing_before_release_restore_passes(self):
        with transaction(self.source) as conn:
            conn.execute("""INSERT INTO cloud_accounts(cloud_name,account_name,credential)
                VALUES('夸克网盘','legacy account','test-plaintext')""")
        report = restore.rehearse_restore(self.source, self.target)
        self.assertFalse(report["ok"])
        self.assertEqual("main_migration_required", report["credential_status"])


if __name__=="__main__":unittest.main()
