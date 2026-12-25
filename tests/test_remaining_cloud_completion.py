"""Actual mobile/Xunlei completion paths, synthetic transport and temporary DBs."""
from contextlib import contextmanager
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.clients.caiyun_client import CaiyunPanClient
from src.clients.caiyun_protocol import TASK_PATH, TRANSFER_PATH
from src.clients.xunlei_client import XunleiPanClient


class MobileTaskCompletionTests(unittest.TestCase):
    def client(self, task):
        client = object.__new__(CaiyunPanClient)
        client.account = "synthetic-account"
        client._parse_share_url = Mock(return_value=("source", None))
        client._request_share_api = Mock(side_effect=[
            {"code": "0", "success": True, "data": {"taskID": "save-task"}}, task])
        return client

    def response(self, status, **fields):
        return {"code": "0", "success": True, "data": {"queryBatchOprTaskDetailRes": {
            "batchOprTask": {"taskStatus": status, **fields}}}}

    def transfer(self, client):
        with patch("src.clients.caiyun_client.time.sleep"):
            return client._transfer("https://yun.139.com/shareweb/#/w/i/source", "/",
                                    [{"coID": "source-file", "path": "/source-file"}], {})

    def test_partial_success_is_not_full_completion_even_with_success_result_code(self):
        client = self.client(self.response("PartialSucceed", taskResultCode="1"))
        self.assertFalse(self.transfer(client))
        self.assertEqual(2, client._request_share_api.call_count)

    def test_explicit_failure_cannot_be_overridden_by_success_result_code(self):
        for state in ("Failed", "PartialSucceed"):
            with self.subTest(state=state):
                self.assertFalse(self.transfer(self.client(self.response(state, taskResultCode=1))))

    def test_only_existing_terminal_states_and_success_code_forms_are_accepted(self):
        for state in (2, "Succeed"):
            for fields in ({}, {"taskResultCode": 1}, {"taskResultCode": "1"}):
                with self.subTest(state=state, fields=fields):
                    self.assertTrue(self.transfer(self.client(self.response(state, **fields))))

    def test_explicit_unknown_invalid_and_failure_result_codes_are_not_success(self):
        for code in (0, "0", 2, "2", 3, "3", True, 1.0, None, "unknown", [], {}):
            with self.subTest(code=code):
                self.assertFalse(self.transfer(self.client(self.response("Succeed", taskResultCode=code))))

    def test_malformed_outer_and_nested_payloads_fail_without_raising(self):
        for task in (["bad"], "bad", {"code": "0", "data": ["bad"]},
                     {"code": "0", "data": {"queryBatchOprTaskDetailRes": ["bad"]}},
                     {"code": "0", "data": {"batchOprTask": "bad"}}):
            with self.subTest(task=task):
                self.assertFalse(self.transfer(self.client(task)))

    def test_outer_business_error_never_becomes_success_from_inner_fields(self):
        task = self.response("Succeed", taskResultCode=1)
        task.update(code="9530", success=False)
        self.assertFalse(self.transfer(self.client(task)))

    def test_float_terminal_state_does_not_match_integer_completion(self):
        client = self.client(self.response(2.0, taskResultCode=1))
        # Keep the creation reply valid; only the subsequent task is malformed.
        client._request_share_api.side_effect = [
            {"code": "0", "data": {"taskID": "save-task"}}, *[self.response(2.0)]*20]
        self.assertFalse(self.transfer(client))

    def test_pending_waits_for_terminal_and_keeps_existing_payload_shapes(self):
        client = self.client(None)
        client._request_share_api.side_effect = [
            {"code": "0", "data": {"createBatchOprTaskRes": {"taskID": "save-task"}}},
            self.response("Running"), self.response("Succeed", taskResultCode="1")]
        self.assertTrue(self.transfer(client))
        self.assertEqual([TRANSFER_PATH, TASK_PATH, TASK_PATH], [call.args[0] for call in client._request_share_api.call_args_list])
        self.assertEqual("save-task", client._request_share_api.call_args_list[-1].args[1]["queryBatchOprTaskDetailReq"]["taskID"])

    def test_poll_exhaustion_is_failure_not_last_partial_response(self):
        client = self.client(None)
        client._request_share_api.side_effect = [
            {"code": "0", "data": {"taskId": "save-task"}}, *[self.response("Running")]*20]
        self.assertFalse(self.transfer(client))
        self.assertEqual(21, client._request_share_api.call_count)


