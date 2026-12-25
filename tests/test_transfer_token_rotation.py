"""Real token exchange, credential CAS, adapter, worker and ledger; synthetic HTTP."""
import base64
from contextlib import ExitStack
import json
import multiprocessing
import secrets
import unittest
from unittest.mock import Mock, patch

import requests
import test_distribution_deliveries as fixtures
from src.clients.xunlei_client import XunleiPanClient, _XUNLEI_ACCESS_TOKEN_CACHE
from src.db.distribution import read_connection, transaction
from src.db import transfer_jobs as jobs
from src.services import agent_account_service as accounts
from src.services.credential_vault import CredentialVault
from src.services.transfer_worker_service import run_one

SOURCE = "https://pan.xunlei.com/s/source"
OWNED = "https://pan.xunlei.com/s/owned"
SUBJECT = "subject-123"


def auth_response(token="new-token", **changes):
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps({"access_token": "synthetic-access", "refresh_token": token,
                                   "user_id": SUBJECT, "expires_in": 3600, **changes}).encode()
    response.headers["Content-Type"] = "application/json"
    return response


def cloud_client(*, refresh_after_save=False, refresh_before_share=False):
    client = XunleiPanClient({"refresh_token": "old-token"})
    client._clean_ad_files_and_folders = Mock(return_value=["saved"])
    client.add_ad = Mock(return_value=False)

    def request(method, url, **values):
        if method == "GET" and url.endswith("/share"):
            return {"files": [{"id": "source-file", "name": "resource.mkv"}], "pass_code_token": "synthetic-pass"}
        if url.endswith("/share/restore"):
            return {"restore_task_id": "task-1"}
        if "/tasks/" in url:
            if refresh_after_save:
                _XUNLEI_ACCESS_TOKEN_CACHE.pop(client.refresh_token, None)
                if not client._get_access_token():
                    return None
            return {"id": "task-1", "progress": 100,
                    "params": {"trace_file_ids": {"source-file": "saved"}}}
        if method == "POST" and url.endswith("/share"):
            if refresh_before_share:
                _XUNLEI_ACCESS_TOKEN_CACHE.pop(client.refresh_token, None)
                if not client._get_access_token():
                    return None
            return {"share_url": OWNED}
        raise AssertionError("Unexpected synthetic cloud operation")

    client._request_pan = Mock(side_effect=request)
    return client


def _token_crash_worker(path, keys, active_key, phase, pipe, stopped):
    """Real spawned process; actual DB/encryption/worker, no live cloud I/O."""
    def checkpoint(current):
        if current == phase:
            pipe.send(current)
            stopped.wait(45)
            raise RuntimeError("Isolated crash checkpoint released")

    client = cloud_client()
    rotate, record = accounts._rotate_token, jobs.record_remote_result

    def rotated(*args, **kwargs):
        result = rotate(*args, **kwargs)
        if result:
            checkpoint("token_committed")
        return result

    def recorded(*args, **kwargs):
        result = record(*args, **kwargs)
        checkpoint("remote_done")
        return result

    try:
        with ExitStack() as guards:
            guards.enter_context(patch("requests.sessions.Session.request", side_effect=requests.ConnectionError("Isolated test")))
            guards.enter_context(patch("curl_cffi.requests.Session.request", side_effect=requests.ConnectionError("Isolated test")))
            guards.enter_context(patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=client))
            guards.enter_context(patch.object(CredentialVault, "configured", return_value=CredentialVault(keys, active_key)))
            guards.enter_context(patch("src.clients.xunlei_client.requests.post", return_value=auth_response()))
            guards.enter_context(patch.object(accounts, "_rotate_token", side_effect=rotated))
            guards.enter_context(patch.object(jobs, "record_remote_result", side_effect=recorded))
            run_one(path, clock=lambda: 1001, checker=lambda _: {"state": "ok", "file_count": 1})
            pipe.send("unexpected-completion")
    except BaseException as exc:
        pipe.send({"error_type": type(exc).__name__})
    finally:
        client.session.close()
        pipe.close()


