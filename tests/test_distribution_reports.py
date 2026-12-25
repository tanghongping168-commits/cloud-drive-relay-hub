"""Report isolation, exact accounting, cursor stability and safe CSV exports."""
import csv
import hashlib
import io
import json
from pathlib import Path
import secrets
import sqlite3
import time
import unittest
from unittest.mock import patch

from flask import Flask
from werkzeug.datastructures import MultiDict

from src.db.distribution import DistributionError, read_connection, transaction
from src.db.wallets import finalize_points, credit_points, reserve_points, reverse_capture
from src.routes.agent_routes import init_distribution
from src.services import distribution_report_service as reports
from src.services.agent_auth_service import login_agent
from src.services.distribution_admin_service import adjust_points
import test_distribution_deliveries as delivery_fixture


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = delivery_fixture.DistributionDeliveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.path, self.owner, self.other = self.fixture.path, self.fixture.owner, self.fixture.other

    def report(self, dataset="deliveries", tenant=None, **options):
        return reports.records(dataset, tenant or self.owner, self.path, **options)

    def error(self, code, fn, *args, **kwargs):
        with self.assertRaises(DistributionError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)

    def populate(self, count=35):
        self.fixture.register()
        return [self.fixture.receive() for _ in range(count)]

    def test_report_read_only_and_private_fields_excluded(self):
        self.populate(1)
        before = hashlib.sha256(Path(self.path).read_bytes()).hexdigest()
        result = self.report()
        self.assertEqual(1, len(result["items"]))
        self.assertEqual("1", result["items"][0]["cost_points"])
        self.assertNotRegex(json.dumps(result), "source_url|result_url|visitor_ref|idempotency_key|source001|owned001|request_digest")
        reports.summary(self.owner, self.path, start="1970-01-01", end="1970-01-01")
        reports.export_csv("ledger", self.owner, self.path)
        self.assertEqual(before, hashlib.sha256(Path(self.path).read_bytes()).hexdigest())

    def test_all_history_keyset_no_duplicates_and_no_empty_final_page(self):
        self.populate(35)
        first = self.report()
        second = self.report(before=int(first["next_before"]), snapshot=int(first["snapshot"]))
        self.assertEqual((30, 5), (len(first["items"]), len(second["items"])))
        self.assertIsNone(second["next_before"])
        self.assertEqual(35, len({row["id"] for row in first["items"] + second["items"]}))
        exact = self.report(limit=35)
        self.assertIsNone(exact["next_before"])

    def test_pagination_excludes_new_rows_until_explicit_refresh(self):
        self.populate(3)
        first = self.report(limit=1)
        new = self.fixture.receive()
        rest = self.report(snapshot=int(first["snapshot"]), limit=100)
        self.assertEqual(3, len(rest["items"]))
        self.assertNotIn(new["delivery_id"], [row["id"] for row in rest["items"]])
        self.assertEqual(4, len(self.report()["items"]))

    def test_ledger_all_pages_do_not_double_count_entries(self):
        self.populate(3)
        first = self.report("ledger", limit=2)
        all_rows = first["items"][:]
        while first["next_before"]:
            first = self.report("ledger", limit=2, before=int(first["next_before"]), snapshot=int(first["snapshot"]))
            all_rows.extend(first["items"])
        self.assertEqual(7, len(all_rows))
        self.assertEqual(7, len({row["id"] for row in all_rows}))
        self.assertEqual(3, sum(-int(row["reserved_delta"]) for row in all_rows if row["kind"] == "capture"))
        self.assertTrue(all("business_ref" not in row and "actor" not in row for row in all_rows))

    def test_agent_scope_excludes_others_main_and_global_snapshot(self):
        self.populate(1)
        credit_points(self.other, 7, "other-credit", "test", path=self.path, now=1000)
        mine = self.report("ledger")
        theirs = reports.records("ledger", self.other, self.path)
        self.assertEqual({self.owner}, {row["tenant_id"] for row in mine["items"]})
        self.assertEqual({self.other}, {row["tenant_id"] for row in theirs["items"]})
        self.assertLess(int(mine["snapshot"]), int(theirs["snapshot"]))
        self.error("NOT_FOUND", reports.records, "ledger", "MAIN", self.path)
        self.error("NOT_FOUND", reports.records, "ledger", "missing", self.path)
        self.error("FORBIDDEN", self.report, "actions")
        totals = reports.summary(None, self.path, start="1970-01-01", end="1970-01-01")
        self.assertEqual("17", totals["credited_points"])
        self.assertEqual("16", totals["available_now"])

    def test_summary_uses_postings_not_pending_price_and_keeps_reversal_date(self):
        self.fixture.receive()  # pending with one frozen point, no capture yet
        summary = reports.summary(self.owner, self.path, start="1970-01-01", end="1970-01-01")
        self.assertEqual(("0", "1", "9"), (summary["captured_points"], summary["reserved_now"], summary["available_now"]))
        reserve_points(self.owner, "report-reserve", "b" * 64, path=self.path, now=1100)
        finalize_points(self.owner, "report-reserve", capture=True, beneficiary_tenant_id=self.owner, path=self.path, now=1200)
        reverse_capture(self.owner, "report-reserve", "test", path=self.path, now=86401)
        first = reports.summary(self.owner, self.path, start="1970-01-01", end="1970-01-01")
        second = reports.summary(self.owner, self.path, start="1970-01-02", end="1970-01-02")
        self.assertEqual(("1", "0", "1"), (first["captured_points"], first["reversed_points"], first["net_consumed_points"]))
        self.assertEqual(("0", "1", "-1"), (second["captured_points"], second["reversed_points"], second["net_consumed_points"]))
        self.assertEqual("10", first["credited_points"])

    def test_exact_large_integer_points_and_holdings_over_sqlite_range(self):
        amount = 2**62
        credit_points(self.owner, amount, "large-a", "test", path=self.path, now=1000)
        credit_points(self.other, amount, "large-b", "test", kind="adjustment", path=self.path, now=1000)
        summary = reports.summary(None, self.path, start="1970-01-01", end="1970-01-01")
        self.assertEqual(str(amount + 10), summary["credited_points"])
        self.assertEqual(str(2 * amount + 10), summary["available_now"])
        rows = self.report("ledger", kind="recharge")["items"]
        self.assertEqual(str(amount), rows[0]["available_delta"])

    def test_dates_utc_inclusive_day_and_range_validation(self):
        self.populate(1)
        self.assertEqual(1, len(self.report(start="1970-01-01", end="1970-01-01")["items"]))
        self.assertEqual([], self.report(start="1970-01-02", end="1970-01-02")["items"])
        for start, end in (("2026-01-01", ""), ("2026-02-30", "2026-03-01"), ("2026-02-02", "2026-02-01"),
                           ("20260101", "20260102"), ("2024-01-01", "2025-01-01"), ("9999-12-31", "9999-12-31")):
            self.error("INVALID_ARGUMENT", self.report, start=start, end=end)
        default = reports.summary(self.owner, self.path, now=1767225600)
        self.assertEqual(("2025-12-03", "2026-01-01", "UTC"), (default["start"], default["end"], default["timezone"]))

    def test_record_filters_and_invalid_combinations(self):
        self.populate(2)
        self.assertEqual(2, len(self.report(status="succeeded", mode="agent")["items"]))
        self.assertEqual([], self.report(mode="original")["items"])
        self.assertEqual(2, len(self.report("ledger", kind="capture")["items"]))
        for options in ({"status":[]}, {"status":"bad"}, {"mode":"MAIN"}, {"kind":"capture"},
                        {"limit":True}, {"limit":101}, {"before":0}, {"snapshot":-1}, {"unknown":self.other}):
            self.error("INVALID_ARGUMENT", self.report, **options)
        self.error("INVALID_ARGUMENT", self.report, "ledger", mode="agent")
        self.error("INVALID_ARGUMENT", self.report, "missing")

    def test_http_query_parser_rejects_unknown_duplicates_unicode_and_precision(self):
        for args in (MultiDict([("before","1"),("before","2")]), MultiDict({"tenant_id":"other"}),
                     MultiDict({"before":"١"}), MultiDict({"before":"1.2"}), MultiDict({"before":"0"}),
                     MultiDict({"snapshot":str(2**63)}), MultiDict({"limit":"-1"})):
            self.error("INVALID_ARGUMENT", reports.parse_options, args)
        self.assertEqual({"snapshot":0}, reports.parse_options(MultiDict({"snapshot":"0"})))
        self.error("INVALID_ARGUMENT", reports.parse_options, MultiDict({"before":"1"}), export=True)
        self.error("INVALID_ARGUMENT", reports.parse_options, MultiDict({"kind":"recharge"}), summary=True)

    def test_empty_snapshot_export_does_not_pull_later_records(self):
        page = self.report()
        self.assertEqual("0", page["snapshot"])
        self.populate(1)
        text, _ = reports.export_csv("deliveries", self.owner, self.path, snapshot=0)
        self.assertEqual(1, len(list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))))

    def test_csv_bom_exact_columns_scope_and_ledger_negative_numbers(self):
        self.populate(1)
        text, snapshot = reports.export_csv("ledger", self.owner, self.path)
        self.assertTrue(text.startswith("\ufeff"))
        data = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))
        self.assertEqual(set(reports.FIELDS["ledger"]), set(data[0]))
        self.assertEqual(-1, int(next(row for row in data if row["kind"] == "capture")["reserved_delta"]))
        self.assertEqual(str(self.report("ledger")["snapshot"]), snapshot)
        self.assertNotRegex(text, "source_url|result_url|credential|business_ref|request_key")

    def test_export_limit_fails_instead_of_silent_truncation(self):
        self.populate(3)
        with patch.object(reports, "EXPORT_LIMIT", 2):
            self.error("EXPORT_TOO_LARGE", reports.export_csv, "deliveries", self.owner, self.path)
        self.error("INVALID_ARGUMENT", reports.export_csv, "ledger", self.owner, self.path, before=1)

    def test_admin_action_exports_escape_spreadsheet_formulas_and_csv_cells(self):
        for reason in ("=SUM(1,2)", "+formula", "-formula", "@formula", "\t=formula", 'normal,"quoted"'):
            with transaction(self.path) as conn:
                conn.execute("""INSERT INTO distribution_admin_actions(actor,request_key,request_digest,action,target,reason,result,created_at)
                    VALUES('admin:test',?,'digest','points.adjust',?,?,'{}',1000)""", (secrets.token_hex(16), self.owner, reason))
        text, _ = reports.export_csv("actions", None, self.path)
        rows = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))
        self.assertEqual('normal,"quoted"', rows[0]["reason"])
        self.assertTrue(all(row["reason"].startswith("'") for row in rows[1:]))
        self.assertNotIn("request_key", text)
        self.assertNotIn("digest", text)

    def test_query_budget_interrupts_and_does_not_change_source(self):
        self.populate(5)
        with patch.object(reports, "QUERY_SECONDS", -1):
            with self.assertRaises(sqlite3.OperationalError):
                reports.summary(self.owner, self.path, start="1970-01-01", end="1970-01-01")
        self.assertEqual(5, len(self.report()["items"]))

    def make_app(self):
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
        app.config.update(TESTING=True, DISTRIBUTION_ENABLED=True, DISTRIBUTION_DB_PATH=self.path,
                          DISTRIBUTION_SECRET="s" * 50, DISTRIBUTION_COOKIE_SECURE=False,
                          DISTRIBUTION_MANAGED_DOMAIN="shops.test")
        init_distribution(app)
        app.context_processor(lambda:{"site_name":"Isolated Reports"})
        return app

    def test_agent_http_auth_owner_override_and_admin_datasets(self):
        app = self.make_app()
        client = app.test_client()
        with app.app_context():
            self.assertEqual(401, client.get("/agent-api/v1/reports/ledger", base_url="http://main.test").status_code)
            with transaction(self.path) as conn:
                from werkzeug.security import generate_password_hash
                conn.execute("UPDATE agent_users SET password_hash=? WHERE tenant_id=?", (generate_password_hash("isolated-test-password"), self.owner))
            token = login_agent(self.fixture.users[0]["login_name"], "isolated-test-password")
            client.set_cookie("agent_session", token, domain="main.test")
            for endpoint in ("ledger", "deliveries", "summary", "ledger/export"):
                response = client.get("/agent-api/v1/reports/" + endpoint, base_url="http://main.test")
                self.assertEqual(200, response.status_code, response.data)
                self.assertEqual("no-store", response.headers["Cache-Control"])
            self.assertEqual(400, client.get("/agent-api/v1/reports/ledger?tenant_id=" + self.other, base_url="http://main.test").status_code)
            self.assertEqual(403, client.get("/agent-api/v1/reports/actions/export", base_url="http://main.test").status_code)
            self.assertEqual(401, client.get("/admin/api/distribution/reports/ledger", base_url="http://main.test").status_code)
            page = client.get("/agent/reports", base_url="http://main.test")
            self.assertEqual(200, page.status_code, page.data)
            self.assertNotIn(b'value="actions"', page.data)

    def test_admin_http_existing_auth_and_strict_scope_export_headers(self):
        app = self.make_app()
        client = app.test_client()
        client.set_cookie("token", "isolated-admin", domain="main.test")
        with app.app_context(), patch("src.utils.auth_utils.validate_jwt_token", return_value={"sub":"admin"}):
            response = client.get("/admin/api/distribution/reports/ledger/export?tenant_id=" + self.owner, base_url="http://main.test")
            self.assertEqual(200, response.status_code, response.data)
            self.assertEqual('attachment; filename="distribution-ledger.csv"', response.headers["Content-Disposition"])
            self.assertIn("X-Report-Snapshot", response.headers)
            self.assertEqual("nosniff", response.headers["X-Content-Type-Options"])
            self.assertNotIn(self.other, response.get_data(as_text=True))
            for query in ("tenant_id=MAIN", "tenant_id=missing", "tenant_id=a&tenant_id=b"):
                self.assertIn(client.get("/admin/api/distribution/reports/ledger?" + query, base_url="http://main.test").status_code, (400,404))
            self.assertEqual(200, client.get("/admin/api/distribution/reports/actions", base_url="http://main.test").status_code)
            self.assertEqual(200, client.get("/admin/api/distribution/reports/summary", base_url="http://main.test").status_code)

    def test_export_rate_limit_not_bypassable_by_dataset(self):
        app = self.make_app()
        client = app.test_client()
        client.set_cookie("token", "isolated-admin", domain="main.test")
        with app.app_context(), patch("src.utils.auth_utils.validate_jwt_token", return_value={"sub":"admin"}):
            for _ in range(10):
                self.assertEqual(200, client.get("/admin/api/distribution/reports/ledger/export", base_url="http://main.test").status_code)
            response = client.get("/admin/api/distribution/reports/deliveries/export", base_url="http://main.test")
            self.assertEqual(429, response.status_code)
            self.assertIn("Retry-After", response.headers)


if __name__ == "__main__":
    unittest.main()
