"""Actual Aliyun copy completion with synthetic transport, never real accounts."""
from copy import deepcopy
from contextlib import contextmanager, nullcontext
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

from src.clients.aliyun_client import AliyunPanClient


class AliyunCopyCompletionTests(unittest.TestCase):
    def client(self, *, asynchronous=True, files=1, batches=None, share_result=None):
        client=object.__new__(AliyunPanClient)
        client.drive_id="owned-drive"
        client._post_anonymous=Mock(return_value={"file_infos":[
            {"file_id":"source-"+str(i),"name":"movie-"+str(i)+".mkv"} for i in range(files)]})
        self.copied=[{"id":str(i),"status":201,"body":{"file_id":"saved-"+str(i),
            **({"async_task_id":"task-"+str(i)} if asynchronous else {})}} for i in range(files)]
        self.batches=list(batches or [])
        self.calls=[]
        def request(method,url,payload=None,**options):
            self.calls.append((method,url,deepcopy(payload),deepcopy(options)))
            if url.endswith("get_share_token"):return {"share_token":"synthetic-share-token"}
            if url.endswith("/batch"):
                if payload["requests"][0]["url"]=="/file/copy":return {"responses":deepcopy(self.copied)}
                if payload["requests"][0]["url"]=="/async_task/get":
                    return deepcopy(self.batches.pop(0) if self.batches else self.task_batch("Running",files=files))
            if url.endswith("/share_link/create"):return share_result if share_result is not None else {"share_url":"https://www.alipan.com/s/owned"}
            raise AssertionError("Unexpected isolated operation")
        client._request=Mock(side_effect=request)
        client._clean_ad_files_and_folders=Mock(return_value=["saved-"+str(i) for i in range(files)])
        client.add_ad=Mock()
        return client

    def task_batch(self,state,*,files=1,**fields):
        return {"responses":[{"id":"task-"+str(i),"status":200,
            "body":{"async_task_id":"task-"+str(i),"state":state,**fields}} for i in range(files)]}

    def store(self,client,*,clock=None):
        with patch("src.clients.aliyun_client.time.sleep"),patch("src.clients.aliyun_client.time.monotonic",side_effect=clock or (lambda:10)):
            return client.store("https://www.alipan.com/s/source")

    def polls(self):
        return [call for call in self.calls if call[1].endswith("/batch") and call[2]["requests"][0]["url"]=="/async_task/get"]

    def test_native_receipts_capture_plan_real_tasks_completion_and_share(self):
        client=self.client(files=2,batches=[self.task_batch("Succeed",files=2)])
        client.begin_transfer_trace()
        events=[]
        with client._transfer_checkpoints(lambda phase,evidence:events.append((phase,deepcopy(evidence)))):
            self.assertIsNotNone(self.store(client)[2])
        self.assertEqual(["copy_planned","copy_received","copy_received","copy_completed",
                          "share_prepared","share_received"],[event[0] for event in events])
        self.assertEqual("owned-drive",events[0][1]["drive_id"])
        self.assertEqual("root",events[0][1]["parent_id"])
        self.assertEqual([{"request_id":"0","source_id":"source-0"},
                          {"request_id":"1","source_id":"source-1"}],events[0][1]["items"])
        self.assertEqual({"request_id":"0","file_id":"saved-0","task_id":"task-0"},events[1][1])
        self.assertEqual(["saved-0","saved-1"],events[-2][1]["file_ids"])
        self.assertEqual("owned",events[-1][1]["share_id"])

    def test_native_receipt_failure_stops_before_the_next_remote_write(self):
        client=self.client(batches=[self.task_batch("Succeed")])
        client.begin_transfer_trace()
        with client._transfer_checkpoints(Mock(side_effect=OSError("Synthetic receipt disk failure"))):
            with self.assertRaises(OSError):self.store(client)
        self.assertFalse(any(call[1].endswith("/batch") or call[1].endswith("/share_link/create")
                             for call in self.calls))

    def test_native_synchronous_receipt_uses_null_task_not_a_fabricated_id(self):
        client=self.client(asynchronous=False)
        client.begin_transfer_trace()
        events=[]
        with client._transfer_checkpoints(lambda phase,evidence:events.append((phase,deepcopy(evidence)))):
            self.assertIsNotNone(self.store(client)[2])
        self.assertEqual({"request_id":"0","file_id":"saved-0","task_id":None},events[1][1])

    def test_native_store_preserves_server_password_in_result_and_durable_receipt(self):
        client=self.client(asynchronous=False,share_result={"share_url":"https://www.alipan.com/s/owned", "share_id":"owned", "share_pwd":"Ab23"})
        client.begin_transfer_trace();events=[]
        with client._transfer_checkpoints(lambda phase,evidence:events.append((phase,deepcopy(evidence)))):
            result=self.store(client)
        self.assertEqual("https://www.alipan.com/s/owned?pwd=Ab23",result[2])
        self.assertEqual(result[2],events[-1][1]["share_url"])
        self.assertEqual("share_received",events[-1][0])
        self.assertNotIn("share_pwd",self.calls[-1][2])

    def test_native_store_invalid_password_cannot_produce_success_receipt(self):
        client=self.client(asynchronous=False,share_result={"share_url":"https://www.alipan.com/s/owned", "share_pwd":"invalid/private"})
        client.begin_transfer_trace();events=[]
        with client._transfer_checkpoints(lambda phase,evidence:events.append(phase)):
            self.assertEqual((None,None,None),self.store(client))
        self.assertEqual("share_prepared",events[-1])

    def test_missing_legacy_response_id_keeps_normal_flow_without_guessing_a_mapping(self):
        client=self.client(asynchronous=False)
        del self.copied[0]["id"]
        client.begin_transfer_trace()
        events=[]
        with client._transfer_checkpoints(lambda phase,evidence:events.append((phase,deepcopy(evidence)))):
            self.assertIsNotNone(self.store(client)[2])
        self.assertEqual(["copy_planned"],[phase for phase,_ in events])

    def test_share_preparation_failure_never_sends_create_or_repeats_advertising(self):
        client=self.client(batches=[self.task_batch("Succeed")])
        client.begin_transfer_trace()
        events=[]
        def record(phase,evidence):
            events.append(phase)
            if phase=="share_prepared":raise OSError("Synthetic preparation failure")
        with client._transfer_checkpoints(record),self.assertRaises(OSError):self.store(client)
        self.assertEqual("share_prepared",events[-1])
        self.assertFalse(any(call[1].endswith("/share_link/create") for call in self.calls))
        client.add_ad.assert_called_once()

    def test_partial_copy_keeps_received_ids_without_completion_or_share_plan(self):
        client=self.client(batches=[self.task_batch("PartialSucceed")])
        client.begin_transfer_trace()
        events=[]
        with client._transfer_checkpoints(lambda phase,evidence:events.append(phase)):
            self.assertEqual((None,None,None),self.store(client))
        self.assertEqual(["copy_planned","copy_received"],events)

    def test_running_copy_is_polled_before_ad_cleanup_or_share(self):
        client=self.client(batches=[self.task_batch("Running"),self.task_batch("Succeed")])
        self.assertEqual(["saved-0"],json.loads(self.store(client)[0]))
        self.assertEqual(2,len(self.polls()))
        self.assertTrue(self.calls[-1][1].endswith("/share_link/create"))
        self.assertEqual(["saved-0"],self.calls[-1][2]["file_id_list"])

    def test_failed_partial_or_unknown_state_never_creates_a_share(self):
        for state in ("Failed","PartialSucceed","unknown",None,True,2):
            with self.subTest(state=state):
                client=self.client(batches=[self.task_batch(state)])
                self.assertEqual((None,None,None),self.store(client))
                client._clean_ad_files_and_folders.assert_not_called()
                client.add_ad.assert_not_called()
                self.assertEqual(1,len(self.polls()))

    def test_synchronous_legacy_copy_does_not_add_polling(self):
        for task in ("absent",""):
            client=self.client(asynchronous=False)
            if task!="absent":self.copied[0]["body"]["async_task_id"]=task
            self.assertEqual(["saved-0"],json.loads(self.store(client)[0]))
            self.assertEqual([],self.polls())

    def test_pending_until_limit_is_not_completed_by_an_allocated_file_id(self):
        client=self.client()
        self.assertEqual((None,None,None),self.store(client))
        self.assertEqual(20,len(self.polls()))
        client._clean_ad_files_and_folders.assert_not_called()

    def test_multiple_async_items_must_all_complete_and_completed_items_are_not_polled_again(self):
        first=self.task_batch("Running",files=2)
        first["responses"][0]["body"]["state"]="Succeed"
        second={"responses":[self.task_batch("Succeed",files=2)["responses"][1]]}
        client=self.client(files=2,batches=[first,second])
        self.assertEqual(["saved-0","saved-1"],json.loads(self.store(client)[0]))
        self.assertEqual(["task-1"],[item["id"] for item in self.polls()[1][2]["requests"]])

    def test_task_ids_missing_duplicate_or_wrong_cannot_become_completion(self):
        valid=self.task_batch("Succeed",files=2)
        variants=[{"responses":valid["responses"][:1]},
                  {"responses":[valid["responses"][0],valid["responses"][0]]}]
        wrong=deepcopy(valid);wrong["responses"][1]["body"]["async_task_id"]="foreign"
        variants.append(wrong)
        wrong=deepcopy(valid);wrong["responses"][1]["id"]="foreign";variants.append(wrong)
        for batch in variants:
            with self.subTest(batch=batch):
                client=self.client(files=2,batches=[batch])
                self.assertEqual((None,None,None),self.store(client))
                client.add_ad.assert_not_called()

    def test_http_or_business_failure_cannot_be_masked_by_success_state(self):
        for fields in ({"error_code":"InternalError"},{"err_code":404},{"code":"Failure"},
                       {"failed_process":1},{"skipped_process":1},{"total_process":2,"consumed_process":1},
                       {"status":"Failed"}):
            with self.subTest(fields=fields):
                client=self.client(batches=[self.task_batch("Succeed",**fields)])
                self.assertEqual((None,None,None),self.store(client))
        for status in (201,401,500,True):
            batch=self.task_batch("Succeed");batch["responses"][0]["status"]=status
            with self.subTest(http=status):
                client=self.client(batches=[batch]);self.assertEqual((None,None,None),self.store(client))

    def test_legacy_status_only_success_and_completed_counts_remain_supported(self):
        batch=self.task_batch("Succeed",total_process=2,consumed_process=2,failed_process=0,skipped_process=0)
        body=batch["responses"][0]["body"];body["status"]=body.pop("state")
        client=self.client(batches=[batch])
        self.assertEqual(["saved-0"],json.loads(self.store(client)[0]))
        self.assertEqual(1,len(self.polls()))

    def test_malformed_batch_and_task_payloads_stop_without_ad_or_share(self):
        for batch in (None,[],{}, {"responses":[]},{"responses":{}},{"responses":[None]},
                      {"responses":[{"id":"task-0","status":200,"body":[]}]}):
            with self.subTest(batch=batch):
                client=self.client(batches=[batch])
                self.assertEqual((None,None,None),self.store(client))
                client.add_ad.assert_not_called()

    def test_late_poll_response_cannot_bypass_total_wait_budget(self):
        now=[0]
        client=self.client(batches=[self.task_batch("Succeed")])
        request=client._request.side_effect
        def late(*args,**kwargs):
            result=request(*args,**kwargs)
            if args[1].endswith("/batch") and args[2]["requests"][0]["url"]=="/async_task/get":now[0]=61
            return result
        client._request.side_effect=late
        self.assertEqual((None,None,None),self.store(client,clock=lambda:now[0]))
        client.add_ad.assert_not_called()

    def test_pending_copy_preserves_provider_file_receipts_but_never_retries_copy(self):
        client=self.client(batches=[self.task_batch("PartialSucceed")]);client.begin_transfer_trace()
        recorder=Mock()
        with client._transfer_file_receipts(recorder):self.assertEqual((None,None,None),self.store(client))
        self.assertEqual("intent",recorder.call_args_list[0].args[0])
        self.assertEqual(("files",["saved-0"]),recorder.call_args_list[1].args)
        copies=[call for call in self.calls if call[1].endswith("/batch") and call[2]["requests"][0]["url"]=="/file/copy"]
        self.assertEqual(1,len(copies))

    def test_invalid_or_duplicate_copy_task_ids_never_start_followup_mutations(self):
        for task in (None,True,1,[],{},"0","root","/path","x"*257):
            client=self.client();self.copied[0]["body"]["async_task_id"]=task
            with self.subTest(task=task):
                self.assertEqual((None,None,None),self.store(client))
                self.assertEqual([],self.polls());client.add_ad.assert_not_called()
        client=self.client(files=2);self.copied[1]["body"]["async_task_id"]="task-0"
        self.assertEqual((None,None,None),self.store(client))
        self.assertEqual([],self.polls())

    def test_invalid_copy_file_ids_and_malformed_members_are_not_shared(self):
        for file_id in (None,True,1,[],{},"0","root","/path","x"*257):
            client=self.client();self.copied[0]["body"]["file_id"]=file_id
            with self.subTest(file_id=file_id):
                self.assertEqual((None,None,None),self.store(client));client.add_ad.assert_not_called()
        for entry in (None,[],{}, {"body":[]},{"body":{},"status":True}):
            client=self.client();self.copied=[entry]
            with self.subTest(entry=entry):self.assertEqual((None,None,None),self.store(client))

    def test_duplicate_copy_response_ids_are_not_an_entire_batch_even_when_files_differ(self):
        client=self.client(files=2);self.copied[1]["id"]="0"
        self.assertEqual((None,None,None),self.store(client));client.add_ad.assert_not_called()

    def test_accepted_copy_without_a_queryable_task_is_not_synchronous_completion(self):
        for status in (202,204,205,206,207):
            client=self.client(asynchronous=False);self.copied[0]["status"]=status
            with self.subTest(status=status):
                self.assertEqual((None,None,None),self.store(client));client.add_ad.assert_not_called()
        client=self.client(batches=[self.task_batch("Succeed")]);self.copied[0]["status"]=202
        self.assertEqual(["saved-0"],json.loads(self.store(client)[0]))
        self.assertEqual(1,len(self.polls()))

    def test_task_queries_are_read_only_bounded_batches_and_do_not_recopy_or_create_shares(self):
        client=self.client(files=101)
        queries=[]
        original=client._request.side_effect
        def response(method,url,payload=None,**options):
            if payload and payload.get("requests",[{}])[0].get("url")=="/async_task/get":
                queries.append(deepcopy(payload))
                self.assertLessEqual(len(payload["requests"]),100)
                self.assertEqual({"X-Share-Token":"synthetic-share-token"},options["extra_headers"])
                return {"responses":[{"id":entry["id"],"status":200,"body":{
                    "state":"Succeed","async_task_id":entry["id"]}} for entry in payload["requests"]]}
            return original(method,url,payload,**options)
        client._request.side_effect=response
        self.assertEqual(101,len(json.loads(self.store(client)[0])))
        self.assertEqual([100,1],[len(entry["requests"]) for entry in queries])
        self.assertTrue(all(entry["method"]=="POST" and entry["url"]=="/async_task/get"
                            and entry["body"]=={"async_task_id":entry["id"]}
                            for query in queries for entry in query["requests"]))

    def test_malformed_optional_counts_cannot_upgrade_success_or_running(self):
        for value in (True,1.0,None,-1,"0",[],{}):
            for key in ("failed_process","skipped_process","total_process","consumed_process"):
                with self.subTest(value=value,key=key):
                    client=self.client(batches=[self.task_batch("Succeed",**{key:value})])
                    self.assertEqual((None,None,None),self.store(client))