class TransferTokenRotationTests(unittest.TestCase):
    def setUp(self):
        _XUNLEI_ACCESS_TOKEN_CACHE.clear()
        self.addCleanup(_XUNLEI_ACCESS_TOKEN_CACHE.clear)

    def scenario(self, *, main=False, refresh_after_save=False, refresh_before_share=False):
        fixture = fixtures.DistributionDeliveryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        vault = CredentialVault({"v1": base64.b64encode(secrets.token_bytes(32)).decode()}, "v1")
        owner = "MAIN" if main else fixture.owner
        account = fixture.accounts[owner]
        credential, version = ("old-token", None) if main else vault.encrypt(
            owner, account, 1, {"credential": "old-token", "extra_data": None})
        with transaction(fixture.path) as conn:
            if main:
                conn.execute("UPDATE cloud_accounts SET is_valid=0 WHERE tenant_id=?", (fixture.owner,))
            conn.execute("""UPDATE cloud_accounts SET cloud_name='迅雷网盘',credential=?,
                credential_key_version=?,provider_subject=? WHERE id=?""", (credential, version, SUBJECT, account))
        receipt = fixture.receive(ticket=fixture.ticket_for(source_url=SOURCE, cloud_name="迅雷网盘"))
        client = cloud_client(refresh_after_save=refresh_after_save, refresh_before_share=refresh_before_share)
        self.addCleanup(client.session.close)
        return fixture, vault, owner, account, receipt, client

    def work(self, fixture, vault, client, response=None):
        with patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=client), \
             patch.object(CredentialVault, "configured", return_value=vault), \
             patch("src.clients.xunlei_client.requests.post", side_effect=response or [auth_response()]) as post:
            self.assertTrue(run_one(fixture.path, clock=lambda: 1001, checker=lambda _: {"state": "ok", "file_count": 1}))
        return post

    def test_main_and_agent_refresh_before_first_write_keep_the_current_identity_and_deliver(self):
        for main in (False, True):
            with self.subTest(main=main):
                f, vault, owner, account, receipt, client = self.scenario(main=main)
                old = f.row("cloud_accounts", account)["credential"]
                self.work(f, vault, client)
                self.assertEqual(OWNED, f.row("deliveries", receipt["delivery_id"])["result_url"])
                row = f.row("cloud_accounts", account)
                self.assertEqual(1, row["credential_generation"])
                self.assertEqual(SUBJECT, row["provider_subject"])
                payload = json.loads(row["credential"]) if main else json.loads(vault.decrypt(row)["credential"])
                self.assertEqual("new-token", payload["refresh_token"])
                self.assertNotEqual(old, row["credential"])
                self.assertEqual((10, 0) if main else (9, 0), f.balance())
                self.assertEqual(0 if main else 1, f.count("point_journals WHERE kind='capture'"))
                self.assertEqual(1, f.count("distribution_audit WHERE action='account.token_rotated'"))
                self.assertEqual(1, f.count("transfer_remote_files"))
                self.assertEqual(0, f.count("agent_account_leases"))
                with read_connection(f.path) as conn:
                    self.assertEqual(1, conn.execute("SELECT credential_generation FROM transfer_remote_intents").fetchone()[0])

    def test_a_second_refresh_after_copy_does_not_invalidate_existing_intent_or_partial_receipts(self):
        f, vault, owner, account, receipt, client = self.scenario(refresh_after_save=True)
        self.work(f, vault, client, [auth_response(), auth_response("second-token")])
        self.assertEqual(OWNED, f.row("deliveries", receipt["delivery_id"])["result_url"])
        self.assertEqual((9, 0), f.balance())
        self.assertEqual(1, f.row("cloud_accounts", account)["credential_generation"])
        self.assertEqual(2, f.count("distribution_audit WHERE action='account.token_rotated'"))
        self.assertEqual(1, sum(call.args[1].endswith("/share/restore") for call in client._request_pan.call_args_list))

    def test_refresh_after_file_receipt_does_not_rewrite_or_invalidate_that_receipt(self):
        f, vault, owner, account, receipt, client = self.scenario(refresh_before_share=True)
        self.work(f, vault, client, [auth_response(), auth_response("second-token")])
        self.assertEqual(OWNED, f.row("deliveries", receipt["delivery_id"])["result_url"])
        self.assertEqual((9, 0), f.balance())
        self.assertEqual(1, f.count("transfer_remote_files"))
        with read_connection(f.path) as conn:
            self.assertEqual((1, SUBJECT, "saved"), tuple(conn.execute("""SELECT i.credential_generation,
                i.provider_subject,f.file_ref FROM transfer_remote_files f JOIN transfer_remote_intents i
                ON i.job_id=f.job_id""").fetchone()))
        self.assertEqual(2, f.count("distribution_audit WHERE action='account.token_rotated'"))

    def test_wrong_authenticated_subject_cannot_update_secret_or_call_cloud_mutations(self):
        f, vault, owner, account, receipt, client = self.scenario()
        before = f.row("cloud_accounts", account)
        self.work(f, vault, client, [auth_response(user_id="another-subject")])
        after = f.row("cloud_accounts", account)
        self.assertEqual(before["credential"], after["credential"])
        self.assertEqual(before["credential_generation"], after["credential_generation"])
        self.assertEqual(0, f.count("distribution_audit WHERE action='account.token_rotated'"))
        client._request_pan.assert_not_called()
        self.assertEqual((10, 0), f.balance())
        self.assertEqual(0, f.count("point_journals WHERE kind='capture'"))

    def test_wrong_cached_subject_cannot_skip_the_account_identity_check(self):
        f, vault, owner, account, receipt, client = self.scenario()
        _XUNLEI_ACCESS_TOKEN_CACHE["old-token"] = {"access_token": "wrong-user-access", "user_id": "another-subject",
                                                "authenticated_user_id": "another-subject", "expires_at": 2**40}
        post = self.work(f, vault, client)
        post.assert_not_called()
        client._request_pan.assert_not_called()
        self.assertNotIn("old-token", _XUNLEI_ACCESS_TOKEN_CACHE)
        self.assertEqual((10, 0), f.balance())

    def test_manual_replacement_during_refresh_is_not_overwritten(self):
        f, vault, owner, account, receipt, client = self.scenario()
        def replace(*args, **kwargs):
            accounts.update_account(owner, account, 1, {"credential": "manual-replacement"}, None, f.path, vault)
            return auth_response()
        self.work(f, vault, client, replace)
        row = f.row("cloud_accounts", account)
        self.assertEqual(2, row["credential_generation"])
        self.assertEqual("manual-replacement", vault.decrypt(row)["credential"])
        self.assertEqual(0, row["is_valid"])
        client._request_pan.assert_not_called()
        self.assertEqual((10, 0), f.balance())

    def test_subject_changed_in_db_during_refresh_cannot_be_silently_adopted(self):
        f, vault, owner, account, receipt, client = self.scenario()
        before = f.row("cloud_accounts", account)["credential"]
        def replace(*args, **kwargs):
            with transaction(f.path) as conn:
                conn.execute("UPDATE cloud_accounts SET provider_subject='different-binding' WHERE id=?", (account,))
            return auth_response()
        self.work(f, vault, client, replace)
        self.assertEqual(before, f.row("cloud_accounts", account)["credential"])
        client._request_pan.assert_not_called()

    def test_audit_failure_rolls_back_encrypted_secret_and_invalidates_access_cache(self):
        f, vault, owner, account, receipt, client = self.scenario()
        before = f.row("cloud_accounts", account)["credential"]
        with transaction(f.path) as conn:
            conn.execute("""CREATE TRIGGER reject_rotation BEFORE INSERT ON distribution_audit
                WHEN NEW.action='account.token_rotated' BEGIN SELECT RAISE(ABORT,'synthetic'); END""")
        self.work(f, vault, client)
        self.assertEqual(before, f.row("cloud_accounts", account)["credential"])
        self.assertEqual(1, f.row("cloud_accounts", account)["credential_generation"])
        self.assertNotIn("old-token", _XUNLEI_ACCESS_TOKEN_CACHE)
        client._request_pan.assert_not_called()
        self.assertEqual((10, 0), f.balance())

    def test_lost_lease_disabled_account_or_suspended_shop_cannot_commit_a_refresh(self):
        mutations = {
            "expired": "UPDATE agent_account_leases SET expires_at=0 WHERE account_id=?",
            "missing": "DELETE FROM agent_account_leases WHERE account_id=?",
            "replaced": "UPDATE agent_account_leases SET token='replacement-lease' WHERE account_id=?",
            "disabled": "UPDATE cloud_accounts SET is_active=0 WHERE id=?",
            "suspended": "UPDATE tenants SET status='suspended' WHERE id=(SELECT tenant_id FROM cloud_accounts WHERE id=?)",
        }
        for label, sql in mutations.items():
            with self.subTest(state=label):
                f, vault, owner, account, receipt, client = self.scenario()
                before = f.row("cloud_accounts", account)["credential"]
                def change(*args, **kwargs):
                    with transaction(f.path) as conn:
                        conn.execute(sql, (account,))
                    return auth_response()
                self.work(f, vault, client, change)
                self.assertEqual(before, f.row("cloud_accounts", account)["credential"])
                self.assertEqual(1, f.row("cloud_accounts", account)["credential_generation"])
                self.assertEqual(0, f.count("distribution_audit WHERE action='account.token_rotated'"))
                self.assertEqual(0, f.count("point_journals WHERE kind='capture'"))
                self.assertNotIn("old-token", _XUNLEI_ACCESS_TOKEN_CACHE)
                client._request_pan.assert_not_called()
                if label == "replaced":
                    with read_connection(f.path) as conn:
                        self.assertEqual("replacement-lease", conn.execute(
                            "SELECT token FROM agent_account_leases WHERE account_id=?", (account,)).fetchone()[0])

    def test_manual_replacement_can_rebind_an_unused_account_but_never_one_with_existing_resources(self):
        import test_distribution_accounts as account_fixtures
        for referenced in (False, True):
            with self.subTest(referenced=referenced):
                _XUNLEI_ACCESS_TOKEN_CACHE.clear()
                f = account_fixtures.DistributionAccountTests()
                f.setUp()
                self.addCleanup(f.doCleanups)
                account = f.create(cloud_name="迅雷网盘", credential="previous-token")
                with transaction(f.path) as conn:
                    conn.execute("UPDATE cloud_accounts SET provider_subject='previous-subject',is_valid=1 WHERE id=?", (account["id"],))
                    if referenced:
                        conn.execute("""INSERT INTO resources(name,share_link,cloud_name,account_id,tenant_id,
                            credential_generation) VALUES('test',?,'迅雷网盘',?,?,1)""", (OWNED, account["id"], f.tenant))
                f.update(account, {"credential": "old-token"})
                client = XunleiPanClient({"refresh_token": "old-token"})
                self.addCleanup(client.session.close)
                client._request_pan = Mock(return_value={"user": {"name": "synthetic"}})
                with patch("src.clients.xunlei_client.requests.post", return_value=auth_response()):
                    result = f.inspect(account, client)
                row = f.raw(account["id"])
                self.assertEqual(not referenced, result["verified"])
                self.assertEqual(2, row["credential_generation"])
                self.assertEqual("previous-subject" if referenced else SUBJECT, row["provider_subject"])
                if referenced:
                    self.assertEqual("old-token", f.vault.decrypt(row)["credential"])
                    client._request_pan.assert_not_called()
                else:
                    self.assertEqual("new-token", json.loads(f.vault.decrypt(row)["credential"])["refresh_token"])

    def kill_at(self, phase):
        f, vault, owner, account, receipt, client = self.scenario()
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        stopped = context.Event()
        keys = {name: base64.b64encode(value).decode() for name, value in vault.keys.items()}
        process = context.Process(target=_token_crash_worker,
                                  args=(f.path, keys, vault.active, phase, child, stopped))
        process.start()
        child.close()
        try:
            self.assertTrue(parent.poll(25), "Spawned worker must reach the durable boundary")
            self.assertEqual(phase, parent.recv())
            self.assertTrue(process.is_alive())
            row = f.row("cloud_accounts", account)
            self.assertEqual(1, row["credential_generation"])
            self.assertEqual("new-token", json.loads(vault.decrypt(row)["credential"])["refresh_token"])
            self.assertEqual((9, 1), f.balance())
            self.assertEqual(0, f.count("point_journals WHERE kind='capture'"))
            process.kill()
            process.join(10)
            self.assertFalse(process.is_alive())
            self.assertNotEqual(0, process.exitcode)
        finally:
            if process.is_alive():
                process.kill()
                process.join(10)
            parent.close()
            process.close()
        with read_connection(f.path) as conn:
            self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())
        return f, receipt

    def test_kill_after_token_commit_never_replays_an_uncertain_transfer_or_charges_late(self):
        f, receipt = self.kill_at("token_committed")
        no_cloud = Mock(side_effect=AssertionError("Uncertain writes must not be replayed"))
        self.assertFalse(run_one(f.path, clock=lambda: 1200, client_context=no_cloud))
        delivery = f.row("deliveries", receipt["delivery_id"])
        self.assertEqual("reconciliation", delivery["status"])
        self.assertIsNone(delivery["result_url"])
        self.assertEqual(0, f.count("transfer_remote_files"))
        self.assertEqual((9, 1), f.balance())
        jobs.recover_jobs(f.path, now=1901)
        self.assertEqual((10, 0), f.balance())
        self.assertEqual(0, f.count("point_journals WHERE kind='capture'"))
        no_cloud.assert_not_called()

    def test_kill_after_completed_result_resumes_settlement_once_without_another_transfer(self):
        f, receipt = self.kill_at("remote_done")
        no_cloud = Mock(side_effect=AssertionError("Completed result must not run the cloud adapter again"))
        self.assertTrue(run_one(f.path, clock=lambda: 1200, client_context=no_cloud,
                                checker=lambda _: {"state": "ok", "file_count": 1}))
        self.assertEqual(OWNED, f.row("deliveries", receipt["delivery_id"])["result_url"])
        self.assertEqual((9, 0), f.balance())
        self.assertEqual(1, f.count("point_journals WHERE kind='capture'"))
        self.assertEqual(1, f.count("resources"))
        self.assertEqual(1, f.count("distribution_audit WHERE action='account.token_rotated'"))
        self.assertFalse(run_one(f.path, clock=lambda: 1201, client_context=no_cloud))
        no_cloud.assert_not_called()


