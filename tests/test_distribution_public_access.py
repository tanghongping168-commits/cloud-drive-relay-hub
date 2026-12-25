"""Real SQLite admission and HTTP policy boundaries, no live cloud or payments."""
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
import json
import os
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

from src.db.distribution import DistributionError, read_connection, transaction
from src.routes.agent_routes import init_distribution
from src.routes.distribution_admin_routes import admin_csrf
from src.services import public_access_service as public
from src.services.shop_search_service import search_shop
from src.services.shop_ticket_service import create_visitor
from src.services.tenant_service import register_agent
import test_distribution_deliveries as fixtures


def _search_in_process(arguments):
    path, owner, visitor = arguments
    try:
        public.admit_search(owner, visitor, path, 1000)
        return "accepted"
    except DistributionError as exc:
        return exc.code


def _register_in_process(arguments):
    path, suffix = arguments
    with patch("src.services.tenant_service.generate_password_hash", return_value="unused"):
        try:
            register_agent("new.agent."+str(suffix), "isolated-password-2026", secrets.token_hex(16),
                           "shops.test", "s"*50, path=path, now=1000)
            return "accepted"
        except DistributionError as exc:
            return exc.code


class PublicAccessTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DistributionDeliveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.path, self.owner, self.visitor = self.fixture.path, self.fixture.owner, self.fixture.visitor

    def publish(self, changes=None, expected=1, key=None):
        return public.publish_policy(expected, {**dict.fromkeys(public.DEFAULTS), **(changes or {})},
                                     "isolated access review", "admin:test", key or secrets.token_hex(16), self.path, 1000)

    def assert_code(self, code, function, *args, **kwargs):
        with self.assertRaises(DistributionError) as caught:
            function(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)
        return caught.exception

    def search(self, owner=None, visitor=None, now=1000):
        public.admit_search(owner or self.owner, visitor or self.visitor, self.path, now)

    def register(self, login="new.agent", key=None, now=1000):
        with patch("src.services.tenant_service.generate_password_hash", return_value="unused"):
            return register_agent(login, "isolated-password-2026", key or secrets.token_hex(16), "shops.test", "s"*50,
                                  path=self.path, now=now)

    def usage(self, now=1000):
        return public.current_policy(self.path, now)["usage"]

    def test_default_and_minimal_policy_reads_do_not_write(self):
        result = public.current_policy(self.path, 1000)
        self.assertEqual(1, result["version"])
        self.assertEqual(set(public.DEFAULTS), {item["name"] for item in result["limits"]})
        self.assertTrue(all(item["ceiling"] == item["effective"] and item["override"] is None for item in result["limits"]))
        self.assertEqual("0", result["usage"]["searches_utc_day"])
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder)/"minimal.db")
            sqlite3.connect(path).close()
            with read_connection(path) as conn:
                self.assertEqual(1, public.read_policy(conn)["version"])
                self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='system_config'").fetchone())

    def test_deployment_values_strict_and_zero_closes_admission(self):
        for value in (True,False,-1,"1.0","1e3"," 1",100001,[],"private-setting"):
            self.assert_code("INSECURE_CONFIGURATION",public.configured_limit,"SEARCHES_PER_UTC_DAY",
                             {"DISTRIBUTION_PUBLIC_SEARCHES_PER_UTC_DAY":value})
        self.assertEqual(0,public.configured_limit("SEARCHES_PER_UTC_DAY",{"DISTRIBUTION_PUBLIC_SEARCHES_PER_UTC_DAY":"0"}))
        with patch.dict(os.environ,DISTRIBUTION_PUBLIC_SEARCHES_PER_UTC_DAY="0"):
            self.assert_code("SEARCH_BUDGET_EXHAUSTED",self.search)

    def test_publish_replay_and_payload_and_version_conflict(self):
        key=secrets.token_hex(16)
        first=self.publish({"SEARCHES_PER_UTC_DAY":1},key=key)
        self.assertEqual(first,self.publish({"SEARCHES_PER_UTC_DAY":1},key=key))
        self.assert_code("IDEMPOTENCY_CONFLICT",self.publish,{"SEARCHES_PER_UTC_DAY":2},key=key)
        self.assert_code("VERSION_CONFLICT",self.publish)
        with read_connection(self.path) as conn:
            self.assertEqual(1,conn.execute("SELECT count(*) FROM distribution_audit WHERE action='public_access.published'").fetchone()[0])

    def test_invalid_policy_values_and_ceiling_rejected(self):
        base=dict.fromkeys(public.DEFAULTS)
        for overrides in (None,{},[],{**base,"unknown":1},*[dict(base,SEARCHES_PER_UTC_DAY=value) for value in (True,-1,1.5,"1",100001)]):
            self.assert_code("INVALID_ARGUMENT",public.publish_policy,1,overrides,"isolated review","admin:test",secrets.token_hex(16),self.path)
        for version in (False,0,"1",2**53):
            self.assert_code("INVALID_ARGUMENT",public.publish_policy,version,base,"isolated review","admin:test",secrets.token_hex(16),self.path)
        self.assert_code("PUBLIC_BUDGET_CEILING",self.publish,{"SEARCHES_PER_UTC_DAY":10001})

    def test_two_concurrent_policy_writers_have_one_winner(self):
        def write(value):
            try:
                return self.publish({"SEARCHES_PER_UTC_DAY":value})["version"]
            except DistributionError as exc:
                return exc.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual([2,"VERSION_CONFLICT"],pool.map(write,(1,2)))

    def test_receipt_failure_rolls_back_policy_and_audit(self):
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_access BEFORE INSERT ON distribution_admin_actions BEGIN SELECT RAISE(ABORT,'injected'); END")
        self.assertRaises(sqlite3.IntegrityError,self.publish)
        self.assertEqual(1,public.current_policy(self.path)["version"])
        with read_connection(self.path) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM distribution_audit WHERE action='public_access.published'").fetchone())

    def test_corrupt_policy_fails_closed_without_leaking_content(self):
        for value in ("private-DO-NOT-PRINT","[]",json.dumps({"version":True,"overrides":dict.fromkeys(public.DEFAULTS)})):
            with transaction(self.path) as conn:
                conn.execute("INSERT OR REPLACE INTO system_config(config_key,config_value) VALUES(?,?)",(public.POLICY_KEY,value))
            error=self.assert_code("PUBLIC_POLICY_INVALID",self.search)
            self.assertNotIn("DO-NOT-PRINT",str(error))
            self.assert_code("PUBLIC_POLICY_INVALID",self.register)
            self.assertEqual(0,self.fixture.count("distribution_limits"))

    def test_daily_registration_budget_is_atomic_and_replay_survives_zero(self):
        self.publish({"REGISTRATIONS_PER_UTC_DAY":1})
        key=secrets.token_hex(16)
        first=self.register(key=key)
        self.assertEqual("1",self.usage()["registrations_utc_day"])
        self.assert_code("REGISTRATION_BUDGET_EXHAUSTED",self.register,"new.second")
        self.publish({"REGISTRATIONS_PER_UTC_DAY":0},expected=2)
        self.assertEqual(first,self.register(key=key))
        self.assertEqual(3,self.fixture.count("agent_users"))

    def test_older_same_day_registrations_and_suspended_shops_count(self):
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenants SET created_at=datetime(1000,'unixepoch'),status='suspended' WHERE kind='agent'")
        self.publish({"REGISTRATIONS_PER_UTC_DAY":2})
        self.assertEqual("2",self.usage()["registrations_utc_day"])
        self.assert_code("REGISTRATION_BUDGET_EXHAUSTED",self.register)

    def test_registration_failure_does_not_consume_a_slot_and_utc_resets(self):
        self.publish({"REGISTRATIONS_PER_UTC_DAY":1})
        self.assert_code("USERNAME_IN_USE",self.register,"delivery.0")
        self.assertEqual("0",self.usage()["registrations_utc_day"])
        self.register()
        self.register("next.day",now=86400)
        self.assertEqual("1",self.usage(86400)["registrations_utc_day"])

    def test_real_processes_cannot_overbook_registration(self):
        self.publish({"REGISTRATIONS_PER_UTC_DAY":2})
        with ProcessPoolExecutor(max_workers=3) as pool:
            results=list(pool.map(_register_in_process,[(self.path,n) for n in range(6)]))
        self.assertEqual(2,results.count("accepted"))
        self.assertEqual(4,results.count("REGISTRATION_BUDGET_EXHAUSTED"))
        self.assertEqual("2",self.usage()["registrations_utc_day"])

    def test_rejected_and_replayed_registration_skip_password_hashing(self):
        key=secrets.token_hex(16)
        first=self.register(key=key)
        self.publish({"REGISTRATIONS_PER_UTC_DAY":0})
        with patch("src.services.tenant_service.generate_password_hash") as hasher:
            arguments=("new.agent","isolated-password-2026",key,"shops.test","s"*50)
            self.assertEqual(first,register_agent(*arguments,path=self.path,now=1000))
            self.assert_code("REGISTRATION_BUDGET_EXHAUSTED",register_agent,"new.second","isolated-password-2026",
                             secrets.token_hex(16),"shops.test","s"*50,path=self.path,now=1000)
            hasher.assert_not_called()

    def test_registration_rechecks_policy_after_hash_without_holding_writer_lock(self):
        def hasher(password):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(self.publish,{"REGISTRATIONS_PER_UTC_DAY":0}).result(timeout=3)
            return "unused"
        with patch("src.services.tenant_service.generate_password_hash",side_effect=hasher):
            self.assert_code("REGISTRATION_BUDGET_EXHAUSTED",register_agent,"new.agent","isolated-password-2026",
                             secrets.token_hex(16),"shops.test","s"*50,path=self.path,now=1000)
        self.assertEqual("0",self.usage()["registrations_utc_day"])
        self.assertEqual(2,self.fixture.count("agent_users"))

    def test_search_daily_budget_shared_across_shops_and_utc_resets(self):
        self.publish({"SEARCHES_PER_UTC_DAY":1})
        self.search()
        self.assert_code("SEARCH_BUDGET_EXHAUSTED",self.search,self.fixture.other,self.fixture.other_visitor)
        visitor=create_visitor(self.owner,self.path,now=86400)
        self.search(visitor=visitor,now=86400)
        self.assertEqual("1",self.usage(86400)["searches_utc_day"])

    def test_shop_budget_cannot_be_bypassed_by_new_visitor_and_all_counters_roll_back(self):
        self.publish({"SEARCHES_PER_SHOP_UTC_DAY":1})
        self.search()
        visitor=create_visitor(self.owner,self.path,now=1000)
        self.assert_code("SHOP_SEARCH_BUDGET_EXHAUSTED",self.search,visitor=visitor)
        usage=self.usage()
        self.assertEqual(("1","1","1"),tuple(usage[name] for name in ("searches_utc_day","searches_5_minutes","busiest_shop_searches_utc_day")))
        self.search(self.fixture.other,self.fixture.other_visitor)
        self.assertEqual("2",self.usage()["searches_utc_day"])

    def test_burst_failure_rolls_back_daily_counters_and_window_reopens(self):
        self.publish({"SEARCHES_PER_5_MINUTES":1})
        self.search()
        error=self.assert_code("SEARCH_BUDGET_EXHAUSTED",self.search)
        self.assertEqual(200,error.retry_after)
        self.assertEqual("1",self.usage()["searches_utc_day"])
        self.search(now=1200)
        self.assertEqual(("2","1"),(self.usage(1200)["searches_utc_day"],self.usage(1200)["searches_5_minutes"]))

    def test_lower_restore_publish_and_deployment_ceiling_do_not_reset_usage(self):
        self.search();self.search()
        self.publish({"SEARCHES_PER_UTC_DAY":3})
        with patch.dict(os.environ,DISTRIBUTION_PUBLIC_SEARCHES_PER_UTC_DAY="1"):
            self.assert_code("SEARCH_BUDGET_EXHAUSTED",self.search)
            row=next(row for row in public.current_policy(self.path,1000)["limits"] if row["name"]=="SEARCHES_PER_UTC_DAY")
            self.assertEqual((3,1,1),(row["override"],row["ceiling"],row["effective"]))
        self.publish(expected=2)
        self.search()
        self.assertEqual("3",self.usage()["searches_utc_day"])

    def test_real_process_searches_share_one_budget(self):
        self.publish({"SEARCHES_PER_UTC_DAY":2})
        with ProcessPoolExecutor(max_workers=3) as pool:
            results=list(pool.map(_search_in_process,[(self.path,self.owner,self.visitor)]*8))
        self.assertEqual(2,results.count("accepted"))
        self.assertEqual(6,results.count("SEARCH_BUDGET_EXHAUSTED"))
        self.assertEqual("2",self.usage()["searches_5_minutes"])

    def test_invalid_cross_shop_and_suspended_visitors_do_not_consume_budget(self):
        for owner,visitor in ((self.owner,"bad"),(self.fixture.other,self.visitor),("MAIN",self.visitor)):
            with self.assertRaises(DistributionError):
                self.search(owner,visitor)
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenants SET status='suspended' WHERE id=?",(self.owner,))
        with self.assertRaises(DistributionError):
            self.search()
        self.assertEqual("0",self.usage()["searches_utc_day"])

    def test_search_rejection_stops_upstream_and_invalid_keyword_has_no_budget_cost(self):
        self.publish({"SEARCHES_PER_UTC_DAY":0})
        with patch("src.services.shop_search_service.discover") as discover:
            self.assert_code("INVALID_ARGUMENT",search_shop,self.owner,self.visitor,"x",self.path,now=1000)
            self.assert_code("SEARCH_BUDGET_EXHAUSTED",search_shop,self.owner,self.visitor,"valid",self.path,now=1000)
            discover.assert_not_called()
        self.assertEqual("0",self.usage()["searches_utc_day"])

    def test_accepted_empty_and_failed_searches_cost_capacity_not_points(self):
        balances=self.fixture.balance()
        with patch("src.services.shop_search_service.discover",return_value=[]):
            self.assertEqual([],search_shop(self.owner,self.visitor,"valid",self.path,now=1000))
        with patch("src.services.shop_search_service.discover",side_effect=RuntimeError("synthetic provider failure")):
            self.assertRaises(RuntimeError,search_shop,self.owner,self.visitor,"valid",self.path,now=1000)
        self.assertEqual("2",self.usage()["searches_utc_day"])
        self.assertEqual(balances,self.fixture.balance())
        self.assertEqual(0,self.fixture.count("deliveries"))

    def test_search_upstream_runs_outside_database_write_lock(self):
        def upstream(keyword):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(self.publish,{"SEARCHES_PER_UTC_DAY":2}).result(timeout=3)
            return []
        with patch("src.services.shop_search_service.discover",side_effect=upstream):
            self.assertEqual([],search_shop(self.owner,self.visitor,"valid",self.path,now=1000))

    def test_admin_api_auth_csrf_whitelist_and_shop_isolation(self):
        app=Flask(__name__)
        app.config.update(TESTING=True,DISTRIBUTION_ENABLED=True,DISTRIBUTION_DB_PATH=self.path,
                          DISTRIBUTION_SECRET="s"*50,DISTRIBUTION_COOKIE_SECURE=False)
        init_distribution(app)
        client=app.test_client();url="/admin/api/distribution/public-access"
        self.assertEqual(401,client.get(url,base_url="http://main.test").status_code)
        client.set_cookie("token","isolated-admin",domain="main.test")
        data={"expected":1,"overrides":dict.fromkeys(public.DEFAULTS),"reason":"isolated review"}
        with app.app_context(),patch("src.utils.auth_utils.validate_jwt_token",return_value={"sub":"admin"}):
            self.assertEqual(200,client.get(url,base_url="http://main.test").status_code)
            self.assertEqual(400,client.get(url+"?tenant_id=MAIN",base_url="http://main.test").status_code)
            self.assertEqual(403,client.post(url,json=data,base_url="http://main.test").status_code)
            headers={"X-Distribution-Admin-CSRF":admin_csrf("isolated-admin"),"Idempotency-Key":secrets.token_hex(16)}
            self.assertEqual(400,client.post(url,json={**data,"tenant_id":self.owner},headers=headers,base_url="http://main.test").status_code)
            self.assertEqual(403,client.post(url,json=data,headers={**headers,"Origin":"https://evil.test"},base_url="http://main.test").status_code)
            self.assertEqual(200,client.post(url,json=data,headers=headers,base_url="http://main.test").status_code)
            self.assertEqual(404,client.get(url,base_url="http://"+self.fixture.users[0]["hostname"]).status_code)
            self.assertEqual(404,client.get("/agent-api/v1/public-access",base_url="http://main.test").status_code)

    def test_http_daily_retry_after_and_no_ticket_on_exhaustion(self):
        import test_distribution_shop_api as api_fixtures
        fixture=api_fixtures.DistributionShopApiTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        fixture.session()
        with fixture.app.app_context():
            public.publish_policy(1,{**dict.fromkeys(public.DEFAULTS),"SEARCHES_PER_UTC_DAY":0},"isolated review","admin:test",secrets.token_hex(16),fixture.path,1000)
        with patch("src.services.shop_search_service.discover") as discover:
            response=fixture.request("GET","/shop-api/v1/search?q=valid")
            self.assertEqual(429,response.status_code)
            self.assertEqual("85400",response.headers["Retry-After"])
            self.assertEqual("SEARCH_BUDGET_EXHAUSTED",response.json["code"])
            discover.assert_not_called()

    def test_preflight_checks_deployment_and_stored_public_policy(self):
        from src.services.distribution_preflight_service import inspect_release
        settings={"DISTRIBUTION_PUBLIC_SEARCHES_PER_UTC_DAY":"invalid"}
        report=inspect_release(self.path,"main.test",settings,1000)
        checks={row["check"]:row["status"] for row in report["checks"]}
        self.assertEqual(("FAIL","PASS"),(checks["public_access_limits"],checks["runtime_public_access_valid"]))
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO system_config(config_key,config_value) VALUES(?,?)",(public.POLICY_KEY,"private-corrupt"))
        report=inspect_release(self.path,"main.test",{},1000)
        self.assertEqual("FAIL",next(row["status"] for row in report["checks"] if row["check"]=="runtime_public_access_valid"))
        self.assertFalse(report["release_approved"])


if __name__=="__main__":
    unittest.main()