class XunleiTaskCompletionTests(unittest.TestCase):
    def poll(self, values, retries=2):
        client = object.__new__(XunleiPanClient)
        client._request_pan = Mock(side_effect=deepcopy(values))
        with patch("src.clients.xunlei_client.time.sleep"):
            result = client._wait_task("save-task", retries=retries)
        return client, result

    def test_progress_100_with_provider_error_is_not_a_success(self):
        client, result = self.poll([{"progress": 100, "error_code": 9}]*2)
        self.assertIsNone(result)
        self.assertEqual(1, client._request_pan.call_count)

    def test_pending_and_failed_phases_cannot_complete_from_progress_alone(self):
        for phase in ("PHASE_TYPE_ERROR", "PHASE_TYPE_RUNNING", "PHASE_TYPE_PAUSED", "unexpected", {}, True):
            with self.subTest(phase=phase):
                _, result = self.poll([{"progress": 100, "phase": phase}]*2)
                self.assertIsNone(result)

    def test_exhaustion_returns_none_instead_of_last_incomplete_payload(self):
        client, result = self.poll([{"progress": 99}]*2)
        self.assertIsNone(result)
        self.assertEqual(2, client._request_pan.call_count)

    def test_malformed_payloads_return_none_without_attribute_errors(self):
        for value in (["bad"], "bad", True):
            with self.subTest(value=value):
                _, result = self.poll([value]*2)
                self.assertIsNone(result)

    def test_valid_numeric_completion_retains_legacy_shape_and_optional_phase(self):
        for progress in (100, 100.0):
            for fields in ({}, {"phase": "PHASE_TYPE_COMPLETE"}):
                response = {"progress": progress, "params": {"trace_file_ids": {"source": "saved"}}, **fields}
                with self.subTest(progress=progress, fields=fields):
                    _, result = self.poll([response])
                    self.assertEqual(response, result)

    def test_pending_then_success_still_uses_existing_task_endpoint(self):
        client, result = self.poll([{"progress": 20}, {"progress": 100}])
        self.assertEqual(100, result["progress"])
        self.assertEqual(2, client._request_pan.call_count)
        self.assertTrue(all(call.args[:2] == ("GET", "https://api-pan.xunlei.com/drive/v1/tasks/save-task")
                            for call in client._request_pan.call_args_list))

    def test_mismatched_echoed_task_id_is_not_accepted(self):
        _, result = self.poll([{"id": "another-task", "progress": 100}]*2)
        self.assertIsNone(result)


