"""Runtime capacity uses the original admission transactions and deployment caps."""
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
from src.db import transfer_jobs as jobs
from src.db.wallets import credit_points
from src.routes.agent_routes import init_distribution
from src.routes.distribution_admin_routes import admin_csrf
from src.services import distribution_limits_service as capacity
from src.services.shop_ticket_service import issue_tickets
import test_distribution_deliveries as fixtures


def _claim_with_stored_capacity(path):
    row = jobs.claim_job(path, now=1001)
    return row["id"] if row else None


class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DistributionDeliveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.path, self.owner = self.fixture.path, self.fixture.owner

    def publish(self, values=None, expected=1, key=None):
        overrides = {**dict.fromkeys(capacity.MANAGED_LIMITS), **(values or {})}
        return capacity.publish_capacity(expected, overrides, "isolated capacity review", "admin:test", key or secrets.token_hex(16), self.path, 1000)

    def assert_code(self, code, fn, *args, **kwargs):
        with self.assertRaises(DistributionError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)

    def distinct(self, suffix, **kwargs):
        return self.fixture.ticket_for(source_url=fixtures.SOURCE.replace("source001", "source"+suffix), **kwargs)

    def disable_agents(self):
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET is_valid=0 WHERE tenant_id<>'MAIN'")

    def test_defaults_and_usage_are_read_only(self):
        state = capacity.current_capacity(self.path, 1000)
        self.assertEqual(1, state["version"])
        self.assertEqual(set(capacity.MANAGED_LIMITS), {item["name"] for item in state["limits"]})
        self.assertTrue(all(item["override"] is None and item["ceiling"] == item["effective"] for item in state["limits"]))
        self.assertEqual("0", state["usage"]["queue_jobs"])
        self.assertEqual((0, 86400), (state["usage"]["day_start"], state["usage"]["day_end"]))
        with read_connection(self.path) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM system_config WHERE config_key=?", (capacity.CAPACITY_KEY,)).fetchone())

    def test_minimal_legacy_database_reads_default_without_creating_table(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder)/"minimal.db")
            sqlite3.connect(path).close()
            with read_connection(path) as conn:
                self.assertEqual(1, capacity.read_capacity(conn)["version"])
                self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='system_config'").fetchone())

    def test_publish_hot_reads_and_reset_preserve_deployment_settings(self):
        result = self.publish({"RUNNING_GLOBAL": 1})
        self.assertEqual(2, result["version"])
        with read_connection(self.path) as conn:
            self.assertEqual(1, capacity.limit("RUNNING_GLOBAL", conn))
            self.assertEqual(4, capacity.configured_limit("RUNNING_GLOBAL"))
        self.publish(expected=2)
        with read_connection(self.path) as conn:
            self.assertEqual(4, capacity.limit("RUNNING_GLOBAL", conn))
        self.assertEqual(7*86400, __import__("src.services.agent_cleanup_service", fromlist=["RETENTION_SECONDS"]).RETENTION_SECONDS)

    def test_deployment_ceiling_and_later_lower_ceiling_cannot_be_bypassed(self):
        self.assert_code("CAPACITY_CEILING", self.publish, {"RUNNING_GLOBAL": 5})
        self.publish({"RUNNING_GLOBAL": 3})
        with patch.dict(os.environ, DISTRIBUTION_RUNNING_GLOBAL="1"):
            with read_connection(self.path) as conn:
                self.assertEqual(1, capacity.limit("RUNNING_GLOBAL", conn))
            item = next(item for item in capacity.current_capacity(self.path)["limits"] if item["name"] == "RUNNING_GLOBAL")
            self.assertEqual((3,1,1), (item["override"],item["ceiling"],item["effective"]))
        with patch.dict(os.environ, DISTRIBUTION_RUNNING_GLOBAL="invalid"):
            self.assert_code("INSECURE_CONFIGURATION", capacity.current_capacity, self.path)

    def test_invalid_structures_numbers_unknown_and_missing_limits_rejected(self):
        base = dict.fromkeys(capacity.MANAGED_LIMITS)
        values = [None, [], {}, {**base,"unknown":1}, {name:None for name in capacity.MANAGED_LIMITS[1:]}]
        values += [{**base,"RUNNING_GLOBAL":value} for value in (0,-1,True,1.5,"1",100001,[],{})]
        values += [{**base,"MAIN_JOBS_PER_UTC_DAY":value} for value in (-1,True,"0")]
        for overrides in values:
            self.assert_code("INVALID_ARGUMENT", capacity.publish_capacity, 1, overrides, "isolated review", "admin:test", secrets.token_hex(16), self.path)
        for version in (0, True, "1", 2**53):
            self.assert_code("INVALID_ARGUMENT", capacity.publish_capacity, version, base, "isolated review", "admin:test", secrets.token_hex(16), self.path)
        self.assertEqual(1, capacity.current_capacity(self.path)["version"])

    def test_idempotent_replay_and_changed_payload_rejection(self):
        key = secrets.token_hex(16)
        first = self.publish({"QUEUED_GLOBAL":1}, key=key)
        self.assertEqual(first, self.publish({"QUEUED_GLOBAL":1}, key=key))
        self.assert_code("IDEMPOTENCY_CONFLICT", self.publish, {"QUEUED_GLOBAL":2}, key=key)
        self.assert_code("VERSION_CONFLICT", self.publish, {"QUEUED_GLOBAL":2})
        with read_connection(self.path) as conn:
            self.assertEqual(1, conn.execute("SELECT count(*) FROM distribution_audit WHERE action='capacity.published'").fetchone()[0])

    def test_concurrent_version_publish_has_one_winner(self):
        def work(value):
            try:
                return self.publish({"RUNNING_GLOBAL":value})["version"]
            except DistributionError as exc:
                return exc.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual([2,"VERSION_CONFLICT"], list(pool.map(work, (1,2))))

    def test_admin_receipt_failure_rolls_back_policy_and_audit(self):
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_capacity BEFORE INSERT ON distribution_admin_actions BEGIN SELECT RAISE(ABORT,'injected'); END")
        self.assertRaises(sqlite3.IntegrityError, self.publish, {"RUNNING_GLOBAL":1})
        self.assertEqual(1, capacity.current_capacity(self.path)["version"])
        with read_connection(self.path) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM distribution_audit WHERE action='capacity.published'").fetchone())

    def test_corrupt_stored_policy_fails_closed_and_never_prints_content(self):
        for value in ("private-DO-NOT-PRINT", "[]", json.dumps({"version":True,"overrides":dict.fromkeys(capacity.MANAGED_LIMITS)}),
                      json.dumps({"version":1,"overrides":{}})):
            with transaction(self.path) as conn:
                conn.execute("INSERT OR REPLACE INTO system_config(config_key,config_value) VALUES(?,?)", (capacity.CAPACITY_KEY,value))
            self.assert_code("CAPACITY_INVALID", capacity.current_capacity, self.path)
            self.assert_code("CAPACITY_INVALID", self.fixture.receive)
            self.assert_code("CAPACITY_INVALID", jobs.claim_job, self.path, now=1000)
            self.assertEqual(0, self.fixture.count("deliveries"))
            self.assertEqual((10,0), self.fixture.balance())
            with self.assertRaises(DistributionError) as caught:
                capacity.current_capacity(self.path)
            self.assertNotIn("DO-NOT-PRINT", str(caught.exception))

    def test_shop_limit_keeps_replay_and_does_not_create_partial_hold(self):
        self.publish({"PENDING_PER_SHOP":1})
        key = secrets.token_hex(16)
        first = self.fixture.receive(key)
        self.assertEqual(first, self.fixture.receive(key))
        self.assert_code("SHOP_BUSY", self.fixture.receive)
        self.assertEqual((9,1), self.fixture.balance())
        self.assertEqual(1, self.fixture.count("deliveries"))

    def test_runtime_queue_limit_allows_join_and_cache_without_new_slot(self):
        self.publish({"QUEUED_GLOBAL":1})
        self.fixture.receive()
        self.fixture.receive()
        self.assert_code("QUEUE_FULL", self.fixture.receive, ticket=self.distinct("second"))
        self.assertEqual(1, self.fixture.count("transfer_jobs"))
        self.assertEqual((8,2), self.fixture.balance())
        self.fixture.finish()
        self.fixture.receive(now=1002)
        self.assertEqual((7,0), self.fixture.balance())

    def test_zero_main_budget_blocks_only_new_main_jobs_without_charging(self):
        self.disable_agents()
        self.fixture.receive()
        self.publish({"MAIN_JOBS_PER_UTC_DAY":0})
        self.assertEqual("pending", self.fixture.receive()["status"])
        receipt = self.fixture.receive(ticket=self.distinct("blocked"))
        row = self.fixture.row("deliveries", receipt["delivery_id"])
        self.assertEqual(("original",0,"PLATFORM_BUDGET_EXHAUSTED"), (row["mode"],row["cost_points"],row["reason"]))
        self.fixture.finish(share=fixtures.MAIN_SHARE)
        self.assertEqual(fixtures.MAIN_SHARE, self.fixture.receive(now=1002)["url"])
        self.assertEqual((10,0), self.fixture.balance())
        self.assertEqual(1, self.fixture.count("transfer_jobs"))
        usage = capacity.current_capacity(self.path,1002)["usage"]
        self.assertEqual(("1","0","0"), (usage["main_jobs_utc_day"],usage["main_budget_remaining"],usage["queue_jobs"]))

    def test_utc_daily_budget_shared_between_shops_and_reset_next_day(self):
        self.disable_agents()
        self.publish({"MAIN_JOBS_PER_UTC_DAY":1})
        self.fixture.receive()
        receipt = self.fixture.receive(owner=self.fixture.other, visitor=self.fixture.other_visitor,
            ticket=self.distinct("other", owner=self.fixture.other, visitor=self.fixture.other_visitor))
        self.assertEqual("original", self.fixture.row("deliveries", receipt["delivery_id"])["mode"])
        ticket = issue_tickets(self.owner,self.fixture.visitor,[{"source_url":fixtures.SOURCE.replace("source001","nextday"),"title":"next day","cloud_name":fixtures.CLOUD}],self.path,now=86400)[0]["result_id"]
        self.assertEqual("pending", self.fixture.receive(ticket=ticket,now=86400)["status"])
        self.assertEqual("1", capacity.current_capacity(self.path,86400)["usage"]["main_jobs_utc_day"])

    def test_lower_running_limit_drains_without_aborting_leases_or_holds(self):
        credit_points(self.fixture.other,5,"setup-other","test",path=self.path,now=1000)
        self.fixture.receive()
        self.fixture.receive(owner=self.fixture.other, visitor=self.fixture.other_visitor,
            ticket=self.distinct("other",owner=self.fixture.other,visitor=self.fixture.other_visitor))
        first = jobs.claim_job(self.path,now=1000)
        second = jobs.claim_job(self.path,now=1000)
        self.assertIsNotNone(second)
        self.publish({"RUNNING_GLOBAL":1})
        self.fixture.receive(ticket=self.distinct("third"))
        self.assertIsNone(jobs.claim_job(self.path,now=1001))
        self.assertEqual("running", self.fixture.row("transfer_jobs",first["id"])["status"])
        self.assertEqual("2", capacity.current_capacity(self.path,1001)["usage"]["leased_jobs"])
        jobs.fail_before_remote(first["id"],first["lease_token"],source_bad=True,path=self.path,now=1001)
        self.assertIsNone(jobs.claim_job(self.path,now=1001))
        jobs.fail_before_remote(second["id"],second["lease_token"],source_bad=True,path=self.path,now=1001)
        self.assertIsNotNone(jobs.claim_job(self.path,now=1001))

    def test_stored_global_limit_enforced_by_real_separate_processes(self):
        credit_points(self.fixture.other,5,"setup-other","test",path=self.path,now=1000)
        self.fixture.receive()
        self.fixture.receive(owner=self.fixture.other, visitor=self.fixture.other_visitor,
            ticket=self.distinct("other",owner=self.fixture.other,visitor=self.fixture.other_visitor))
        self.publish({"RUNNING_GLOBAL":1})
        with ProcessPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(_claim_with_stored_capacity, [self.path]*6))
        self.assertEqual(1, len([identity for identity in results if identity]))

    def test_runtime_per_cloud_limit_applies_across_owners(self):
        credit_points(self.fixture.other,5,"setup-other","test",path=self.path,now=1000)
        self.fixture.receive()
        self.fixture.receive(owner=self.fixture.other,visitor=self.fixture.other_visitor,
            ticket=self.distinct("other",owner=self.fixture.other,visitor=self.fixture.other_visitor))
        self.publish({"RUNNING_PER_CLOUD":1})
        self.assertIsNotNone(jobs.claim_job(self.path,now=1000))
        self.assertIsNone(jobs.claim_job(self.path,now=1001))

    def test_runtime_per_owner_cloud_limit_below_deployment_cap(self):
        with patch.dict(os.environ,DISTRIBUTION_RUNNING_PER_OWNER_CLOUD="2"):
            self.fixture.receive()
            self.fixture.receive(ticket=self.distinct("second"))
            self.publish({"RUNNING_PER_OWNER_CLOUD":1})
            self.assertIsNotNone(jobs.claim_job(self.path,now=1000))
            self.assertIsNone(jobs.claim_job(self.path,now=1001))

    def test_main_host_auth_csrf_whitelist_and_no_agent_endpoint(self):
        app = Flask(__name__)
        app.config.update(TESTING=True,DISTRIBUTION_ENABLED=True,DISTRIBUTION_DB_PATH=self.path,
            DISTRIBUTION_SECRET="s"*50,DISTRIBUTION_COOKIE_SECURE=False,DISTRIBUTION_MANAGED_DOMAIN="shops.test")
        init_distribution(app)
        client = app.test_client()
        url = "/admin/api/distribution/capacity"
        self.assertEqual(401, client.get(url,base_url="http://main.test").status_code)
        client.set_cookie("token","isolated-admin",domain="main.test")
        data = {"expected":1,"overrides":{**dict.fromkeys(capacity.MANAGED_LIMITS),"RUNNING_GLOBAL":1},"reason":"isolated review"}
        with app.app_context(), patch("src.utils.auth_utils.validate_jwt_token",return_value={"sub":"admin"}):
            self.assertEqual(200,client.get(url,base_url="http://main.test").status_code)
            self.assertEqual(400,client.get(url+"?tenant_id=MAIN",base_url="http://main.test").status_code)
            self.assertEqual(403,client.post(url,json=data,base_url="http://main.test").status_code)
            headers = {"X-Distribution-Admin-CSRF":admin_csrf("isolated-admin"),"Idempotency-Key":secrets.token_hex(16)}
            self.assertEqual(400,client.post(url,json={**data,"tenant_id":self.owner},headers=headers,base_url="http://main.test").status_code)
            self.assertEqual(403,client.post(url,json=data,headers={**headers,"Origin":"https://other.test"},base_url="http://main.test").status_code)
            self.assertEqual(404,client.get(url,base_url="http://"+self.fixture.users[0]["hostname"]).status_code)
            response = client.post(url,json=data,headers=headers,base_url="http://main.test")
            self.assertEqual(200,response.status_code,response.data)
            self.assertEqual(2,response.json["data"]["version"])
            self.assertEqual(404,client.get("/agent-api/v1/capacity",base_url="http://main.test").status_code)


if __name__ == "__main__":
    unittest.main()
