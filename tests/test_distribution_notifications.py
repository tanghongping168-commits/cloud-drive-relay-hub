"""Durable notification gates: actual SQLite, no production data or senders."""
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import json
import multiprocessing
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from src.db.distribution import DistributionError,migrate,read_connection,transaction
from src.db.wallets import credit_points,reserve_points,finalize_points
from src.services import notification_service as notices
from src.services.tenant_service import register_agent


def consume_process(path):
    return notices.publish_batch(path, now=2000000)


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pan-notifications-")
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name)/"test.db")
        sqlite3.connect(self.path).close()
        migrate(self.path,"main.test")
        with patch("src.services.tenant_service.generate_password_hash",side_effect=lambda v:generate_password_hash(v,method="pbkdf2:sha256:1000")):
            self.a = self.register("agent.one")
            self.b = self.register("agent.two")

    def register(self,name):
        return register_agent(name,"password-test-2026",secrets.token_hex(16),"shops.test","s"*50,True,self.path)

    def count(self,table):
        with read_connection(self.path) as conn:
            return conn.execute("SELECT count(*) FROM " + table).fetchone()[0]

    def inbox(self,user=None,**kwargs):
        user = user or self.a
        return notices.list_notifications(user["tenant_id"],user["id"],self.path,**kwargs)

    def code(self,expected,fn,*args,**kwargs):
        with self.assertRaises(DistributionError) as caught:
            fn(*args,**kwargs)
        self.assertEqual(expected,caught.exception.code)

    def enqueue(self,kind,payload=None,owner=None,created=100):
        event_id = secrets.token_hex(16)
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO distribution_outbox(id,tenant_id,event_type,aggregate_id,payload,created_at) VALUES(?,?,?,?,?,?)",
                         (event_id,owner or self.a["tenant_id"],kind,secrets.token_hex(16),json.dumps(payload if payload is not None else {"target":"safe-reference"}),created))
        return event_id

    def test_shop_event_is_created_with_business_transaction(self):
        self.assertEqual(2,self.count("distribution_outbox"))
        self.assertEqual({"published":2,"quarantined":0},notices.publish_batch(self.path,now=100))
        self.assertEqual("店铺已创建",self.inbox()["items"][0]["title"])
        self.assertEqual(1,self.inbox()["unread"])

    def test_replay_does_not_duplicate_notifications_or_attempts(self):
        notices.publish_batch(self.path)
        self.assertEqual({"published":0,"quarantined":0},notices.publish_batch(self.path))
        self.assertEqual(2,self.count("distribution_notifications"))
        with read_connection(self.path) as conn:
            self.assertEqual([1,1],[r[0] for r in conn.execute("SELECT attempts FROM distribution_outbox")])

    def test_successful_deliveries_are_acknowledged_without_inbox_spam(self):
        self.enqueue("delivery.succeeded",{"delivery_id":"d1","status":"succeeded","mode":"agent","cost_points":1,"reason":None})
        result = notices.publish_batch(self.path)
        self.assertEqual(3,result["published"])
        self.assertEqual(2,self.count("distribution_notifications"))

    def test_failure_and_reconciliation_have_safe_titles(self):
        for state in ("failed","reconciliation"):
            self.enqueue("delivery."+state,{"delivery_id":"d1","status":state,"mode":None,"cost_points":0,"reason":"REMOTE_OUTCOME_UNKNOWN"})
        self.assertEqual(4,notices.publish_batch(self.path)["published"])
        self.assertEqual(3,len(self.inbox()["items"]))
        self.assertNotIn("REMOTE_OUTCOME_UNKNOWN",json.dumps(self.inbox()))

    def test_unknown_events_quarantine_once_without_blocking_known_events(self):
        self.enqueue("future.event")
        first = notices.publish_batch(self.path)
        self.assertEqual({"published":2,"quarantined":1},first)
        self.assertEqual({"published":0,"quarantined":0},notices.publish_batch(self.path))
        with read_connection(self.path) as conn:
            self.assertEqual("UNKNOWN_EVENT",conn.execute("SELECT error_code FROM distribution_outbox_failures").fetchone()[0])
            self.assertEqual(1,conn.execute("SELECT count(*) FROM distribution_outbox WHERE published_at IS NULL").fetchone()[0])

    def test_invalid_payload_is_never_rendered_or_acknowledged(self):
        for value in ([],None,{"target":"safe","credential":"SECRET"},{"target":"x"*4096},{"target":True}):
            self.enqueue("shop.created",value if value is not None else {"unexpected":None})
        self.assertEqual(5,notices.publish_batch(self.path)["quarantined"])
        self.assertEqual(1,len(self.inbox()["items"]))

    def test_malformed_delivery_field_types_quarantine(self):
        base = {"delivery_id":"d","status":"succeeded","mode":"agent","cost_points":1,"reason":None}
        for key,value in (("mode",[]),("cost_points",True),("status","failed"),("reason",{})):
            self.enqueue("delivery.succeeded",{**base,key:value})
        self.assertEqual(4,notices.publish_batch(self.path)["quarantined"])

    def test_bad_json_quarantine_and_titles_never_use_target_content(self):
        event = self.enqueue("shop.created",{"target":"<script>credential=SECRET</script>"})
        invalid = self.enqueue("shop.created")
        with transaction(self.path) as conn:
            conn.execute("UPDATE distribution_outbox SET payload='{' WHERE id=?",(invalid,))
        self.assertEqual(1,notices.publish_batch(self.path)["quarantined"])
        self.assertNotIn("SECRET",json.dumps(self.inbox()))
        with read_connection(self.path) as conn:
            self.assertIsNotNone(conn.execute("SELECT published_at FROM distribution_outbox WHERE id=?",(event,)).fetchone()[0])

    def test_ack_failure_rolls_back_inbox_insertion_and_attempts(self):
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_ack BEFORE UPDATE OF published_at ON distribution_outbox BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            notices.publish_batch(self.path)
        self.assertEqual(0,self.count("distribution_notifications"))
        with read_connection(self.path) as conn:
            self.assertEqual(0,conn.execute("SELECT sum(attempts) FROM distribution_outbox").fetchone()[0])
        with transaction(self.path) as conn:
            conn.execute("DROP TRIGGER fail_ack")
        self.assertEqual(2,notices.publish_batch(self.path)["published"])

    def test_actual_multiprocess_consumers_publish_once(self):
        for _ in range(20):
            self.enqueue("shop.created")
        with ProcessPoolExecutor(max_workers=4,mp_context=multiprocessing.get_context("spawn")) as pool:
            reports = list(pool.map(consume_process,[self.path]*4))
        self.assertEqual(22,sum(report["published"] for report in reports))
        self.assertEqual(22,self.count("distribution_notifications"))

    def test_owner_scope_read_mark_and_unread_count(self):
        notices.publish_batch(self.path)
        self.code("FORBIDDEN",notices.list_notifications,self.a["tenant_id"],self.b["id"],self.path)
        self.code("FORBIDDEN",notices.mark_read,self.a["tenant_id"],self.b["id"],2**63-1,self.path)
        notices.mark_read(self.a["tenant_id"],self.a["id"],2**63-1,self.path,now=100)
        self.assertEqual(0,self.inbox()["unread"])
        self.assertEqual(1,self.inbox(self.b)["unread"])
        self.assertEqual(0,notices.mark_read(self.a["tenant_id"],self.a["id"],2**63-1,self.path,now=200))
        self.assertEqual(100,self.inbox()["items"][0]["read_at"])

    def test_read_snapshot_does_not_mark_later_events(self):
        notices.publish_batch(self.path)
        through = self.inbox()["items"][0]["sequence"]
        self.enqueue("wallet.low")
        notices.publish_batch(self.path)
        notices.mark_read(self.a["tenant_id"],self.a["id"],through,self.path)
        self.assertEqual(1,self.inbox()["unread"])

    def test_cursor_pagination_has_no_duplicates(self):
        for _ in range(5):
            self.enqueue("wallet.low")
        notices.publish_batch(self.path)
        first = self.inbox(limit=3)
        second = self.inbox(limit=3,before=first["next_before"])
        self.assertEqual(6,len({r["sequence"] for r in first["items"]+second["items"]}))
        self.code("INVALID_ARGUMENT",self.inbox,before=2**70)
        self.code("INVALID_ARGUMENT",self.inbox,limit=True)

    def test_credit_notifications_share_wallet_rollback_and_idempotency(self):
        credit_points(self.a["tenant_id"],20,"credit1","review",path=self.path,now=100)
        credit_points(self.a["tenant_id"],20,"credit1","review",path=self.path,now=100)
        self.assertEqual(1,self.count("distribution_outbox WHERE event_type='wallet.recharged'"))
        try:
            with transaction(self.path) as conn:
                credit_points(self.a["tenant_id"],5,"credit2","review",conn=conn,now=100)
                raise RuntimeError()
        except RuntimeError:
            pass
        self.assertEqual(1,self.count("distribution_outbox WHERE event_type='wallet.recharged'"))

    def test_low_points_and_depleted_transitions_emit_once_per_transition(self):
        owner = self.a["tenant_id"]
        credit_points(owner,10,"credit","review",path=self.path,now=100)
        for n in range(10):
            reserve_points(owner,f"d{n}","a"*64,path=self.path,now=100+n)
            finalize_points(owner,f"d{n}",capture=True,beneficiary_tenant_id=owner,path=self.path,now=100+n)
        self.assertEqual(1,self.count("distribution_outbox WHERE event_type='wallet.low'"))
        self.assertEqual(1,self.count("distribution_outbox WHERE event_type='wallet.depleted'"))
        self.assertEqual(1,self.count("distribution_outbox WHERE event_type='wallet.restored'"))

    def test_long_depletion_sweep_deduplicates_and_restores(self):
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenants SET depleted_since=100 WHERE kind='agent'")
        now = 100 + 168*3600
        self.assertEqual(0,notices.sweep_alerts(self.path,now=now-1)["depleted"])
        self.assertEqual(2,notices.sweep_alerts(self.path,now=now)["depleted"])
        self.assertEqual(0,notices.sweep_alerts(self.path,now=now)["depleted"])
        credit_points(self.a["tenant_id"],1,"restore","review",path=self.path,now=now)
        self.assertEqual(0,notices.sweep_alerts(self.path,now=now)["depleted"])

    def test_domain_expiry_sweep_deduplicates_per_certificate(self):
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenant_domains SET cert_expires_at=1000 WHERE kind='managed'")
        self.assertEqual(2,notices.sweep_alerts(self.path,now=100)["expiring"])
        self.assertEqual(0,notices.sweep_alerts(self.path,now=100)["expiring"])
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenant_domains SET cert_expires_at=1001 WHERE tenant_id=?",(self.a["tenant_id"],))
        self.assertEqual(1,notices.sweep_alerts(self.path,now=100)["expiring"])

    def test_suspended_tenants_not_swept_but_inbox_remains_owner_scoped(self):
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenants SET status='suspended',depleted_since=1 WHERE id=?",(self.a["tenant_id"],))
            conn.execute("UPDATE tenants SET depleted_since=1 WHERE id=?",(self.b["tenant_id"],))
        self.assertEqual(1,notices.sweep_alerts(self.path,now=2000000)["depleted"])
        # Service identity ownership is still checked; HTTP authentication may
        # separately reject suspended accounts until the platform restores them.
        notices.publish_batch(self.path)
        self.assertTrue(self.inbox()["items"])

    def test_agent_http_auth_csrf_and_read_are_connected(self):
        from flask import Flask
        from src.routes.agent_routes import init_distribution
        app = Flask(__name__)
        app.config.update(TESTING=True,DISTRIBUTION_ENABLED=True,DISTRIBUTION_DB_PATH=self.path,
                          DISTRIBUTION_SECRET="s"*50,DISTRIBUTION_MANAGED_DOMAIN="shops.test",DISTRIBUTION_COOKIE_SECURE=False)
        init_distribution(app)
        client = app.test_client()
        url = "https://main.test"
        self.assertEqual(401,client.get("/agent-api/v1/notifications",base_url=url).status_code)
        login = client.post("/agent-api/v1/sessions",json={"login_name":"agent.one","password":"password-test-2026"},base_url=url)
        csrf = login.json["data"]["csrf_token"]
        notices.publish_batch(self.path)
        data = client.get("/agent-api/v1/notifications",base_url=url).json["data"]
        through = data["items"][0]["sequence"]
        self.assertEqual(403,client.post("/agent-api/v1/notifications/read",json={"through":through},base_url=url).status_code)
        response = client.post("/agent-api/v1/notifications/read",json={"through":through},headers={"X-Agent-CSRF":csrf},base_url=url)
        self.assertEqual(1,response.json["data"]["updated"])
        self.assertEqual(0,client.get("/agent-api/v1/notifications",base_url=url).json["data"]["unread"])
        self.assertEqual(400,client.get("/agent-api/v1/notifications?before=9999999999999999999999999",base_url=url).status_code)


if __name__=="__main__":
    unittest.main()
