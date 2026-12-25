"""Administrative isolation, accounting, revocation and concurrency gates."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import json
import secrets
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from flask import Flask
from werkzeug.security import generate_password_hash

from src.db.distribution import DistributionError,migrate,read_connection,transaction
from src.db.wallets import reconcile_points,reserve_points,wallet_summary
from src.routes.agent_routes import init_distribution
from src.routes.distribution_admin_routes import admin_csrf
from src.services import distribution_admin_service as admin
from src.services.agent_auth_service import login_agent,authenticate_agent
from src.services.tenant_service import register_agent


class AdminTests(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory(prefix="pan-admin-tests-")
        self.addCleanup(self.directory.cleanup)
        self.path=str(Path(self.directory.name)/"test.db")
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript((Path(__file__).resolve().parents[1]/"schema_sqlite.sql").read_text(encoding="utf-8"))
        migrate(self.path,"main.test")
        with patch("src.services.tenant_service.generate_password_hash",side_effect=lambda v:generate_password_hash(v,method="pbkdf2:sha256:1000")):
            self.a=register_agent("agent.one","password-test-2026",secrets.token_hex(16),"shops.test","s"*50,True,self.path)
            self.b=register_agent("agent.two","password-test-2026",secrets.token_hex(16),"shops.test","s"*50,True,self.path)
        self.actor="admin:review"

    def key(self):
        return secrets.token_hex(16)

    def code(self,expected,fn,*args,**kwargs):
        with self.assertRaises(DistributionError) as caught:
            fn(*args,**kwargs)
        self.assertEqual(expected,caught.exception.code)

    def adjust(self,amount=10,key=None,actor=None,reason="isolated review",tenant=None):
        return admin.adjust_points(tenant or self.a["tenant_id"],amount,reason,actor or self.actor,key or self.key(),self.path,1000)

    def status(self,expected="active",status="suspended",key=None):
        return admin.change_status(self.a["tenant_id"],expected,status,"isolated review",self.actor,key or self.key(),self.path,1000)

    def test_admin_cannot_change_main_or_nonexistent(self):
        self.code("NOT_FOUND",self.adjust,tenant="MAIN")
        self.code("NOT_FOUND",admin.tenant_detail,"missing",self.path)
        self.code("FORBIDDEN",self.adjust,actor="agent:pretender")

    def test_adjustment_balanced_and_replay_once(self):
        key=self.key()
        first=self.adjust(key=key)
        self.assertEqual(first,self.adjust(key=key))
        self.assertEqual(10,wallet_summary(self.a["tenant_id"],self.path)["available"])
        self.assertTrue(reconcile_points(self.path)["ok"])
        self.assertEqual(1,len(admin.action_history(self.path)))
        self.code("IDEMPOTENCY_CONFLICT",self.adjust,11,key)
        self.code("IDEMPOTENCY_CONFLICT",self.adjust,10,key,reason="another review")

    def test_same_key_independent_admins_do_not_collide_in_ledger(self):
        key=self.key()
        self.adjust(key=key)
        self.adjust(key=key,actor="admin:second")
        self.assertEqual(20,wallet_summary(self.a["tenant_id"],self.path)["available"])

    def test_negative_adjustment_never_touches_reserved_or_overdraws(self):
        self.adjust(10)
        reserve_points(self.a["tenant_id"],"reservation","a"*64,path=self.path,now=1000)
        self.code("INSUFFICIENT_POINTS",self.adjust,-10)
        self.adjust(-9)
        wallet=wallet_summary(self.a["tenant_id"],self.path)
        self.assertEqual((0,1),(wallet["available"],wallet["reserved"]))
        self.assertTrue(reconcile_points(self.path)["ok"])

    def test_invalid_amount_reason_and_state_do_not_write(self):
        for amount in (0,True,1.2,"1",2**70):
            with self.assertRaises(DistributionError):
                self.adjust(amount)
        for reason in ("", "x",None,"a\nbcd","x\ud800abc"):
            self.code("INVALID_ARGUMENT",self.adjust,reason=reason)
        self.code("INVALID_ARGUMENT",self.status,[],"active")
        self.assertEqual([],admin.action_history(self.path))

    def test_operator_receipt_failure_rolls_back_points_outbox_and_audit(self):
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_action BEFORE INSERT ON distribution_admin_actions BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.adjust()
        self.assertEqual(0,wallet_summary(self.a["tenant_id"],self.path)["available"])
        self.assertTrue(reconcile_points(self.path)["ok"])
        with read_connection(self.path) as conn:
            self.assertEqual(0,conn.execute("SELECT count(*) FROM point_journals").fetchone()[0])

    def test_pause_revoke_sessions_cas_and_replay(self):
        raw=login_agent("agent.one","password-test-2026",self.path,now=900)
        key=self.key()
        result=self.status(key=key)
        self.assertEqual(result,self.status(key=key))
        self.code("AUTH_REQUIRED",authenticate_agent,raw,self.path,now=1000)
        self.code("VERSION_CONFLICT",self.status)
        self.status("suspended","active")
        self.assertEqual("active",admin.tenant_detail(self.a["tenant_id"],self.path)["status"])
        self.code("AUTH_REQUIRED",authenticate_agent,raw,self.path,now=1000)

    def test_pause_releases_pending_points_and_prevents_new_cloud_job(self):
        from test_distribution_deliveries import DistributionDeliveryTests
        from src.db import transfer_jobs
        fixture=DistributionDeliveryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        receipt=fixture.receive()
        admin.change_status(fixture.owner,"active","suspended","isolated review",self.actor,self.key(),fixture.path,1001)
        self.assertEqual((10,0),fixture.balance())
        self.assertEqual("failed",fixture.row("deliveries",receipt["delivery_id"])["status"])
        self.assertIsNone(transfer_jobs.claim_job(fixture.path,now=1002))

    def test_pause_locked_wallet_still_stops_shop_without_silent_money_repair(self):
        from test_distribution_deliveries import DistributionDeliveryTests
        from src.db import transfer_jobs
        fixture=DistributionDeliveryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        receipt=fixture.receive()
        with transaction(fixture.path) as conn:
            conn.execute("UPDATE wallets SET locked_reason='test-lock' WHERE tenant_id=?",(fixture.owner,))
        admin.change_status(fixture.owner,"active","suspended","isolated review",self.actor,self.key(),fixture.path,1001)
        self.assertEqual("reconciliation",fixture.row("deliveries",receipt["delivery_id"])["status"])
        self.assertEqual((9,1),fixture.balance())
        self.assertIsNone(transfer_jobs.claim_job(fixture.path,now=1002))

    def test_pricing_is_versioned_cas_and_keeps_frozen_snapshot(self):
        self.adjust()
        reserve_points(self.a["tenant_id"],"existing","a"*64,path=self.path,now=1000)
        key=self.key()
        data=admin.change_pricing(1,200,3,"isolated review",self.actor,key,self.path,1000)
        self.assertEqual(data,admin.change_pricing(1,200,3,"isolated review",self.actor,key,self.path,1000))
        self.code("VERSION_CONFLICT",admin.change_pricing,1,200,3,"isolated review",self.actor,self.key(),self.path,1000)
        with read_connection(self.path) as conn:
            row=conn.execute("SELECT cost_points,price_version FROM point_reservations WHERE id='existing'").fetchone()
            self.assertEqual((1,1),tuple(row))
        self.assertEqual(2,len(admin.pricing_history(self.path)))

    def test_concurrent_price_publication_one_wins_without_lost_update(self):
        def publish(_):
            try:
                return admin.change_pricing(1,100,2,"isolated review",self.actor,self.key(),self.path,1000)["version"]
            except DistributionError as exc:
                return exc.code
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(publish,range(8)))
        self.assertEqual(1,results.count(2))
        self.assertEqual(7,results.count("VERSION_CONFLICT"))

    def test_concurrent_same_adjustment_receipt_one_posting(self):
        key=self.key()
        with ThreadPoolExecutor(max_workers=4) as pool:
            reports=list(pool.map(lambda _:self.adjust(10,key),range(12)))
        self.assertEqual(1,len({r["journal_id"] for r in reports}))
        self.assertEqual(10,wallet_summary(self.a["tenant_id"],self.path)["available"])

    def test_queries_metadata_redaction_and_filters(self):
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO cloud_accounts(tenant_id,cloud_name,account_name,credential) VALUES(?,'夸克网盘','label','SECRET-CREDENTIAL')",(self.a["tenant_id"],))
        self.assertNotIn("SECRET-CREDENTIAL",json.dumps(admin.tenant_detail(self.a["tenant_id"],self.path)))
        self.assertEqual(1,len(admin.list_tenants(self.path,query="agent.one")["items"]))
        self.assertEqual(0,len(admin.list_tenants(self.path,query="' OR 1=1")["items"]))
        self.assertEqual([],admin.activity(self.a["tenant_id"],self.path)["items"])
        self.assertEqual(0,admin.operations(self.path)["wallets_locked"])

    def test_http_admin_only_host_csrf_strict_fields_and_receipts(self):
        import jwt
        def validate(token):
            if token!="valid-admin-cookie":
                raise jwt.InvalidTokenError()
            return {"sub":"isolated-admin"}
        app=Flask(__name__)
        app.config.update(TESTING=True,DISTRIBUTION_ENABLED=True,DISTRIBUTION_DB_PATH=self.path,
                          DISTRIBUTION_SECRET="s"*50,DISTRIBUTION_MANAGED_DOMAIN="shops.test",DISTRIBUTION_COOKIE_SECURE=False)
        init_distribution(app)
        client=app.test_client()
        with patch.dict(sys.modules,{"src.utils.auth_utils":SimpleNamespace(validate_jwt_token=validate)}):
            url="https://main.test"
            self.assertEqual(401,client.get("/admin/api/distribution/tenants",base_url=url).status_code)
            client.set_cookie("token","valid-admin-cookie",domain="main.test")
            self.assertEqual(200,client.get("/admin/api/distribution/tenants",base_url=url).status_code)
            with app.app_context():
                csrf=admin_csrf("valid-admin-cookie")
            payload={"tenant_id":self.a["tenant_id"],"amount":10,"reason":"isolated review"}
            headers={"X-Distribution-Admin-CSRF":csrf,"Idempotency-Key":self.key()}
            self.assertEqual(403,client.post("/admin/api/distribution/point-adjustments",json=payload,base_url=url).status_code)
            self.assertEqual(403,client.post("/admin/api/distribution/point-adjustments",json=payload,headers={**headers,"Origin":"https://evil.com"},base_url=url).status_code)
            first=client.post("/admin/api/distribution/point-adjustments",json=payload,headers=headers,base_url=url)
            self.assertEqual(200,first.status_code)
            second=client.post("/admin/api/distribution/point-adjustments",json=payload,headers=headers,base_url=url)
            self.assertEqual(first.json,second.json)
            self.assertEqual(400,client.post("/admin/api/distribution/point-adjustments",json={**payload,"actor":"hijack"},headers=headers,base_url=url).status_code)
            app.config.update(DISTRIBUTION_SHOPS_READY=True)
            self.assertEqual(404,client.get("/admin/api/distribution/tenants",base_url="https://"+self.a["hostname"]).status_code)

    def test_notification_quarantine_redacted_retry_and_receipt(self):
        from src.services.notification_service import publish_batch
        with transaction(self.path) as conn:
            row=conn.execute("SELECT id FROM distribution_outbox WHERE tenant_id=? AND event_type='shop.created'",(self.a["tenant_id"],)).fetchone()
            event=row["id"]
            conn.execute("INSERT INTO distribution_outbox_failures(event_id,error_code,next_attempt_at,quarantined) VALUES(?,'OLD_CONSUMER',0,1)",(event,))
        listing=admin.quarantined_events(self.path)
        self.assertEqual(event,listing["items"][0]["id"])
        self.assertNotIn("payload",listing["items"][0])
        key=self.key()
        result=admin.retry_notification(event,"consumer upgraded",self.actor,key,self.path,1000)
        self.assertEqual(result,admin.retry_notification(event,"consumer upgraded",self.actor,key,self.path,1000))
        self.assertEqual([],admin.quarantined_events(self.path)["items"])
        publish_batch(self.path,1001)
        with read_connection(self.path) as conn:
            self.assertEqual(1,conn.execute("SELECT count(*) FROM distribution_notifications WHERE event_id=?",(event,)).fetchone()[0])
        self.assertEqual(result,admin.retry_notification(event,"consumer upgraded",self.actor,key,self.path,1002))

    def test_invalid_notification_never_forced_back_into_queue(self):
        from src.services.notification_service import publish_batch
        event=self.key()
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO distribution_outbox(id,tenant_id,event_type,aggregate_id,payload,created_at) VALUES(?,?,'unknown.event',?,'{}',1000)",(event,self.a["tenant_id"],event))
        publish_batch(self.path,1001)
        self.code("EVENT_NOT_RETRYABLE",admin.retry_notification,event,"review invalid event",self.actor,self.key(),self.path,1002)
        self.assertEqual(1,len(admin.quarantined_events(self.path)["items"]))
        self.assertEqual([],admin.action_history(self.path))

    def test_activity_pagination_scoping_and_no_private_result_fields(self):
        from test_distribution_deliveries import DistributionDeliveryTests
        fixture=DistributionDeliveryTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        fixture.register()
        first=fixture.receive();second=fixture.receive()
        page=admin.activity(fixture.owner,fixture.path,1)
        self.assertEqual(second["delivery_id"],page["items"][0]["id"])
        older=admin.activity(fixture.owner,fixture.path,1,page["next_before"])
        self.assertEqual(first["delivery_id"],older["items"][0]["id"])
        self.assertEqual([],admin.activity(fixture.other,fixture.path)["items"])
        self.assertFalse({"source_url","result_url","visitor_ref","idempotency_key","source_key"}&set(page["items"][0]))
        self.code("INVALID_ARGUMENT",admin.activity,fixture.owner,fixture.path,30,0)


if __name__=="__main__":
    unittest.main()
