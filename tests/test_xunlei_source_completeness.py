"""Actual store/worker/ledger; only provider responses are synthetic."""
from copy import deepcopy
import json
import unittest
from unittest.mock import Mock, patch

import requests
import test_transfer_token_rotation as rotation
from src.clients.xunlei_client import XunleiPanClient, _XUNLEI_CAPTCHA_TOKEN_CACHE


def page(identities, following="", **changes):
    return {"files": [{"id": value, "name": value+".mkv"} for value in identities],
            "next_page_token": following, "pass_code_token": "source-token", **changes}


def source_client(pages):
    client = XunleiPanClient({"refresh_token": "synthetic-refresh"})
    client._get_access_token = Mock(return_value="synthetic-access")
    client._clean_ad_files_and_folders = Mock(side_effect=lambda files: files)
    client.add_ad = Mock(return_value=False)
    pending = iter(deepcopy(pages))
    saved = []

    def request(method, url, **values):
        if method == "GET" and url.endswith("/share"):
            return next(pending)
        if url.endswith("/share/restore"):
            saved.extend(values["payload"]["file_ids"])
            return {"restore_task_id": "save-task"}
        if method == "POST" and url.endswith("/share"):
            return {"share_url": rotation.OWNED}
        raise AssertionError("Unexpected provider request")

    client._request_pan = Mock(side_effect=request)
    client._wait_task = Mock(side_effect=lambda _: {"progress": 100, "id": "save-task",
        "params": {"trace_file_ids": {value: "saved-"+str(value) for value in saved}}})
    return client, saved


class XunleiSourceCompletenessTests(unittest.TestCase):
    def store(self, pages):
        client, saved = source_client(pages)
        self.addCleanup(client.session.close)
        client.begin_transfer_trace()
        return client, saved, client.store(rotation.SOURCE)

    def assert_no_mutation(self, pages):
        client, saved, result = self.store(pages)
        self.assertEqual((None, None, None), result)
        self.assertEqual([], saved)
        self.assertFalse(client.distribution_mutation_started)
        self.assertTrue(all(call.args[0] == "GET" for call in client._request_pan.call_args_list))
        client.add_ad.assert_not_called()
        return client

    def test_continuation_is_consumed_before_one_atomic_restore_and_share(self):
        client, saved, result = self.store([page(["one"], "page-two"), page(["two"])])
        self.assertEqual(["one", "two"], saved)
        self.assertEqual("saved-one,saved-two", result[0])
        self.assertEqual(rotation.OWNED, result[2])
        gets = [call for call in client._request_pan.call_args_list if call.args[0] == "GET"]
        self.assertEqual(["", "page-two"], [call.kwargs["params"]["page_token"] for call in gets])
        self.assertEqual(["", "source-token"], [call.kwargs["params"]["pass_code_token"] for call in gets])
        self.assertEqual(1, sum(call.args[1].endswith("/share/restore") for call in client._request_pan.call_args_list))

    def test_legacy_single_page_without_a_continuation_field_remains_supported(self):
        first = page(["one"])
        del first["next_page_token"]
        _, saved, result = self.store([first])
        self.assertEqual(["one"], saved)
        self.assertEqual(rotation.OWNED, result[2])

    def test_empty_or_advertisement_only_first_page_does_not_hide_later_resources(self):
        for first in (page([], "page-two"), page(["advertisement"], "page-two")):
            with self.subTest(first=first):
                with patch("src.services.ad_filter_service.is_ad_filename", side_effect=lambda name: name=="advertisement.mkv"):
                    _, saved, result = self.store([first, page(["two"])])
                self.assertEqual(["two"], saved)
                self.assertEqual(rotation.OWNED, result[2])

    def test_duplicate_ids_across_pages_are_rejected_before_saving_a_partial_or_unstable_snapshot(self):
        self.assert_no_mutation([page(["one"], "page-two"), page(["one", "two"])])

    def test_repeated_page_token_is_bounded_and_never_reaches_restore(self):
        client = self.assert_no_mutation([page(["one"], "repeat"), page(["two"], "repeat")])
        self.assertEqual(2, client._request_pan.call_count)

    def test_later_page_error_identity_mismatch_or_invalid_state_never_delivers_a_subset(self):
        values = (None, {"error_code": 9}, page(["two"], error="failed"),
                  page(["two"], share_id="different-share"), page(["two"], share_status="EXPIRED"))
        for later in values:
            with self.subTest(later=later):
                self.assert_no_mutation([page(["one"], "page-two"), later])

    def test_malformed_continuation_tokens_cannot_turn_into_silent_first_page_success(self):
        for token in (None, False, 1, [], {}, "bad\nheader", "has space", "x"*2049):
            with self.subTest(token=token):
                self.assert_no_mutation([page(["one"], token)])

    def test_invalid_source_authorization_tokens_are_rejected_before_mutation(self):
        for token in (None, False, 1, [], {}, "", "bad\nheader", "has space", "x"*8193):
            with self.subTest(token=token):
                self.assert_no_mutation([page(["one"], pass_code_token=token)])

    def test_invalid_file_entries_are_rejected_without_exceptions_or_remote_writes(self):
        values = ([None], ["invalid"], [{"id": True}], [{"name": "missing-id"}],
                  [{"id": "0"}], [{"id": "/path"}], [{"id": "one", "name": {}}],
                  [{"id": "one", "name": "x"*1025}], [{"id": "same"}, {"id": "same"}])
        for files in values:
            with self.subTest(files=files):
                self.assert_no_mutation([page([], files=files)])

    def test_each_page_and_the_total_file_budget_are_enforced_before_any_restore(self):
        self.assert_no_mutation([page(["f"+str(i) for i in range(101)])])
        pages = [page([f"f{p}_{i}" for i in range(100)], f"p{p+1}" if p<10 else "") for p in range(11)]
        self.assert_no_mutation(pages)

    def test_an_empty_continuation_chain_has_a_page_budget(self):
        client = self.assert_no_mutation([page([], "p"+str(i)) for i in range(1,22)])
        self.assertEqual(20, client._request_pan.call_count)

    def test_exact_page_and_file_boundaries_keep_every_source_entry(self):
        pages = [page([f"f{p}_{i}" for i in range(50)], f"p{p+1}" if p<19 else "") for p in range(20)]
        client, saved = source_client(pages[1:])
        self.addCleanup(client.session.close)
        files, token = client._share_entries("source", "", pages[0])
        self.assertEqual(1000, len(files))
        self.assertEqual(1000, len({entry["id"] for entry in files}))
        self.assertEqual("source-token", token)
        self.assertEqual(19, client._request_pan.call_count)
        self.assertEqual([], saved)

    def test_later_page_can_reuse_source_authorization_but_cannot_replace_it_with_an_invalid_value(self):
        second = page(["two"])
        del second["pass_code_token"]
        _, saved, result = self.store([page(["one"], "page-two"), second])
        self.assertEqual(["one", "two"], saved)
        self.assertEqual(rotation.OWNED, result[2])
        self.assert_no_mutation([page(["one"], "page-two"), page(["two"], pass_code_token=None)])

    def test_all_source_pages_flow_through_the_real_worker_and_charge_only_one_delivery(self):
        fixture = rotation.TransferTokenRotationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        f, vault, owner, account, receipt, original = fixture.scenario()
        client, saved = source_client([page(["one"], "page-two"), page(["two"])])
        self.addCleanup(client.session.close)
        fixture.work(f, vault, client)
        self.assertEqual(["one", "two"], saved)
        self.assertEqual(rotation.OWNED, f.row("deliveries", receipt["delivery_id"])["result_url"])
        self.assertEqual(2, f.count("transfer_remote_files"))
        self.assertEqual((9, 0), f.balance())
        self.assertEqual(1, f.count("point_journals WHERE kind='capture'"))

    def test_source_listing_failure_cannot_create_partial_agent_resource_or_capture(self):
        fixture = rotation.TransferTokenRotationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        f, vault, owner, account, receipt, original = fixture.scenario()
        client, saved = source_client([page(["one"], "page-two"), None])
        self.addCleanup(client.session.close)
        fixture.work(f, vault, client)
        self.assertEqual([], saved)
        self.assertEqual(0, f.count("transfer_remote_files"))
        self.assertEqual(0, f.count("point_journals WHERE kind='capture'"))
        self.assertEqual((10, 0), f.balance())


