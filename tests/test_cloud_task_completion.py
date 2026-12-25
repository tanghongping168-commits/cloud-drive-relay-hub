"""Real poll/delivery paths with synthetic transport and disposable databases."""
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace
from urllib.parse import urlsplit
import unittest
from unittest.mock import Mock, patch

from src.clients.quark_client import QuarkPanClient
from src.clients.uc_client import UcPanClient


class CloudTaskCompletionTests(unittest.TestCase):
    def clients(self):
        for cls, method, module in ((QuarkPanClient,"task","src.clients.quark_client"),
                                    (UcPanClient,"_wait_task","src.clients.uc_client")):
            client=object.__new__(cls)
            yield client,getattr(client,method),module

    def test_pending_partial_file_ids_do_not_complete_a_task(self):
        for client,poll,module in self.clients():
            for state in (0,1):
                with self.subTest(client=type(client).__name__,state=state):
                    client._request=Mock(side_effect=[
                        {"status":200,"data":{"status":state,"save_as":{"save_as_top_fids":["partial"]}}},
                        {"status":200,"data":{"status":2,"save_as":{"save_as_top_fids":["one","two"]}}}])
                    with patch(module+".time.sleep"):
                        result=poll("task",retries=2)
                    payload=result["data"] if isinstance(client,QuarkPanClient) else result
                    self.assertEqual(["one","two"],payload["save_as"]["save_as_top_fids"])
                    self.assertEqual(2,client._request.call_count)

    def test_pending_share_id_is_not_a_terminal_share(self):
        for client,poll,module in self.clients():
            with self.subTest(client=type(client).__name__):
                client._request=Mock(side_effect=[
                    {"status":200,"data":{"status":1,"share_id":"partial"}},
                    {"status":200,"data":{"status":2,"share_id":"complete"}}])
                with patch(module+".time.sleep"):
                    result=poll("task",retries=2)
                payload=result["data"] if isinstance(client,QuarkPanClient) else result
                self.assertEqual("complete",payload["share_id"])
                self.assertEqual(2,client._request.call_count)

    def test_explicit_failure_wins_over_leftover_file_and_share_ids(self):
        for client,poll,module in self.clients():
            for fields in ({"share_id":"leftover"},{"save_as":{"save_as_top_fids":["leftover"]}}):
                with self.subTest(client=type(client).__name__,fields=fields):
                    client._request=Mock(return_value={"status":200,"data":{"status":3,**fields}})
                    with patch(module+".time.sleep"):
                        self.assertIsNone(poll("task",retries=3))
                    self.assertEqual(1,client._request.call_count)

    def test_missing_invalid_or_unknown_state_cannot_succeed_from_result_fields(self):
        for client,poll,module in self.clients():
            for state in (None,"2",True,2.0,[],{},99):
                with self.subTest(client=type(client).__name__,state=state):
                    client._request=Mock(return_value={"status":200,"data":{"status":state,"share_id":"unsafe"}})
                    with patch(module+".time.sleep"):
                        self.assertIsNone(poll("task",retries=2))
                    self.assertLessEqual(client._request.call_count,2)

    def test_completed_envelope_and_empty_success_tasks_keep_existing_return_shapes(self):
        for client,poll,module in self.clients():
            for extra in ({},{"share_id":"complete"},{"save_as":{"save_as_top_fids":["saved"]}}):
                with self.subTest(client=type(client).__name__,extra=extra):
                    response={"status":200,"data":{"status":2,**deepcopy(extra)}}
                    client._request=Mock(return_value=response)
                    with patch(module+".time.sleep"):
                        result=poll("task",retries=1)
                    self.assertEqual(response if isinstance(client,QuarkPanClient) else response["data"],result)
                    self.assertEqual(1,client._request.call_count)

    def test_pending_until_poll_limit_never_publishes_partial_result(self):
        for client,poll,module in self.clients():
            with self.subTest(client=type(client).__name__):
                client._request=Mock(return_value={"status":200,"data":{"status":1,"share_id":"partial"}})
                with patch(module+".time.sleep"):
                    self.assertIsNone(poll("task",retries=3))
                self.assertEqual(3,client._request.call_count)

    def test_outer_provider_error_cannot_be_overridden_by_success_shaped_data(self):
        for client,poll,module in self.clients():
            with self.subTest(client=type(client).__name__):
                client._request=Mock(return_value={"status":401,"message":"require login [guest]","data":{"status":2,"share_id":"unsafe"}})
                with patch(module+".time.sleep"):
                    self.assertIsNone(poll("task",retries=2))

    def test_invalid_task_payloads_do_not_raise_or_create_any_operation(self):
        for client,poll,module in self.clients():
            for response in (["invalid"],{"status":200,"data":["invalid"]},{"status":200,"data":"invalid"}):
                with self.subTest(client=type(client).__name__,response=response):
                    client._request=Mock(return_value=response)
                    with patch(module+".time.sleep"):
                        self.assertIsNone(poll("task",retries=2))
                    self.assertTrue(all(call.args[0]=="GET" for call in client._request.call_args_list))


