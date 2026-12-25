"""Actual Aliyun adapter methods with a synthetic transport and strict test scope."""
import base64
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import requests

from scripts.aliyun_live_acceptance import BASE, SOURCE, PROFILE, AliyunLiveClient, AliyunLiveScope, ScopeBlocked, execute, execute_existing_copy, prepare_existing_copy, safe_http_failure
from src.services.credential_vault import private_cloud_operation
from src.clients.aliyun_qr_client import AliyunQRClient, GENERATE, QUERY, TOKEN, QUOTA
from test_quark_live_acceptance import Response


class AliyunLiveScopeTests(unittest.TestCase):
    def test_qr_exchange_stays_on_current_official_pds_endpoint_without_file_writes(self):
        scope = AliyunLiveScope("PanRelayLive_test")
        calls = []
        def respond(session, method, url, **options):
            calls.append(url)
            if url == GENERATE:
                data = {"content": {"success": True, "data": {"t": 123, "ck": "test-ck",
                    "codeContent": "https://passport.aliyundrive.com/qrcodeCheck.htm?lgToken=test"}}}
            elif url == QUERY:
                ticket = json.dumps({"pds_login_result": {"refreshToken": "private-refresh", "nickName": "测试用户"}}, ensure_ascii=False).encode("gb18030")
                data = {"content": {"success": True, "data": {"qrCodeStatus": "CONFIRMED", "bizExt": base64.b64encode(ticket).decode()}}}
            elif url == TOKEN:
                self.assertEqual("https://pdsapi.aliyundrive.com/v2/account/token", url)
                self.assertEqual("XMLHttpRequest", session.headers["X-Requested-With"])
                self.assertEqual({"refresh_token": "private-refresh", "grant_type": "refresh_token"}, options["json"])
                data = {"access_token": "private-access", "refresh_token": "private-rotated", "user_id": "test-subject"}
            elif url == PROFILE:
                data = {"user_id": "test-subject", "display_name": "测试用户"}
            elif url == QUOTA:
                data = {"drive_total_size": 1000, "drive_used_size": 0}
            else:
                raise AssertionError("Unexpected QR request")
            response = requests.Response();response.status_code = 200
            response._content = json.dumps(data).encode();response._content_consumed = True
            return response
        client = AliyunQRClient();self.addCleanup(client.close)
        with patch("requests.sessions.Session.request", new=scope.transport(respond)):
            client.create();result = client.poll()
        self.assertEqual("ready", result["status"])
        self.assertEqual([GENERATE, QUERY, TOKEN, PROFILE, QUOTA], calls)
        self.assertEqual({"directory": 0, "save": 0, "share": 0}, scope.writes)

    def setup_flow(self, *, lose_save=False, wrong_source=False, wrong_identity=False, wrong_recipient=False, share_password="", lose_share=False):
        scope = AliyunLiveScope("PanRelayLive_test")
        scope.expected_subject = "test-subject"
        records, calls = [], []
        source = {"file_id": SOURCE["fid"], "name": SOURCE["file_name"], "size": SOURCE["size"], "type": "file"}

        def respond(session, method, url, **options):
            body = options.get("json") or {}
            calls.append((url, body, session.headers.get("Authorization", ""), options))
            if url == TOKEN:
                value = {"access_token": "private-access", "refresh_token": "private-rotated-refresh",
                    "user_id": "test-subject", "default_drive_id": "test-drive", "expires_in": 7200}
            elif url == PROFILE:
                value = {"user_id": "another-subject" if wrong_identity else "test-subject"}
            elif url.endswith("/get_share_token"):
                self.assertEqual(share_password if body["share_id"] == "NewShare123" else "", body["share_pwd"])
                value = {"share_token": "private-share-grant"}
            elif url.endswith("/file/create"):
                value = {"file_id": "new-directory"}
            elif url.endswith("/file/list"):
                if body.get("share_id") == SOURCE["share_id"]:
                    item = {**source, "size": SOURCE["size"] + 1} if wrong_source else source
                else:
                    item = {**source, "file_id": "new-file"}
                    if wrong_recipient and body.get("share_id") == "NewShare123":
                        item["file_id"] = "wrong-recipient-file"
                value = {"items": [item], "next_marker": ""}
            elif url.endswith("/batch"):
                if body["requests"][0]["url"] == "/file/copy":
                    if lose_save:
                        raise requests.ConnectionError("private-provider-error")
                    value = {"responses": [{"id": "0", "status": 202,
                        "body": {"file_id": "new-file", "async_task_id": "test-task"}}]}
                else:
                    value = {"responses": [{"id": "test-task", "status": 200,
                        "body": {"async_task_id": "test-task", "state": "Succeed"}}]}
            elif url.endswith("/share_link/create"):
                self.assertNotIn("share_pwd", body)
                if lose_share:
                    raise requests.ConnectionError("private-provider-error")
                value = {"share_url": "https://www.alipan.com/s/NewShare123", "share_id": "NewShare123", "share_pwd": share_password}
            elif url.endswith("/get_share_by_anonymous"):
                self.assertEqual(share_password, body["share_pwd"])
                value = {"expiration": scope.expiration, "file_count": 1}
            else:
                raise AssertionError("Unexpected Aliyun test endpoint")
            return Response(value)

        return scope, records, calls, scope.transport(respond)

    def run_flow(self, options):
        scope, records, calls, transport = self.setup_flow(**options)
        with patch("requests.sessions.Session.request", new=transport), patch.dict(
                "src.clients.aliyun_client._ALIYUN_ACCESS_TOKEN_CACHE", {}, clear=True), private_cloud_operation():
            client = AliyunLiveClient("private-refresh")
            self.addCleanup(client.session.close)
            execute(client, scope, lambda stage, **details: records.append({"stage": stage, **details}))
        return scope, records, calls

    def test_selected_file_and_async_receipt_reach_anonymous_recipient(self):
        scope, records, calls = self.run_flow({})
        self.assertEqual("passed", records[-1]["stage"])
        self.assertTrue(records[-1]["expiry_confirmed"])
        self.assertEqual({"directory": 1, "save": 1, "share": 1}, scope.writes)
        self.assertEqual(["", "", ""], [entry[2] for entry in calls[-3:]])
        self.assertNotIn("private", json.dumps(records))
        self.assertTrue(all(entry[3]["verify"] is True and entry[3]["allow_redirects"] is False for entry in calls))

    def test_changed_bound_identity_stops_before_any_write(self):
        scope, records, calls, transport = self.setup_flow(wrong_identity=True)
        with patch("requests.sessions.Session.request", new=transport), private_cloud_operation():
            client = AliyunLiveClient("")
            self.addCleanup(client.session.close)
            client.drive_id = "test-drive"
            with self.assertRaises(ScopeBlocked):
                execute(client, scope, lambda *args, **kwargs: None)
        self.assertEqual({"directory": 0, "save": 0, "share": 0}, scope.writes)

    def test_changed_public_file_stops_before_directory_creation(self):
        scope, _, _, transport = self.setup_flow(wrong_source=True)
        with patch("requests.sessions.Session.request", new=transport), private_cloud_operation():
            client = AliyunLiveClient("")
            self.addCleanup(client.session.close)
            client.drive_id = "test-drive"
            with self.assertRaises(ScopeBlocked):
                execute(client, scope, lambda *args, **kwargs: None)
        self.assertEqual({"directory": 0, "save": 0, "share": 0}, scope.writes)

    def test_lost_copy_response_is_consumed_and_never_replayed(self):
        scope, _, calls, transport = self.setup_flow(lose_save=True)
        with patch("requests.sessions.Session.request", new=transport), private_cloud_operation():
            client = AliyunLiveClient("")
            self.addCleanup(client.session.close)
            client.drive_id = "test-drive"
            with self.assertRaises(requests.ConnectionError):
                execute(client, scope, lambda *args, **kwargs: None)
            with self.assertRaises(ScopeBlocked):
                execute(client, scope, lambda *args, **kwargs: None)
        self.assertEqual({"directory": 1, "save": 1, "share": 0}, scope.writes)
        self.assertEqual(1, sum(e[0].endswith("/batch") for e in calls))

    def test_wrong_recipient_file_does_not_count_as_a_pass(self):
        with self.assertRaises(ScopeBlocked):
            self.run_flow({"wrong_recipient": True})

    def test_server_generated_password_is_preserved_and_used_by_blank_recipient(self):
        scope, records, calls = self.run_flow({"share_password": "aB23"})
        self.assertEqual("https://www.alipan.com/s/NewShare123?pwd=aB23", records[-1]["share_url"])
        self.assertEqual("aB23", scope.recipient_passcode)
        self.assertEqual(["", "", ""], [entry[2] for entry in calls[-3:]])

    def existing_copy(self, **options):
        scope, records, calls, transport = self.setup_flow(**options)
        scope.reuse_copy = True
        scope.required_subject = "test-subject"
        scope.parent, scope.saved = "new-directory", ["new-file"]
        return scope, records, calls, transport

    def test_share_only_rechecks_known_copy_and_never_repeats_mkdir_or_save(self):
        scope, records, calls, transport = self.existing_copy(share_password="aB23")
        with patch("requests.sessions.Session.request", new=transport), private_cloud_operation():
            client = AliyunLiveClient("");self.addCleanup(client.session.close)
            client.drive_id = "test-drive"
            execute_existing_copy(client, scope, lambda stage, **details: records.append({"stage": stage, **details}))
        self.assertEqual(["existing_copy_verified", "share_created", "passed"], [r["stage"] for r in records])
        self.assertEqual({"directory": 0, "save": 0, "share": 1}, scope.writes)
        self.assertFalse(any(url.endswith(("/file/create", "/batch")) for url, *_ in calls))
        with self.assertRaises(ScopeBlocked):
            scope.authorize(client.session, "POST", BASE + "/adrive/v2/file/create", {"json": {
                "drive_id": "test-drive", "parent_file_id": "root", "name": scope.directory,
                "type": "folder", "check_name_mode": "refuse"}})

    def test_share_only_rejects_a_different_bound_account_before_listing_or_writes(self):
        scope, _, calls, transport = self.existing_copy()
        scope.expected_subject = "different-account"
        with patch("requests.sessions.Session.request", new=transport), private_cloud_operation():
            client = AliyunLiveClient("");self.addCleanup(client.session.close)
            with self.assertRaises(ScopeBlocked):
                execute_existing_copy(client, scope, lambda *a, **k: None)
        self.assertEqual([PROFILE], [c[0] for c in calls])
        self.assertEqual({"directory": 0, "save": 0, "share": 0}, scope.writes)

    def test_share_only_lost_response_is_consumed_without_replay(self):
        scope, _, calls, transport = self.existing_copy(lose_share=True)
        with patch("requests.sessions.Session.request", new=transport), private_cloud_operation():
            client = AliyunLiveClient("");self.addCleanup(client.session.close)
            client.drive_id = "test-drive"
            with self.assertRaises(requests.ConnectionError):
                execute_existing_copy(client, scope, lambda *a, **k: None)
            with self.assertRaises(ScopeBlocked):
                execute_existing_copy(client, scope, lambda *a, **k: None)
        self.assertEqual(1, sum(c[0].endswith("/share_link/create") for c in calls))
        self.assertEqual({"directory": 0, "save": 0, "share": 1}, scope.writes)

    def test_share_only_requires_isolated_receipts_and_reads_only_original_principal(self):
        with tempfile.TemporaryDirectory(prefix="pan-live-review-") as directory:
            root = Path(directory);(root / "output").mkdir()
            proof = root / "output" / "proof.json";database = root / "review.db"
            with closing(sqlite3.connect(database)) as conn, conn:
                conn.execute("CREATE TABLE cloud_accounts(provider_subject TEXT,cloud_name TEXT,is_valid INTEGER)")
                conn.execute("INSERT INTO cloud_accounts VALUES('test-subject','阿里云盘',1)")
            report = {"provider": "aliyun", "source": SOURCE, "production_modified": False,
                "file_deletions": False, "directory": "PanRelayLive_20261105_1234abcd", "steps": [
                    {"stage": "directory_created", "directory_id": "new-directory"},
                    {"stage": "copy_verified", "saved_file_id": "new-file", "file_size": 810}]}
            proof.write_text(json.dumps(report), encoding="utf-8")
            scope = AliyunLiveScope("unused")
            with patch("scripts.aliyun_live_acceptance.ROOT", root):
                prepare_existing_copy(scope, proof, database)
                self.assertEqual(("new-directory", ["new-file"], "test-subject"), (scope.parent, scope.saved, scope.required_subject))
                self.assertTrue(scope.reuse_copy)
                for change in ({"file_deletions": True}, {"steps": report["steps"] + [{"stage": "share_created"}]}, {"directory": "private"}):
                    proof.write_text(json.dumps({**report, **change}), encoding="utf-8")
                    with self.assertRaises(ScopeBlocked):
                        prepare_existing_copy(AliyunLiveScope("unused"), proof, database)

    def test_http_diagnostics_keep_only_status_and_safe_code(self):
        response = requests.Response();response.status_code = 403
        response._content = json.dumps({"code": "ForbiddenNoPermission", "message": "private-token-and-user"}).encode()
        error = requests.HTTPError("private-token-and-user", response=response)
        self.assertEqual({"http_status": 403, "provider_error_code": "ForbiddenNoPermission"}, safe_http_failure(error))
        response._content = json.dumps({"code": "private-token-and-user", "message": "private"}).encode()
        self.assertEqual({"http_status": 403, "provider_error_code": "unrecognized"}, safe_http_failure(error))
        response._content = b"private" * 50000
        self.assertEqual({"http_status": 403}, safe_http_failure(error))

    def test_scope_rejects_private_inventory_deletion_and_permanent_share(self):
        scope = AliyunLiveScope("PanRelayLive_test")
        client = AliyunLiveClient("")
        self.addCleanup(client.session.close)
        scope.drive, scope.parent, scope.saved = "test-drive", "new-directory", ["new-file"]
        for url, body in (
            (BASE + "/adrive/v3/file/list", {"drive_id": "test-drive", "parent_file_id": "root", "limit": 50}),
            (BASE + "/adrive/v2/recyclebin/trash", {"file_id": "private-file"}),
            (BASE + "/adrive/v2/share_link/create", {"drive_id": "test-drive", "expiration": "", "share_pwd": "", "file_id_list": ["new-file"]}),
            ("https://api.aliyundrive.com.evil.test/token/refresh", {"refresh_token": "private"}),
        ):
            with self.subTest(url=url), self.assertRaises(ScopeBlocked):
                scope.authorize(client.session, "POST", url, {"json": body})