class XunleiTransportBoundaryTests(unittest.TestCase):
    def test_authenticated_provider_requests_never_follow_redirects(self):
        client = XunleiPanClient({"refresh_token": "synthetic"})
        self.addCleanup(client.session.close)
        client._get_access_token = Mock(return_value="synthetic-access")
        client._get_captcha_token = Mock(return_value="synthetic-captcha")
        response = requests.Response()
        response.status_code = 307
        response._content = b'{}'
        with patch.object(client.session, "request", return_value=response) as transport:
            self.assertIsNone(client._request_pan("POST", "https://api-pan.xunlei.com/drive/v1/share/restore", payload={"pass_code_token":"private"}))
        self.assertFalse(transport.call_args.kwargs.get("allow_redirects", True))
        self.assertIs(transport.call_args.kwargs.get("verify"), True)

    def test_transport_exception_is_not_reflected_into_legacy_logs(self):
        client = XunleiPanClient({"refresh_token": "synthetic"})
        self.addCleanup(client.session.close)
        client._get_access_token = Mock(return_value="synthetic-access")
        client._get_captcha_token = Mock(return_value="synthetic-captcha")
        with patch.object(client.session, "request", side_effect=requests.ConnectionError("PRIVATE-EXCEPTION-CANARY")), \
             patch("src.clients.xunlei_client.logger") as logger:
            self.assertIsNone(client._request_pan("GET", "https://api-pan.xunlei.com/drive/v1/about"))
        self.assertNotIn("PRIVATE-EXCEPTION-CANARY", str(logger.mock_calls))