class XunleiTransportCompletionTests(unittest.TestCase):
    def client(self, status, payload):
        import requests
        client = object.__new__(XunleiPanClient)
        client._get_access_token = Mock(return_value="synthetic-access")
        client._get_captcha_token = Mock(return_value="synthetic-captcha")
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(payload).encode("utf-8")
        client.session = Mock(headers={"User-Agent": "synthetic-agent"})
        client.session.request.return_value = response
        return client

    def test_http_error_cannot_complete_a_task_from_success_shaped_json(self):
        for status in (301, 302, 304, 401, 403, 429, 500, 503):
            with self.subTest(status=status):
                client = self.client(status, {"id": "save-task", "progress": 100})
                with patch("src.clients.xunlei_client.time.sleep"):
                    self.assertIsNone(client._wait_task("save-task", retries=1))
                self.assertEqual(1, client.session.request.call_count)

    def test_http_success_with_non_object_json_is_not_a_provider_result(self):
        for payload in ([], ["bad"], "bad", 1, True, None):
            with self.subTest(payload=payload):
                client = self.client(200, payload)
                self.assertIsNone(client._request_pan("GET", "https://api-pan.xunlei.com/drive/v1/tasks/save-task"))

    def test_valid_success_keeps_real_task_poll_transport_and_headers(self):
        payload = {"id": "save-task", "phase": "PHASE_TYPE_COMPLETE", "progress": 100}
        client = self.client(200, payload)
        with patch("src.clients.xunlei_client.time.sleep"):
            self.assertEqual(payload, client._wait_task("save-task", retries=1))
        client.session.request.assert_called_once_with(
            "GET", "https://api-pan.xunlei.com/drive/v1/tasks/save-task", json=None, params=None,
            headers={"User-Agent": "synthetic-agent", "Authorization": "Bearer synthetic-access",
                     "x-captcha-token": "synthetic-captcha"}, timeout=20, allow_redirects=False, verify=True)

    def test_http_error_diagnostics_do_not_include_raw_provider_body(self):
        client = self.client(503, {"error_description": "private-response-marker"})
        with patch("src.clients.xunlei_client.logger") as logger:
            self.assertIsNone(client._request_pan("GET", "https://api-pan.xunlei.com/drive/v1/tasks/save-task"))
        self.assertTrue(logger.error.called)
        self.assertNotIn("private-response-marker", str(logger.mock_calls))


class XunleiBatchCompletionTests(unittest.TestCase):
    def store(self, params, *, task_fields=None):
        client = object.__new__(XunleiPanClient)
        client._get_access_token = Mock(return_value="synthetic-token")
        client._parse_share_url = Mock(return_value=("source", ""))
        client._request_pan = Mock(side_effect=[
            {"files": [{"id": "one", "name": "one.mkv"}, {"id": "two", "name": "two.mkv"}], "pass_code_token": "token"},
            {"restore_task_id": "save-task"}, {"share_url": "https://pan.xunlei.com/s/owned"}])
        client._wait_task = Mock(return_value={"progress": 100, "params": params, **(task_fields or {})})
        client._clean_ad_files_and_folders = Mock(side_effect=lambda values: values)
        client.add_ad = Mock(return_value=False)
        client.begin_transfer_trace()
        recorder = Mock()
        with client._transfer_file_receipts(recorder):
            result = client.store("https://pan.xunlei.com/s/source")
        return client, recorder, result

    def test_partial_completed_batch_keeps_returned_ids_but_never_creates_share(self):
        client, recorder, result = self.store({"trace_file_ids": {"one": "saved-one"}})
        self.assertEqual((None, None, None), result)
        self.assertEqual(("files", ["saved-one"]), recorder.call_args_list[-1].args)
        self.assertEqual(2, client._request_pan.call_count)
        client.add_ad.assert_not_called()

    def test_duplicate_invalid_or_empty_target_ids_are_not_complete_batches(self):
        for values in (["saved", "saved"], [True, "saved"], [None, "saved"], ["0", "saved"], ["/path", "saved"], [], ["saved", {}]):
            with self.subTest(values=values):
                client, _, result = self.store({"trace_file_ids": values})
                self.assertEqual((None, None, None), result)
                self.assertEqual(2, client._request_pan.call_count)
                client.add_ad.assert_not_called()

    def test_malformed_authoritative_trace_cannot_fall_back_and_gain_trusted_provenance(self):
        for trace in ("invalid-json", 7, True, {"one": None}):
            with self.subTest(trace=trace):
                client, recorder, result = self.store({"trace_file_ids": trace, "file_ids": ["candidate-one", "candidate-two"]})
                self.assertEqual((None, None, None), result)
                self.assertEqual(["intent"], [entry.args[0] for entry in recorder.call_args_list])
                self.assertEqual(2, client._request_pan.call_count)

    def test_legacy_dict_list_json_and_candidate_shapes_preserve_return_format_and_provenance(self):
        shapes = [({"trace_file_ids": {"one": "saved-one", "two": "saved-two"}}, "provider_response"),
                  ({"trace_file_ids": ["saved-one", "saved-two"]}, "provider_response"),
                  ({"trace_file_ids": json.dumps(["saved-one", "saved-two"])}, "provider_response"),
                  ({"file_ids": ["saved-one", "saved-two"]}, "listing_candidate")]
        for params, provenance in shapes:
            with self.subTest(params=params):
                client, recorder, result = self.store(params)
                self.assertEqual("saved-one,saved-two", result[0])
                self.assertEqual("https://pan.xunlei.com/s/owned", result[2])
                self.assertEqual(provenance, recorder.call_args_list[-1].kwargs["provenance"])
                self.assertEqual(["saved-one", "saved-two"], client._request_pan.call_args_list[-1].kwargs["payload"]["file_ids"])

    def test_invalid_params_do_not_raise_or_send_followup_mutations(self):
        for params in (None, [], "bad", True):
            with self.subTest(params=params):
                client, _, result = self.store(params)
                self.assertEqual((None, None, None), result)
                self.assertEqual(2, client._request_pan.call_count)
                client.add_ad.assert_not_called()

    def test_excess_target_files_are_retained_as_evidence_not_added_to_a_share(self):
        client, recorder, result = self.store({"trace_file_ids": ["saved-one", "saved-two", "unexpected-third"]})
        self.assertEqual((None, None, None), result)
        self.assertEqual(("files", ["saved-one", "saved-two", "unexpected-third"]), recorder.call_args_list[-1].args)
        self.assertEqual(2, client._request_pan.call_count)
        client.add_ad.assert_not_called()