class AliyunCopyTransportTests(unittest.TestCase):
    def client(self,status=200,body=None):
        client=object.__new__(AliyunPanClient)
        client.session=Mock();client.session.headers={"Authorization":"Bearer synthetic-private"}
        response=requests.Response();response.status_code=status
        response._content=json.dumps(body if body is not None else {"responses":[]}).encode()
        response.close=Mock()
        client.session.request.return_value=response
        return client,response

    def test_only_2xx_json_objects_are_returned_from_authenticated_transport(self):
        for status in (301,302,304,401,403,429,500,503):
            client,response=self.client(status,{"responses":[{"body":{"state":"Succeed"}}]})
            with self.subTest(status=status),self.assertRaises(requests.HTTPError):
                client._request("POST","https://api.aliyundrive.com/adrive/v4/batch",{})
            response.close.assert_called_once()

    def test_non_object_json_is_rejected_and_transport_resources_are_closed(self):
        for body in ([],True,"bad",17):
            client,response=self.client(body=body)
            with self.subTest(body=body),self.assertRaises(ValueError):
                client._request("POST","https://api.aliyundrive.com/adrive/v4/batch",{})
            response.close.assert_called_once()

    def test_request_keeps_existing_timeout_and_payload_but_never_follows_cookie_redirects(self):
        client,response=self.client(body={"ok":True})
        result=client._request("POST","https://api.aliyundrive.com/adrive/v4/batch",{"requests":[]},
                               extra_headers={"X-Share-Token":"synthetic-source"})
        self.assertEqual({"ok":True},result)
        options=client.session.request.call_args.kwargs
        self.assertEqual(20,options["timeout"])
        self.assertIs(options["allow_redirects"],False)
        self.assertIs(options["verify"],True)
        self.assertEqual({"requests":[]},options["json"])
        response.close.assert_called_once()

    def test_anonymous_share_info_uses_the_same_http_and_json_contract(self):
        for status,body in ((302,{"file_infos":[{}]}),(500,{}),(200,[])):
            client,response=self.client(status,body)
            with patch("src.clients.aliyun_client.requests.post",return_value=response):
                with self.subTest(status=status),self.assertRaises((requests.HTTPError,ValueError)):
                    client._post_anonymous("https://api.aliyundrive.com/adrive/v3/share_link/get_share_by_anonymous",{})
            response.close.assert_called_once()


