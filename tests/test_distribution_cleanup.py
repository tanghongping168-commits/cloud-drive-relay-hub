"""Agent retention, cross-owner fences and uncertain remote deletion recovery."""
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
import json
import secrets
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from src.db.distribution import DistributionError,read_connection,transaction
from src.db.wallets import reconcile_points
from src.services import agent_cleanup_service as cleanup


def process_claim(args):
    path,now=args
    job=cleanup.claim(path,cleanup.ID_CLOUDS,now)
    return job["resource_id"] if job else None


class CleanupTests(unittest.TestCase):
    def setUp(self):
        from test_distribution_deliveries import DistributionDeliveryTests
        self.fixture=DistributionDeliveryTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.path=self.fixture.path
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET provider_subject='official-test-owner' WHERE id=?",(self.fixture.accounts[self.fixture.owner],))
        self.receipt=self.fixture.receive()
        self.job,self.resource=self.fixture.finish()
        self.now=1001+cleanup.RETENTION_SECONDS
        self.deleted=[]

    def row(self,table):
        with read_connection(self.path) as conn:
            row=conn.execute(f"SELECT * FROM {table} WHERE resource_id=?",(self.resource,)).fetchone()
            return dict(row) if row else None

    def candidate(self,now=None):
        return cleanup.inspect_candidates(self.path,cleanup.ID_CLOUDS,now=now or self.now)["items"][0]

    @contextmanager
    def context(self,owner,account_id,path=None,result=True,hook=None,close_error=False):
        self.assertEqual(self.fixture.owner,owner)
        self.assertEqual(self.fixture.accounts[owner],account_id)
        token=secrets.token_hex(16)
        with transaction(path) as conn:
            conn.execute("INSERT INTO agent_account_leases(account_id,tenant_id,token,expires_at) VALUES(?,?,?,?)",(account_id,owner,token,self.now+300))
        def delete(ids):
            self.deleted.append(ids)
            if hook:hook()
            if isinstance(result,Exception):raise result
            return result
        try:
            yield SimpleNamespace(generation=1,lease=token,client=SimpleNamespace(del_file=delete))
            if close_error:raise RuntimeError("private session close error")
        finally:
            with transaction(path) as conn:conn.execute("DELETE FROM agent_account_leases WHERE account_id=? AND token=?",(account_id,token))

    def run_worker(self,**kwargs):
        return cleanup.run_one(self.path,cleanup.ID_CLOUDS,clock=lambda:self.now,client_context=lambda *a,**k:self.context(*a,**k,**kwargs))

    def test_proof_only_for_new_agent_worker_resource(self):
        proof=self.row("resource_cleanup_proofs")
        self.assertEqual(self.fixture.owner,proof["tenant_id"])
        self.assertEqual("official-test-owner",proof["provider_subject"])
        self.assertEqual(self.job["id"],proof["creation_job_id"])
        self.fixture.register(owner="MAIN",share="https://pan.quark.cn/s/main-cleanup-test")
        self.assertEqual(1,len(cleanup.inspect_candidates(self.path,cleanup.ID_CLOUDS,now=self.now)["items"]))

    def test_retention_exact_boundary_and_new_delivery_extends_it(self):
        self.assertEqual("RETENTION_ACTIVE",self.candidate(self.now-1)["reason"])
        self.assertTrue(self.candidate()["eligible"])
        with transaction(self.path) as conn:conn.execute("UPDATE deliveries SET updated_at=1002 WHERE id=?",(self.receipt["delivery_id"],))
        self.assertEqual("RETENTION_ACTIVE",self.candidate()["reason"])

    def test_auto_delete_keeps_history_ledger_and_main_untouched(self):
        balance=self.fixture.balance()
        self.assertTrue(self.run_worker())
        self.assertEqual([["file"]],self.deleted)
        self.assertEqual("deleted",self.row("resource_cleanup_jobs")["status"])
        self.assertEqual(0,self.fixture.row("resources",self.resource)["is_replaced"])
        self.assertEqual("succeeded",self.fixture.row("deliveries",self.receipt["delivery_id"])["status"])
        self.assertEqual(balance,self.fixture.balance())
        self.assertTrue(reconcile_points(self.path)["ok"])
        self.assertFalse(self.run_worker())

    def test_disabled_or_unapproved_never_calls_client(self):
        client=Mock()
        self.assertFalse(cleanup.run_one(self.path,(),clock=lambda:self.now,client_context=client))
        client.assert_not_called()

    def test_unknown_account_identity_or_generation_blocked(self):
        with transaction(self.path) as conn:conn.execute("UPDATE cloud_accounts SET provider_subject=NULL WHERE id=?",(self.fixture.accounts[self.fixture.owner],))
        self.assertEqual("OWNER_OR_GENERATION_CHANGED",self.candidate()["reason"])
        with transaction(self.path) as conn:conn.execute("UPDATE cloud_accounts SET provider_subject='official-test-owner',credential_generation=2 WHERE id=?",(self.fixture.accounts[self.fixture.owner],))
        self.assertEqual("OWNER_OR_GENERATION_CHANGED",self.candidate()["reason"])
        self.assertFalse(self.run_worker());self.assertEqual([],self.deleted)

    def test_active_temp_overlap_or_replay_blocks(self):
        with transaction(self.path) as conn:conn.execute("UPDATE temp_share SET expires_at=datetime(?,'unixepoch') WHERE tenant_id=?",(self.now+1,self.fixture.owner))
        self.assertEqual("LIVE_TEMP_REFERENCE",self.candidate()["reason"])
        with transaction(self.path) as conn:
            conn.execute("UPDATE temp_share SET expires_at=datetime(5000,'unixepoch') WHERE tenant_id=?",(self.fixture.owner,))
            conn.execute("UPDATE deliveries SET replay_until=? WHERE id=?",(self.now+1,self.receipt["delivery_id"]))
        self.assertEqual("LIVE_DELIVERY",self.candidate()["reason"])

    def test_pending_job_or_in_use_account_not_claimed(self):
        with transaction(self.path) as conn:conn.execute("UPDATE transfer_jobs SET status='queued' WHERE id=?",(self.job["id"],))
        self.assertEqual("LIVE_TRANSFER",self.candidate()["reason"])
        self.assertIsNone(cleanup.claim(self.path,cleanup.ID_CLOUDS,self.now))
        with transaction(self.path) as conn:
            conn.execute("UPDATE transfer_jobs SET status='succeeded' WHERE id=?",(self.job["id"],))
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)",(self.fixture.accounts[self.fixture.owner],self.fixture.owner,"busy",self.now+100))
        self.assertIsNone(cleanup.claim(self.path,cleanup.ID_CLOUDS,self.now))

    def test_claim_fences_cached_and_settlement_results(self):
        from src.db import tenant_resources as registry
        self.assertIsNotNone(cleanup.claim(self.path,cleanup.ID_CLOUDS,self.now))
        with transaction(self.path) as conn:
            self.assertIsNone(registry.cached_resource(conn,self.fixture.owner,self.job["source_url"],self.job["cloud_name"],now=self.now))
            with self.assertRaises(DistributionError):registry.resource_for_settlement(conn,self.fixture.owner,self.resource,now=self.now)
            with self.assertRaises(DistributionError):registry.register_resource(conn,self.fixture.owner,self.job["account_id"],1,self.job["source_url"],self.job["cloud_name"],"file","https://pan.quark.cn/s/owned001","test",now=self.now)

    def test_timeout_false_or_partial_result_never_blindly_retried(self):
        self.assertTrue(self.run_worker(result=TimeoutError("PRIVATE-TOKEN")))
        self.assertEqual("reconciliation",self.row("resource_cleanup_jobs")["status"])
        self.assertFalse(self.run_worker())
        self.assertNotIn("PRIVATE-TOKEN",json.dumps(self.row("resource_cleanup_jobs")))
        self.assertEqual(1,len(self.deleted))

    def test_successful_delete_close_error_does_not_redelete(self):
        self.assertTrue(self.run_worker(close_error=True))
        self.assertEqual("deleted",self.row("resource_cleanup_jobs")["status"])
        self.assertFalse(self.run_worker());self.assertEqual(1,len(self.deleted))

    def test_prepared_expired_reclaim_but_remote_expired_quarantined(self):
        first=cleanup.claim(self.path,cleanup.ID_CLOUDS,self.now)
        second=cleanup.claim(self.path,cleanup.ID_CLOUDS,self.now+301)
        self.assertNotEqual(first["lease_token"],second["lease_token"])
        with transaction(self.path) as conn:conn.execute("UPDATE resource_cleanup_jobs SET stage='remote_started' WHERE resource_id=?",(self.resource,))
        self.assertIsNone(cleanup.claim(self.path,cleanup.ID_CLOUDS,self.now+602))
        self.assertEqual("reconciliation",self.row("resource_cleanup_jobs")["status"])

    def test_multiple_processes_only_one_claim(self):
        with ProcessPoolExecutor(max_workers=4) as pool:results=list(pool.map(process_claim,[(self.path,self.now)]*8))
        self.assertEqual(1,results.count(self.resource))

    def test_operator_reconciliation_idempotent_and_without_money_changes(self):
        self.run_worker(result=False)
        cleanup.resolve(self.resource,"operator:test",True,self.path,self.now)
        self.assertEqual({"status":"deleted"},cleanup.resolve(self.resource,"operator:test",True,self.path,self.now))
        self.assertTrue(reconcile_points(self.path)["ok"])

    def test_operator_confirms_not_deleted_explicitly_releases_fence(self):
        self.run_worker(result=False)
        cleanup.resolve(self.resource,"operator:test",False,self.path,self.now)
        self.assertIsNone(self.row("resource_cleanup_jobs"))
        self.assertTrue(self.run_worker())
        self.assertEqual(2,len(self.deleted))

    def test_ids_are_strict_never_root_path_or_malformed_list(self):
        for value in ("/","root","0",'["root"]','["ok",null]','["ok","ok"]','["x",[]]','{bad}',"/same-path",None):
            self.assertIsNone(cleanup.targets(value),value)
        self.assertEqual(["one","two"],cleanup.targets('["one","two"]'))

    def test_uc_requires_completed_async_task_not_only_acceptance(self):
        from src.clients.uc_client import UcPanClient
        client=object.__new__(UcPanClient)
        client._request=Mock(return_value={"status":200,"data":{"task_id":"delete-task"}})
        client._wait_task=Mock(return_value={"status":1})
        self.assertFalse(client.delete_owned_files(["file"]))
        client._wait_task.return_value={"status":2}
        self.assertTrue(client.delete_owned_files(["file"]))
        client._request.return_value={"status":200}
        self.assertFalse(client.delete_owned_files(["file"]))

    def test_quark_requires_completed_delete_task(self):
        from src.clients.quark_client import QuarkPanClient
        client=object.__new__(QuarkPanClient)
        client._request=Mock(return_value={"status":200,"data":{"task_id":"delete-task"}})
        client.task=Mock(return_value={"status":200,"data":{"status":1}})
        self.assertFalse(client.delete_owned_files(["file"]))
        client.task.return_value={"status":200,"data":{"status":2}}
        self.assertTrue(client.delete_owned_files(["file"]))

    def test_xunlei_partial_batch_never_reported_as_full_success(self):
        from src.clients.xunlei_client import XunleiPanClient
        client=object.__new__(XunleiPanClient)
        client._request_pan=Mock(side_effect=[{},None])
        self.assertFalse(client.del_file(["one","two"]))
        client._request_pan=Mock(side_effect=[{},{}])
        self.assertTrue(client.del_file(["one","two"]))

    def test_blocked_oldest_batch_does_not_starve_later_resources(self):
        owner=self.fixture.owner;account=self.fixture.accounts[owner]
        with transaction(self.path) as conn:
            conn.execute("UPDATE resource_cleanup_proofs SET provider_subject=NULL WHERE resource_id=?",(self.resource,))
            for i in range(101):
                file_id=f"extra-{i}"
                rid=conn.execute("""INSERT INTO resources(tenant_id,account_id,credential_generation,file_id,name,share_link,cloud_name,origin_type)
                    VALUES(?,?,1,?,'test',?,'夸克网盘',?)""",(owner,account,file_id,f"https://pan.quark.cn/s/extra-{i}","relay" if i==100 else "manual")).lastrowid
                conn.execute("INSERT INTO resource_cleanup_proofs VALUES(?,?,?,1,'official-test-owner',?,?,1000)",(rid,owner,account,file_id,self.job["id"]))
        self.assertIsNone(cleanup.claim(self.path,cleanup.ID_CLOUDS,self.now))
        job=cleanup.claim(self.path,cleanup.ID_CLOUDS,self.now)
        self.assertIsNotNone(job);self.assertEqual(["extra-100"],job["targets"])

    def test_late_delete_result_cannot_overwrite_expired_lease(self):
        def lose_lease():
            with transaction(self.path) as conn:conn.execute("UPDATE resource_cleanup_jobs SET lease_until=? WHERE resource_id=?",(self.now-1,self.resource))
        self.run_worker(hook=lose_lease)
        self.assertEqual("reconciliation",self.row("resource_cleanup_jobs")["status"])
        self.assertFalse(self.run_worker())

    def test_delete_audit_failure_keeps_intent_and_financial_history(self):
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_cleanup_audit BEFORE INSERT ON distribution_audit WHEN NEW.action='resource.cleaned' BEGIN SELECT RAISE(ABORT,'injected'); END")
        self.run_worker()
        self.assertEqual("reconciliation",self.row("resource_cleanup_jobs")["status"])
        self.assertEqual(1,self.fixture.row("resources",self.resource)["is_replaced"])
        self.assertTrue(reconcile_points(self.path)["ok"])
        self.assertFalse(self.run_worker())


if __name__=="__main__":unittest.main()
