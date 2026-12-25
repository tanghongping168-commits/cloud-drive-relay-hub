"""QR sessions are isolated, encrypted, bounded and atomic; no real accounts."""
from concurrent.futures import ThreadPoolExecutor
import json
import secrets
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

from src.db.distribution import DistributionError, migrate, read_connection, require_initialized, transaction
from src.services import agent_qr_service as qr
from src.services.agent_auth_service import digest_token, login_agent, logout_agent
import test_distribution_accounts as fixtures


class FakeProvider:
    def __init__(self,state=None):
        self.input=state

    def create(self):
        return {"token":"isolated-qr-token","cookies":[]}

    def poll(self):
        return {"status":"ready","state":{"credential":"__pus=isolated-private; __puus=isolated-private-extra",
            "subject":"isolated-physical-account","nickname":"isolated verified user","total_space_bytes":1000,"used_space_bytes":100}}

    def close(self):
        pass


class FakeAliyunProvider(FakeProvider):
    def create(self):
        return {"token": "https://passport.aliyundrive.com/qrcodeCheck.htm?lgToken=isolated-challenge", "cookies": []}

    def poll(self):
        result = super().poll()
        result["state"].update(credential="isolated-private-aliyun-refresh", subject="isolated-aliyun-drive")
        return result


class QRTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.DistributionAccountTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.path,self.owner,self.actor=self.fixture.path,self.fixture.tenant,self.fixture.actor
        self.secret,self.vault=self.fixture.secret,self.fixture.vault
        self.now=int(time.time())
        self.raw=login_agent(self.fixture.user["login_name"],"isolated-password-2026",self.path,now=self.now)
        self.session=digest_token(self.raw)

    def create(self,key=None,factory=FakeProvider,**kwargs):
        return qr.create_authorization(self.owner,self.actor,self.session,{"cloud_name":qr.CLOUD,"account_name":"isolated QR account"},
            key or secrets.token_hex(16),self.secret,self.path,vault=self.vault,factory=factory,now=kwargs.pop("now",self.now),**kwargs)

    def poll(self,identity,**kwargs):
        return qr.poll_authorization(self.owner,self.actor,self.session,identity,self.secret,self.path,vault=self.vault,
            factory=kwargs.pop("factory",FakeProvider),now=kwargs.pop("now",self.now+3),**kwargs)

    def commit(self,identity,confirmed=True):
        return qr.commit_authorization(self.owner,self.actor,self.session,identity,confirmed,self.secret,self.path,vault=self.vault,now=self.now+5)

    def cancel(self,identity):
        return qr.cancel_authorization(self.owner,self.actor,self.session,identity,self.path,now=self.now+4)

    def row(self,identity):
        with read_connection(self.path) as conn:
            row=conn.execute("SELECT * FROM agent_qr_authorizations WHERE id=?",(identity,)).fetchone()
            return dict(row) if row else None

    def count(self):
        with read_connection(self.path) as conn:
            return conn.execute("SELECT count(*) FROM cloud_accounts WHERE tenant_id=?",(self.owner,)).fetchone()[0]

    def code(self,code,fn,*args,**kwargs):
        with self.assertRaises(DistributionError) as caught:
            fn(*args,**kwargs)
        self.assertEqual(code,caught.exception.code)

    def test_create_is_encrypted_and_public_challenge_has_no_credentials(self):
        result=self.create();row=self.row(result["id"])
        self.assertEqual("waiting",result["status"])
        self.assertTrue(result["qr_url"].startswith("https://su.quark.cn/4_eMHBJ?"))
        self.assertNotIn("isolated-qr-token",row["sealed_state"])
        self.assertEqual("isolated-qr-token",qr.decrypt_state(self.vault,row)["token"])
        self.assertNotIn("cookie",json.dumps(result).lower())
        self.assertEqual(0,self.count())

    def test_create_idempotency_never_requests_second_challenge(self):
        calls=[]
        class Provider(FakeProvider):
            def create(self):
                calls.append(1);return super().create()
        key=secrets.token_hex(16)
        first=self.create(key,factory=Provider)
        self.assertEqual(first,self.create(key,factory=Provider))
        self.assertEqual(1,len(calls))
        self.code("IDEMPOTENCY_CONFLICT",qr.create_authorization,self.owner,self.actor,self.session,
            {"cloud_name":qr.CLOUD,"account_name":"different name"},key,self.secret,self.path,vault=self.vault,now=self.now)

    def test_v16_upgrade_preserves_in_flight_quark_authorization(self):
        identity = self.create()["id"]
        original = self.row(identity)
        with transaction(self.path) as conn:
            ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='agent_qr_authorizations'").fetchone()[0]
            old_ddl = ddl.replace("cloud_name IN ('夸克网盘','UC网盘','阿里云盘')", "cloud_name='夸克网盘'")
            self.assertNotEqual(ddl, old_ddl)
            conn.execute("ALTER TABLE agent_qr_authorizations RENAME TO qr_test_current")
            conn.execute(old_ddl)
            conn.execute("INSERT INTO agent_qr_authorizations SELECT * FROM qr_test_current")
            conn.execute("DROP TABLE qr_test_current")
            conn.execute("CREATE INDEX idx_agent_qr_expiry ON agent_qr_authorizations(expires_at,status)")
            conn.execute("CREATE INDEX idx_agent_qr_owner ON agent_qr_authorizations(tenant_id,status)")
            conn.execute("DELETE FROM distribution_migrations WHERE version>=17")
        self.code("DISTRIBUTION_NOT_INITIALIZED", require_initialized, self.path)
        for _ in range(2):
            migrate(self.path, "main.test")
            require_initialized(self.path)
            self.assertEqual(original, self.row(identity))
        with read_connection(self.path) as conn:
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())
            indices = {row[1] for row in conn.execute("PRAGMA index_list(agent_qr_authorizations)")}
            self.assertTrue({"idx_agent_qr_expiry", "idx_agent_qr_owner"} <= indices)
        self.assertEqual("ready", self.poll(identity)["status"])
        self.assertEqual("completed", self.commit(identity)["status"])

    def test_active_limit_releases_after_cancel_and_expiry(self):
        first,second=self.create(),self.create()
        self.code("QR_LIMIT",self.create)
        self.assertEqual("cancelled",self.cancel(first["id"])["status"])
        self.create(now=self.now+5)
        self.create(now=self.now+200)
        self.assertIsNone(self.row(second["id"])["sealed_state"])

    def test_same_user_new_browser_session_cannot_claim_challenge(self):
        first=self.create()
        raw=login_agent(self.fixture.user["login_name"],"isolated-password-2026",self.path,now=self.now)
        self.code("QR_NOT_FOUND",qr.poll_authorization,self.owner,self.actor,digest_token(raw),first["id"],self.secret,self.path,vault=self.vault,now=self.now+3)

    def test_cross_tenant_cannot_read_cancel_or_commit(self):
        first=self.create();other=self.fixture.users[1]
        raw=login_agent(other["login_name"],"isolated-password-2026",self.path,now=self.now)
        arguments=(other["tenant_id"],other["id"],digest_token(raw),first["id"])
        self.code("QR_NOT_FOUND",qr.poll_authorization,*arguments,self.secret,self.path,vault=self.vault,now=self.now+3)
        self.code("QR_NOT_FOUND",qr.cancel_authorization,*arguments,self.path,now=self.now+3)
        self.code("QR_NOT_FOUND",qr.commit_authorization,*arguments,True,self.secret,self.path,vault=self.vault,now=self.now+3)

    def test_ready_only_exposes_nickname_and_explicit_confirm_is_required(self):
        identity=self.create()["id"]
        ready=self.poll(identity)
        self.assertEqual("ready",ready["status"])
        self.assertEqual("isolated verified user",ready["nickname"])
        self.assertNotIn("private",json.dumps(ready))
        self.assertNotIn("qr_url",ready)
        self.assertEqual(0,self.count())
        for value in (False,1,"true",None):
            self.code("QR_CONFIRMATION_REQUIRED",self.commit,identity,value)
        self.assertEqual(0,self.count())

    def test_commit_encrypts_account_is_idempotent_and_never_posts_points(self):
        identity=self.create()["id"];self.poll(identity)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda _:self.commit(identity),range(6)))
        self.assertTrue(all(value==results[0] for value in results))
        self.assertEqual(1,self.count())
        row=self.fixture.raw(results[0]["account_id"])
        self.assertEqual((1,"isolated-physical-account",1000,100,900),tuple(row[name] for name in ("is_valid","provider_subject","total_space_bytes","used_space_bytes","left_space_bytes")))
        self.assertNotIn("isolated-private",row["credential"])
        self.assertIn("__puus=isolated-private-extra",self.vault.decrypt(row)["credential"])
        self.assertIsNone(self.row(identity)["sealed_state"])
        with read_connection(self.path) as conn:
            self.assertEqual(1,conn.execute("SELECT count(*) FROM distribution_audit WHERE action='account.qr_bound'").fetchone()[0])
            self.assertEqual(0,conn.execute("SELECT count(*) FROM point_journals").fetchone()[0])

    def test_real_protocol_adapter_without_web_uid_reaches_one_encrypted_binding(self):
        from test_quark_qr_client import Session, QuarkQRClientTests
        from src.clients.quark_qr_client import QuarkQRClient
        session=Session()
        session.responses=[{"data":{"status":2000000,"data":{"members":{"token":"isolated-token"}}}}]
        with patch("src.clients.quark_qr_client.requests.Session",return_value=session):
            identity=self.create(factory=QuarkQRClient)["id"]
            session.responses=QuarkQRClientTests().success()
            session.responses[1]["cookies"]["provider.session+v1"]="private-cookie"
            session.responses[1]["cookies"]["__uid"]="isolated-native-user"
            session.responses[3]={"data":{"success":True,"data":{"nickname":"isolated user","mobilekps":"private-mobile-token"}}}
            ready=self.poll(identity,factory=QuarkQRClient)
        self.assertEqual("ready",ready["status"])
        self.assertEqual(0,self.count())
        self.assertNotIn("private",json.dumps(ready))
        self.assertNotIn("isolated-native-user",self.row(identity)["sealed_state"])
        result=self.commit(identity)
        self.assertEqual(result,self.commit(identity))
        self.assertEqual(1,self.count())
        account=self.fixture.raw(result["account_id"])
        self.assertEqual((1,"isolated-native-user"),(account["is_valid"],account["provider_subject"]))
        self.assertNotIn("private",account["credential"])
        self.assertIn("__puus=private-puus",self.vault.decrypt(account)["credential"])
        self.assertIsNone(self.row(identity)["sealed_state"])
        self.assertEqual([2],[index for index,(_,options) in enumerate(session.calls) if "st" in (options.get("params") or {})])

    def test_duplicate_physical_account_does_not_create_second_binding(self):
        first,second=self.create()["id"],self.create()["id"]
        self.poll(first);self.poll(second);self.commit(first)
        self.code("QR_ACCOUNT_ALREADY_BOUND",self.commit,second)
        self.assertEqual(1,self.count())
        self.assertEqual("ready",self.row(second)["status"])

    def test_commit_receipt_audit_failure_rolls_back_entire_binding(self):
        identity=self.create()["id"];self.poll(identity)
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_qr BEFORE INSERT ON distribution_audit WHEN NEW.action='account.qr_bound' BEGIN SELECT RAISE(ABORT,'injected'); END")
        self.assertRaises(sqlite3.IntegrityError,self.commit,identity)
        self.assertEqual(0,self.count())
        self.assertEqual("ready",self.row(identity)["status"])
        with transaction(self.path) as conn:
            self.assertEqual(0,conn.execute("SELECT count(*) FROM agent_account_requests").fetchone()[0])
            conn.execute("DROP TRIGGER fail_qr")
        self.assertEqual("completed",self.commit(identity)["status"])

    def test_poll_interval_does_not_call_provider_early(self):
        identity=self.create()["id"]
        calls=[]
        class Waiting(FakeProvider):
            def poll(self):
                calls.append(1);return {"status":"waiting","state":self.input}
        self.poll(identity,factory=Waiting)
        self.poll(identity,factory=Waiting,now=self.now+4)
        self.assertEqual(1,len(calls))

    def test_pending_poll_is_fenced_across_threads_without_holding_db_writer(self):
        identity=self.create()["id"];entered=threading.Event();release=threading.Event()
        class Slow(FakeProvider):
            def poll(instance):
                entered.set();release.wait(5);return super(Slow,instance).poll()
        with ThreadPoolExecutor(max_workers=2) as pool:
            task=pool.submit(self.poll,identity,factory=Slow)
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual("polling",self.poll(identity)["status"])
                with transaction(self.path) as conn:
                    conn.execute("UPDATE tenants SET contact='writer not blocked' WHERE id=?",(self.owner,))
            finally:
                release.set()
            self.assertEqual("ready",task.result()["status"])

    def test_cancel_during_poll_discards_late_credentials(self):
        identity=self.create()["id"];entered=threading.Event();release=threading.Event()
        class Slow(FakeProvider):
            def poll(instance):
                entered.set();release.wait(5);return super(Slow,instance).poll()
        with ThreadPoolExecutor(max_workers=1) as pool:
            task=pool.submit(self.poll,identity,factory=Slow)
            try:
                self.assertTrue(entered.wait(3));self.cancel(identity)
            finally:
                release.set()
            self.assertEqual("cancelled",task.result()["status"])
        self.assertIsNone(self.row(identity)["sealed_state"])
        self.code("QR_NOT_READY",self.commit,identity)

    def test_logout_cascades_encrypted_state_and_prevents_binding(self):
        identity=self.create()["id"];self.poll(identity)
        logout_agent(self.raw,self.path)
        self.assertIsNone(self.row(identity))
        self.code("AUTH_REQUIRED",self.commit,identity)

    def test_expired_qr_and_ready_state_are_not_usable(self):
        identity=self.create()["id"]
        self.assertEqual("expired",self.poll(identity,now=self.now+121)["status"])
        self.assertIsNone(self.row(identity)["sealed_state"])
        identity=self.create()["id"];self.poll(identity)
        result=self.poll(identity,now=self.now+304)
        self.assertEqual("expired",result["status"])
        self.assertIsNone(self.row(identity)["sealed_state"])
        self.code("QR_NOT_READY",self.commit,identity)

    def test_stale_remote_lease_is_terminal_not_retried(self):
        identity=self.create()["id"]
        with transaction(self.path) as conn:
            conn.execute("UPDATE agent_qr_authorizations SET status='polling',lease_token='lost',lease_until=? WHERE id=?",(self.now+2,identity))
        result=self.poll(identity)
        self.assertEqual(("failed","QR_OPERATION_UNKNOWN"),(result["status"],result["code"]))
        self.assertIsNone(self.row(identity)["sealed_state"])

    def test_provider_exceptions_are_redacted_and_state_is_removed(self):
        class Broken(FakeProvider):
            def poll(self):
                raise RuntimeError("private-cookie-and-service-ticket")
        identity=self.create()["id"]
        result=self.poll(identity,factory=Broken)
        self.assertEqual("failed",result["status"])
        self.assertNotIn("private-cookie",json.dumps(result))
        self.assertIsNone(self.row(identity)["sealed_state"])

    def test_provider_failures_have_distinct_safe_guidance_without_creating_accounts(self):
        messages=set()
        for code in ("QR_PROVIDER_INVALID","QR_IDENTITY_UNAVAILABLE","QR_PROVIDER_UNAVAILABLE"):
            class Broken(FakeProvider):
                def poll(self):
                    raise DistributionError(code,"private-cookie-and-user-id",502)
            identity=self.create()["id"]
            result=self.poll(identity,factory=Broken)
            self.assertEqual(("failed",code),(result["status"],result["code"]))
            self.assertIn("账号未绑定",result["message"])
            self.assertNotIn("private",json.dumps(result))
            self.assertIsNone(self.row(identity)["sealed_state"])
            self.assertEqual(0,self.count())
            messages.add(result["message"])
        self.assertEqual(3,len(messages))

    def test_encrypted_state_cannot_be_swapped_between_sessions(self):
        first,second=self.create()["id"],self.create()["id"]
        with transaction(self.path) as conn:
            conn.execute("UPDATE agent_qr_authorizations SET sealed_state=? WHERE id=?",(self.row(first)["sealed_state"],second))
        self.assertEqual("failed",self.poll(second)["status"])
        self.assertEqual(0,self.count())

    def test_cancel_does_not_require_old_decryption_key(self):
        identity=self.create()["id"]
        self.assertEqual("cancelled",self.cancel(identity)["status"])
        self.assertIsNone(self.row(identity)["sealed_state"])

    def test_rotation_reports_active_qr_using_old_key_until_cancelled(self):
        import base64
        from src.services.credential_rotation_service import rotate_page
        from src.services.credential_vault import CredentialVault
        identity=self.create()["id"]
        target=CredentialVault({**self.fixture.keys,"v2":base64.b64encode(secrets.token_bytes(32)).decode()},"v2")
        report=rotate_page(self.path,vault=target,now=self.now+3)
        self.assertFalse(report["ok"])
        self.assertEqual(1,report["qr_sessions_using_old_keys"])
        self.cancel(identity)
        self.assertTrue(rotate_page(self.path,vault=target,now=self.now+5)["ok"])

    def test_preflight_authenticates_active_qr_cipher_without_printing_state(self):
        from src.services.distribution_preflight_service import inspect_release
        identity=self.create()["id"]
        config={"DISTRIBUTION_CREDENTIAL_KEYS":self.fixture.keys,"DISTRIBUTION_CREDENTIAL_ACTIVE_KEY":"v1"}
        def status():
            report=inspect_release(self.path,"main.test",config,self.now+3)
            self.assertNotIn("isolated-qr-token",json.dumps(report))
            return next(item["status"] for item in report["checks"] if item["check"]=="agent_credentials_authenticated")
        self.assertEqual("PASS",status())
        with transaction(self.path) as conn:
            conn.execute("UPDATE agent_qr_authorizations SET sealed_state='ag1:broken' WHERE id=?",(identity,))
        self.assertEqual("FAIL",status())

    def test_revocation_during_poll_cannot_write_back_authorization(self):
        identity=self.create()["id"];entered=threading.Event();release=threading.Event()
        class Slow(FakeProvider):
            def poll(instance):
                entered.set();release.wait(5);return super(Slow,instance).poll()
        with ThreadPoolExecutor(max_workers=1) as pool:
            task=pool.submit(self.poll,identity,factory=Slow)
            try:
                self.assertTrue(entered.wait(3));logout_agent(self.raw,self.path)
            finally:
                release.set()
            self.code("AUTH_REQUIRED",task.result)
        self.assertIsNone(self.row(identity))
        self.assertEqual(0,self.count())

    def test_routes_feature_gate_csrf_scope_and_no_credential_projection(self):
        app=self.fixture.app;client=self.fixture.client
        with app.app_context():
            headers=self.fixture.login()
            url="/agent-api/v1/account-authorizations"
            body={"cloud_name":qr.CLOUD,"account_name":"isolated API auth"}
            key={**headers,"Idempotency-Key":secrets.token_hex(16)}
            self.assertEqual(403,self.fixture.request("POST",url,json=body,headers=key).status_code)
            app.config["DISTRIBUTION_QR_LOGIN_ENABLED"]=True
            self.assertEqual(403,self.fixture.request("POST",url,json=body).status_code)
            self.assertEqual(400,self.fixture.request("POST",url,json={**body,"actor":"other"},headers=key).status_code)
            with patch("src.clients.quark_qr_client.QuarkQRClient",FakeProvider):
                created=self.fixture.request("POST",url,json=body,headers=key)
                self.assertEqual(200,created.status_code,created.data)
                identity=created.json["data"]["id"]
                with transaction(self.path) as conn:
                    conn.execute("UPDATE agent_qr_authorizations SET poll_after=0 WHERE id=?",(identity,))
                ready=self.fixture.request("POST",url+"/"+identity+"/poll",json={},headers=headers)
                self.assertEqual("ready",ready.json["data"]["status"])
                self.assertNotIn("isolated-private",ready.get_data(as_text=True))
                self.assertEqual(400,self.fixture.request("POST",url+"/"+identity+"/commit",json={"confirmed":False},headers=headers).status_code)
                complete=self.fixture.request("POST",url+"/"+identity+"/commit",json={"confirmed":True},headers=headers)
                self.assertEqual("completed",complete.json["data"]["status"])
                self.assertEqual(405,self.fixture.request("GET",url+"/"+identity+"/poll").status_code)

    def test_uc_binding_is_opt_in_and_preserves_platform_and_provider_identity(self):
        app = self.fixture.app
        with app.app_context():
            headers = self.fixture.login()
            url = "/agent-api/v1/account-authorizations"
            body = {"cloud_name": "UC网盘", "account_name": "UC test"}
            key = {**headers, "Idempotency-Key": secrets.token_hex(16)}
            app.config["DISTRIBUTION_QR_LOGIN_ENABLED"] = True
            self.assertEqual(400, self.fixture.request("POST", url, json=body, headers=key).status_code)
            app.config["DISTRIBUTION_QR_LOGIN_ENABLED"] = False
            app.config["DISTRIBUTION_UC_QR_LOGIN_ENABLED"] = True
            listing = self.fixture.request("GET", "/agent-api/v1/accounts", headers=headers)
            self.assertEqual(["UC网盘"], listing.json["data"]["qr_login_platforms"])
            with patch("src.clients.uc_qr_client.UcQRClient", FakeProvider):
                created = self.fixture.request("POST", url, json=body, headers=key).json["data"]
                self.assertTrue(created["qr_url"].startswith("https://su.uc.cn/1_n0ZCv?"))
                path = url + "/" + created["id"]
                with transaction(self.path) as conn:
                    conn.execute("UPDATE agent_qr_authorizations SET poll_after=0 WHERE id=?", (created["id"],))
                ready = self.fixture.request("POST", path + "/poll", json={}, headers=headers).json["data"]
                self.assertEqual("ready", ready["status"])
                self.assertNotIn("isolated-private", json.dumps(ready))
                app.config["DISTRIBUTION_UC_QR_LOGIN_ENABLED"] = False
                app.config["DISTRIBUTION_QR_LOGIN_ENABLED"] = True
                self.assertEqual(403, self.fixture.request("POST", path + "/commit", json={"confirmed": True}, headers=headers).status_code)
                app.config["DISTRIBUTION_UC_QR_LOGIN_ENABLED"] = True
                bound = self.fixture.request("POST", path + "/commit", json={"confirmed": True}, headers=headers).json["data"]
            self.assertEqual("completed", bound["status"])
            with read_connection(self.path) as conn:
                account = conn.execute("SELECT cloud_name,provider_subject,credential LIKE 'ag1:%' FROM cloud_accounts WHERE id=?",
                                       (bound["account_id"],)).fetchone()
            self.assertEqual(("UC网盘", "isolated-physical-account", 1), tuple(account))

    def test_aliyun_refresh_token_binding_is_separately_gated_and_encrypted(self):
        app = self.fixture.app
        with app.app_context():
            headers = self.fixture.login()
            url = "/agent-api/v1/account-authorizations"
            body = {"cloud_name": qr.ALIYUN_CLOUD, "account_name": "Aliyun test"}
            key = {**headers, "Idempotency-Key": secrets.token_hex(16)}
            app.config["DISTRIBUTION_UC_QR_LOGIN_ENABLED"] = True
            self.assertEqual(400, self.fixture.request("POST", url, json=body, headers=key).status_code)
            app.config["DISTRIBUTION_UC_QR_LOGIN_ENABLED"] = False
            app.config["DISTRIBUTION_ALIYUN_QR_LOGIN_ENABLED"] = True
            listing = self.fixture.request("GET", "/agent-api/v1/accounts")
            self.assertEqual([qr.ALIYUN_CLOUD], listing.json["data"]["qr_login_platforms"])
            with patch("src.clients.aliyun_qr_client.AliyunQRClient", FakeAliyunProvider):
                created = self.fixture.request("POST", url, json=body, headers=key).json["data"]
                self.assertTrue(created["qr_url"].startswith("https://passport.aliyundrive.com/qrcodeCheck.htm?"))
                path = url + "/" + created["id"]
                with transaction(self.path) as conn:
                    conn.execute("UPDATE agent_qr_authorizations SET poll_after=0 WHERE id=?", (created["id"],))
                ready = self.fixture.request("POST", path + "/poll", json={}, headers=headers)
                self.assertEqual("ready", ready.json["data"]["status"])
                self.assertNotIn("isolated-private", ready.get_data(as_text=True))
                app.config["DISTRIBUTION_ALIYUN_QR_LOGIN_ENABLED"] = False
                self.assertEqual(403, self.fixture.request("POST", path + "/commit", json={"confirmed": True}, headers=headers).status_code)
                app.config["DISTRIBUTION_ALIYUN_QR_LOGIN_ENABLED"] = True
                bound = self.fixture.request("POST", path + "/commit", json={"confirmed": True}, headers=headers).json["data"]
            row = self.fixture.raw(bound["account_id"])
            self.assertEqual(qr.ALIYUN_CLOUD, row["cloud_name"])
            self.assertEqual("isolated-aliyun-drive", row["provider_subject"])
            self.assertTrue(row["credential"].startswith("ag1:"))
            self.assertEqual("isolated-private-aliyun-refresh", self.vault.decrypt(row)["credential"])

    def test_v17_upgrade_preserves_uc_and_quark_encrypted_authorizations(self):
        quark = self.create()
        uc = qr.create_authorization(self.owner, self.actor, self.session,
            {"cloud_name": qr.UC_CLOUD, "account_name": "UC migration"}, secrets.token_hex(16),
            self.secret, self.path, vault=self.vault, factory=FakeProvider, now=self.now)
        with transaction(self.path) as conn:
            ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='agent_qr_authorizations'").fetchone()[0]
            old = ddl.replace("cloud_name IN ('夸克网盘','UC网盘','阿里云盘')", "cloud_name IN ('夸克网盘','UC网盘')")
            self.assertNotEqual(ddl, old)
            before = [dict(row) for row in conn.execute("SELECT * FROM agent_qr_authorizations ORDER BY id")]
            conn.execute("ALTER TABLE agent_qr_authorizations RENAME TO qr_test_current")
            conn.execute(old)
            conn.execute("INSERT INTO agent_qr_authorizations SELECT * FROM qr_test_current")
            conn.execute("DROP TABLE qr_test_current")
            conn.execute("DELETE FROM distribution_migrations WHERE version>=18")
        self.code("DISTRIBUTION_NOT_INITIALIZED", require_initialized, self.path)
        migrate(self.path, "main.test")
        require_initialized(self.path)
        with read_connection(self.path) as conn:
            self.assertEqual(before, [dict(row) for row in conn.execute("SELECT * FROM agent_qr_authorizations ORDER BY id")])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())
        for item in (quark, uc):
            self.assertEqual("ready", self.poll(item["id"])["status"])


if __name__=="__main__":
    unittest.main()