class CloudTaskDeliveryTests(unittest.TestCase):
    def scenario(self, cls, mode, *, checkpoint_failure=None):
        import test_distribution_deliveries as fixtures
        from src.db.distribution import read_connection, transaction
        from src.db import transfer_checkpoints
        from src.db import transfer_jobs
        from src.services.transfer_worker_service import run_one
        fixture=fixtures.DistributionDeliveryTests()
        fixture.setUp()
        try:
            cloud,host=("夸克网盘","pan.quark.cn") if cls is QuarkPanClient else ("UC网盘","drive.uc.cn")
            with transaction(fixture.path) as conn:
                conn.execute("UPDATE cloud_accounts SET cloud_name=? WHERE tenant_id=?",(cloud,fixture.owner))
                if checkpoint_failure:
                    self.assertIn(checkpoint_failure,transfer_checkpoints.PHASES)
                    conn.execute("CREATE TRIGGER refuse_checkpoint AFTER INSERT ON transfer_checkpoints WHEN NEW.phase='"+
                                 checkpoint_failure+"' BEGIN SELECT RAISE(ABORT,'isolated persistence fault'); END")
            ticket=fixture.ticket_for(source_url="https://"+host+"/s/source001",cloud_name=cloud)
            receipt=fixture.receive(ticket=ticket)
            client=object.__new__(cls)
            polls={"save":0,"share":0}
            events=[]
            completed=set()

            def request(method,url,payload=None,params=None):
                route=urlsplit(url).path
                events.append((method,route))
                if route.endswith("/sharepage/token"):
                    return {"status":200,"data":{"stoken":"synthetic"}}
                if route.endswith("/sharepage/v2/detail"):
                    return {"status":200,"data":{"token_info":{"stoken":"synthetic"}}}
                if route.endswith("/sharepage/detail"):
                    return {"status":200,"data":{"list":[{"fid":str(i),"share_fid_token":"t","file_name":"file.mkv"} for i in range(2)]}}
                if route.endswith("/sharepage/save"):
                    self.assertEqual(["0","1"],payload["fid_list"])
                    return {"status":200,"data":{"task_id":"save"}}
                if route.endswith("/task"):
                    task=params["task_id"]
                    polls[task]+=1
                    if task=="save":
                        if mode=="save_failure":
                            data={"status":3,"save_as":{"save_as_top_fids":["partial"]}}
                        elif mode=="pending" or polls[task]==1:
                            data={"status":1,"save_as":{"save_as_top_fids":["partial"]}}
                        else:
                            data={"status":2,"save_as":{"save_as_top_fids":["saved-one","saved-two"]}}
                    else:
                        self.assertIn("save",completed)
                        data={"status":3 if mode=="share_failure" else 1 if polls[task]==1 else 2,
                              "share_id":"complete" if polls[task]>1 else "partial"}
                    if data["status"]==2:
                        completed.add(task)
                    return {"status":200,"data":data}
                if route.endswith("/file/sort"):
                    self.assertIn("save",completed)
                    return {"status":200,"data":{"list":[]}}
                if route.endswith("/clouddrive/share"):
                    self.assertIn("save",completed)
                    self.assertEqual(["saved-one","saved-two"],payload["fid_list"])
                    if mode=="share_response_lost":
                        return None
                    return {"status":200,"data":{"task_id":"share"}}
                if route.endswith("/share/password"):
                    self.assertIn("share",completed)
                    self.assertEqual("complete",payload["share_id"])
                    return {"status":200,"data":{"share_url":"https://"+host+"/s/owned001"}}
                raise AssertionError("Unexpected provider operation: "+route)

            client._request=Mock(side_effect=request)

            @contextmanager
            def context(owner,account,*,path):
                with transaction(path) as conn:
                    conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)",(account,owner,"synthetic",1301))
                try:
                    yield SimpleNamespace(tenant_id=owner,account_id=account,generation=1,lease="synthetic",client=client)
                finally:
                    with transaction(path) as conn:
                        conn.execute("DELETE FROM agent_account_leases WHERE account_id=? AND token='synthetic'",(account,))

            module="src.clients.quark_client" if cls is QuarkPanClient else "src.clients.uc_client"
            with patch(module+".time.sleep"):
                self.assertTrue(run_one(fixture.path,clock=lambda:1001,client_context=context,
                                        checker=lambda _: {"state":"ok","file_count":2}))
            delivery=fixture.row("deliveries",receipt["delivery_id"])
            job=fixture.row("transfer_jobs",delivery["transfer_job_id"])
            with read_connection(fixture.path) as conn:
                checkpoints=transfer_checkpoints.listing(conn,job["id"])
            expected_phases=(transfer_checkpoints.PHASES[:transfer_checkpoints.PHASES.index(checkpoint_failure)] if checkpoint_failure
                             else transfer_checkpoints.PHASES if mode=="success"
                             else transfer_checkpoints.PHASES[:4] if mode=="share_failure"
                             else transfer_checkpoints.PHASES[:3] if mode=="share_response_lost"
                             else transfer_checkpoints.PHASES[:1])
            self.assertEqual(list(expected_phases),[item["phase"] for item in checkpoints])
            self.assertIsNone(getattr(client,"_distribution_checkpoint_recorder",None))
            if mode=="success" and not checkpoint_failure:
                self.assertEqual("succeeded",delivery["status"])
                self.assertEqual((9,0),fixture.balance())
                self.assertEqual(1,fixture.count("point_journals WHERE kind='capture'"))
                self.assertEqual(1,fixture.count("resources WHERE tenant_id<>'MAIN'"))
                self.assertEqual("remote_done",job["stage"])
                self.assertEqual({"save":2,"share":2},polls)
            else:
                self.assertEqual(("reconciliation","remote_started"),(job["status"],job["stage"]))
                self.assertEqual("reconciliation",delivery["status"])
                self.assertIsNone(delivery["result_url"])
                self.assertEqual((9,1),fixture.balance())
                self.assertEqual(0,fixture.count("point_journals WHERE kind='capture'"))
                self.assertEqual(0,fixture.count("resources WHERE tenant_id<>'MAIN'"))
                before=len(events)
                self.assertFalse(run_one(fixture.path,clock=lambda:1002,client_context=context))
                self.assertEqual(before,len(events))
                transfer_jobs.recover_jobs(fixture.path,now=1901)
                self.assertEqual((10,0),fixture.balance())
                if mode in {"save_failure","pending"} or checkpoint_failure in transfer_checkpoints.PHASES[:3]:
                    self.assertFalse(any(route.endswith("/clouddrive/share") for _,route in events))
                self.assertFalse(any(route.endswith("/share/password") for _,route in events))
            self.assertFalse(any("delete" in route for _,route in events))
        finally:
            fixture.doCleanups()

    def test_pending_then_completed_real_adapter_charges_once_for_both_clouds(self):
        for cls in (QuarkPanClient,UcPanClient):
            with self.subTest(client=cls.__name__):
                self.scenario(cls,"success")

    def test_failed_save_with_partial_ids_never_shares_or_charges(self):
        for cls in (QuarkPanClient,UcPanClient):
            with self.subTest(client=cls.__name__):
                self.scenario(cls,"save_failure")

    def test_failed_share_with_leftover_id_never_publishes_or_charges(self):
        for cls in (QuarkPanClient,UcPanClient):
            with self.subTest(client=cls.__name__):
                self.scenario(cls,"share_failure")

    def test_poll_exhaustion_does_not_create_another_transfer_or_lose_frozen_points(self):
        for cls in (QuarkPanClient,UcPanClient):
            with self.subTest(client=cls.__name__):
                self.scenario(cls,"pending")

    def test_persistence_failure_at_every_boundary_stops_before_the_next_provider_step(self):
        from src.db.transfer_checkpoints import PHASES
        for cls in (QuarkPanClient,UcPanClient):
            for phase in PHASES:
                with self.subTest(client=cls.__name__,phase=phase):
                    self.scenario(cls,"success",checkpoint_failure=phase)

    def test_lost_share_submission_keeps_prepared_file_ids_without_inventing_a_task_id(self):
        for cls in (QuarkPanClient,UcPanClient):
            with self.subTest(client=cls.__name__):
                self.scenario(cls,"share_response_lost")
