"""Real evidence/ledger transactions, reference protection and exact-delete failure recovery."""
from contextlib import contextmanager
from contextlib import ExitStack
import json
import multiprocessing
import os
import secrets
import sqlite3
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.db import transfer_jobs as jobs, transfer_remote_files as files
from src.db.distribution import DistributionError, read_connection, transaction
from src.services import distribution_recovery_service as recovery, transfer_orphan_service as orphans
from src.services import orphan_cleanup_service as cleanup
from src.services import remote_intent_review_service as intents
from src.services.delivery_audit_service import audit_deliveries
import test_distribution_deliveries as fixtures

SECRET = "orphan-review-"+"s"*48
AGED = 1001+7*86400


def _receipt_process(path, job, before_commit, pipe):
    os.environ["PYTHON_DOTENV_DISABLED"]="1"
    from src.db import transfer_remote_files as receipts
    original=receipts.transaction
    def pause():
        pipe.send("inside" if before_commit else "after")
        time.sleep(30)
        raise RuntimeError("Isolated parent did not stop writer")
    @contextmanager
    def gated(value):
        with original(value) as conn:
            if before_commit:
                conn.create_function("hold_orphan_receipt",0,pause)
                conn.execute("CREATE TEMP TRIGGER pause_receipt AFTER INSERT ON transfer_remote_files BEGIN SELECT hold_orphan_receipt(); END")
            yield conn
    with patch.object(receipts,"transaction",gated):
        receipts.record(job["id"],job["lease_token"],"files",["killed-save"],path=path,now=1001,
            handle=SimpleNamespace(tenant_id=job["owner_tenant_id"],account_id=job["account_id"],generation=1,lease="child-receipt"))
    pause()


def _cleanup_process(path, remote_path, pipe):
    os.environ["PYTHON_DOTENV_DISABLED"]="1"
    @contextmanager
    def context(owner,account,*,path):
        with transaction(path) as conn:
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)",(account,owner,"child-delete",AGED+300))
        def delete(values):
            with sqlite3.connect(remote_path) as conn:
                conn.execute("INSERT INTO calls(file_ref) VALUES(?)",(values[0],))
            pipe.send("remote-requested")
            time.sleep(30)
            return True
        yield SimpleNamespace(tenant_id=owner,account_id=account,generation=1,lease="child-delete",client=SimpleNamespace(delete_owned_files=delete))
    with ExitStack() as guards:
        guards.enter_context(patch("requests.sessions.Session.request",side_effect=AssertionError("No live provider")))
        guards.enter_context(patch("curl_cffi.requests.Session.request",side_effect=AssertionError("No live provider")))
        cleanup.run_one(path,{fixtures.CLOUD},clock=lambda:AGED,client_context=context)