class XunleiCaptchaBoundaryTests(unittest.TestCase):
    def setUp(self):
        _XUNLEI_CAPTCHA_TOKEN_CACHE.clear()
        self.addCleanup(_XUNLEI_CAPTCHA_TOKEN_CACHE.clear)
        self.client = XunleiPanClient({"refresh_token": "synthetic-captcha-refresh"})
        self.addCleanup(self.client.session.close)
        self.local_files = patch("os.path.exists", return_value=False)
        self.local_files.start()
        self.addCleanup(self.local_files.stop)

    @staticmethod
    def response(data, status=200):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(data).encode()
        return response

    def test_redirect_and_unsuccessful_response_cannot_supply_a_cached_captcha(self):
        for status in (204, 301, 302, 307, 308, 400, 500):
            with self.subTest(status=status):
                _XUNLEI_CAPTCHA_TOKEN_CACHE.clear()
                data = None if status == 204 else {"captcha_token": "synthetic-captcha"}
                with patch("src.clients.xunlei_client.requests.post", return_value=self.response(data, status)) as post:
                    self.assertEqual("", self.client._get_captcha_token("POST:/drive/v1/share/restore"))
                self.assertFalse(post.call_args.kwargs.get("allow_redirects", True))
                self.assertIs(post.call_args.kwargs.get("verify"), True)
                self.assertEqual({}, _XUNLEI_CAPTCHA_TOKEN_CACHE)

    def test_malformed_authentication_responses_do_not_escape_or_poison_the_cache(self):
        values = [None, [], "text", {}, {"data": None}, {"data": []},
                  {"error": "denied", "captcha_token": "synthetic"},
                  {"data": {"error_code": 1, "captcha_token": "synthetic"}}]
        values += [{"captcha_token": value} for value in (False, 1, [], {}, "", "has space", "bad\nheader", "x"*8193)]
        values += [{"captcha_token": "synthetic", "expires_in": value}
                   for value in (None, False, 0, -1, 1.5, "", "bad", [], {}, 2**31, "9"*11)]
        for value in values:
            with self.subTest(value=str(value)[:100]):
                _XUNLEI_CAPTCHA_TOKEN_CACHE.clear()
                with patch("src.clients.xunlei_client.requests.post", return_value=self.response(value)):
                    self.assertEqual("", self.client._get_captcha_token("GET:/drive/v1/share"))
                self.assertEqual({}, _XUNLEI_CAPTCHA_TOKEN_CACHE)

    def test_legacy_flat_and_nested_valid_responses_remain_cached_per_action(self):
        for data in ({"captcha_token": "flat-token"}, {"data": {"captcha_token": "nested-token", "expires_in": "300"}}):
            with self.subTest(data=data):
                _XUNLEI_CAPTCHA_TOKEN_CACHE.clear()
                expected = data.get("data", data)["captcha_token"]
                with patch("src.clients.xunlei_client.requests.post", return_value=self.response(data)) as post, \
                     patch("src.clients.xunlei_client.time.time", return_value=900) as clock:
                    self.assertEqual(expected, self.client._get_captcha_token("GET:/drive/v1/share"))
                    self.assertEqual(expected, self.client._get_captcha_token("GET:/drive/v1/share"))
                    self.assertEqual(1, post.call_count)
                    self.assertEqual(expected, self.client._get_captcha_token("POST:/drive/v1/share/restore"))
                    self.assertEqual(2, post.call_count)
                    clock.return_value = 1191
                    self.assertEqual(expected, self.client._get_captcha_token("GET:/drive/v1/share"))
                    self.assertEqual(3, post.call_count)

    def test_unparseable_json_and_transport_exceptions_are_not_logged_with_private_details(self):
        bad_json = self.response({})
        bad_json._content = b"PRIVATE-JSON-CANARY"
        for failure in (requests.ConnectionError("PRIVATE-EXCEPTION-CANARY"), bad_json):
            with self.subTest(kind=type(failure).__name__):
                options = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
                with patch("src.clients.xunlei_client.requests.post", **options), \
                     patch("src.clients.xunlei_client.logger") as logger:
                    self.assertEqual("", self.client._get_captcha_token("GET:/drive/v1/share"))
                self.assertNotIn("PRIVATE-", str(logger.mock_calls))
                self.assertEqual({}, _XUNLEI_CAPTCHA_TOKEN_CACHE)

    def test_failed_captcha_never_reaches_private_copy_or_delivery_charge(self):
        fixture = rotation.TransferTokenRotationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        f, vault, owner, account, receipt, original = fixture.scenario()
        self.client._get_access_token = Mock(return_value="synthetic-access")
        with patch("src.clients.xunlei_client.requests.post", return_value=self.response({"captcha_token": "synthetic", "error": "denied"})), \
             patch.object(self.client.session, "request", side_effect=AssertionError("Invalid captcha must never reach provider data API")) as request:
            fixture.work(f, vault, self.client)
        request.assert_not_called()
        self.assertEqual(0, f.count("transfer_remote_files"))
        self.assertEqual(0, f.count("point_journals WHERE kind='capture'"))
        self.assertEqual((10, 0), f.balance())
