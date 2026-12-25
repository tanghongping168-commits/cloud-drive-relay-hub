"""Envelope rotation, isolation, recovery and operator command contracts."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import secrets
import sqlite3
import unittest
from unittest.mock import patch

import test_distribution_accounts as fixtures
from src.db.distribution import read_connection, transaction
from src.services import agent_account_service as accounts
from src.services.credential_rotation_service import rotate_page
from src.services.credential_vault import CredentialVault
from scripts.rotate_agent_credentials import main as rotate_cli


class DistributionCredentialRotationTests(unittest.TestCase):
    setUp = fixtures.DistributionAccountTests.setUp
    create = fixtures.DistributionAccountTests.create
    raw = fixtures.DistributionAccountTests.raw
    assertCode = fixtures.DistributionAccountTests.assertCode

    def target(self, *, omit_old=False):
        keys = {} if omit_old else dict(self.keys)
        keys["v2"] = base64.b64encode(secrets.token_bytes(32)).decode()
        return CredentialVault(keys, "v2")

    def rotate(self, target, **kwargs):
        return rotate_page(self.path, vault=target, now=1000, actor="ops:test", **kwargs)

    def test_dry_run_decrypts_but_changes_no_files_or_audit(self):
        account = self.create()
        before = self.raw(account["id"])
        with open(self.path, "rb") as stream:
            original = stream.read()
        report = self.rotate(self.target())
        self.assertEqual((1, 0), (report["eligible"], report["rotated"]))
        self.assertEqual(before, self.raw(account["id"]))
        with open(self.path, "rb") as stream:
            self.assertEqual(original, stream.read())

    def test_apply_preserves_generation_health_extra_and_plaintext(self):
        account = self.create(extra_data={"refresh_token": "isolated-private-token"})
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET is_valid=1,username='verified',provider_subject='official',total_space_bytes=100,left_space_bytes=50 WHERE id=?", (account["id"],))
        old = self.raw(account["id"])
        payload = self.vault.decrypt(old)
        target = self.target()
        report = self.rotate(target, apply=True)
        new = self.raw(account["id"])
        self.assertTrue(report["ok"])
        self.assertEqual(1, report["rotated"])
        self.assertEqual("v2", new["credential_key_version"])
        self.assertEqual(payload, target.decrypt(new))
        for key in old.keys() - {"credential", "credential_key_version"}:
            self.assertEqual(old[key], new[key], key)
        self.assertCode("CREDENTIAL_UNAVAILABLE", self.vault.decrypt, new)
        self.assertNotIn("isolated-private-token", json.dumps(report))
        self.assertEqual(0, self.rotate(target, apply=True)["rotated"])
        with read_connection(self.path) as conn:
            self.assertEqual(1, conn.execute("SELECT count(*) FROM distribution_audit WHERE action='account.key_rotated'").fetchone()[0])

    def test_main_plaintext_is_never_selected_or_modified(self):
        with transaction(self.path) as conn:
            identity = conn.execute("INSERT INTO cloud_accounts(tenant_id,cloud_name,account_name,credential) VALUES('MAIN','夸克网盘','main','main-private')").lastrowid
        self.create()
        before = self.raw(identity)
        self.assertEqual(1, self.rotate(self.target(), apply=True)["scanned"])
        self.assertEqual(before, self.raw(identity))

    def test_busy_account_skipped_then_resumable_without_overwriting(self):
        account = self.create()
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)", (account["id"], self.tenant, "busy-token", 1001))
        target = self.target()
        report = self.rotate(target, apply=True)
        self.assertFalse(report["ok"])
        self.assertEqual([account["id"]], report["busy"])
        self.assertEqual("v1", self.raw(account["id"])["credential_key_version"])
        report = rotate_page(self.path, vault=target, now=1001, apply=True)
        self.assertEqual(1, report["rotated"])

    def test_missing_old_key_and_corrupt_cipher_never_overwritten(self):
        account = self.create()
        before = self.raw(account["id"])
        report = self.rotate(self.target(omit_old=True), apply=True)
        self.assertFalse(report["ok"])
        self.assertEqual(before, self.raw(account["id"]))
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET credential='ag1:invalid' WHERE id=?", (account["id"],))
        report = self.rotate(self.target(), apply=True)
        self.assertEqual([{ "account_id": account["id"], "code": "CREDENTIAL_UNAVAILABLE"}], report["errors"])
        self.assertEqual("ag1:invalid", self.raw(account["id"])["credential"])

    def test_even_already_active_cipher_is_authenticated(self):
        account = self.create()
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET credential='ag1:invalid' WHERE id=?", (account["id"],))
        self.assertFalse(self.rotate(self.vault)["ok"])

    def test_paging_and_restart_are_idempotent(self):
        ids = [self.create()["id"] for _ in range(3)]
        target = self.target()
        first = self.rotate(target, apply=True, batch_size=2)
        self.assertEqual(ids[1], first["next_after"])
        second = self.rotate(target, apply=True, after=first["next_after"], batch_size=2)
        self.assertEqual(1, second["rotated"])
        self.assertIsNone(second["next_after"])
        self.assertEqual(3, self.rotate(target, apply=True)["unchanged"])

    def test_audit_failure_rolls_back_reencryption_for_that_account(self):
        account = self.create()
        before = self.raw(account["id"])
        with transaction(self.path) as conn:
            conn.execute("""CREATE TRIGGER fail_rotation_audit BEFORE INSERT ON distribution_audit
                WHEN NEW.action='account.key_rotated' BEGIN SELECT RAISE(ABORT,'isolated audit failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.rotate(self.target(), apply=True)
        self.assertEqual(before, self.raw(account["id"]))

    def test_manual_replacement_after_rotation_keeps_monotonic_generation(self):
        account = self.create()
        target = self.target()
        self.rotate(target, apply=True)
        accounts.update_account(self.tenant, account["id"], 1, {"credential": "new-cookie"}, self.actor, self.path, target)
        self.assertEqual(2, self.raw(account["id"])["credential_generation"])
        self.assertEqual("new-cookie", target.decrypt(self.raw(account["id"]))["credential"])

    def test_concurrent_manual_update_is_never_overwritten_by_rotation(self):
        account = self.create()
        target = self.target()
        with ThreadPoolExecutor(max_workers=2) as pool:
            rotation = pool.submit(self.rotate, target, apply=True)
            replacement = pool.submit(accounts.update_account, self.tenant, account["id"], 1,
                                      {"credential": "concurrent-new-cookie"}, self.actor, self.path, target)
            rotation.result()
            replacement.result()
        row = self.raw(account["id"])
        self.assertEqual(2, row["credential_generation"])
        self.assertEqual("concurrent-new-cookie", target.decrypt(row)["credential"])

    def test_concurrent_rotators_only_write_one_rotation_audit(self):
        self.create()
        target = self.target()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.rotate(target, apply=True), range(2)))
        self.assertEqual(1, sum(r["rotated"] for r in results))
        with read_connection(self.path) as conn:
            self.assertEqual(1, conn.execute("SELECT count(*) FROM distribution_audit WHERE action='account.key_rotated'").fetchone()[0])

    def test_invalid_arguments_do_not_write(self):
        for changes in ({"apply": 1}, {"after": -1}, {"batch_size": 51}, {"actor": "invalid\nactor"}):
            self.assertCode("INVALID_ARGUMENT", rotate_page, self.path, vault=self.vault, **changes)

    def test_cli_requires_backup_and_actor_and_never_overwrites_backup(self):
        account = self.create()
        target = self.target()
        backup = str(Path(self.directory.name) / "backup.db")
        env = {"DISTRIBUTION_CREDENTIAL_KEYS": json.dumps({k: base64.b64encode(v).decode() for k, v in target.keys.items()}),
               "DISTRIBUTION_CREDENTIAL_ACTIVE_KEY": "v2"}
        with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            rotate_cli(["--database", self.path, "--apply"])
        with patch.dict(os.environ, env), redirect_stdout(io.StringIO()):
            self.assertEqual(0, rotate_cli(["--database", self.path, "--apply", "--actor", "ops:test", "--backup", backup]))
            self.assertEqual(1, rotate_cli(["--database", self.path, "--apply", "--actor", "ops:test", "--backup", backup]))
        with closing(sqlite3.connect(backup)) as conn:
            self.assertEqual("v1", conn.execute("SELECT credential_key_version FROM cloud_accounts WHERE id=?", (account["id"],)).fetchone()[0])
        self.assertEqual("v2", self.raw(account["id"])["credential_key_version"])


if __name__ == "__main__":
    unittest.main()
