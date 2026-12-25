"""Aliyun QR transport and identity checks with synthetic provider responses."""
import base64
import json
import logging
import unittest
from unittest.mock import patch

import requests

from src.clients.aliyun_qr_client import AliyunQRClient, GENERATE, QUERY, TOKEN, PROFILE, QUOTA, qr_url
from src.db.distribution import DistributionError


QR = "https://passport.aliyundrive.com/qrcodeCheck.htm?lgToken=test-challenge&_from=pc"


class AliyunQRTests(unittest.TestCase):
    def setUp(self):
        self.client = AliyunQRClient()
        self.addCleanup(self.client.close)
        self.calls = []

    def flow(self, *, status="CONFIRMED", subject="drive-user-123", quota_used=0, ticket_encoding="utf-8"):
        def respond(method, url, **options):
            self.calls.append((method, url, options))
            if url == GENERATE:
                result = {"content": {"success": True, "data": {"codeContent": QR, "ck": "test-ck", "t": 123}}}
            elif url == QUERY:
                login = {"pds_login_result": {"refreshToken": "private-login-refresh", "nickName": "扫码用户"}}
                result = {"content": {"success": True, "data": {"qrCodeStatus": status,
                    "bizExt": base64.b64encode(json.dumps(login, ensure_ascii=False).encode(ticket_encoding)).decode()}}}
            elif url == TOKEN:
                self.assertEqual(0, len(self.client.session.cookies))
                self.assertEqual({"refresh_token": "private-login-refresh", "grant_type": "refresh_token"}, options["json"])
                result = {"access_token": "private-access", "refresh_token": "private-rotated-refresh", "user_id": "drive-user-123"}
            elif url == PROFILE:
                self.assertEqual("Bearer private-access", self.client.session.headers["Authorization"])
                result = {"user_id": subject, "display_name": "Test Aliyun user"}
            elif url == QUOTA:
                result = {"drive_total_size": 1000, "drive_used_size": quota_used}
            else:
                raise AssertionError("Unexpected Aliyun endpoint")
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(result).encode()
            response._content_consumed = True
            return response
        with patch.object(self.client.session, "request", side_effect=respond):
            self.client.create()
            self.client.session.cookies.set("old", "anonymous-cookie", domain=".aliyundrive.com")
            return self.client.poll()

    def test_ticket_exchange_uses_drive_identity_and_latest_refresh_token(self):
        result = self.flow()
        self.assertEqual("ready", result["status"])
        self.assertEqual("private-rotated-refresh", result["state"]["credential"])
        self.assertEqual("drive-user-123", result["state"]["subject"])
        self.assertEqual(0, result["state"]["used_space_bytes"])
        self.assertEqual([GENERATE, QUERY, TOKEN, PROFILE, QUOTA], [c[1] for c in self.calls])
        self.assertTrue(all(c[2]["allow_redirects"] is False and c[2]["verify"] is True for c in self.calls))
        self.assertFalse(self.client.session.trust_env)

    def test_unconfirmed_scan_retains_only_anonymous_state(self):
        result = self.flow(status="SCANED")
        self.assertEqual("waiting", result["status"])
        self.assertEqual([GENERATE, QUERY], [c[1] for c in self.calls])
        self.assertNotIn("private-login-refresh", json.dumps(result))
        resumed = AliyunQRClient(result["state"])
        self.addCleanup(resumed.close)
        self.assertEqual(result["state"], resumed.state())

    def test_confirmed_ticket_supports_gb18030_chinese_without_changing_credentials(self):
        result = self.flow(ticket_encoding="gb18030")
        self.assertEqual("ready", result["status"])
        self.assertEqual("private-rotated-refresh", result["state"]["credential"])
        self.assertEqual([GENERATE, QUERY, TOKEN, PROFILE, QUOTA], [c[1] for c in self.calls])

    def test_changed_drive_identity_prevents_ready(self):
        with self.assertRaises(DistributionError) as error:
            self.flow(subject="another-drive-user")
        self.assertEqual("QR_IDENTITY_UNAVAILABLE", error.exception.code)
        self.assertNotIn(QUOTA, [c[1] for c in self.calls])

    def test_missing_or_invalid_capacity_is_not_a_zero_default(self):
        for value in (None, False, "0", -1):
            with self.subTest(value=value), self.assertRaises(DistributionError):
                self.flow(quota_used=value)

    def test_expired_qr_does_not_exchange_any_credentials(self):
        with self.assertRaises(DistributionError) as error:
            self.flow(status="EXPIRED")
        self.assertEqual("QR_PROVIDER_REJECTED", error.exception.code)
        self.assertEqual([GENERATE, QUERY], [c[1] for c in self.calls])

    def test_untrusted_urls_cannot_be_used_for_qr_or_account_requests(self):
        with patch.object(self.client.session, "request") as request:
            for url in ("https://evil.test/qrcodeCheck.htm?lgToken=test",
                        QR.replace("passport.aliyundrive.com", "passport.aliyundrive.com.evil.test"),
                        "http://passport.aliyundrive.com/qrcodeCheck.htm?lgToken=test"):
                with self.subTest(url=url), self.assertRaises(DistributionError):
                    qr_url(url)
            with self.assertRaises(DistributionError):
                self.client._request("https://api.aliyundrive.com/v2/file/list", body={})
            with self.assertRaises(DistributionError):
                self.client._request("https://api.aliyundrive.com/v2/account/token", body={})
            request.assert_not_called()

    def test_network_failure_logs_only_fixed_stage_and_exception_type(self):
        disabled = logging.root.manager.disable
        try:
            # The full offline runner intentionally mutes logs. Capture this
            # privacy boundary explicitly, then restore that global setting.
            logging.disable(logging.NOTSET)
            with patch.object(self.client.session, "request", side_effect=requests.ConnectionError("private-token-must-not-log")):
                with self.assertLogs("src.clients.aliyun_qr_client", level="WARNING") as captured:
                    with self.assertRaises(DistributionError) as error:
                        self.client._request(TOKEN, body={"refresh_token": "private-refresh"})
        finally:
            logging.disable(disabled)
        self.assertEqual("QR_PROVIDER_UNAVAILABLE", error.exception.code)
        self.assertIn("stage=token", " ".join(captured.output))
        self.assertNotIn("private", " ".join(captured.output))
