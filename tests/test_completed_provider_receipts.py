"""Five actual adapter return paths, real DB posting and spawned process loss.

Provider transports are synthetic. These tests do not certify live protocols or
recover an operation whose provider response was never received.
"""
from contextlib import contextmanager
import multiprocessing
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.clients.baidu_client import BaiduPanClient
from src.clients.caiyun_client import CaiyunPanClient
from src.clients.guangya_client import GuangyaPanClient
from src.clients.wukong_client import WukongPanClient
from src.clients.xunlei_client import XunleiPanClient
from src.db import transfer_jobs as jobs
from src.db.distribution import read_connection, transaction
from src.services.transfer_worker_service import run_one
import test_distribution_deliveries as fixtures

CLOUDS = {
    "百度网盘": "https://pan.baidu.com/s/", "迅雷网盘": "https://pan.xunlei.com/s/",
    "移动云盘": "https://yun.139.com/shareweb/#/w/i/", "光鸭云盘": "https://www.guangyapan.com/s/",
    "悟空网盘": "https://pan.wkbrowser.com/s/",
}


def completed_client(cloud):
    owned=CLOUDS[cloud]+"owned"
    if cloud=="百度网盘":
        client=object.__new__(BaiduPanClient)
        client._parse_share_url=Mock(return_value=("source",""))
        client._get_share_page_info=Mock(return_value=("sid","uk",[1],["file.mkv"]))
        client._transfer_file=Mock(return_value={"fs_id":101,"path":"/saved.mkv"})
        client._clean_ad_files=Mock(return_value=True)
        client._create_share=Mock(return_value=owned)
    elif cloud=="移动云盘":
        client=object.__new__(CaiyunPanClient);client.account="synthetic-account"
        client._share_entries=Mock(return_value=({"lkName":"file.mkv"},[{"coID":"source-file","coName":"file.mkv"}]))
        client._list_personal=Mock(side_effect=[[],[{"fileId":"saved","name":"file.mkv","type":"file"}]])
        client._transfer=Mock(return_value=True);client._create_share=Mock(return_value=owned)
    elif cloud=="迅雷网盘":
        client=object.__new__(XunleiPanClient)
        client._parse_share_url=Mock(return_value=("source",""));client._get_access_token=Mock(return_value="synthetic-token")
        client._request_pan=Mock(side_effect=[
            {"files":[{"id":"source-file","name":"file.mkv"}],"pass_code_token":"synthetic-pass"},
            {"restore_task_id":"task"},{"progress":100,"params":{"trace_file_ids":{"source-file":"saved"}}},
            {"share_url":owned}])
        client._clean_ad_files_and_folders=Mock(return_value=["saved"])
    else:
        cls=GuangyaPanClient if cloud=="光鸭云盘" else WukongPanClient
        client=object.__new__(cls)
        client._parse_share_url=Mock(return_value=("source",""));client._get_access_token=Mock(return_value="synthetic-token")
        client._request_api=Mock(side_effect=[
            {"files":[{"id":"source-file","name":"file.mkv"}],"pass_code_token":"synthetic-pass"},
            {"file_ids":["saved"]},{"share_url":owned}])
    client.add_ad=Mock()
    return client


def client_context(client, path, *, expires=2000):
    @contextmanager
    def context(owner, account, *, path):
        lease="completed-result-test"
        with transaction(path) as conn:
            conn.execute("INSERT INTO agent_account_leases(account_id,tenant_id,token,expires_at) VALUES(?,?,?,?)",
                         (account,owner,lease,expires))
        try:
            yield SimpleNamespace(tenant_id=owner,account_id=account,generation=1,lease=lease,client=client)
        finally:
            with transaction(path) as conn:
                conn.execute("DELETE FROM agent_account_leases WHERE account_id=? AND token=?",(account,lease))
    return context


def pause_after_commit(path, cloud, pipe):
    client=completed_client(cloud)
    original=client._transfer_result_receipt
    @contextmanager
    def gated(recorder):
        def checkpoint(result):
            recorder(result)
            pipe.send("completed-result-committed")
            time.sleep(60)
        with original(checkpoint):
            yield
    client._transfer_result_receipt=gated
    run_one(path,clock=lambda:1001,checker=lambda _: {"state":"ok","file_count":1},
            client_context=client_context(client,path))


