"""Native Aliyun recovery uses real leases/ledger and synthetic read-only HTTP."""
import base64
from contextlib import contextmanager, ExitStack
from copy import deepcopy
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import requests

from src.db import transfer_jobs, transfer_recovery, transfer_remote_files
from src.db.distribution import read_connection, transaction
from src.services import remote_transfer_recovery_service as service
from src.services.credential_vault import CredentialVault


def _recovery_child(path, observations, phase, pipe):
    os.environ.update(PYTHON_DOTENV_DISABLED="1", SQLITE_DB_PATH=path, DISTRIBUTION_DB_PATH=path,
                      WERKZEUG_RUN_MAIN="false")
    def wait():
        pipe.send(phase)
        time.sleep(60)
        raise AssertionError("Parent did not stop owned recovery process")
    try:
        from src.clients.aliyun_client import AliyunPanClient
        from src.services.agent_account_service import transfer_account_client
        from test_remote_transfer_recovery import Response
        client=object.__new__(AliyunPanClient)
        client.drive_id="new-default-drive"
        class Session:
            headers={"Authorization":"Bearer synthetic-token"}
            def request(self,method,url,**options):
                route=urlsplit(url).path
                if method!="POST" or route not in {"/v2/user/get","/adrive/v3/file/list","/adrive/v3/share_link/list"}:
                    raise AssertionError("Child recovery cannot mutate cloud state")
                with sqlite3.connect(observations) as conn:
                    conn.execute("INSERT INTO queries(route,payload) VALUES(?,?)",(route,json.dumps(options["json"])))
                if route=="/v2/user/get":return Response({"user_id":"original-subject"})
                if route.endswith("/file/list"):
                    return Response({"items":[{"file_id":"target-"+str(i),"drive_id":"original-drive",
                        "parent_file_id":"root","status":"available","type":"file"} for i in range(2)],"next_marker":""})
                return Response({"items":[{"share_id":"owned","share_url":"https://www.alipan.com/s/owned",
                    "creator":"original-subject","drive_id":"original-drive","file_id_list":["target-0","target-1"],
                    "status":"enabled","expired":False,"expiration":"","share_pwd":""}],"next_marker":""})
            def close(self):pass
        client.session=Session()
        vault=CredentialVault({"v1":base64.b64encode(b"x"*32).decode()},"v1")
        @contextmanager
        def context(owner,account,*,path):
            with transfer_account_client(owner,account,path=path,vault=vault) as handle:
                yield handle
        finish=transfer_recovery.finish
        def after_post(*args,**kwargs):
            result=finish(*args,**kwargs)
            if phase=="after_post" and kwargs.get("result") is not None:wait()
            return result
        def checker(_):
            if phase=="before_post":wait()
            return {"state":"ok","file_count":2}
        with ExitStack() as guards:
            guards.enter_context(patch("requests.sessions.Session.request",side_effect=AssertionError("No live network")))
            guards.enter_context(patch("curl_cffi.requests.Session.request",side_effect=AssertionError("No live network")))
            guards.enter_context(patch("src.services.agent_account_service.time.time",return_value=1003))
            guards.enter_context(patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account",return_value=client))
            guards.enter_context(patch.object(transfer_recovery,"finish",side_effect=after_post))
            service.run_one(path,clock=lambda:1003,client_context=context,checker=checker,settings={service.SWITCH:"true"})
        pipe.send("unexpected completion")
    finally:
        pipe.close()


class AliyunRecoveryTests(unittest.TestCase):
    def setUp(self):
        import test_aliyun_transfer_receipts as fixtures
        self.fixture = fixtures.AliyunReceiptTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.path, self.job = self.fixture.path, self.fixture.job
        self.now, self.elapsed = 1003, 10
        self.requests, self.responses = [], []
        self.subject, self.task_state, self.hook = "original-subject", "Succeed", None
        self.vault = CredentialVault({"v1":base64.b64encode(b"x"*32).decode()}, "v1")
        sealed = self.vault.encrypt(self.fixture.handle.tenant_id, self.fixture.handle.account_id, 1,
                                    {"credential":"synthetic-refresh-token", "extra_data":None})
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET credential=?,credential_key_version=? WHERE id=?", (*sealed, self.fixture.handle.account_id))
        self.files = [{"file_id":"target-"+str(i), "drive_id":"original-drive", "parent_file_id":"root",
                       "status":"available", "type":"file", "trashed":False} for i in range(2)]
        self.shares = [{"share_id":"owned", "share_url":"https://www.alipan.com/s/owned", "creator":self.subject,
                        "drive_id":"original-drive", "file_id_list":["target-0","target-1"], "status":"enabled",
                        "expired":False, "expiration":"", "share_pwd":""}]
        self.file_pages, self.share_pages, self.override = None, None, None
        self.health = {"state":"ok", "file_count":2}
        from src.clients.aliyun_client import AliyunPanClient
        self.client = object.__new__(AliyunPanClient)
        self.client.drive_id = "new-default-drive"
        owner = self
        class Session:
            headers = {"Authorization":"Bearer synthetic-token"}
            def request(self, method, url, **options):
                from test_remote_transfer_recovery import Response
                parsed = urlsplit(url)
                owner.requests.append((method, url, deepcopy(options)))
                owner.assertEqual("https", parsed.scheme)
                owner.assertIn(parsed.hostname, {"api.aliyundrive.com", "user.aliyundrive.com"})
                owner.assertEqual("POST", method)
                if owner.hook:owner.hook(parsed.path, options)
                if owner.override:
                    response = owner.override(parsed.path, options)
                    if response is not None:
                        owner.responses.append(response)
                        return response
                if parsed.path == "/v2/user/get":
                    data = {"user_id":owner.subject, "default_drive_id":"new-default-drive"}
                elif parsed.path == "/v2/share_link/get_share_token":
                    owner.assertEqual("source", options["json"]["share_id"])
                    data = {"share_token":"synthetic-source-token"}
                elif parsed.path == "/adrive/v4/batch":
                    owner.assertEqual("synthetic-source-token", options.get("headers",{}).get("X-Share-Token"))
                    owner.assertTrue(all(item["url"] == "/async_task/get" for item in options["json"]["requests"]))
                    data = {"responses":[{"id":item["id"], "status":200,
                            "body":{"async_task_id":item["id"], "state":owner.task_state}}
                            for item in options["json"]["requests"]]}
                elif parsed.path == "/adrive/v3/file/list":
                    owner.assertEqual("original-drive", options["json"]["drive_id"])
                    owner.assertEqual("root", options["json"]["parent_file_id"])
                    data = owner.file_pages.pop(0) if owner.file_pages is not None else {"items":deepcopy(owner.files), "next_marker":""}
                elif parsed.path == "/adrive/v3/share_link/list":
                    owner.assertEqual(owner.subject, options["json"]["creator"])
                    owner.assertIs(options["json"]["include_canceled"], False)
                    data = owner.share_pages.pop(0) if owner.share_pages is not None else {"items":deepcopy(owner.shares), "next_marker":""}
                else:
                    raise AssertionError("Recovery attempted an unapproved provider route")
                response = Response(data)
                owner.responses.append(response)
                return response
            def close(self):pass
        self.client.session = Session()
        for method in ("store", "add_ad", "del_file", "delete_file"):
            setattr(self.client, method, Mock(side_effect=AssertionError("Recovery must not mutate cloud files")))

    def prepare(self, phase="share_prepared", *, waiters=1):
        if waiters > 1:
            for _ in range(waiters-1):
                self.fixture.fixture.receive(ticket=self.fixture.fixture.ticket_for(
                    cloud_name="阿里云盘", source_url="https://www.alipan.com/s/source"))
        if phase == "copy_planned":
            self.fixture.record("copy_planned", self.fixture.plan)
        elif phase == "copy_received":
            self.fixture.record("copy_planned", self.fixture.plan)
            for i in range(2):
                self.fixture.record("copy_received", {"request_id":str(i), "file_id":"target-"+str(i),
                                                       "task_id":None if i == 0 else "real-task"})
        else:
            self.fixture.complete_copy()
            if phase in {"share_prepared", "share_received"}:
                self.fixture.record("share_prepared", {"file_ids":["target-0","target-1"], "name":self.fixture.plan["name"]})
            if phase == "share_received":
                self.fixture.record("share_received", {"share_id":"owned", "share_url":"https://www.alipan.com/s/owned"})
        if phase != "copy_planned":
            transfer_remote_files.record(self.job["id"], self.job["lease_token"], "files", ["target-0","target-1"],
                                        path=self.path, now=1002, handle=self.fixture.handle)
        with transaction(self.path) as conn:
            conn.execute("DELETE FROM agent_account_leases WHERE token=?", (self.fixture.handle.lease,))
        transfer_jobs.mark_uncertain(self.job["id"], self.job["lease_token"], self.path, now=1002)

    @contextmanager
    def context(self, tenant, account, *, path):
        from src.services.agent_account_service import transfer_account_client
        with transfer_account_client(tenant, account, path=path, vault=self.vault) as handle:
            yield handle

    def work(self, checker=None):
        with patch("src.services.agent_account_service.time.time", side_effect=lambda:self.now), \
             patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=self.client):
            return service.run_one(self.path, clock=lambda:self.now, monotonic=lambda:self.elapsed,
                                   client_context=self.context, checker=checker or (lambda _:self.health),
                                   settings={service.SWITCH:"true"})

    def state(self):
        with read_connection(self.path) as conn:
            row = conn.execute("SELECT * FROM transfer_recovery_checks WHERE job_id=?", (self.job["id"],)).fetchone()
            return dict(row) if row else None

    def assert_read_only(self):
        for method in ("store", "add_ad", "del_file", "delete_file"):
            getattr(self.client, method).assert_not_called()
        self.assertTrue(all(response.closed for response in self.responses))
        for _, _, options in self.requests:
            self.assertIs(options["allow_redirects"], False)
            self.assertIs(options["verify"], True)
            self.assertIs(options["stream"], True)

    @contextmanager
    def fresh(self):
        case = AliyunRecoveryTests()
        case.setUp()
        try:
            yield case
        finally:
            case.doCleanups()

    def assert_unsettled(self, code, *, status="manual"):
        self.assertEqual((status, code), (self.state()["status"], self.state()["error_code"]))
        self.assertEqual((9, 1), self.fixture.fixture.balance())
        self.assertEqual(0, self.fixture.fixture.count("resources"))
        self.assertEqual(0, self.fixture.fixture.count("point_journals WHERE kind='capture'"))
        self.assert_read_only()

    def test_recovery_authenticates_lazy_client_and_rotates_before_reading_existing_share(self):
        from src.clients.aliyun_client import AliyunPanClient, TOKEN_ENDPOINT

        self.prepare()
        synthetic = self.client
        client = AliyunPanClient("synthetic-refresh-token")
        self.addCleanup(client.session.close)
        self.client = client
        routes = []

        def request(session, method, url, **options):
            routes.append(urlsplit(url).path)
            if url == TOKEN_ENDPOINT:
                self.assertEqual({"refresh_token": "synthetic-refresh-token", "grant_type": "refresh_token"}, options["json"])
                response = requests.Response()
                response.status_code = 200
                response._content = json.dumps({"user_id": self.subject, "access_token": "authorized-read-token",
                    "refresh_token": "rotated-read-token", "expires_in": 7200}).encode()
                response._content_consumed = True
                return response
            self.assertEqual("Bearer authorized-read-token", session.headers.get("Authorization"))
            with read_connection(self.path) as conn:
                row = conn.execute("SELECT * FROM cloud_accounts WHERE id=?", (self.fixture.handle.account_id,)).fetchone()
                self.assertEqual(1, row["credential_generation"])
                self.assertEqual("rotated-read-token", self.vault.decrypt(row)["credential"])
            return synthetic.session.request(method, url, **options)

        with patch("requests.sessions.Session.request", new=request), patch.dict(
                "src.clients.aliyun_client._ALIYUN_ACCESS_TOKEN_CACHE", {}, clear=True):
            self.assertTrue(self.work())
        self.assertEqual(["/v2/account/token", "/v2/user/get", "/adrive/v3/file/list", "/adrive/v3/share_link/list"], routes)
        self.assertEqual("recovered", self.state()["status"])
        self.client = synthetic
        self.assert_read_only()

    def test_lost_share_response_recovers_existing_owned_share_and_charges_each_waiter_once(self):
        self.prepare(waiters=2)
        self.assertTrue(self.work())
        self.assertEqual("recovered", self.state()["status"])
        self.assertEqual((8, 0), self.fixture.fixture.balance())
        self.assertEqual(2, self.fixture.fixture.count("point_journals WHERE kind='capture'"))
        self.assertEqual(1, self.fixture.fixture.count("resources"))
        self.assertFalse(self.work())
        self.assertEqual("new-default-drive", self.client.drive_id)
        self.assert_read_only()

    def test_copy_receipts_query_real_task_without_creating_a_missing_share(self):
        self.prepare("copy_received")
        self.assertTrue(self.work())
        self.assertEqual(("manual", "QUERY_ORPHAN_CANDIDATES"), (self.state()["status"], self.state()["error_code"]))
        self.assertEqual((9, 1), self.fixture.fixture.balance())
        self.assertEqual(0, self.fixture.fixture.count("resources"))
        self.assertTrue(any(url.endswith("/batch") for _, url, _ in self.requests))
        self.assertFalse(any(url.endswith("/share_link/list") for _, url, _ in self.requests))
        self.assert_read_only()

    def test_missing_target_mapping_remains_manual_without_listing_or_task_guessing(self):
        self.prepare("copy_planned")
        self.assertTrue(self.work())
        self.assert_unsettled("QUERY_COPY_RECEIPT_MISSING")
        self.assertEqual(1, len(self.requests))

    def test_identity_mismatch_or_missing_never_reaches_files_or_shares(self):
        for subject in ("other-subject", None, True, [], ""):
            with self.subTest(subject=subject), self.fresh() as case:
                case.prepare()
                case.subject = subject
                case.assertTrue(case.work())
                case.assert_unsettled("QUERY_IDENTITY_MISMATCH")
                case.assertEqual(1, len(case.requests))

    def test_missing_original_subject_never_makes_an_authenticated_request(self):
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET provider_subject=NULL WHERE id=?", (self.fixture.handle.account_id,))
            conn.execute("DROP TRIGGER transfer_intents_no_update")
            conn.execute("UPDATE transfer_remote_intents SET provider_subject=NULL WHERE job_id=?", (self.job["id"],))
        self.prepare()
        self.assertTrue(self.work())
        self.assert_unsettled("QUERY_IDENTITY_UNPROVEN")
        self.assertEqual([], self.requests)

    def test_task_running_backs_off_and_later_success_only_retains_orphan_candidates(self):
        self.prepare("copy_received")
        self.task_state = "Running"
        self.assertTrue(self.work())
        self.assert_unsettled("QUERY_TASK_PENDING", status="ready")
        self.assertFalse(any(url.endswith("/file/list") for _, url, _ in self.requests))
        self.assertFalse(self.work())
        self.now = self.state()["next_probe_at"]
        self.task_state = "Succeed"
        self.assertTrue(self.work())
        self.assert_unsettled("QUERY_ORPHAN_CANDIDATES")

    def test_partial_failed_unknown_and_malformed_task_responses_stop_before_listing(self):
        from test_remote_transfer_recovery import Response
        variants = [None, [], {}, {"responses":[]}, {"responses":[{"id":"other", "status":200, "body":{"state":"Succeed"}}]}]
        for fields in ({"state":"PartialSucceed"}, {"state":"Failed"}, {"state":None}, {"state":[]},
                       {"state":"Succeed", "status":"Running"}, {"state":"Succeed", "failed_process":1},
                       {"state":"Succeed", "consumed_process":True}, {"state":"Succeed", "total_process":2,"consumed_process":1},
                       {"state":"Succeed", "async_task_id":"foreign"}, {"state":"Succeed", "code":"Failure"}):
            variants.append({"responses":[{"id":"real-task", "status":200, "body":fields}]})
        for data in variants:
            with self.subTest(data=data), self.fresh() as case:
                case.prepare("copy_received")
                case.override = lambda route,options: Response(data) if route.endswith("/batch") else None
                case.assertTrue(case.work())
                case.assertIn(case.state()["error_code"], {"QUERY_TASK_INVALID","QUERY_RESPONSE_INVALID"})
                case.assert_unsettled(case.state()["error_code"])
                case.assertFalse(any(url.endswith("/file/list") for _,url,_ in case.requests))

    def test_bad_source_token_and_provider_errors_never_query_a_task(self):
        from test_remote_transfer_recovery import Response
        for data in ({"share_token":None}, {"share_token":"bad\nheader"}, {"share_token":"x"*8193},
                     {"share_token":"token", "code":False}, {"share_token":"token", "code":[]},
                     {"code":"TooManyRequests"}):
            with self.subTest(data=data), self.fresh() as case:
                case.prepare("copy_received")
                case.override = lambda route,options: Response(data) if route.endswith("get_share_token") else None
                case.assertTrue(case.work())
                code = "QUERY_PROVIDER_ERROR" if "code" in data else "QUERY_SOURCE_TOKEN_INVALID"
                case.assert_unsettled(code, status="ready" if data.get("code")=="TooManyRequests" else "manual")
                case.assertFalse(any(url.endswith("/batch") for _,url,_ in case.requests))

    def test_files_require_exact_original_drive_parent_and_available_state(self):
        cases = [("drive_id","foreign"), ("parent_file_id","other-folder"), ("status","uploading"),
                 ("trashed",True), ("trashed",1), ("punish_flag",1), ("punish_flag",True), ("type",[])]
        for key,value in cases:
            with self.subTest(key=key,value=value), self.fresh() as case:
                case.prepare()
                case.files[0][key]=value
                case.assertTrue(case.work())
                case.assert_unsettled("QUERY_FILES_NOT_OWNED")
                case.assertFalse(any(url.endswith("/share_link/list") for _,url,_ in case.requests))

    def test_missing_duplicate_or_unavailable_target_files_do_not_settle(self):
        for mode in ("missing","duplicate","invalid-id","missing-drive"):
            with self.subTest(mode=mode), self.fresh() as case:
                case.prepare()
                if mode=="missing":case.files.pop()
                elif mode=="duplicate":case.files.append(deepcopy(case.files[0]))
                elif mode=="invalid-id":case.files[0]["file_id"]="root"
                else:case.files[0].pop("drive_id")
                case.assertTrue(case.work())
                case.assert_unsettled("QUERY_FILES_INVALID" if mode in {"duplicate","invalid-id"} else "QUERY_FILES_NOT_OWNED")

    def test_file_pagination_uses_original_marker_and_never_replaces_default_drive(self):
        self.prepare()
        self.file_pages=[{"items":[self.files[0]],"next_marker":"next-files"},
                         {"items":[self.files[1]],"next_marker":""}]
        self.assertTrue(self.work())
        pages=[options["json"] for _,url,options in self.requests if url.endswith("/file/list")]
        self.assertNotIn("marker",pages[0])
        self.assertEqual("next-files",pages[1]["marker"])
        self.assertEqual("new-default-drive",self.client.drive_id)
        self.assertEqual("recovered",self.state()["status"])
        self.assert_read_only()

    def test_marker_loops_and_page_limits_never_prove_file_ownership(self):
        for mode in ("loop","limit","missing-marker","bad-marker"):
            with self.subTest(mode=mode),self.fresh() as case:
                case.prepare()
                if mode=="loop":case.file_pages=[{"items":[],"next_marker":"repeat"}]*2
                elif mode=="limit":case.file_pages=[{"items":[],"next_marker":"page-"+str(i)} for i in range(20)]
                elif mode=="missing-marker":case.file_pages=[{"items":case.files}]
                else:case.file_pages=[{"items":[],"next_marker":"invalid\nmarker"}]
                case.assertTrue(case.work())
                case.assert_unsettled("QUERY_FILES_LOOP" if mode=="loop" else "QUERY_FILES_LIMIT" if mode=="limit" else "QUERY_FILES_INVALID")

    def test_exact_share_file_set_owner_drive_and_identity_are_required(self):
        for key,value,code in (("creator","other","QUERY_SHARE_MISMATCH"), ("drive_id","foreign","QUERY_SHARE_MISMATCH"),
                               ("file_id_list",["target-0"],"QUERY_SHARE_UNKNOWN"),
                               ("file_id_list",["target-0","target-0"],"QUERY_SHARES_INVALID"),
                               ("file_id_list",["target-0","target-1","extra"],"QUERY_SHARE_UNKNOWN"),
                               ("share_url","https://www.alipan.com/s/other","QUERY_RESULT_INVALID")):
            with self.subTest(key=key,value=value),self.fresh() as case:
                case.prepare()
                case.shares[0][key]=value
                case.assertTrue(case.work())
                case.assert_unsettled(code)

    def test_expired_cancelled_or_ambiguous_shares_cannot_recover(self):
        for mode in ("expired","past","cancelled","ambiguous","duplicate","missing-expiration","bad-date"):
            with self.subTest(mode=mode),self.fresh() as case:
                case.prepare()
                if mode=="expired":case.shares[0]["expired"]=True
                elif mode=="past":case.shares[0]["expiration"]="1970-01-01T00:16:43Z"
                elif mode=="cancelled":case.shares[0]["status"]="cancelled"
                elif mode=="ambiguous":case.shares.append({**case.shares[0],"share_id":"second","share_url":"https://www.alipan.com/s/second"})
                elif mode=="duplicate":case.shares.append(deepcopy(case.shares[0]))
                elif mode=="missing-expiration":case.shares[0].pop("expiration")
                else:case.shares[0]["expiration"]="2026-02-31T00:00:00Z"
                case.assertTrue(case.work())
                code="QUERY_SHARE_AMBIGUOUS" if mode=="ambiguous" else "QUERY_SHARES_INVALID" if mode in {"duplicate","missing-expiration","bad-date"} else "QUERY_SHARE_UNKNOWN"
                case.assert_unsettled(code)

    def test_known_share_id_never_recovers_another_share_with_the_same_files(self):
        self.prepare("share_received")
        self.shares=[{**self.shares[0],"share_id":"second","share_url":"https://www.alipan.com/s/second"}]
        self.assertTrue(self.work())
        self.assert_unsettled("QUERY_SHARE_UNKNOWN")

    def test_unknown_share_search_finishes_all_pages_and_rejects_later_ambiguity(self):
        self.prepare()
        self.share_pages=[{"items":self.shares,"next_marker":"page-two"},
                          {"items":[{**self.shares[0],"share_id":"other","share_url":"https://www.alipan.com/s/other"}],"next_marker":""}]
        self.assertTrue(self.work())
        self.assert_unsettled("QUERY_SHARE_AMBIGUOUS")
        self.assertEqual(2,len([url for _,url,_ in self.requests if url.endswith("/share_link/list")]))

    def test_share_marker_loop_limit_and_incomplete_scan_cannot_settle_first_match(self):
        for mode in ("loop","limit","bad-type"):
            with self.subTest(mode=mode),self.fresh() as case:
                case.prepare()
                if mode=="loop":case.share_pages=[{"items":case.shares,"next_marker":"same"},{"items":[],"next_marker":"same"}]
                elif mode=="limit":case.share_pages=[{"items":case.shares if i==0 else [],"next_marker":"page-"+str(i)} for i in range(20)]
                else:case.share_pages=[{"items":case.shares,"next_marker":False}]
                case.assertTrue(case.work())
                case.assert_unsettled("QUERY_SHARES_LOOP" if mode=="loop" else "QUERY_SHARES_LIMIT" if mode=="limit" else "QUERY_SHARES_INVALID")

    def test_expired_old_deliveries_release_and_late_recovery_does_not_charge_them(self):
        self.prepare()
        self.now=1901
        self.assertTrue(self.work())
        self.assertEqual("recovered",self.state()["status"])
        self.assertEqual((10,0),self.fixture.fixture.balance())
        self.assertEqual(0,self.fixture.fixture.count("point_journals WHERE kind='capture'"))
        self.assertEqual(1,self.fixture.fixture.count("resources"))
        self.assert_read_only()

    def test_account_change_after_last_read_never_posts_a_late_result(self):
        for column,value in (("credential_generation",2),("is_active",0),("provider_subject","changed")):
            with self.subTest(column=column),self.fresh() as case:
                case.prepare()
                def checker(_):
                    with transaction(case.path) as conn:
                        conn.execute("UPDATE cloud_accounts SET "+column+"=? WHERE id=?",(value,case.fixture.handle.account_id))
                    return {"state":"ok","file_count":2}
                case.assertTrue(case.work(checker))
                case.assert_unsettled("QUERY_OBJECT_CHANGED")

    def test_transport_http_json_and_body_limit_fail_without_exposing_provider_secrets(self):
        from test_remote_transfer_recovery import Response
        for response,code,status in ((Response({},status=302),"QUERY_HTTP_ERROR","manual"),
                                     (Response({},status=503),"QUERY_HTTP_ERROR","ready"),
                                     (Response(raw=b"not-json-secret"),"QUERY_RESPONSE_INVALID","manual"),
                                     (Response([]),"QUERY_RESPONSE_INVALID","manual"),
                                     (Response(raw=b"x"*(1024*1024+1)),"QUERY_RESPONSE_LIMIT","manual")):
            with self.subTest(code=code,status=status),self.fresh() as case:
                case.prepare()
                case.override=lambda route,options:response
                case.assertTrue(case.work())
                case.assert_unsettled(code,status=status)
                case.assertNotIn("secret",json.dumps(case.state()))

    def test_time_budget_after_checker_stops_settlement(self):
        self.prepare()
        def checker(_):
            self.elapsed=71
            return self.health
        self.assertTrue(self.work(checker))
        self.assert_unsettled("QUERY_TIME_BUDGET",status="ready")

    def test_share_expiring_during_final_check_does_not_deliver_a_dead_link(self):
        self.prepare()
        self.shares[0]["expiration"]="1970-01-01T00:16:45Z"
        def checker(_):
            self.now=1005
            return self.health
        self.assertTrue(self.work(checker))
        self.assert_unsettled("QUERY_SHARE_EXPIRED")

    def test_new_cached_delivery_still_charges_after_single_recovery(self):
        self.prepare()
        self.assertTrue(self.work())
        self.assertEqual((9,0),self.fixture.fixture.balance())
        receipt=self.fixture.fixture.receive(ticket=self.fixture.fixture.ticket_for(
            cloud_name="阿里云盘",source_url="https://www.alipan.com/s/source"),now=1004)
        self.assertEqual("succeeded",receipt["status"])
        self.assertEqual((8,0),self.fixture.fixture.balance())
        self.assertEqual(2,self.fixture.fixture.count("point_journals WHERE kind='capture'"))
        self.assert_read_only()

    def test_share_password_and_reordered_exact_set_are_preserved(self):
        self.prepare()
        self.shares[0].update(file_id_list=["target-1","target-0"],share_pwd="a1b2")
        self.assertTrue(self.work())
        with read_connection(self.path) as conn:
            self.assertEqual("https://www.alipan.com/s/owned?pwd=a1b2",conn.execute("SELECT result_url FROM deliveries").fetchone()[0])
        self.assert_read_only()

    def test_known_share_does_not_require_unbounded_search_for_unrelated_candidates(self):
        self.prepare("share_received")
        self.share_pages=[{"items":self.shares,"next_marker":"unrelated-next-page"}]
        self.assertTrue(self.work())
        self.assertEqual("recovered",self.state()["status"])
        self.assertEqual(1,len([url for _,url,_ in self.requests if url.endswith("/share_link/list")]))
        self.assert_read_only()

    def test_health_failures_are_bounded_retries_not_success(self):
        for health in (None,{}, {"state":"invalid"},{"state":"ok","file_count":0},{"state":"ok","file_count":True}):
            with self.subTest(health=health),self.fresh() as case:
                case.prepare()
                case.health=health
                case.assertTrue(case.work())
                case.assert_unsettled("QUERY_SHARE_UNVERIFIED",status="ready")

    def test_concurrent_recovery_claims_use_the_original_single_query_lease(self):
        from concurrent.futures import ThreadPoolExecutor
        self.prepare()
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs=list(pool.map(lambda _:transfer_recovery.claim(self.path,now=self.now),range(8)))
        self.assertEqual(1,len([job for job in jobs if job]))
        self.assertEqual("running",self.state()["status"])
        self.assertEqual((9,1),self.fixture.fixture.balance())

    def test_main_ledger_lock_does_not_turn_a_valid_remote_result_into_a_second_copy(self):
        self.prepare()
        with transaction(self.path) as conn:
            conn.execute("UPDATE wallets SET locked_reason='isolated-review' WHERE tenant_id=?",(self.fixture.handle.tenant_id,))
        self.assertTrue(self.work())
        self.assertEqual(("manual","SETTLEMENT_PENDING"),(self.state()["status"],self.state()["error_code"]))
        self.assertEqual(1,self.fixture.fixture.count("resources"))
        self.assertEqual(0,self.fixture.fixture.count("point_journals WHERE kind='capture'"))
        self.assertFalse(self.work())
        self.assert_read_only()

    def test_timeout_after_partial_query_preserves_receipts_and_original_release(self):
        self.prepare()
        def hook(route,options):
            if route.endswith("/share_link/list"):self.elapsed=71
        self.hook=hook
        self.assertTrue(self.work())
        self.assert_unsettled("QUERY_TIME_BUDGET",status="ready")
        transfer_jobs.recover_jobs(self.path,now=1901)
        self.assertEqual((10,0),self.fixture.fixture.balance())
        self.assertIsNotNone(self.fixture.state())

    def test_tenant_suspension_after_query_never_settles(self):
        self.prepare()
        def checker(_):
            with transaction(self.path) as conn:
                conn.execute("UPDATE tenants SET status='suspended' WHERE id=?",(self.fixture.handle.tenant_id,))
            return self.health
        self.assertTrue(self.work(checker))
        self.assert_unsettled("QUERY_OBJECT_CHANGED")

    def kill_query(self,phase):
        self.prepare()
        observations=str(Path(self.path).with_name("synthetic-provider-queries.db"))
        with sqlite3.connect(observations) as conn:
            conn.execute("CREATE TABLE queries(route TEXT,payload TEXT)")
        with read_connection(self.path) as conn:
            conn.execute("PRAGMA query_only=OFF")
            self.assertEqual("wal",conn.execute("PRAGMA journal_mode=WAL").fetchone()[0])
        context=multiprocessing.get_context("spawn")
        receiving,sending=context.Pipe(duplex=False)
        process=context.Process(target=_recovery_child,args=(self.path,observations,phase,sending))
        process.start();sending.close()
        def stop():
            if process.is_alive():process.kill()
            process.join(15)
            receiving.close();process.close()
        self.addCleanup(stop)
        self.assertTrue(receiving.poll(30),"Owned recovery child did not reach checkpoint")
        self.assertEqual(phase,receiving.recv())
        self.assertTrue(process.is_alive())
        process.kill();process.join(15)
        self.assertFalse(process.is_alive())
        self.assertNotEqual(0,process.exitcode)
        with sqlite3.connect(observations) as conn:
            routes=[row[0] for row in conn.execute("SELECT route FROM queries ORDER BY rowid")]
        self.assertEqual(["/v2/user/get","/adrive/v3/file/list","/adrive/v3/share_link/list"],routes)
        if phase=="before_post":
            self.assertEqual((9,1),self.fixture.fixture.balance())
            self.assertEqual(0,self.fixture.fixture.count("resources"))
            self.assertEqual(0,self.fixture.fixture.count("point_journals WHERE kind='capture'"))
            self.now=1304
            self.assertFalse(self.work())
            self.now+=31
            self.assertTrue(self.work())
        else:
            self.now=1304
            self.assertFalse(self.work())
            self.assertEqual([],self.requests)
        self.assertEqual((9,0),self.fixture.fixture.balance())
        self.assertEqual(1,self.fixture.fixture.count("point_journals WHERE kind='capture'"))
        self.assertEqual(1,self.fixture.fixture.count("resources"))
        with read_connection(self.path) as conn:
            self.assertEqual("ok",conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([],conn.execute("PRAGMA foreign_key_check").fetchall())
        self.assert_read_only()

    def test_real_process_kill_after_query_before_post_reclaims_lease_once(self):self.kill_query("before_post")

    def test_real_process_kill_after_atomic_post_never_charges_or_queries_again(self):self.kill_query("after_post")
