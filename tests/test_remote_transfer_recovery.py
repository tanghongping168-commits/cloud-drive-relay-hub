"""Actual account leases, bounded HTTP transport and existing posting on temp DBs."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack, nullcontext
import importlib.util
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit


class Response:
    def __init__(self, data=None, *, status=200, raw=None):
        self.status_code, self.closed = status, False
        self.raw = json.dumps(data).encode() if raw is None else raw

    def iter_content(self, chunk_size):
        for index in range(0, len(self.raw), chunk_size):
            yield self.raw[index:index+chunk_size]

    def close(self):
        self.closed = True


def _query_child(path, phase, pipe):
    os.environ.update(PYTHON_DOTENV_DISABLED="1", SQLITE_DB_PATH=path, DISTRIBUTION_DB_PATH=path,
                      WERKZEUG_RUN_MAIN="false")
    def wait():
        pipe.send(phase)
        time.sleep(30)
        raise RuntimeError("Parent did not terminate isolated query")
    try:
        with ExitStack() as guards:
            guards.enter_context(patch("dotenv.load_dotenv", return_value=False))
            guards.enter_context(patch("src.configs.logging_setup.setup_logging"))
            guards.enter_context(patch("src.services.scheduler_service.start_scheduler"))
            guards.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("No live network")))
            from src.db import transfer_recovery as db
            from src.clients.quark_client import QuarkPanClient
            from src.services.agent_account_service import transfer_account_client
            from src.services.credential_vault import CredentialVault
            from src.services.remote_transfer_recovery_service import run_one, SWITCH
            client = object.__new__(QuarkPanClient)
            class Session:
                def request(self, method, url, **options):
                    route = urlsplit(url).path
                    if route == "/account/info": return Response({"data": {"user_id": "subject-one"}})
                    if route.endswith("/task"):
                        return Response({"status": 200, "data": {"status": 2, "task_id": "share-task", "share_id": "owned-share"}})
                    if route.endswith("/file/sort"):
                        return Response({"status": 200, "data": {"list": [{"fid": "owned-one"}, {"fid": "owned-two"}]}})
                    if route.endswith("/share/password"):
                        return Response({"status": 200, "data": {"share_url": "https://pan.quark.cn/s/recovered-share"}})
                    raise AssertionError("Unexpected isolated provider route")
                def close(self): pass
            client.session = Session()
            vault = CredentialVault({"v1": base64.b64encode(b"x"*32).decode()}, "v1")
            @contextmanager
            def context(owner, account, *, path):
                with transfer_account_client(owner, account, path=path, vault=vault) as handle:
                    yield handle
            finish = db.finish
            def after_post(*args, **kwargs):
                result = finish(*args, **kwargs)
                if phase == "after_post" and kwargs.get("result") is not None: wait()
                return result
            def checker(_):
                if phase == "before_post": wait()
                return {"state": "ok", "file_count": 2}
            guards.enter_context(patch("src.services.agent_account_service.time.time", return_value=1002))
            guards.enter_context(patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=client))
            guards.enter_context(patch.object(db, "finish", side_effect=after_post))
            run_one(path, clock=lambda: 1002, client_context=context, checker=checker, settings={SWITCH: "true"})
            pipe.send("unexpected completion")
    finally:
        pipe.close()


class RemoteTransferRecoveryTests(unittest.TestCase):
    def setUp(self):
        import test_distribution_deliveries as fixtures
        from src.db import transfer_checkpoints, transfer_jobs, transfer_recovery
        from src.db.distribution import read_connection, transaction
        from src.services import remote_transfer_recovery_service
        from src.services.credential_vault import CredentialVault
        self.receipts, self.jobs, self.probes = transfer_checkpoints, transfer_jobs, transfer_recovery
        self.service, self.read, self.transaction = remote_transfer_recovery_service, read_connection, transaction
        self.fixture = fixtures.DistributionDeliveryTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.path, self.now = self.fixture.path, 1002
        self.vault = CredentialVault({"v1": base64.b64encode(b"x"*32).decode()}, "v1")
        self.requests, self.responses = [], []
        self.task_state, self.task_mismatch, self.share_mismatch = 2, False, False
        self.identity, self.owned = "subject-one", ["owned-one", "owned-two"]
        self.hook, self.http_override, self.close_error = None, None, False
        self.health = {"state": "ok", "file_count": 2}
        self.sealed = self.vault.encrypt(self.fixture.owner, self.fixture.accounts[self.fixture.owner], 1,
                                        {"credential": "synthetic-private-cookie", "extra_data": None})

    def prepare(self, cloud="夸克网盘", phase="share_submitted", *, waiters=1, subject="subject-one"):
        from src.clients.quark_client import QuarkPanClient
        from src.clients.uc_client import UcPanClient
        self.cloud, self.host = cloud, "pan.quark.cn" if cloud == "夸克网盘" else "drive.uc.cn"
        with self.transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET cloud_name=?,provider_subject=?,credential=?,credential_key_version=? WHERE id=?",
                         (cloud, subject, *self.sealed, self.fixture.accounts[self.fixture.owner]))
        ticket = self.fixture.ticket_for(cloud_name=cloud, source_url="https://"+self.host+"/s/source-recovery")
        self.receipt = self.fixture.receive(ticket=ticket)
        self.additional = [self.fixture.receive(ticket=ticket) for _ in range(waiters-1)]
        self.job = self.jobs.claim_job(self.path, now=1001)
        self.jobs.mark_remote_started(self.job["id"], self.job["lease_token"], self.path, now=1001)
        for step in self.receipts.PHASES[:self.receipts.PHASES.index(phase)+1]:
            evidence = {"task_id": "save-task" if step in {"save_submitted", "saved"} else None if step == "share_prepared" else "share-task",
                        "file_ids": None if step == "save_submitted" else ["owned-one", "owned-two"],
                        "name": "isolated", "share_id": "owned-share" if step == "share_completed" else None}
            self.receipts.record(self.job["id"], self.job["lease_token"], step, evidence, self.path, now=1001)
        self.jobs.mark_uncertain(self.job["id"], self.job["lease_token"], self.path, now=1001)
        self.client = object.__new__(QuarkPanClient if cloud == "夸克网盘" else UcPanClient)
        owner = self
        class Session:
            def request(self, method, url, **options):
                route = urlsplit(url).path
                owner.requests.append((method, route, options))
                if owner.hook:
                    owner.hook(route)
                if owner.http_override:
                    value = owner.http_override(method, route, options)
                    if value is not None:
                        owner.responses.append(value)
                        return value
                if route == "/account/info":
                    data = {"data": {"user_id": owner.identity}}
                elif route.endswith("/task"):
                    task = options["params"]["task_id"]
                    data = {"status": 200, "data": {"task_id": "other" if owner.task_mismatch else task, "status": owner.task_state,
                        "share_id": "other-share" if owner.share_mismatch else "owned-share",
                        "save_as": {"save_as_top_fids": ["owned-one", "owned-two"]}}}
                elif route.endswith("/file/sort"):
                    data = {"status": 200, "data": {"list": [{"fid": fid} for fid in owner.owned]}}
                elif route.endswith("/share/password"):
                    owner.assertEqual("POST", method)
                    owner.assertEqual({"share_id": "owned-share"}, options["json"])
                    data = {"status": 200, "data": {"share_url": "https://"+owner.host+"/s/recovered-share", "pass_code": "a1b2"}}
                else:
                    raise AssertionError("Unexpected recovery operation: "+route)
                response = Response(data)
                owner.responses.append(response)
                return response

            def close(self):
                if owner.close_error:
                    raise OSError("synthetic-cookie-must-not-be-reflected")
        self.client.session = Session()
        self.client.store = Mock(side_effect=AssertionError("Recovery cannot store"))
        self.client.del_file = Mock(side_effect=AssertionError("Recovery cannot delete"))

    @contextmanager
    def context(self, tenant, account, *, path):
        from src.services.agent_account_service import transfer_account_client
        with patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=self.client), \
             patch("src.services.agent_account_service.time.time", side_effect=lambda: self.now):
            with transfer_account_client(tenant, account, path=path, vault=self.vault) as handle:
                yield handle

    def work(self, **changes):
        return self.service.run_one(self.path, clock=lambda: self.now, client_context=self.context,
            checker=lambda _: self.health, settings={self.service.SWITCH: "true"}, **changes)

    def state(self):
        with self.read(self.path) as conn:
            return self.probes.public(conn, self.job["id"])

    def assert_safe(self, balance=(9, 1)):
        self.assertEqual(balance, self.fixture.balance())
        self.client.store.assert_not_called()
        self.client.del_file.assert_not_called()
        self.assertTrue(all(r.closed for r in self.responses))
        for method, route, options in self.requests:
            self.assertIn(method, {"GET", "POST"})
            if method == "POST": self.assertTrue(route.endswith("/share/password"))
            self.assertIs(options["allow_redirects"], False)
            self.assertIs(options["verify"], True)
            self.assertIs(options["stream"], True)
        with self.read(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM agent_account_leases").fetchone()[0])
            self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_quark_query_to_resource_and_single_posting_uses_original_receipt(self):
        self.prepare()
        self.assertTrue(self.work())
        self.assertEqual("recovered", self.state()["status"])
        self.assertEqual("succeeded", self.fixture.row("deliveries", self.receipt["delivery_id"])["status"])
        self.assertEqual(1, self.fixture.count("point_journals WHERE kind='capture'"))
        self.assertEqual(1, self.fixture.count("resource_cleanup_proofs"))
        self.assertFalse(self.work())
        self.assert_safe((9, 0))

    def test_uc_query_preserves_password_and_original_multi_file_shape(self):
        self.prepare("UC网盘", "share_completed")
        self.health = {"state": "ok"}  # Existing UC detector does not report a count.
        self.assertTrue(self.work())
        delivery = self.fixture.row("deliveries", self.receipt["delivery_id"])
        self.assertIn("pwd=a1b2", delivery["result_url"])
        resource = self.fixture.row("resources", delivery["resource_id"])
        self.assertEqual(["owned-one", "owned-two"], json.loads(resource["file_id"]))
        self.assert_safe((9, 0))

    def test_multiple_waiters_share_one_query_but_each_frozen_delivery_is_charged(self):
        self.prepare(waiters=2)
        second = self.additional[0]
        self.assertTrue(self.work())
        self.assertEqual(2, self.fixture.count("point_journals WHERE kind='capture'"))
        self.assertEqual(1, self.fixture.count("resources"))
        self.assertEqual("succeeded", self.fixture.row("deliveries", second["delivery_id"])["status"])
        self.assert_safe((8, 0))

    def test_expired_success_is_registered_without_late_charge_or_overwriting_delivery(self):
        self.prepare()
        self.now = 2001
        self.assertTrue(self.work())
        self.assertEqual("failed", self.fixture.row("deliveries", self.receipt["delivery_id"])["status"])
        self.assertEqual("recovered", self.state()["status"])
        self.assertEqual(0, self.fixture.count("point_journals WHERE kind='capture'"))
        self.assertEqual(1, self.fixture.count("resource_cleanup_proofs"))
        self.assert_safe((10, 0))

    def test_pending_task_defers_without_partial_ids_or_duplicate_writes(self):
        self.prepare(); self.task_state = 1
        self.assertTrue(self.work())
        self.assertEqual(("ready", 1, []), (self.state()["status"], self.state()["attempts"], self.state()["candidate_file_ids"]))
        self.assertFalse(self.work())
        self.assertEqual(2, len(self.requests))
        self.assert_safe()

    def test_eight_pending_queries_are_bounded_and_never_charge(self):
        self.prepare(); self.task_state = 1
        for _ in range(8):
            self.assertTrue(self.work())
            self.now = self.state()["next_probe_at"]
        self.assertEqual(("manual", 8), (self.state()["status"], self.state()["attempts"]))
        self.assertFalse(self.work())
        self.assertEqual(16, len(self.requests))
        self.assert_safe((10, 0))

    def test_provider_failure_with_leftover_share_id_does_not_trigger_fallback(self):
        self.prepare(); self.task_state = 3
        self.work()
        self.assertEqual("QUERY_TASK_FAILED", self.state()["error_code"])
        self.assertEqual(self.job["id"], self.fixture.row("deliveries", self.receipt["delivery_id"])["transfer_job_id"])
        self.assertEqual(2, len(self.requests))
        self.assert_safe()

    def test_task_or_share_id_mismatch_is_not_success(self):
        self.prepare(phase="share_completed"); self.task_mismatch = True
        self.work(); self.assertEqual("QUERY_TASK_MISMATCH", self.state()["error_code"])
        self.assert_safe()

    def test_completed_share_id_mismatch_is_not_success(self):
        self.prepare(phase="share_completed"); self.share_mismatch = True
        self.work(); self.assertEqual("QUERY_SHARE_MISMATCH", self.state()["error_code"])
        self.assert_safe()

    def test_lost_current_identity_stops_before_any_network(self):
        self.prepare()
        with self.transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET provider_subject=NULL WHERE id=?", (self.job["account_id"],))
        self.work()
        self.assertEqual("INVALID_CHECKPOINT", self.state()["error_code"])
        self.assertEqual([], self.requests)
        self.assert_safe()

    def test_missing_original_subject_is_not_replaced_by_a_later_identity(self):
        self.prepare(subject=None)
        self.work()
        self.assertEqual("QUERY_IDENTITY_UNPROVEN",self.state()["error_code"])
        self.assertEqual([],self.requests)
        self.assert_safe()

    def test_live_account_identity_mismatch_stops_before_task_query(self):
        self.prepare(); self.identity = "another-account"
        self.work(); self.assertEqual("QUERY_IDENTITY_MISMATCH", self.state()["error_code"])
        self.assertEqual(1, len(self.requests))
        self.assert_safe()

    def test_missing_owned_file_is_not_treated_as_a_complete_share(self):
        self.prepare(); self.owned = ["owned-one"]
        self.work(); self.assertEqual("QUERY_FILES_NOT_OWNED", self.state()["error_code"])
        self.assertEqual(3, len(self.requests))
        self.assert_safe()

    def test_save_only_completion_identifies_candidates_but_never_creates_a_share(self):
        self.prepare(phase="save_submitted")
        self.work(); self.assertEqual("QUERY_ORPHAN_CANDIDATES", self.state()["error_code"])
        self.assertEqual(["owned-one", "owned-two"], self.state()["candidate_file_ids"])
        self.assertEqual(0, self.fixture.count("resources"))
        self.assert_safe()

    def test_unknown_share_submission_does_not_invent_absence_or_repeat_submission(self):
        self.prepare(phase="share_prepared")
        self.work(); self.assertEqual("QUERY_SHARE_UNKNOWN", self.state()["error_code"])
        self.assertFalse(any(route.endswith("/task") for _, route, _ in self.requests))
        self.assert_safe()

    def test_disabled_flag_does_not_open_or_create_a_database(self):
        missing = Path(self.fixture.directory.name)/"missing.db"
        self.assertFalse(self.service.run_one(missing, settings={self.service.SWITCH: "false"}))
        self.assertFalse(missing.exists())

    def test_invalid_flag_and_unpatched_native_runtime_stop_before_db_access(self):
        missing = Path(self.fixture.directory.name)/"missing.db"
        from src.db.distribution import DistributionError
        for value in (True, [], "yes", "TRUE"):
            with self.assertRaises(DistributionError):
                self.service.run_one(missing, settings={self.service.SWITCH: value})
        with patch("src.utils.sqlite_runtime.require_wal_reset_fix", side_effect=RuntimeError("old runtime")), self.assertRaises(RuntimeError):
            self.service.run_one(missing, settings={self.service.SWITCH: "true"})
        self.assertFalse(missing.exists())

    def test_account_generation_change_before_query_is_not_claimed(self):
        self.prepare()
        with self.transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET credential_generation=2 WHERE id=?", (self.job["account_id"],))
        self.assertFalse(self.work())
        self.assertEqual([], self.requests)

    def test_account_change_after_task_reply_fences_subsequent_io_and_posting(self):
        self.prepare()
        def hook(route):
            if route.endswith("/task"):
                with self.transaction(self.path) as conn:
                    conn.execute("UPDATE cloud_accounts SET is_active=0 WHERE id=?", (self.job["account_id"],))
        self.hook = hook
        self.work(); self.assertEqual("manual", self.state()["status"])
        self.assertEqual(2, len(self.requests))
        self.assert_safe()

    def test_account_lease_loss_during_health_check_prevents_late_posting(self):
        self.prepare()
        def checker(_):
            with self.transaction(self.path) as conn:
                conn.execute("DELETE FROM agent_account_leases WHERE account_id=?", (self.job["account_id"],))
            return self.health
        self.service.run_one(self.path, clock=lambda: self.now, client_context=self.context, checker=checker,
                             settings={self.service.SWITCH: "true"})
        self.assertEqual("manual", self.state()["status"])
        self.assert_safe()

    def test_concurrent_trusted_main_fallback_cannot_be_overwritten_by_late_query(self):
        self.prepare()
        def hook(route):
            if route.endswith("/task"):
                self.jobs.resolve_uncertain(self.job["id"], "operator:test", confirmed_failure=True,
                                            path=self.path, now=self.now)
        self.hook = hook
        self.work()
        delivery = self.fixture.row("deliveries", self.receipt["delivery_id"])
        self.assertNotEqual(self.job["id"], delivery["transfer_job_id"])
        self.assertEqual("MAIN", self.fixture.row("transfer_jobs", delivery["transfer_job_id"])["owner_tenant_id"])
        self.assertEqual(0, self.fixture.count("resources"))
        self.assert_safe((10, 0))

    def test_locked_wallet_remains_an_operator_obligation_without_duplicate_capture(self):
        self.prepare()
        with self.transaction(self.path) as conn:
            conn.execute("UPDATE wallets SET locked_reason='isolated lock' WHERE tenant_id=?", (self.fixture.owner,))
        self.work(); self.assertEqual("SETTLEMENT_PENDING", self.state()["error_code"])
        self.assertEqual("reconciliation", self.fixture.row("transfer_jobs", self.job["id"])["status"])
        self.assertEqual(1, self.fixture.count("resources"))
        self.assert_safe()

    def test_session_close_error_does_not_discard_already_committed_recovery(self):
        self.prepare(); self.close_error = True
        self.work(); self.assertEqual("recovered", self.state()["status"])
        self.assert_safe((9, 0))

    def test_redirect_and_oversized_or_non_json_responses_are_closed_not_followed(self):
        self.prepare()
        self.http_override = lambda *args: Response(raw=b"redirect-secret", status=302)
        self.work(); self.assertEqual("QUERY_HTTP_ERROR", self.state()["error_code"])
        self.assertEqual(1, len(self.requests)); self.assert_safe()

    def test_oversized_body_is_bounded_before_parsing_or_posting(self):
        self.prepare(); self.http_override = lambda *args: Response(raw=b"x"*(self.service.MAX_BODY+1))
        self.work(); self.assertEqual("QUERY_RESPONSE_LIMIT", self.state()["error_code"])
        self.assert_safe()

    def test_non_json_response_is_not_interpreted_as_authenticated_account(self):
        self.prepare(); self.http_override = lambda *args: Response(raw=b"<html>secret</html>")
        self.work(); self.assertEqual("QUERY_RESPONSE_INVALID", self.state()["error_code"])
        self.assert_safe()

    def test_transport_failure_defers_with_generic_error_without_marking_account_invalid(self):
        self.prepare()
        def fail(*args): raise OSError("synthetic-cookie-do-not-log")
        self.http_override = fail
        self.work(); self.assertEqual("QUERY_TRANSPORT_ERROR", self.state()["error_code"])
        self.assertEqual(1, self.fixture.row("cloud_accounts", self.job["account_id"])["is_valid"])
        self.assertNotIn("cookie", json.dumps(self.state()))
        self.assert_safe()

    def test_unverified_or_empty_share_never_settles(self):
        self.prepare(); self.health = {"state": "uncertain", "file_count": 2}
        self.work(); self.assertEqual("QUERY_SHARE_UNVERIFIED", self.state()["error_code"])
        self.assert_safe()

    def test_final_transaction_failure_rolls_back_resource_money_and_recovery_status(self):
        self.prepare()
        with self.transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER reject_recovery_audit BEFORE INSERT ON distribution_audit WHEN NEW.action='job.remote_recovered' BEGIN SELECT RAISE(ABORT,'isolated'); END")
        self.work()
        self.assertEqual(0, self.fixture.count("resources"))
        self.assertEqual(0, self.fixture.count("point_journals WHERE kind='capture'"))
        self.assertEqual("reconciliation", self.fixture.row("transfer_jobs", self.job["id"])["status"])
        self.assert_safe()
        with self.transaction(self.path) as conn:
            conn.execute("DROP TRIGGER reject_recovery_audit")
        self.now = self.state()["next_probe_at"]
        self.work(); self.assertEqual("recovered", self.state()["status"])
        self.assertEqual(1, self.fixture.count("point_journals WHERE kind='capture'"))
        self.assert_safe((9, 0))

    def test_normal_inflight_job_prevents_recovery_claim_when_global_capacity_is_full(self):
        self.prepare()
        ticket = self.fixture.ticket_for(source_url="https://"+self.host+"/s/normal-inflight")
        self.fixture.receive(ticket=ticket)
        with patch.dict(os.environ, {"DISTRIBUTION_RUNNING_GLOBAL": "1"}):
            self.assertIsNotNone(self.jobs.claim_job(self.path, now=self.now))
            self.assertIsNone(self.probes.claim(self.path, now=self.now))

    def test_file_scan_is_bounded_and_does_not_publish_a_partial_inventory(self):
        self.prepare()
        self.owned = ["unrelated-"+str(i) for i in range(100)]
        self.work(); self.assertEqual("QUERY_FILE_SCAN_LIMIT", self.state()["error_code"])
        self.assertEqual(22, len(self.requests))
        self.assertEqual([], self.state()["candidate_file_ids"])
        self.assert_safe()

    def test_query_deadline_stops_before_sending_any_request(self):
        self.prepare()
        self.work(monotonic=Mock(side_effect=[0, 61]))
        self.assertEqual("QUERY_TIME_BUDGET", self.state()["error_code"])
        self.assertEqual([], self.requests)
        self.assert_safe()

    def test_deadline_during_streaming_closes_response_and_preserves_retry(self):
        self.prepare()
        self.work(monotonic=Mock(side_effect=[0, 0, 61]))
        self.assertEqual(("ready", "QUERY_TIME_BUDGET"), (self.state()["status"], self.state()["error_code"]))
        self.assertEqual(1, len(self.requests))
        self.assert_safe()

    def test_main_operator_view_is_stale_and_busy_as_soon_as_a_probe_is_claimed(self):
        from src.services import distribution_recovery_service as ui
        from src.db.distribution import DistributionError
        self.prepare()
        secret = "recovery-operator-"+"s"*40
        with patch("src.services.distribution_recovery_service.time.time", return_value=self.now):
            before = ui.case_detail("transfer", self.job["id"], secret, self.path)
            self.assertIsNotNone(self.probes.claim(self.path, now=self.now))
            current = ui.case_detail("transfer", self.job["id"], secret, self.path)
        self.assertNotEqual(before["expected"], current["expected"])
        self.assertTrue(current["account_busy"])
        data = {"expected": current["expected"], "confirmation": self.job["id"], "reviewed": True,
                "outcome": "failure", "evidence": None, "reason": "isolated check"}
        with self.assertRaises(DistributionError) as caught:
            ui.reconcile_case("transfer", self.job["id"], data, secret, "admin:test", "k"*32, self.path, self.now)
        self.assertEqual("ACCOUNT_BUSY", caught.exception.code)

    def test_main_http_probe_projection_is_private_no_store_and_has_no_internal_tokens(self):
        from flask import Flask
        from src.routes.agent_routes import init_distribution
        self.prepare(); self.task_state = 1; self.work()
        app = Flask(__name__)
        app.config.update(TESTING=True, DISTRIBUTION_ENABLED=True, DISTRIBUTION_DB_PATH=self.path,
                          DISTRIBUTION_SECRET="operator-secret-"+"s"*40, DISTRIBUTION_COOKIE_SECURE=False)
        init_distribution(app); client = app.test_client()
        endpoint = "/admin/api/distribution/recovery/transfer/"+self.job["id"]
        self.assertEqual(401, client.get(endpoint, base_url="http://main.test").status_code)
        client.set_cookie("token", "isolated-token", domain="main.test")
        with patch("src.utils.auth_utils.validate_jwt_token", return_value={"sub": "admin"}):
            response = client.get(endpoint, base_url="http://main.test")
        self.assertEqual(200, response.status_code)
        self.assertEqual("no-store", response.headers["Cache-Control"])
        self.assertEqual(self.state(), response.json["data"]["remote_probe"])
        self.assertNotRegex(response.get_data(as_text=True), "synthetic|provider_subject|recovery_token|snapshot_digest|lease_token|share_url")

    def test_inconsistent_receipt_history_is_quarantined_before_network(self):
        self.prepare()
        bad = {"task_id": "different-task", "file_ids": ["owned-one", "owned-two"], "name": "isolated", "share_id": "owned-share"}
        with self.transaction(self.path) as conn:
            conn.execute("INSERT INTO transfer_checkpoints VALUES(?,?,?,?,?,?,?)",
                         (self.job["id"], "share_completed", self.fixture.owner, self.job["account_id"], 1, json.dumps(bad), 1001))
        self.assertFalse(self.work())
        self.assertEqual("INVALID_CHECKPOINT", self.state()["error_code"])
        self.assertEqual([], self.requests)
        self.assert_safe()

    def test_root_membership_can_be_proven_on_a_later_bounded_page(self):
        self.prepare()
        def page(method, route, options):
            if route.endswith("/file/sort") and options["params"]["_page"] == 1:
                return Response({"status": 200, "data": {"list": [{"fid": "unrelated-"+str(i)} for i in range(100)]}})
        self.http_override = page
        self.work(); self.assertEqual("recovered", self.state()["status"])
        self.assert_safe((9, 0))

    def test_wrong_provider_result_host_is_never_fetched_or_posted(self):
        self.prepare()
        def wrong_url(method, route, options):
            if route.endswith("/share/password"):
                return Response({"status": 200, "data": {"share_url": "https://127.0.0.1/private"}})
        self.http_override = wrong_url
        self.work(); self.assertEqual("QUERY_RESULT_INVALID", self.state()["error_code"])
        self.assert_safe()

    def test_parallel_claims_get_one_lease_and_expired_query_is_fenced(self):
        self.prepare()
        with ThreadPoolExecutor(max_workers=4) as pool:
            claimed = list(pool.map(lambda _: self.probes.claim(self.path, now=self.now), range(8)))
        self.assertEqual(1, sum(item is not None for item in claimed))
        original = next(item for item in claimed if item)
        self.now += 181
        self.assertIsNone(self.probes.claim(self.path, now=self.now))
        self.now += 31
        next_job = self.probes.claim(self.path, now=self.now)
        self.assertIsNotNone(next_job)
        from src.db.distribution import DistributionError
        with self.assertRaises(DistributionError):
            self.probes.finish(original, "OLD", self.path, now=self.now)
        self.assertNotEqual(original["recovery_token"], next_job["recovery_token"])

    def test_recovery_and_normal_jobs_share_the_same_owner_concurrency_budget(self):
        self.prepare()
        ticket = self.fixture.ticket_for(source_url="https://"+self.host+"/s/another-source")
        self.fixture.receive(ticket=ticket)
        query = self.probes.claim(self.path, now=self.now)
        self.assertIsNotNone(query)
        self.assertIsNone(self.jobs.claim_job(self.path, now=self.now))
        self.probes.finish(query, "MANUAL", self.path, now=self.now)
        self.assertIsNotNone(self.jobs.claim_job(self.path, now=self.now))

    def test_explicit_v12_upgrade_preserves_populated_receipts_and_backup(self):
        from scripts.migrate_distribution import backup_database
        from src.db.distribution import migrate, require_initialized, DistributionError
        self.prepare()
        with self.transaction(self.path) as conn:
            conn.execute("DROP TABLE transfer_recovery_checks")
            conn.execute("DELETE FROM distribution_migrations WHERE version=13")
            before = [tuple(r) for r in conn.execute("SELECT * FROM transfer_checkpoints ORDER BY phase")]
        backup = Path(self.fixture.directory.name)/"before-v13.db"
        backup_database(self.path, backup)
        with self.assertRaises(DistributionError): self.work()
        migrate(self.path, "main.test"); migrate(self.path, "main.test"); require_initialized(self.path)
        with self.read(self.path) as conn, self.read(backup) as old:
            self.assertEqual(before, [tuple(r) for r in conn.execute("SELECT * FROM transfer_checkpoints ORDER BY phase")])
            self.assertEqual(before, [tuple(r) for r in old.execute("SELECT * FROM transfer_checkpoints ORDER BY phase")])
            self.assertIsNone(old.execute("SELECT name FROM sqlite_master WHERE name='transfer_recovery_checks'").fetchone())
        self.work(); self.assert_safe((9, 0))

    def kill_query(self, phase):
        self.prepare()
        with self.read(self.path) as conn:
            conn.execute("PRAGMA query_only=OFF")
            self.assertEqual("wal", conn.execute("PRAGMA journal_mode=WAL").fetchone()[0])
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        process = context.Process(target=_query_child, args=(self.path, phase, child), name="isolated-remote-query")
        process.start(); child.close()
        try:
            self.assertTrue(parent.poll(25), "No query checkpoint from isolated process")
            self.assertEqual(phase, parent.recv())
            self.assertTrue(process.is_alive())
            expected = (9, 0) if phase == "after_post" else (9, 1)
            self.assertEqual(expected, self.fixture.balance())
            process.kill(); process.join(15)
            self.assertFalse(process.is_alive())
        finally:
            if process.is_alive(): process.kill(); process.join(15)
            parent.close()
            if not process.is_alive(): process.close()

    def test_kill_after_query_before_posting_reclaims_lease_and_charges_once(self):
        self.kill_query("before_post")
        self.now = 1303
        self.assertFalse(self.work())
        self.now += 31
        self.assertTrue(self.work())
        self.assertEqual(1, self.fixture.count("point_journals WHERE kind='capture'"))
        self.assert_safe((9, 0))

    def test_kill_after_posting_does_not_query_or_charge_again(self):
        self.kill_query("after_post")
        self.now = 1303
        self.assertFalse(self.work())
        self.assertEqual([], self.requests)
        self.assertEqual((9, 0), self.fixture.balance())
        self.assertEqual(1, self.fixture.count("point_journals WHERE kind='capture'"))
        with self.read(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM agent_account_leases WHERE expires_at>?", (self.now,)).fetchone()[0])
            self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])


class DeliveryRecoveryLoopTests(unittest.TestCase):
    def test_cold_import_does_not_capture_mocked_clocks_as_persistent_defaults(self):
        from src.services import remote_transfer_recovery_service as original
        spec = importlib.util.spec_from_file_location("isolated_recovery_clock_import", original.__file__)
        module = importlib.util.module_from_spec(spec)
        first_time, first_monotonic = Mock(return_value=1), Mock(return_value=2)
        with patch("time.time", first_time), patch("time.monotonic", first_monotonic):
            spec.loader.exec_module(module)
        def probe(job, handle, path, clock, monotonic, checker):
            self.assertIsNot(clock, first_time)
            self.assertIsNot(monotonic, first_monotonic)
            self.assertIs(clock, time.time)
            self.assertIs(monotonic, time.monotonic)
        with patch.object(module.recovery, "claim", return_value={"owner_tenant_id": "isolated", "account_id": 1}), \
             patch.object(module, "_probe", side_effect=probe), \
             patch("src.utils.sqlite_runtime.require_wal_reset_fix"), patch("src.db.distribution.require_initialized"):
            self.assertTrue(module.run_one("unused", client_context=lambda *a, **kw: nullcontext(None),
                                          settings={module.SWITCH: "true"}))

    def exercise(self, enabled, stop_after_delivery=False):
        import run_delivery_worker
        class Stop:
            stopped = False
            def is_set(self): return self.stopped
            def set(self): self.stopped = True
            def wait(self, _): self.set()
        stopped = Stop()
        def delivery():
            if stop_after_delivery: stopped.set()
            return True
        with patch.dict(os.environ, {"DISTRIBUTION_ENABLED": "true", "DISTRIBUTION_REMOTE_RECOVERY_ENABLED": str(enabled).lower()}), \
             patch("dotenv.load_dotenv"), patch("src.db.distribution.require_initialized"), \
             patch("run_delivery_worker.signal.signal"), patch("run_delivery_worker.threading.Event", return_value=stopped), \
             patch("src.services.transfer_worker_service.run_one", side_effect=delivery), \
             patch("src.services.shop_metadata_service.prune_expired", return_value={"tickets_deleted": 0, "visitors_deleted": 0}), \
             patch("src.services.remote_transfer_recovery_service.run_one") as probe, \
             patch("run_delivery_worker.time.monotonic", side_effect=iter([0, 0, 100, 100, 100, 100, 100])):
            run_delivery_worker.main()
        return probe.call_count

    def test_enabled_loop_queries_without_a_new_scheduler(self):
        self.assertEqual(1, self.exercise(True))

    def test_disabled_loop_does_not_query(self):
        self.assertEqual(0, self.exercise(False))

    def test_stop_after_delivery_does_not_start_another_remote_query(self):
        self.assertEqual(0, self.exercise(True, True))