class CompletedProviderReceiptTests(unittest.TestCase):
    def scenario(self,cloud):
        fixture=fixtures.DistributionDeliveryTests();fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with transaction(fixture.path) as conn:
            conn.execute("UPDATE cloud_accounts SET cloud_name=?,provider_subject='synthetic-subject' WHERE id=?",
                         (cloud,fixture.accounts[fixture.owner]))
        receipt=fixture.receive(ticket=fixture.ticket_for(source_url=CLOUDS[cloud]+"source",cloud_name=cloud))
        receipt={**receipt,"job_id":fixture.row("deliveries",receipt["delivery_id"])["transfer_job_id"]}
        return fixture,receipt

    def test_each_real_adapter_emits_the_complete_result_and_restores_context(self):
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                client=completed_client(cloud);client.begin_transfer_trace();record=Mock()
                with client._transfer_result_receipt(record):
                    result=client.store(CLOUDS[cloud]+"source")
                self.assertTrue(result[0]);self.assertEqual(CLOUDS[cloud]+"owned",result[2])
                record.assert_called_once_with(result)
                self.assertIsNone(client._distribution_result_recorder)

    def test_all_five_process_loss_after_committed_result_resumes_without_reentering_cloud(self):
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                fixture,receipt=self.scenario(cloud)
                parent,child=multiprocessing.get_context("spawn").Pipe()
                process=multiprocessing.get_context("spawn").Process(target=pause_after_commit,args=(fixture.path,cloud,child))
                process.start();child.close()
                try:
                    self.assertTrue(parent.poll(25),"Child must reach the real committed-result boundary")
                    self.assertEqual("completed-result-committed",parent.recv())
                    row=fixture.row("transfer_jobs",receipt["job_id"])
                    self.assertEqual(("remote_done","remote_done"),(row["status"],row["stage"]))
                    self.assertEqual((9,1),fixture.balance())
                finally:
                    if process.is_alive():process.terminate()
                    process.join(10);parent.close()
                self.assertFalse(process.is_alive())
                with read_connection(fixture.path) as conn:
                    expiry=conn.execute("SELECT lease_until FROM transfer_jobs WHERE id=?",(receipt["job_id"],)).fetchone()[0]
                no_cloud=Mock(side_effect=AssertionError("Completed result must never replay cloud operations"))
                check=Mock(return_value={"state":"ok","file_count":1})
                self.assertTrue(run_one(fixture.path,clock=lambda:expiry+1,client_context=no_cloud,checker=check))
                no_cloud.assert_not_called();check.assert_called_once_with(CLOUDS[cloud]+"owned")
                self.assertEqual("succeeded",fixture.row("deliveries",receipt["delivery_id"])["status"])
                self.assertEqual((9,0),fixture.balance())
                self.assertFalse(run_one(fixture.path,clock=lambda:expiry+2,client_context=no_cloud,checker=check))
                self.assertEqual((9,0),fixture.balance())

    def test_failed_result_persistence_does_not_settle_or_replay_a_remote_mutation(self):
        for cloud in CLOUDS:
            with self.subTest(cloud=cloud):
                fixture,receipt=self.scenario(cloud)
                client=completed_client(cloud)
                with patch.object(jobs,"record_remote_result",side_effect=OSError("synthetic disk failure")):
                    self.assertTrue(run_one(fixture.path,clock=lambda:1001,checker=lambda _: {"state":"ok"},
                        client_context=client_context(client,fixture.path)))
                self.assertEqual("reconciliation",fixture.row("transfer_jobs",receipt["job_id"])["status"])
                self.assertEqual((9,1),fixture.balance())
                self.assertEqual(0,fixture.count("resources"))
                self.assertFalse(run_one(fixture.path,clock=lambda:1002,client_context=Mock()))

    def test_incomplete_result_never_emits_a_completion_receipt(self):
        client=completed_client("迅雷网盘");client.begin_transfer_trace();record=Mock()
        with client._transfer_result_receipt(record):
            for result in ((None,"partial",None),("saved","partial","")):
                self.assertEqual(result,client._completed_transfer_result(*result))
        record.assert_not_called()

    def test_baidu_pending_second_copy_preserves_first_receipt_and_enters_review(self):
        cloud = "百度网盘"
        fixture, receipt = self.scenario(cloud)
        with patch.object(BaiduPanClient, "_get_bdstoken", return_value="synthetic"):
            client = BaiduPanClient("BDUSS=synthetic")
        self.addCleanup(client.session.close)
        client._get_share_page_info = Mock(return_value=("sid", "uk", [101, 102], ["first.txt", "second.txt"]))
        client._request = Mock(side_effect=[
            {"errno": 0, "extra": {"list": [{"to_fs_id": "201", "to": "/first(1).txt"}]}},
            {"errno": 0, "task_id": 999, "extra": {}},
        ])
        client._clean_ad_files = Mock(return_value=True)
        client.add_ad = Mock()
        client.del_file = Mock()
        client._create_share = Mock()
        context = client_context(client, fixture.path)
        checker = Mock(return_value={"state": "ok", "file_count": 2})
        self.assertTrue(run_one(fixture.path, clock=lambda: 1001, checker=checker, client_context=context))
        self.assertEqual("reconciliation", fixture.row("transfer_jobs", receipt["job_id"])["status"])
        self.assertEqual((9, 1), fixture.balance())
        self.assertEqual(0, fixture.count("resources"))
        self.assertEqual(0, fixture.count("point_journals WHERE kind='capture'"))
        with read_connection(fixture.path) as conn:
            files = conn.execute("SELECT ref_kind,file_ref,provenance FROM transfer_remote_files WHERE job_id=?",
                (receipt["job_id"],)).fetchall()
            self.assertEqual([("path", "/first(1).txt", "provider_response")], [tuple(row) for row in files])
        self.assertFalse(run_one(fixture.path, clock=lambda: 1002, checker=checker, client_context=context))
        self.assertEqual(2, client._request.call_count)
        client._clean_ad_files.assert_called_once_with("/first(1).txt")
        client.del_file.assert_not_called()
        client._create_share.assert_not_called()