class OrphanTests(unittest.TestCase):
    def setUp(self):
        OrphanTests.new_case(self)

    def new_case(self, subject="physical-one"):
        self.fixture = fixtures.DistributionDeliveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.path = self.fixture.path
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET provider_subject=? WHERE id=?", (subject,self.fixture.accounts[self.fixture.owner]))
        self.receipt = self.fixture.receive()
        self.job = jobs.claim_job(self.path, now=1001)
        jobs.mark_remote_started(self.job["id"], self.job["lease_token"], self.path, now=1001)
        self.settings = {"DISTRIBUTION_CLEANUP_APPROVED_CLOUDS":"夸克网盘"}

    def record(self, event="files", values=None, **changes):
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)",(self.job["account_id"],self.fixture.owner,"receipt-lease",1100))
        try:
            return files.record(self.job["id"], self.job["lease_token"], event,
                ["owned-one"] if values is None and event == "files" else values, path=self.path, now=1001,
                handle=SimpleNamespace(tenant_id=self.fixture.owner,account_id=self.job["account_id"],generation=1,lease="receipt-lease"),**changes)
        finally:
            with transaction(self.path) as conn:
                conn.execute("DELETE FROM agent_account_leases WHERE token='receipt-lease'")

    def saved(self, **changes):
        self.record("intent")
        self.record(**changes)
        with read_connection(self.path) as conn:
            self.identity = str(conn.execute("SELECT id FROM transfer_remote_files WHERE job_id=? ORDER BY id LIMIT 1", (self.job["id"],)).fetchone()[0])
        return self.identity

    def terminal(self):
        self.saved()
        jobs.mark_uncertain(self.job["id"], self.job["lease_token"], self.path, now=1001)
        view = recovery.case_detail("transfer", self.job["id"], SECRET, self.path)
        recovery.reconcile_case("transfer", self.job["id"], {"expected":view["expected"],"confirmation":self.job["id"],
            "reviewed":True,"outcome":"failure","evidence":None,"reason":"isolated physical result review"},
            SECRET,"admin:review",secrets.token_hex(16),self.path,1002)
        self.fixture.finish(share=fixtures.MAIN_SHARE, now=1003)

    def detail(self, now=AGED):
        return orphans.case_detail(self.identity, SECRET, self.path, now=now, settings=self.settings)

    def payload(self, outcome="cleanup", now=AGED, **changes):
        return {"expected":self.detail(now)["expected"],"confirmation":self.identity,"reviewed":True,
                "outcome":outcome,"evidence":None,"reason":"verified isolated physical file and all references",**changes}

    def resolve(self, data=None, key=None, now=AGED):
        return orphans.reconcile_case(self.identity, data or self.payload(now=now), SECRET, "admin:review",
            key or secrets.token_hex(16), self.path, now, settings=self.settings)

    def error(self, code, fn, *args, **kwargs):
        with self.assertRaises(DistributionError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)

    @contextmanager
    def client(self, owner, account, path):
        with transaction(path) as conn:
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)", (account,owner,"isolated-lease",AGED+1000))
        try:
            yield SimpleNamespace(client=self.remote,tenant_id=owner,account_id=account,generation=1,lease="isolated-lease")
        finally:
            with transaction(path) as conn:
                conn.execute("DELETE FROM agent_account_leases WHERE token='isolated-lease'")

    def test_receipt_requires_intent_and_is_immutable_idempotent_and_fenced(self):
        self.error("ACCOUNT_LEASE_LOST", files.record, self.job["id"], self.job["lease_token"], "files", ["owned-one"],path=self.path,now=1001)
        self.saved()
        self.record()
        for sql in ("UPDATE transfer_remote_files SET file_ref='other'", "DELETE FROM transfer_remote_files",
                    "INSERT OR REPLACE INTO transfer_remote_files SELECT * FROM transfer_remote_files",
                    "UPDATE transfer_remote_intents SET provider_subject='other'", "DELETE FROM transfer_remote_intents"):
            with self.assertRaises(sqlite3.IntegrityError), transaction(self.path) as conn:
                conn.execute(sql)
        self.error("INVALID_REMOTE_RECEIPT", self.record, name="changed")
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET provider_subject='changed' WHERE id=?", (self.job["account_id"],))
        self.error("RESOURCE_OWNER_CHANGED", self.record)

    def test_invalid_file_ids_paths_and_duplicate_arrays_never_persist(self):
        self.record("intent")
        for value in (["0"],["root"],["/private"],["one","one"],[["nested"]],[True],["a/b"],[],["x"*257]):
            self.error("INVALID_REMOTE_RECEIPT", self.record, values=value)
        for value in (["/"],["/a/../private"],["/a//private"],["/a\\private"],["/x\nprivate"]):
            self.error("INVALID_REMOTE_RECEIPT", self.record, values=value, kind="path")
        self.assertEqual(0,self.fixture.count("transfer_remote_files"))

    def test_partial_save_is_visible_after_manual_failure_and_main_fallback(self):
        self.terminal()
        view=self.detail()
        self.assertEqual([],view["reasons"])
        self.assertTrue(view["cleanup_allowed"])
        self.assertEqual(self.identity,orphans.list_cases(self.path)["items"][0]["id"])
        self.assertNotRegex(json.dumps(view),"physical-one|source001|provider_subject|lease_token|credential_key")
        self.assertEqual((10,0),self.fixture.balance())

    def test_retention_boundary_is_exact_and_does_not_release_held_points(self):
        self.saved()
        view=self.detail(AGED-1)
        self.assertIn("ORPHAN_RETENTION_ACTIVE",view["reasons"])
        self.assertIn("ORPHAN_OBLIGATIONS_PENDING",view["reasons"])
        self.assertFalse(view["cleanup_allowed"])
        self.assertEqual((9,1),self.fixture.balance())
        self.assertEqual((1,"1",False),(view["waiting_count"],view["waiting_reserved_points"],view["locked_wallets"]))
        self.error("ORPHAN_NOT_SAFE",self.resolve)

    def test_multiple_waiters_show_real_reservations_and_wallet_lock_changes(self):
        self.fixture.receive();self.fixture.receive();self.saved()
        view=self.detail()
        self.assertEqual((3,"3",False),(view["waiting_count"],view["waiting_reserved_points"],view["locked_wallets"]))
        data=self.payload("keep")
        with transaction(self.path) as conn:
            conn.execute("UPDATE wallets SET locked_reason='isolated manual review' WHERE tenant_id=?",(self.fixture.owner,))
        locked=self.detail()
        self.assertEqual((3,"3",True),(locked["waiting_count"],locked["waiting_reserved_points"],locked["locked_wallets"]))
        self.error("VERSION_CONFLICT",self.resolve,data)

    def test_current_owner_main_listing_candidates_and_paths_are_protected(self):
        self.terminal()
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET credential_generation=2 WHERE id=?",(self.job["account_id"],))
        self.assertIn("ORPHAN_OWNER_UNPROVEN",self.detail()["reasons"])
        self.error("ORPHAN_NOT_SAFE",self.resolve)

    def test_missing_subject_never_becomes_creation_proof(self):
        self.new_case(None)
        self.terminal()
        self.assertFalse(self.detail()["cleanup_allowed"])
        self.assertFalse(self.detail()["adopt_allowed"])

    def test_live_and_unknown_resources_block_deletion_and_absence_confirmation(self):
        self.terminal()
        for value in ('["owned-one"]', 'bad/path'):
            with transaction(self.path) as conn:
                conn.execute("INSERT INTO resources(tenant_id,account_id,credential_generation,file_id,name,share_link,cloud_name) VALUES(?,?,1,?,'private','https://pan.quark.cn/s/protected',?)",(self.fixture.owner,self.job["account_id"],value,fixtures.CLOUD))
            self.assertFalse(self.detail()["cleanup_allowed"])
            self.assertFalse(self.detail()["absent_allowed"])
            self.error("ORPHAN_NOT_SAFE",self.resolve)
            with transaction(self.path) as conn:
                conn.execute("DELETE FROM resources WHERE share_link='https://pan.quark.cn/s/protected'")

    def test_existing_share_is_adopted_without_recharging_or_reopening_old_delivery(self):
        self.terminal()
        old=self.fixture.row("deliveries",self.receipt["delivery_id"])
        data=self.payload("adopt",evidence={"file_id":"owned-one","share_link":fixtures.SHARE,"name":"recovered","credential_generation":1})
        key=secrets.token_hex(16)
        first=self.resolve(data,key)
        self.assertEqual(first,self.resolve(data,key))
        self.assertIsNotNone(first["resource_id"])
        self.assertEqual(old,self.fixture.row("deliveries",self.receipt["delivery_id"]))
        self.assertEqual((10,0),self.fixture.balance())
        self.assertEqual(0,self.fixture.count("resource_cleanup_proofs"))
        self.assertTrue(self.detail()["review_current"])
        self.assertTrue(audit_deliveries(self.path)["ok"])

    def test_original_link_or_different_file_cannot_be_adopted(self):
        self.terminal()
        for evidence, code in (({"file_id":"private","share_link":fixtures.SHARE,"name":"x","credential_generation":1},"ORPHAN_NOT_SAFE"),
                ({"file_id":"owned-one","share_link":fixtures.SOURCE,"name":"x","credential_generation":1},"INVALID_REMOTE_RESULT")):
            self.error(code,self.resolve,self.payload("adopt",evidence=evidence))

    def test_approval_stale_view_and_idempotency_do_not_duplicate_cleanup(self):
        self.terminal()
        data=self.payload();key=secrets.token_hex(16)
        first=self.resolve(data,key)
        self.assertEqual(first,self.resolve(data,key))
        self.assertEqual(1,self.fixture.count("transfer_orphan_cleanup"))
        self.error("VERSION_CONFLICT",self.resolve,data)

    def test_new_reference_after_approval_cancels_without_remote_delete(self):
        self.terminal();self.resolve()
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO resources(tenant_id,account_id,credential_generation,file_id,name,share_link,cloud_name) VALUES(?,?,1,'owned-one','private',?,?)",(self.fixture.owner,self.job["account_id"],fixtures.SHARE,fixtures.CLOUD))
        self.remote=SimpleNamespace(delete_owned_files=Mock(return_value=True))
        self.assertFalse(cleanup.run_one(self.path,{fixtures.CLOUD},clock=lambda:AGED,client_context=self.client))
        self.remote.delete_owned_files.assert_not_called()

    def test_exact_delete_success_never_uses_store_or_legacy_parent_cleanup(self):
        self.terminal();self.resolve()
        self.remote=SimpleNamespace(delete_owned_files=Mock(return_value=True),del_file=Mock(side_effect=AssertionError("broad helper forbidden")),store=Mock(side_effect=AssertionError("no replay")))
        self.assertTrue(cleanup.run_one(self.path,{fixtures.CLOUD},clock=lambda:AGED,client_context=self.client))
        self.remote.delete_owned_files.assert_called_once_with(["owned-one"])
        self.assertEqual("deleted",self.detail()["cleanup_status"])
        self.assertFalse(cleanup.run_one(self.path,{fixtures.CLOUD},clock=lambda:AGED+1,client_context=self.client))
        self.assertEqual((10,0),self.fixture.balance())

    def test_unknown_delete_is_not_retried_and_requires_explicit_resolution(self):
        self.terminal();self.resolve()
        self.remote=SimpleNamespace(delete_owned_files=Mock(side_effect=RuntimeError("private-cookie")))
        cleanup.run_one(self.path,{fixtures.CLOUD},clock=lambda:AGED,client_context=self.client)
        self.assertEqual("reconciliation",self.detail()["cleanup_status"])
        self.assertFalse(cleanup.run_one(self.path,{fixtures.CLOUD},clock=lambda:AGED+100,client_context=self.client))
        self.assertEqual(1,self.remote.delete_owned_files.call_count)
        self.resolve(self.payload("not_deleted"))
        self.assertEqual("cancelled",self.detail()["cleanup_status"])
        self.assertEqual((10,0),self.fixture.balance())

    def test_prepared_kill_can_retry_but_remote_started_kill_cannot(self):
        self.terminal();self.resolve()
        claim=cleanup.claim(self.path,{fixtures.CLOUD},now=AGED)
        self.assertIsNotNone(claim)
        second=cleanup.claim(self.path,{fixtures.CLOUD},now=AGED+301)
        self.assertIsNotNone(second)
        with transaction(self.path) as conn:
            conn.execute("UPDATE transfer_orphan_cleanup SET stage='remote_started' WHERE file_record_id=?",(int(self.identity),))
        self.assertIsNone(cleanup.claim(self.path,{fixtures.CLOUD},now=AGED+602))
        self.assertEqual("reconciliation",self.detail(AGED+602)["cleanup_status"])

    def test_unapproved_provider_and_legacy_delete_only_never_execute(self):
        self.terminal();self.settings={}
        self.error("ORPHAN_NOT_SAFE",self.resolve)
        self.settings={"DISTRIBUTION_CLEANUP_APPROVED_CLOUDS":fixtures.CLOUD};self.resolve()
        self.remote=SimpleNamespace(del_file=Mock(return_value=True))
        cleanup.run_one(self.path,{fixtures.CLOUD},clock=lambda:AGED,client_context=self.client)
        self.remote.del_file.assert_not_called()
        self.assertEqual("cancelled",self.detail()["cleanup_status"])

    def test_expired_review_never_authorizes_a_later_delete(self):
        self.terminal();self.resolve()
        self.remote=SimpleNamespace(delete_owned_files=Mock(return_value=True))
        self.assertFalse(cleanup.run_one(self.path,{fixtures.CLOUD},clock=lambda:AGED+901,client_context=self.client))
        self.remote.delete_owned_files.assert_not_called()
        self.assertEqual("cancelled",self.detail(AGED+901)["cleanup_status"])

    def test_adopting_one_object_protects_the_remaining_files_of_the_same_save(self):
        self.record("intent");self.record(values=["owned-one","owned-two"])
        with read_connection(self.path) as conn:
            rows=conn.execute("SELECT id FROM transfer_remote_files ORDER BY id").fetchall()
        self.identity=str(rows[0][0])
        jobs.mark_uncertain(self.job["id"],self.job["lease_token"],self.path,now=1001)
        jobs.recover_jobs(self.path,now=1901)
        self.resolve(self.payload("adopt",evidence={"file_id":"owned-one","share_link":fixtures.SHARE,"name":"owned","credential_generation":1}))
        self.identity=str(rows[1][0])
        self.assertIn("ORPHAN_REFERENCED",self.detail()["reasons"])
        self.error("ORPHAN_NOT_SAFE",self.resolve)

    def test_http_main_auth_csrf_and_strict_payload_apply_to_the_new_cases(self):
        from flask import Flask
        from src.routes.agent_routes import init_distribution
        from src.routes.distribution_admin_routes import admin_csrf
        self.terminal()
        app=Flask(__name__);app.config.update(TESTING=True,DISTRIBUTION_ENABLED=True,DISTRIBUTION_DB_PATH=self.path,
            DISTRIBUTION_SECRET=SECRET,DISTRIBUTION_COOKIE_SECURE=False)
        init_distribution(app);client=app.test_client();base="/admin/api/distribution/recovery/orphan"
        self.assertEqual(401,client.get(base,base_url="http://main.test").status_code)
        client.set_cookie("token","isolated-token",domain="main.test")
        with app.app_context(),patch("src.utils.auth_utils.validate_jwt_token",return_value={"sub":"admin"}):
            response=client.get(base+"/"+self.identity,base_url="http://main.test")
            self.assertEqual(200,response.status_code,response.data)
            self.assertEqual("no-store",response.headers["Cache-Control"])
            data={**self.payload("keep"),"expected":response.json["data"]["expected"]}
            self.assertEqual(403,client.post(base+"/"+self.identity+"/resolve",json=data,base_url="http://main.test").status_code)
            headers={"X-Distribution-Admin-CSRF":admin_csrf("isolated-token"),"Idempotency-Key":secrets.token_hex(16)}
            self.assertEqual(400,client.post(base+"/"+self.identity+"/resolve",json={**data,"tenant_id":"MAIN"},headers=headers,base_url="http://main.test").status_code)
            self.assertEqual(200,client.post(base+"/"+self.identity+"/resolve",json=data,headers=headers,base_url="http://main.test").status_code)
            self.assertEqual(404,client.get("/agent-api/v1/recovery/orphan",base_url="http://main.test").status_code)

    def test_main_legacy_local_delete_keeps_orphan_review_history(self):
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET provider_subject='main-physical' WHERE id=?",(self.fixture.accounts["MAIN"],))
            conn.execute("INSERT INTO pricing_rules(version,points_per_yuan,delivery_cost_points) VALUES(2,100,20)")
        self.fixture.receive()
        main=jobs.claim_job(self.path,now=1001)
        self.assertEqual("MAIN",main["owner_tenant_id"])
        jobs.mark_remote_started(main["id"],main["lease_token"],self.path,now=1001)
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)",(main["account_id"],"MAIN","main-orphan-receipt",1100))
        files.record(main["id"],main["lease_token"],"files",["main-owned"],path=self.path,now=1001,
            handle=SimpleNamespace(tenant_id="MAIN",account_id=main["account_id"],generation=1,lease="main-orphan-receipt"))
        with transaction(self.path) as conn:
            conn.execute("DELETE FROM agent_account_leases WHERE token='main-orphan-receipt'")
            self.identity=str(conn.execute("SELECT id FROM transfer_remote_files WHERE job_id=?",(main["id"],)).fetchone()[0])
        jobs.mark_uncertain(main["id"],main["lease_token"],self.path,now=1001)
        jobs.recover_jobs(self.path,now=1901)
        result=self.resolve(self.payload("adopt",evidence={"file_id":"main-owned","share_link":fixtures.MAIN_SHARE,"name":"main","credential_generation":1}))
        with transaction(self.path) as conn:
            conn.execute("DELETE FROM resources WHERE tenant_id='MAIN' AND id=?",(result["resource_id"],))
            review=conn.execute("SELECT decision,resource_id FROM transfer_orphan_reviews WHERE file_record_id=?",(int(self.identity),)).fetchone()
            self.assertEqual(("adopt",None),tuple(review))
            self.assertEqual(1,conn.execute("SELECT count(*) FROM transfer_remote_files WHERE id=?",(int(self.identity),)).fetchone()[0])
        self.assertFalse(self.detail()["cleanup_allowed"])

    def kill_child(self,target,args,expected):
        context=multiprocessing.get_context("spawn")
        parent,child=context.Pipe(duplex=False)
        process=context.Process(target=target,args=(*args,child),name="isolated-orphan-review")
        process.start();child.close()
        try:
            self.assertTrue(parent.poll(25),"No boundary reached by isolated process")
            self.assertEqual(expected,parent.recv())
            self.assertTrue(process.is_alive())
            process.kill();process.join(15)
            self.assertFalse(process.is_alive())
        finally:
            if process.is_alive():process.kill();process.join(15)
            parent.close();process.close()

    def test_real_kill_inside_and_after_file_receipt_transaction(self):
        for before in (True,False):
            if not before:self.new_case()
            with sqlite3.connect(self.path) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)",(self.job["account_id"],self.fixture.owner,"child-receipt",1100))
            self.kill_child(_receipt_process,(self.path,self.job,before),"inside" if before else "after")
            self.assertEqual(0 if before else 1,self.fixture.count("transfer_remote_files"))
            jobs.recover_jobs(self.path,now=1182)
            self.assertEqual("reconciliation",self.fixture.row("transfer_jobs",self.job["id"])["status"])
            self.assertEqual((9,1),self.fixture.balance())
            with read_connection(self.path) as conn:
                self.assertEqual("ok",conn.execute("PRAGMA integrity_check").fetchone()[0])
                self.assertEqual([],conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_real_kill_after_delete_request_does_not_repeat_external_effect(self):
        from pathlib import Path
        self.terminal();self.resolve()
        remote_path=str(Path(self.fixture.directory.name)/"synthetic-remote.db")
        with sqlite3.connect(remote_path) as conn:
            conn.execute("CREATE TABLE calls(file_ref TEXT)")
        self.kill_child(_cleanup_process,(self.path,remote_path),"remote-requested")
        self.assertIsNone(cleanup.claim(self.path,{fixtures.CLOUD},now=AGED+301))
        self.assertEqual("reconciliation",self.detail(AGED+301)["cleanup_status"])
        self.assertIsNone(cleanup.claim(self.path,{fixtures.CLOUD},now=AGED+302))
        with sqlite3.connect(remote_path) as conn:
            self.assertEqual([("owned-one",)],conn.execute("SELECT file_ref FROM calls").fetchall())
        self.assertEqual((10,0),self.fixture.balance())


class IntentReviewTests(unittest.TestCase):
    setUp = OrphanTests.setUp
    error = OrphanTests.error

    def view(self):
        return intents.case_detail(self.job["id"],SECRET,self.path)

    def data(self,outcome="locate",**changes):
        return {"expected":self.view()["expected"],"confirmation":self.job["id"],"reviewed":True,"outcome":outcome,
            "evidence":{"file_ids":["located-one"],"ref_kind":"id","name":"located"} if outcome=="locate" else None,
            "reason":"isolated reviewed physical account findings",**changes}

    def resolve(self,data=None,key=None):
        return intents.reconcile_case(self.job["id"],data or self.data(),SECRET,"admin:review",key or secrets.token_hex(16),self.path,1002)

    def test_no_identifier_job_stays_visible_and_located_files_never_authorize_delete(self):
        jobs.mark_uncertain(self.job["id"],self.job["lease_token"],self.path,now=1001)
        self.assertEqual(self.job["id"],intents.list_cases(self.path)["items"][0]["id"])
        view=self.view()
        self.assertEqual((1,"1",False),(view["waiting_count"],view["waiting_reserved_points"],view["locked_wallets"]))
        data=self.data();key=secrets.token_hex(16)
        self.assertEqual(self.resolve(data,key),self.resolve(data,key))
        with read_connection(self.path) as conn:
            receipt=dict(conn.execute("SELECT * FROM transfer_remote_files").fetchone())
        self.assertEqual("listing_candidate",receipt["provenance"])
        self.assertFalse(orphans.case_detail(str(receipt["id"]),SECRET,self.path,now=AGED,settings=self.settings)["cleanup_allowed"])
        self.assertEqual((9,1),self.fixture.balance())
        self.assertEqual("reconciliation",self.fixture.row("transfer_jobs",self.job["id"])["status"])

    def test_absence_note_does_not_release_funds_or_erase_the_unknown_operation(self):
        jobs.mark_uncertain(self.job["id"],self.job["lease_token"],self.path,now=1001)
        self.resolve(self.data("absent"))
        self.assertEqual("absent",intents.list_cases(self.path)["items"][0]["decision"])
        self.assertEqual((9,1),self.fixture.balance())
        self.assertEqual(0,self.fixture.count("transfer_remote_files"))

    def test_changed_account_stale_view_and_invalid_discovery_are_rejected(self):
        data=self.data()
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET credential_generation=2 WHERE id=?",(self.job["account_id"],))
        self.error("VERSION_CONFLICT",self.resolve,data)
        self.error("RESOURCE_OWNER_CHANGED",self.resolve,self.data())

    def test_root_duplicate_unknown_keys_and_non_string_outcome_are_rejected(self):
        for evidence in ({"file_ids":["root"],"ref_kind":"id","name":"x"},
            {"file_ids":["one","one"],"ref_kind":"id","name":"x"},
            {"file_ids":["one"],"ref_kind":"id","name":"x","extra":True}):
            self.error("INVALID_ARGUMENT",self.resolve,self.data(evidence=evidence))
        self.error("INVALID_ARGUMENT",self.resolve,self.data(outcome=[]))

    def test_schema13_upgrade_preserves_job_and_balance_without_invented_identity(self):
        from pathlib import Path
        import hashlib
        import subprocess
        import sys
        from src.db.distribution import SCHEMA_VERSION
        before=self.fixture.row("transfer_jobs",self.job["id"])
        with transaction(self.path) as conn:
            for table in ("aliyun_transfer_receipts","transfer_orphan_reviews","transfer_orphan_cleanup","transfer_intent_reviews","transfer_remote_files","transfer_remote_intents"):
                conn.execute("DROP TABLE "+table)
            conn.execute("DELETE FROM distribution_migrations WHERE version>=14")
        backup=Path(self.fixture.directory.name)/"before-v14.db"
        result=subprocess.run([sys.executable,str(Path(__file__).resolve().parents[1]/"scripts/migrate_distribution.py"),
            "--database",self.path,"--main-host","main.test","--backup",str(backup)],
            env={**os.environ,"PYTHON_DOTENV_DISABLED":"1","PYTHONIOENCODING":"utf-8"},capture_output=True,text=True,encoding="utf-8",timeout=30)
        self.assertEqual(0,result.returncode,result.stderr)
        digest=hashlib.sha256(backup.read_bytes()).hexdigest()
        with sqlite3.connect(backup) as old:
            self.assertEqual(13,old.execute("SELECT max(version) FROM distribution_migrations").fetchone()[0])
            self.assertIsNone(old.execute("SELECT name FROM sqlite_master WHERE name='transfer_remote_intents'").fetchone())
            self.assertIsNone(old.execute("SELECT name FROM sqlite_master WHERE name='aliyun_transfer_receipts'").fetchone())
        from src.db.distribution import migrate
        migrate(self.path,"main.test")
        self.assertEqual(digest,hashlib.sha256(backup.read_bytes()).hexdigest())
        with read_connection(self.path) as conn:
            self.assertEqual(SCHEMA_VERSION,conn.execute("SELECT max(version) FROM distribution_migrations").fetchone()[0])
            from src.db.aliyun_transfer_receipts import schema_present
            self.assertTrue(schema_present(conn))
            self.assertEqual(0,conn.execute("SELECT count(*) FROM aliyun_transfer_receipts").fetchone()[0])
        self.assertEqual(before,self.fixture.row("transfer_jobs",self.job["id"]))
        self.assertEqual((9,1),self.fixture.balance())
        self.assertEqual(0,self.fixture.count("transfer_remote_intents"))
        self.resolve()
        with read_connection(self.path) as conn:
            self.assertIsNone(conn.execute("SELECT provider_subject FROM transfer_remote_intents").fetchone()[0])
            self.assertEqual("ok",conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([],conn.execute("PRAGMA foreign_key_check").fetchall())


