"""MAIN evidence workbench, stale-view fences and transactional recovery."""
from concurrent.futures import ThreadPoolExecutor
import json
import secrets
import sqlite3
import unittest
from unittest.mock import patch

from flask import Flask

from src.db import transfer_jobs as jobs
from src.db.distribution import DistributionError, read_connection, transaction
from src.routes.agent_routes import init_distribution
from src.routes.distribution_admin_routes import admin_csrf
from src.services import distribution_recovery_service as recovery
from src.services.delivery_audit_service import audit_deliveries
import test_distribution_deliveries as fixtures

SECRET = "recovery-secret-" + "s"*40


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.DistributionDeliveryTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.path=self.fixture.path

    def uncertain(self, suffix="one"):
        ticket=self.fixture.ticket_for(source_url=fixtures.SOURCE.replace("source001","recover-"+suffix))
        receipt=self.fixture.receive(ticket=ticket)
        job=jobs.claim_job(self.path,now=1001)
        jobs.mark_remote_started(job["id"],job["lease_token"],self.path,now=1001)
        jobs.mark_uncertain(job["id"],job["lease_token"],self.path,now=1001)
        return job["id"],receipt["delivery_id"]

    def detail(self,kind,identity):
        return recovery.case_detail(kind,str(identity),SECRET,self.path)

    def payload(self,kind,identity,outcome="failure",**changes):
        return {"expected":self.detail(kind,identity)["expected"],"confirmation":str(identity),"reviewed":True,
                "outcome":outcome,"evidence":self.fixture.result() if outcome=="success" else None,
                "reason":"isolated complete evidence review",**changes}

    def resolve(self,kind,identity,data=None,key=None,now=1002):
        return recovery.reconcile_case(kind,str(identity),data or self.payload(kind,identity),SECRET,"admin:review",key or secrets.token_hex(16),self.path,now)

    def error(self,code,fn,*args,**kwargs):
        with self.assertRaises(DistributionError) as caught:fn(*args,**kwargs)
        self.assertEqual(code,caught.exception.code)

    def test_listing_pagination_and_safe_projection(self):
        ids=[self.uncertain(str(i))[0] for i in range(3)]
        page=recovery.list_cases("transfer",self.path,limit=2)
        rest=recovery.list_cases("transfer",self.path,limit=2,before=int(page["next_before"]))
        self.assertEqual((2,1),(len(page["items"]),len(rest["items"])))
        self.assertIsNone(rest["next_before"])
        self.assertEqual(set(ids),{row["id"] for row in page["items"]+rest["items"]})
        detail=self.detail("transfer",ids[0])
        self.assertEqual((1,"1"),(detail["waiting_count"],detail["waiting_reserved_points"]))
        self.assertNotRegex(json.dumps([page,detail]),"source_url|result_url|remote_result|source001|provider_subject|lease_token|credential_key")

    def test_success_settles_once_and_keeps_manual_result_out_of_auto_cleanup(self):
        identity,receipt=self.uncertain()
        data=self.payload("transfer",identity,"success");key=secrets.token_hex(16)
        first=self.resolve("transfer",identity,data,key)
        self.assertEqual(first,self.resolve("transfer",identity,data,key))
        self.assertEqual(("succeeded",0),(first["status"],first["remaining_obligations"]))
        self.assertEqual((9,0),self.fixture.balance())
        self.assertEqual("succeeded",self.fixture.row("deliveries",receipt)["status"])
        self.assertTrue(audit_deliveries(self.path)["ok"])
        with read_connection(self.path) as conn:
            self.assertEqual(0,conn.execute("SELECT count(*) FROM resource_cleanup_proofs").fetchone()[0])
            self.assertEqual(1,conn.execute("SELECT count(*) FROM distribution_admin_actions").fetchone()[0])
            self.assertNotIn("owned001",conn.execute("SELECT result FROM distribution_admin_actions").fetchone()[0])

    def test_confirmed_failure_releases_and_uses_existing_main_fallback(self):
        identity,receipt=self.uncertain()
        result=self.resolve("transfer",identity)
        self.assertEqual("failed",result["status"])
        self.assertEqual((10,0),self.fixture.balance())
        followup=self.fixture.row("deliveries",receipt)
        self.assertEqual("pending",followup["status"])
        self.assertNotEqual(identity,followup["transfer_job_id"])
        self.assertEqual("MAIN",self.fixture.row("transfer_jobs",followup["transfer_job_id"])["owner_tenant_id"])
        self.assertTrue(audit_deliveries(self.path)["ok"])
        self.fixture.finish(share=fixtures.MAIN_SHARE,now=1003)
        self.assertEqual("platform",self.fixture.row("deliveries",receipt)["mode"])
        self.assertEqual((10,0),self.fixture.balance())
        self.assertTrue(audit_deliveries(self.path)["ok"])

    def test_late_verified_success_does_not_charge_expired_receipt(self):
        identity,receipt=self.uncertain()
        self.resolve("transfer",identity,self.payload("transfer",identity,"success"),now=2001)
        self.assertEqual((10,0),self.fixture.balance())
        self.assertEqual("failed",self.fixture.row("deliveries",receipt)["status"])
        self.assertTrue(audit_deliveries(self.path)["ok"])

    def test_evidence_checkbox_confirmation_and_type_are_mandatory(self):
        identity,_=self.uncertain()
        for changes in ({"reviewed":False},{"reviewed":1},{"confirmation":"different"},{"expected":"f"},
                        {"unexpected":True}):
            self.error("EVIDENCE_REQUIRED",self.resolve,"transfer",identity,self.payload("transfer",identity,**changes))
        self.error("INVALID_ARGUMENT",self.resolve,"transfer",identity,self.payload("transfer",identity,"partial"))
        self.error("INVALID_ARGUMENT",self.resolve,"transfer",identity,self.payload("transfer",identity,evidence={"anything":True}))

    def test_stale_account_generation_or_wallet_snapshot_rejected(self):
        identity,_=self.uncertain()
        data=self.payload("transfer",identity,"success")
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET credential_generation=2 WHERE id=?",(self.fixture.accounts[self.fixture.owner],))
        self.error("VERSION_CONFLICT",self.resolve,"transfer",identity,data)
        fresh=self.payload("transfer",identity,"success")
        self.error("RESOURCE_OWNER_CHANGED",self.resolve,"transfer",identity,fresh)
        fresh=self.payload("transfer",identity)
        with transaction(self.path) as conn:conn.execute("UPDATE wallets SET locked_reason='isolated' WHERE tenant_id=?",(self.fixture.owner,))
        self.error("VERSION_CONFLICT",self.resolve,"transfer",identity,fresh)

    def test_foreign_generation_or_original_link_not_accepted_as_success(self):
        identity,_=self.uncertain()
        data=self.payload("transfer",identity,"success",evidence={**self.fixture.result(),"credential_generation":2})
        self.error("RESOURCE_OWNER_CHANGED",self.resolve,"transfer",identity,data)
        with read_connection(self.path) as conn:
            source=conn.execute("SELECT source_url FROM transfer_jobs WHERE id=?",(identity,)).fetchone()[0]
        data=self.payload("transfer",identity,"success",evidence={**self.fixture.result(),"share_link":source})
        self.error("INVALID_REMOTE_RESULT",self.resolve,"transfer",identity,data)

    def test_active_account_lease_prevents_manual_race(self):
        identity,_=self.uncertain()
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)",(self.fixture.accounts[self.fixture.owner],self.fixture.owner,"lease",2**31))
        self.assertTrue(self.detail("transfer",identity)["account_busy"])
        self.error("ACCOUNT_BUSY",self.resolve,"transfer",identity)

    def test_locked_wallet_remains_locked_and_obligation_is_visible(self):
        identity,_=self.uncertain()
        with transaction(self.path) as conn:conn.execute("UPDATE wallets SET locked_reason='isolated lock' WHERE tenant_id=?",(self.fixture.owner,))
        self.assertTrue(self.detail("transfer",identity)["locked_wallets"])
        result=self.resolve("transfer",identity,self.payload("transfer",identity,"success"))
        self.assertEqual(1,result["remaining_obligations"])
        self.assertEqual((9,1),self.fixture.balance())
        with read_connection(self.path) as conn:self.assertEqual("isolated lock",conn.execute("SELECT locked_reason FROM wallets WHERE tenant_id=?",(self.fixture.owner,)).fetchone()[0])

    def test_request_receipt_failure_rolls_back_task_resource_wallet_and_audit(self):
        identity,_=self.uncertain()
        data=self.payload("transfer",identity,"success")
        with transaction(self.path) as conn:conn.execute("CREATE TRIGGER recovery_fail BEFORE INSERT ON distribution_admin_actions BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.resolve("transfer",identity,data)
        self.assertEqual((9,1),self.fixture.balance())
        self.assertEqual("reconciliation",self.fixture.row("transfer_jobs",identity)["status"])
        self.assertEqual(0,self.fixture.count("resources"))
        self.assertEqual(data["expected"],self.detail("transfer",identity)["expected"])

    def test_same_key_concurrent_retry_settles_one_journal(self):
        identity,_=self.uncertain()
        data=self.payload("transfer",identity,"success");key=secrets.token_hex(16)
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(lambda _:self.resolve("transfer",identity,data,key),range(2)))
        self.assertEqual(results[0],results[1]);self.assertEqual((9,0),self.fixture.balance())
        conflict={**data,"outcome":"failure","evidence":None}
        self.error("IDEMPOTENCY_CONFLICT",self.resolve,"transfer",identity,conflict,key)

    def cleanup_case(self):
        from test_distribution_cleanup import CleanupTests
        fixture=CleanupTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        with transaction(fixture.path) as conn:
            conn.execute("INSERT INTO resource_cleanup_jobs(resource_id,tenant_id,status,stage,error_code,created_at,updated_at) VALUES(?,?,'reconciliation','remote_started','REMOTE_DELETE_UNKNOWN',?,?)",(fixture.resource,fixture.fixture.owner,fixture.now,fixture.now))
        self.path=fixture.path
        return fixture

    def test_cleanup_deleted_preserves_history_and_never_calls_remote(self):
        fixture=self.cleanup_case();identity=str(fixture.resource)
        data=self.payload("cleanup",identity,"deleted");before=fixture.fixture.balance()
        with patch("src.services.agent_cleanup_service.run_one",side_effect=AssertionError("No remote cleanup")):
            result=self.resolve("cleanup",identity,data,now=fixture.now)
        self.assertEqual("deleted",result["status"])
        self.assertEqual(before,fixture.fixture.balance())
        self.assertEqual("succeeded",fixture.fixture.row("deliveries",fixture.receipt["delivery_id"])["status"])
        self.assertTrue(audit_deliveries(self.path)["ok"])

    def test_cleanup_old_view_cannot_resolve_new_same_second_attempt(self):
        fixture=self.cleanup_case();identity=str(fixture.resource)
        data=self.payload("cleanup",identity,"not_deleted");key=secrets.token_hex(16)
        with read_connection(self.path) as conn:original=dict(conn.execute("SELECT * FROM resource_cleanup_jobs WHERE resource_id=?",(fixture.resource,)).fetchone())
        result=self.resolve("cleanup",identity,data,key,now=fixture.now)
        self.assertEqual("released",result["status"])
        with transaction(self.path) as conn:
            fields=tuple(original)
            conn.execute("INSERT INTO resource_cleanup_jobs("+",".join(fields)+") VALUES("+",".join("?" for _ in fields)+")",tuple(original.values()))
        self.assertNotEqual(data["expected"],self.detail("cleanup",identity)["expected"])
        self.error("VERSION_CONFLICT",self.resolve,"cleanup",identity,data,now=fixture.now)
        self.assertEqual(result,self.resolve("cleanup",identity,data,key,now=fixture.now))
        self.assertEqual("reconciliation",fixture.row("resource_cleanup_jobs")["status"])

    def test_invalid_ids_cursors_and_dataset_are_rejected(self):
        for kind,identity in (("unknown","x"),("cleanup","0"),("cleanup","１"),("cleanup",str(2**63)),("transfer","x/y")):
            self.error("INVALID_ARGUMENT",self.detail,kind,identity)
        for params in ({"before":0},{"before":True},{"limit":101}):
            self.error("INVALID_ARGUMENT",recovery.list_cases,"transfer",self.path,**params)

    def test_http_auth_csrf_strict_fields_and_no_public_agent_route(self):
        identity,_=self.uncertain()
        app=Flask(__name__);app.config.update(TESTING=True,DISTRIBUTION_ENABLED=True,DISTRIBUTION_DB_PATH=self.path,DISTRIBUTION_SECRET=SECRET,DISTRIBUTION_COOKIE_SECURE=False)
        init_distribution(app);client=app.test_client();base="/admin/api/distribution/recovery/transfer"
        self.assertEqual(401,client.get(base,base_url="http://main.test").status_code)
        client.set_cookie("token","isolated-token",domain="main.test")
        with app.app_context(),patch("src.utils.auth_utils.validate_jwt_token",return_value={"sub":"admin"}):
            self.assertEqual(200,client.get(base,base_url="http://main.test").status_code)
            self.assertEqual(400,client.get(base+"?before=1&before=2",base_url="http://main.test").status_code)
            detail=client.get(base+"/"+identity,base_url="http://main.test")
            self.assertEqual("no-store",detail.headers["Cache-Control"])
            data=self.payload("transfer",identity,"success")
            self.assertEqual(403,client.post(base+"/"+identity+"/resolve",json=data,base_url="http://main.test").status_code)
            headers={"X-Distribution-Admin-CSRF":admin_csrf("isolated-token"),"Idempotency-Key":secrets.token_hex(16)}
            self.assertEqual(400,client.post(base+"/"+identity+"/resolve",json={**data,"tenant_id":"MAIN"},headers=headers,base_url="http://main.test").status_code)
            response=client.post(base+"/"+identity+"/resolve",json=data,headers=headers,base_url="http://main.test")
            self.assertEqual(200,response.status_code,response.data)
            self.assertEqual(404,client.get("/agent-api/v1/recovery/transfer",base_url="http://main.test").status_code)


if __name__ == "__main__":unittest.main()
