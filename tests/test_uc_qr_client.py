"""Check the UC-specific exchange with synthetic HTTP and real Cookie handling."""
import json
import unittest
from unittest.mock import patch

import requests

from src.clients.uc_qr_client import CAS, MEMBER, PROFILE, UcQRClient, qr_url
from src.db.distribution import DistributionError


class UcQRTests(unittest.TestCase):
    def setUp(self):
        self.client = UcQRClient()
        self.addCleanup(self.client.close)
        self.calls = []

    def exchange(self, *, user_id="user-123", cookie_uid=None, exchange_uid=None,
                 exchange_success=True, quota_status=200):
        def respond(url, *, params, **kwargs):
            self.calls.append((url, params, kwargs))
            if url == CAS + "getServiceTicketByQrcodeToken":
                data = {"status": 2000000, "data": {"members": {"service_ticket": "private-ticket"}}}
            elif url == PROFILE and params:
                self.assertEqual(0, len(self.client.session.cookies))
                data = {"success": exchange_success, "data": {"nickname": "Test user"}}
                if exchange_uid is not None:
                    data["data"]["uid"] = exchange_uid
            elif url == PROFILE:
                data = {"success": True, "data": {"nickname": "Test user"}}
                if user_id is not None:
                    data["data"]["uid"] = user_id
            elif url == MEMBER:
                data = {"status": quota_status, "code": 0, "data": {"total_capacity": 123, "use_capacity": 0}}
            else:
                raise AssertionError("Unexpected UC endpoint")
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(data).encode()
            response._content_consumed = True
            if url == PROFILE and params:
                response.cookies.set("auth", "private-cloud-session", domain=".uc.cn")
                if cookie_uid is not None:
                    response.cookies.set("__uid", cookie_uid, domain=".uc.cn")
                self.client.session.cookies.update(response.cookies)
            return response

        self.client.token = "anonymous-challenge"
        self.client.session.cookies.set("cas", "private-cas-cookie", domain="api.open.uc.cn")
        self.client.session.cookies.set("old", "stale-domain-cookie", domain=".uc.cn")
        with patch.object(self.client.session, "get", side_effect=respond):
            return self.client.poll()

    def test_uses_web_ticket_flow_and_exports_only_cloud_cookies(self):
        result = self.exchange()
        self.assertEqual("ready", result["status"])
        self.assertEqual("user-123", result["state"]["subject"])
        self.assertEqual("auth=private-cloud-session", result["state"]["credential"])
        self.assertEqual([CAS + "getServiceTicketByQrcodeToken", PROFILE, PROFILE, MEMBER],
                         [entry[0] for entry in self.calls])
        self.assertEqual("381", self.calls[0][1]["client_id"])
        self.assertTrue(all(entry[2]["allow_redirects"] is False for entry in self.calls))
        self.assertFalse(self.client.session.trust_env)
        self.assertIn("client_id=381", qr_url("anonymous-challenge"))

    def test_drive_uid_is_used_when_login_cookie_has_another_identifier(self):
        result = self.exchange(cookie_uid="login-456", exchange_uid="user-123")
        self.assertEqual("user-123", result["state"]["subject"])

    def test_missing_profile_uid_cannot_use_login_cookie_as_identity(self):
        with self.assertRaises(DistributionError) as error:
            self.exchange(user_id=None, cookie_uid="login-456", exchange_uid="user-123")
        self.assertEqual("QR_IDENTITY_UNAVAILABLE", error.exception.code)

    def test_disagreement_between_drive_profiles_is_terminal(self):
        with self.assertRaises(DistributionError) as error:
            self.exchange(exchange_uid="other-drive-user")
        self.assertEqual("QR_IDENTITY_UNAVAILABLE", error.exception.code)

    def test_unsuccessful_ticket_exchange_cannot_bind(self):
        with self.assertRaises(DistributionError) as error:
            self.exchange(exchange_success=False)
        self.assertEqual("QR_IDENTITY_UNAVAILABLE", error.exception.code)

    def test_capacity_error_cannot_mark_a_credential_ready(self):
        with self.assertRaises(DistributionError) as error:
            self.exchange(quota_status=503)
        self.assertEqual("QR_IDENTITY_UNAVAILABLE", error.exception.code)

    def test_no_request_to_foreign_or_non_login_endpoints(self):
        with patch.object(self.client.session, "get") as get:
            for url in ("https://pan.quark.cn/account/info", "https://drive.uc.cn/account/info?st=bad",
                        "https://pc-api.uc.cn/1/clouddrive/file/delete"):
                with self.subTest(url=url), self.assertRaises(DistributionError):
                    self.client._request(url)
            get.assert_not_called()
