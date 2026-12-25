"""Exercise a saved task through the actual worker, database and read-only probe."""
import base64
from contextlib import contextmanager
import unittest
from unittest.mock import Mock, patch

import test_distribution_deliveries as delivery_fixtures
from test_remote_transfer_recovery import Response
from test_xunlei_source_completeness import page, source_client
from src.db import transfer_checkpoints, transfer_recovery
from src.db.distribution import read_connection, transaction
from src.services import remote_transfer_recovery_service, transfer_worker_service
from src.services.agent_account_service import transfer_account_client
from src.services.credential_vault import CredentialVault


class XunleiTaskRecoveryTests(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = delivery_fixtures.DistributionDeliveryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.path, self.now = fixture.path, 1001
        self.vault = CredentialVault({"v1": base64.b64encode(b"x" * 32).decode()}, "v1")
        account = fixture.accounts[fixture.owner]
        sealed, version = self.vault.encrypt(fixture.owner, account, 1, {"credential": "test", "extra_data": None})
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET cloud_name='迅雷网盘',provider_subject='subject-one',"
                         "credential=?,credential_key_version=? WHERE id=?", (sealed, version, account))
        ticket = fixture.ticket_for(cloud_name="迅雷网盘", source_url="https://pan.xunlei.com/s/source")
        self.delivery = fixture.receive(ticket=ticket)
        self.client, self.restore_ids = source_client([page(["one", "two"])])
        request = self.client._request_pan.side_effect

        def provider(method, url, **kwargs):
            result = request(method, url, **kwargs)
            if url.endswith("/share/restore"):
                result["restore_status"] = "RESTORE_START"
            return result

        self.client._request_pan.side_effect = provider
        self.client._wait_task = Mock(return_value=None)
        self.client.authenticated_user_id = "subject-one"
        self.client._get_captcha_token = Mock(return_value="synthetic-captcha")
        self.response = {"id": "save-task", "user_id": "subject-one", "type": "restore",
                         "phase": "PHASE_TYPE_COMPLETE", "progress": 100,
                         "params": {"share_id": "source", "trace_file_ids": {"one": "saved-one", "two": "saved-two"}}}

    @contextmanager
    def account(self, owner, account, *, path):
        with patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=self.client), \
             patch("src.services.agent_account_service.time.time", side_effect=lambda: self.now):
            with transfer_account_client(owner, account, path, vault=self.vault) as handle:
                yield handle

    def stop_after_restore(self):
        self.assertTrue(transfer_worker_service.run_one(self.path, clock=lambda: self.now, client_context=self.account,
                                                        checker=lambda _: {"state": "ok"}))
        with read_connection(self.path) as conn:
            self.job_id, status = conn.execute("SELECT id,status FROM transfer_jobs").fetchone()
            self.assertEqual("reconciliation", status)
            self.assertEqual(["save-task"], [row["evidence"]["task_id"] for row in transfer_checkpoints.listing(conn, self.job_id)])
        self.assertEqual(["one", "two"], self.restore_ids)

    def probe(self):
        self.now = 1002
        response = Response(self.response)
        session = Mock()
        session.request.return_value = response
        self.client.session.close()
        self.client.session = session
        self.client.store = Mock(side_effect=AssertionError("replay prohibited"))
        self.client.del_file = Mock(side_effect=AssertionError("delete prohibited"))
        self.assertTrue(remote_transfer_recovery_service.run_one(self.path, clock=lambda: self.now,
            client_context=self.account, settings={remote_transfer_recovery_service.SWITCH: "true"}))
        self.client.store.assert_not_called()
        self.client.del_file.assert_not_called()
        self.assertEqual(0, self.fixture.count("point_journals WHERE kind='capture'"))
        self.assertEqual(0, self.fixture.count("resources"))
        with read_connection(self.path) as conn:
            state = transfer_recovery.public(conn, self.job_id)
        return session, response, state

    def test_known_task_is_queried_once_and_yields_candidates_without_settlement(self):
        self.stop_after_restore()
        session, response, state = self.probe()
        session.request.assert_called_once()
        self.assertEqual(("GET", "https://api-pan.xunlei.com/drive/v1/tasks/save-task"), session.request.call_args.args)
        self.assertIs(session.request.call_args.kwargs["allow_redirects"], False)
        self.assertIs(session.request.call_args.kwargs["verify"], True)
        self.assertTrue(response.closed)
        self.assertEqual("manual", state["status"])
        self.assertEqual(["saved-one", "saved-two"], state["candidate_file_ids"])

    def test_other_account_task_never_becomes_candidate_evidence(self):
        self.stop_after_restore()
        self.response["user_id"] = "other-account"
        _, _, state = self.probe()
        self.assertEqual("QUERY_IDENTITY_MISMATCH", state["error_code"])
        self.assertEqual([], state["candidate_file_ids"])

    def test_other_source_task_never_becomes_candidate_evidence(self):
        self.stop_after_restore()
        self.response["params"]["share_id"] = "other-source"
        _, _, state = self.probe()
        self.assertEqual("QUERY_TASK_MISMATCH", state["error_code"])
        self.assertEqual([], state["candidate_file_ids"])

    def test_pending_task_retains_original_write_and_schedules_read_retry(self):
        self.stop_after_restore()
        self.response.update(phase="PHASE_TYPE_RUNNING", progress=45)
        _, _, state = self.probe()
        self.assertEqual("ready", state["status"])
        self.assertEqual("QUERY_TASK_PENDING", state["error_code"])
        self.assertGreater(state["next_probe_at"], self.now)

    def test_wrong_authenticated_identity_blocks_query_before_transport(self):
        self.stop_after_restore()
        self.client.authenticated_user_id = "other-account"
        session, _, state = self.probe()
        session.request.assert_not_called()
        self.assertEqual("QUERY_IDENTITY_UNPROVEN", state["error_code"])