class TokenIdentityResponseTests(unittest.TestCase):
    def test_invalid_bound_identity_and_ambiguous_response_fields_never_persist(self):
        values = ({"user_id": "different"}, {"user_id": True}, {"user_id": []}, {"user_id": None},
                  {"user_id": SUBJECT, "sub": "different"}, {"access_token": True},
                  {"refresh_token": []}, {"expires_in": True}, {"expires_in": "invalid"})
        for changes in values:
            with self.subTest(fields=changes):
                _XUNLEI_ACCESS_TOKEN_CACHE.clear()
                client = XunleiPanClient({"refresh_token": "old-token"})
                client.expected_provider_subject = SUBJECT
                client.credential_update_handler = Mock(return_value=True)
                try:
                    with patch("src.clients.xunlei_client.requests.post", return_value=auth_response(**changes)):
                        self.assertEqual("", client._get_access_token())
                    client.credential_update_handler.assert_not_called()
                    self.assertNotIn("old-token", _XUNLEI_ACCESS_TOKEN_CACHE)
                finally:
                    client.session.close()
                    _XUNLEI_ACCESS_TOKEN_CACHE.clear()

    def test_http_failures_redirects_and_malformed_json_never_persist_or_follow_redirects(self):
        responses = []
        for status in (301, 302, 307, 401, 403, 429, 500, 503):
            response = auth_response()
            response.status_code = status
            responses.append(response)
        for body in ([], None, "not-an-object", {"data": []}, {}):
            response = auth_response()
            response._content = json.dumps(body).encode()
            responses.append(response)
        response = auth_response()
        response._content = b"not-json"
        responses.append(response)
        for response in responses:
            with self.subTest(status=response.status_code, body=response.content):
                client = XunleiPanClient({"refresh_token": "old-token"})
                client.credential_update_handler = Mock(return_value=True)
                try:
                    with patch("src.clients.xunlei_client.requests.post", return_value=response) as post:
                        self.assertEqual("", client._get_access_token())
                    self.assertFalse(post.call_args.kwargs["allow_redirects"])
                    client.credential_update_handler.assert_not_called()
                    self.assertEqual("old-token", client.refresh_token)
                    self.assertNotIn("old-token", _XUNLEI_ACCESS_TOKEN_CACHE)
                finally:
                    client.session.close()
                    _XUNLEI_ACCESS_TOKEN_CACHE.clear()

    def test_legacy_unbound_account_does_not_treat_credential_user_id_as_authentication_proof(self):
        client = XunleiPanClient({"refresh_token": "old-token", "user_id": "unverified-input"})
        client.credential_update_handler = Mock(return_value=True)
        self.addCleanup(client.session.close)
        self.addCleanup(_XUNLEI_ACCESS_TOKEN_CACHE.clear)
        with patch("src.clients.xunlei_client.requests.post", return_value=auth_response(user_id=None)):
            self.assertEqual("synthetic-access", client._get_access_token())
        self.assertEqual("", client.authenticated_user_id)
        self.assertEqual("unverified-input", client.user_id)
        client.credential_update_handler.assert_called_once_with("new-token", "old-token")