class AliyunCopyDeliveryTests(unittest.TestCase):
    def scenario(self,mode):
        import test_distribution_deliveries as fixtures
        from src.db.distribution import read_connection,transaction
        from src.db import transfer_jobs
        from src.services.transfer_worker_service import run_one
        fixture=fixtures.DistributionDeliveryTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        path,owner,now=fixture.path,fixture.owner,1001
        account=fixture.accounts[owner]
        with transaction(path) as conn:
            conn.execute("UPDATE cloud_accounts SET cloud_name='阿里云盘',provider_subject='synthetic-subject' WHERE id=?",(account,))
        receipt=fixture.receive(ticket=fixture.ticket_for(cloud_name="阿里云盘",source_url="https://www.alipan.com/s/source"))
        client=object.__new__(AliyunPanClient);client.drive_id="owned-drive";client.session=Mock();client.session.headers={}
        client._post_anonymous=Mock(return_value={"file_infos":[
            {"file_id":"source-one","name":"one.mkv"},{"file_id":"source-two","name":"two.mkv"}]})
        client.add_ad=Mock(return_value=False)
        client.del_file=Mock(side_effect=AssertionError("No remote delete in completion tests"))
        calls=[];responses=[]
        def transport(method,url,**options):
            payload=options.get("json",{});calls.append((url,deepcopy(payload)))
            status=200
            if url.endswith("get_share_token"):data={"share_token":"synthetic-source-token"}
            elif url.endswith("/batch") and payload["requests"][0]["url"]=="/file/copy":
                data={"responses":[{"id":str(i),"status":201,"body":{"file_id":file,
                    **({} if mode=="sync" else {"async_task_id":"task-"+str(i)})}}
                    for i,file in enumerate(("saved-one","saved-two"))]}
            elif url.endswith("/batch") and payload["requests"][0]["url"]=="/async_task/get":
                if mode=="http-error":status=302
                data={"responses":[{"id":entry["id"],"status":200,"body":{"async_task_id":entry["id"],
                    "state":"PartialSucceed" if mode=="partial" else "Running" if mode=="pending" else "Succeed"}}
                    for entry in payload["requests"]]}
            elif url.endswith("/file/get"):
                data={"file_id":payload["file_id"],"name":"retained.mkv"}
            elif url.endswith("/share_link/create"):
                self.assertEqual(["saved-one","saved-two"],payload["file_id_list"])
                data={"share_url":"https://www.alipan.com/s/owned"}
            else:raise AssertionError("Unexpected synthetic provider operation")
            response=requests.Response();response.status_code=status;response._content=json.dumps(data).encode()
            response.close=Mock();responses.append(response);return response
        client.session.request.side_effect=transport
        @contextmanager
        def context(tenant,identity,*,path):
            with transaction(path) as conn:
                conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)",(identity,tenant,"synthetic-lease",now+300))
            try:yield SimpleNamespace(tenant_id=tenant,account_id=identity,generation=1,lease="synthetic-lease",client=client)
            finally:
                with transaction(path) as conn:conn.execute("DELETE FROM agent_account_leases WHERE token='synthetic-lease'")
        failure = (patch("src.db.aliyun_transfer_receipts.record", side_effect=sqlite3.OperationalError("Synthetic full receipt disk"))
                   if mode == "persistence-error" else nullcontext())
        with patch("src.clients.aliyun_client.time.sleep"), failure:
            self.assertTrue(run_one(path,clock=lambda:now,client_context=context,
                                   checker=lambda _: {"state":"ok","file_count":2}))
        delivery=fixture.row("deliveries",receipt["delivery_id"])
        failed=mode in {"pending","partial","http-error","persistence-error"}
        if failed:
            self.assertEqual("reconciliation",delivery["status"]);self.assertIsNone(delivery["result_url"])
            self.assertEqual((9,1),fixture.balance())
            self.assertEqual(0,fixture.count("resources"));self.assertEqual(0,fixture.count("point_journals WHERE kind='capture'"))
            client.add_ad.assert_not_called()
            self.assertFalse(any(url.endswith("/share_link/create") or url.endswith("/file/get") for url,_ in calls))
        else:
            self.assertEqual("succeeded",delivery["status"]);self.assertEqual((9,0),fixture.balance())
            self.assertEqual(1,fixture.count("resources"));self.assertEqual(1,fixture.count("point_journals WHERE kind='capture'"))
            self.assertEqual("https://www.alipan.com/s/owned",delivery["result_url"])
            resource=fixture.row("resources",delivery["resource_id"])
            self.assertEqual(["saved-one","saved-two"],json.loads(resource["file_id"]))
        before=len(calls)
        self.assertFalse(run_one(path,clock=lambda:now+1,client_context=context))
        self.assertEqual(before,len(calls))
        if failed:
            transfer_jobs.recover_jobs(path,now=1901)
            self.assertEqual((10,0),fixture.balance())
        self.assertEqual(0 if mode=="persistence-error" else 1,
                         sum(url.endswith("/batch") and payload["requests"][0]["url"]=="/file/copy" for url,payload in calls))
        for response in responses:response.close.assert_called_once()
        client.del_file.assert_not_called()
        with read_connection(path) as conn:
            self.assertEqual(1,conn.execute("SELECT count(*) FROM transfer_remote_intents WHERE job_id=?",(delivery["transfer_job_id"],)).fetchone()[0])
            self.assertEqual(0 if mode=="persistence-error" else 2,
                             conn.execute("SELECT count(*) FROM transfer_remote_files WHERE job_id=?",(delivery["transfer_job_id"],)).fetchone()[0])
            from src.db.aliyun_transfer_receipts import snapshot
            job=dict(conn.execute("SELECT * FROM transfer_jobs WHERE id=?",(delivery["transfer_job_id"],)).fetchone())
            native=snapshot(conn,job)
            if mode=="persistence-error":self.assertIsNone(native)
            else:
                self.assertEqual("owned-drive",native["context"]["drive_id"])
                self.assertEqual(2,len([item for item in native["items"] if "file_id" in item]))
                self.assertEqual(0 if failed else 2,sum(item["completed"] for item in native["items"]))
                self.assertEqual(None if failed else "owned",native["share_result"]["share_id"] if native["share_result"] else None)
            self.assertEqual("ok",conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([],conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_async_completion_enters_existing_resource_and_single_capture_chain(self):self.scenario("success")

    def test_legacy_synchronous_copy_keeps_existing_delivery_and_charge(self):self.scenario("sync")

    def test_partial_copy_retains_evidence_without_share_or_charge(self):self.scenario("partial")

    def test_pending_copy_uses_existing_uncertain_and_timeout_release_without_recopy(self):self.scenario("pending")

    def test_success_shaped_redirect_cannot_complete_or_charge(self):self.scenario("http-error")

    def test_receipt_database_failure_stops_copy_and_uses_original_timeout_release(self):self.scenario("persistence-error")