class RemainingCloudDeliveryTests(unittest.TestCase):
    def scenario(self, cloud, failure, *, partial_ids=False):
        import test_distribution_deliveries as fixtures
        from src.db.distribution import read_connection, transaction
        from src.db import transfer_jobs
        from src.services.transfer_worker_service import run_one
        fixture = fixtures.DistributionDeliveryTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        path, owner, now = fixture.path, fixture.owner, 1001
        account = fixture.accounts[owner]
        events = []
        source = "https://yun.139.com/shareweb/#/w/i/source" if cloud == "移动云盘" else "https://pan.xunlei.com/s/source"
        owned = "https://yun.139.com/shareweb/#/w/i/owned" if cloud == "移动云盘" else "https://pan.xunlei.com/s/owned"
        with transaction(path) as conn:
            conn.execute("UPDATE cloud_accounts SET cloud_name=?,provider_subject='isolated-subject' WHERE id=?", (cloud, account))
        receipt = fixture.receive(ticket=fixture.ticket_for(source_url=source, cloud_name=cloud))
        if cloud == "移动云盘":
            client = object.__new__(CaiyunPanClient)
            client.account = "synthetic-account"
            client._share_entries = Mock(return_value=({"lkName": "two files"}, [
                {"coID": "source-one", "coName": "one.mkv", "path": "/source-one"},
                {"coID": "source-two", "coName": "two.mkv", "path": "/source-two"}]))
            client._list_personal = Mock(side_effect=[[], [
                {"fileId": "saved-one", "name": "one.mkv", "type": "file"},
                {"fileId": "saved-two", "name": "two.mkv", "type": "file"}]])
            def request(route, payload):
                events.append(route)
                if route == TRANSFER_PATH: return {"code": "0", "data": {"taskID": "save-task"}}
                if route == TASK_PATH:
                    return {"code": "0", "data": {"batchOprTask": {"taskStatus": "PartialSucceed" if failure else "Succeed", "taskResultCode": "1"}}}
                raise AssertionError("Unexpected provider operation")
            client._request_share_api = Mock(side_effect=request)
            client._create_share = Mock(return_value=owned)
        else:
            client = object.__new__(XunleiPanClient)
            client._get_access_token = Mock(return_value="synthetic-access")
            def request(method, url, **values):
                events.append((method, url))
                if method == "GET" and url.endswith("/share"):
                    return {"files": [{"id": "source-one", "name": "one.mkv"}, {"id": "source-two", "name": "two.mkv"}], "pass_code_token": "synthetic-token"}
                if url.endswith("/share/restore"): return {"restore_task_id": "save-task"}
                if "/tasks/" in url:
                    return {"progress": 100, "error_code": 9 if failure else 0,
                            "params": {"trace_file_ids": {"source-one": "saved-one"} if partial_ids else
                                       {"source-one": "saved-one", "source-two": "saved-two"}}}
                if method == "POST" and url.endswith("/share"):
                    self.assertEqual(["saved-one", "saved-two"], values["payload"]["file_ids"])
                    return {"share_url": owned}
                if method == "GET" and "/files" in url: return {"files": []}
                raise AssertionError("Unexpected provider operation")
            client._request_pan = Mock(side_effect=request)
        client.add_ad = Mock(return_value=False)
        client.del_file = Mock(side_effect=AssertionError("No deletion in isolated completion scenarios"))
        @contextmanager
        def context(tenant, identity, *, path):
            with transaction(path) as conn:
                conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)", (identity, tenant, "isolated-lease", now+300))
            try:
                yield SimpleNamespace(tenant_id=tenant, account_id=identity, generation=1, lease="isolated-lease", client=client)
            finally:
                with transaction(path) as conn:
                    conn.execute("DELETE FROM agent_account_leases WHERE token='isolated-lease'")
        with patch("time.sleep"):
            self.assertTrue(run_one(path, clock=lambda: now, client_context=context, checker=lambda _: {"state": "ok", "file_count": 2}))
        delivery = fixture.row("deliveries", receipt["delivery_id"])
        job_id = delivery["transfer_job_id"]
        if failure or partial_ids:
            self.assertEqual("reconciliation", delivery["status"])
            self.assertIsNone(delivery["result_url"])
            self.assertEqual((9, 1), fixture.balance())
            self.assertEqual(0, fixture.count("point_journals WHERE kind='capture'"))
            self.assertEqual(0, fixture.count("resources"))
            before = len(events)
            self.assertFalse(run_one(path, clock=lambda: now+1, client_context=context))
            self.assertEqual(before, len(events))
            transfer_jobs.recover_jobs(path, now=1901)
            self.assertEqual((10, 0), fixture.balance())
            client.add_ad.assert_not_called()
            if cloud == "移动云盘":
                self.assertEqual(1, client._list_personal.call_count)
                client._create_share.assert_not_called()
            else:
                self.assertFalse(any(method == "POST" and url.endswith("/share") for method, url in events))
        else:
            self.assertEqual("succeeded", delivery["status"])
            self.assertEqual((9, 0), fixture.balance())
            self.assertEqual(1, fixture.count("point_journals WHERE kind='capture'"))
            self.assertEqual(1, fixture.count("resources"))
            self.assertEqual(owned, delivery["result_url"])
            resource = fixture.row("resources", delivery["resource_id"])
            saved = json.loads(resource["file_id"]) if cloud == "移动云盘" else resource["file_id"].split(",")
            self.assertEqual(["saved-one", "saved-two"], saved)
        client.del_file.assert_not_called()
        with read_connection(path) as conn:
            self.assertEqual(1, conn.execute("SELECT count(*) FROM transfer_remote_intents WHERE job_id=?", (job_id,)).fetchone()[0])
            self.assertEqual(1 if partial_ids else 0 if failure else 2,
                             conn.execute("SELECT count(*) FROM transfer_remote_files WHERE job_id=?", (job_id,)).fetchone()[0])
            self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_mobile_partial_success_never_creates_share_or_charges(self):
        self.scenario("移动云盘", True)

    def test_mobile_full_completion_keeps_both_files_and_single_charge(self):
        self.scenario("移动云盘", False)

    def test_xunlei_failed_progress_100_never_creates_share_or_charges(self):
        self.scenario("迅雷网盘", True)

    def test_xunlei_full_completion_keeps_both_files_and_single_charge(self):
        self.scenario("迅雷网盘", False)

    def test_xunlei_partial_completed_task_is_retained_for_review_without_charge(self):
        self.scenario("迅雷网盘", False, partial_ids=True)
