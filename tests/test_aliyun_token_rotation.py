"""Native PDS exchange, real leases, encrypted CAS and physical identity fences."""
import json
import unittest
from unittest.mock import patch

import requests
import test_distribution_accounts as fixtures
from src.clients.aliyun_client import AliyunPanClient, TOKEN_ENDPOINT, _ALIYUN_ACCESS_TOKEN_CACHE
from src.db.distribution import transaction, read_connection
from src.services import agent_account_service as accounts
from src.services.account_pool_manager import _aliyun_refresh_token

SUBJECT = "test-ali-subject"
PROFILE = "https://user.aliyundrive.com/v2/user/get"


class AliyunTokenRotationTests(unittest.TestCase):
    def setUp(self):
        _ALIYUN_ACCESS_TOKEN_CACHE.clear()
        self.addCleanup(_ALIYUN_ACCESS_TOKEN_CACHE.clear)
        self.f = fixtures.DistributionAccountTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.calls = []

    def account(self, credential="old-token", extra=None):
        value = self.f.create(cloud_name="阿里云盘", credential=credential, extra_data=extra)
        with transaction(self.f.path) as conn:
            conn.execute("UPDATE cloud_accounts SET is_valid=1,provider_subject=? WHERE id=?", (SUBJECT, value["id"]))
        return value

    def transport(self, *, token_changes=None, before_response=None, resource_drive=None):
        def respond(session, method, url, **options):
            self.calls.append((url, options))
            self.assertFalse(session.trust_env)
            self.assertIs(options["allow_redirects"], False)
            self.assertIs(options["verify"], True)
            if url == TOKEN_ENDPOINT:
                self.assertEqual({"refresh_token": "old-token", "grant_type": "refresh_token"}, options["json"])
                self.assertIsNone(options["headers"]["Authorization"])
                if before_response:
                    before_response()
                result = {"access_token": "private-access", "refresh_token": "new-token", "user_id": SUBJECT,
                    "default_drive_id": "test-drive", "expires_in": 3600, **(token_changes or {})}
            elif url == PROFILE:
                self.assertEqual("Bearer private-access", options["headers"]["Authorization"])
                result = {"user_id": SUBJECT, "display_name": "Test account"}
                if resource_drive is not None:
                    result["resource_drive_id"] = resource_drive
            elif url == "https://api.aliyundrive.com/adrive/v2/file/create":
                self.assertEqual(resource_drive or "test-drive", options["json"]["drive_id"])
                result = {"file_id": "new-directory"}
            else:
                raise AssertionError("Unanticipated synthetic Aliyun operation")
            response = requests.Response();response.status_code = 200
            response._content = json.dumps(result).encode();response._content_consumed = True
            return response
        return respond

    def test_constructor_performs_no_exchange_before_lease_callback_is_attached(self):
        with patch("requests.sessions.Session.request") as request:
            client = AliyunPanClient("old-token")
            self.addCleanup(client.session.close)
            request.assert_not_called()
        self.assertEqual("", client.access_token)

    def test_rotated_token_is_encrypted_before_private_request_without_advancing_generation(self):
        account = self.account()
        with patch("requests.sessions.Session.request", new=self.transport()):
            with accounts.transfer_account_client(self.f.tenant, account["id"], self.f.path, self.f.vault) as handle:
                self.assertEqual([], self.calls)
                handle.client._request("POST", PROFILE, {})
                self.assertEqual(1, handle.generation)
                self.assertEqual("new-token", handle.client.refresh_token)
        row = self.f.raw(account["id"])
        self.assertEqual(1, row["credential_generation"])
        self.assertTrue(row["credential"].startswith("ag1:"))
        self.assertEqual("new-token", self.f.vault.decrypt(row)["credential"])
        self.assertEqual([TOKEN_ENDPOINT, PROFILE], [c[0] for c in self.calls])
        self.assertNotIn("old-token", _ALIYUN_ACCESS_TOKEN_CACHE)
        self.assertIn("new-token", _ALIYUN_ACCESS_TOKEN_CACHE)
        with read_connection(self.f.path) as conn:
            self.assertEqual(1, conn.execute("SELECT count(*) FROM distribution_audit WHERE action='account.token_rotated'").fetchone()[0])

    def test_changed_pds_identity_never_rotates_or_calls_private_api(self):
        account = self.account();before = self.f.raw(account["id"])["credential"]
        with patch("requests.sessions.Session.request", new=self.transport(token_changes={"user_id": "other-subject"})):
            with accounts.transfer_account_client(self.f.tenant, account["id"], self.f.path, self.f.vault) as handle:
                with self.assertRaises(ValueError):
                    handle.client._request("POST", PROFILE, {})
        self.assertEqual(before, self.f.raw(account["id"])["credential"])
        self.assertEqual([TOKEN_ENDPOINT], [c[0] for c in self.calls])
        self.assertEqual({}, _ALIYUN_ACCESS_TOKEN_CACHE)

    def test_resource_drive_is_resolved_before_directory_payload_is_built(self):
        account = self.account()
        with patch("requests.sessions.Session.request", new=self.transport(resource_drive="resource-drive")):
            with accounts.transfer_account_client(self.f.tenant, account["id"], self.f.path, self.f.vault) as handle:
                self.assertEqual("new-directory", handle.client.get_or_create_dir("new-test"))
        self.assertEqual([TOKEN_ENDPOINT, PROFILE, "https://api.aliyundrive.com/adrive/v2/file/create"], [c[0] for c in self.calls])

    def test_missing_legacy_drive_in_token_is_resolved_from_verified_profile(self):
        account = self.account()
        with patch("requests.sessions.Session.request", new=self.transport(token_changes={"default_drive_id": None}, resource_drive="resource-drive")):
            with accounts.transfer_account_client(self.f.tenant, account["id"], self.f.path, self.f.vault) as handle:
                self.assertEqual("new-directory", handle.client.get_or_create_dir("new-test"))
                self.assertEqual("resource-drive", handle.client.drive_id)

    def test_lost_lease_stops_after_exchange_and_does_not_replay_or_cache(self):
        account = self.account();before = self.f.raw(account["id"])["credential"]
        def revoke():
            with transaction(self.f.path) as conn:
                conn.execute("DELETE FROM agent_account_leases WHERE account_id=?", (account["id"],))
        with patch("requests.sessions.Session.request", new=self.transport(before_response=revoke)):
            with accounts.transfer_account_client(self.f.tenant, account["id"], self.f.path, self.f.vault) as handle:
                for _ in range(2):
                    with self.assertRaises(ValueError):
                        handle.client._request("POST", PROFILE, {})
        self.assertEqual([TOKEN_ENDPOINT], [c[0] for c in self.calls])
        self.assertEqual(before, self.f.raw(account["id"])["credential"])
        self.assertEqual({}, _ALIYUN_ACCESS_TOKEN_CACHE)

    def test_manual_generation_change_fences_late_refresh(self):
        account = self.account();before = self.f.raw(account["id"])["credential"]
        def change():
            with transaction(self.f.path) as conn:
                conn.execute("UPDATE cloud_accounts SET credential_generation=2 WHERE id=?", (account["id"],))
        with patch("requests.sessions.Session.request", new=self.transport(before_response=change)):
            with accounts.transfer_account_client(self.f.tenant, account["id"], self.f.path, self.f.vault) as handle:
                with self.assertRaises(ValueError):
                    handle.client._request("POST", PROFILE, {})
        self.assertEqual(before, self.f.raw(account["id"])["credential"])
        self.assertEqual([TOKEN_ENDPOINT], [c[0] for c in self.calls])

    def test_json_credential_format_is_preserved_during_rotation(self):
        account = self.account(json.dumps({"refresh_token": "old-token", "label": "keep"}))
        with patch("requests.sessions.Session.request", new=self.transport()):
            with accounts.transfer_account_client(self.f.tenant, account["id"], self.f.path, self.f.vault) as handle:
                handle.client._request("POST", PROFILE, {})
        payload = self.f.vault.decrypt(self.f.raw(account["id"]))
        self.assertEqual({"refresh_token": "new-token", "label": "keep"}, json.loads(payload["credential"]))

    def test_main_transfer_rotation_preserves_bound_generation(self):
        with transaction(self.f.path) as conn:
            account_id = conn.execute("""INSERT INTO cloud_accounts(tenant_id,cloud_name,account_name,credential,is_valid,provider_subject)
                VALUES('MAIN','阿里云盘','test-main','old-token',1,?)""", (SUBJECT,)).lastrowid
        with patch("requests.sessions.Session.request", new=self.transport()):
            with accounts.transfer_account_client("MAIN", account_id, self.f.path) as handle:
                handle.client._request("POST", PROFILE, {})
        row = self.f.raw(account_id)
        self.assertEqual(("new-token", 1, SUBJECT), (row["credential"], row["credential_generation"], row["provider_subject"]))

    def test_old_token_compare_and_swap_does_not_overwrite_a_newer_credential(self):
        account = self.account()
        updated, version = self.f.vault.encrypt(self.f.tenant, account["id"], 1,
            {"credential": "already-updated", "extra_data": None})
        def change():
            with transaction(self.f.path) as conn:
                conn.execute("UPDATE cloud_accounts SET credential=?,credential_key_version=? WHERE id=?", (updated, version, account["id"]))
        with patch("requests.sessions.Session.request", new=self.transport(before_response=change)):
            with accounts.transfer_account_client(self.f.tenant, account["id"], self.f.path, self.f.vault) as handle:
                with self.assertRaises(ValueError):
                    handle.client._request("POST", PROFILE, {})
        self.assertEqual(updated, self.f.raw(account["id"])["credential"])
        self.assertEqual([TOKEN_ENDPOINT], [c[0] for c in self.calls])

    def test_extra_credential_format_and_metadata_are_preserved(self):
        account = self.account("placeholder", {"refresh_token": "old-token", "client_id": "keep"})
        with patch("requests.sessions.Session.request", new=self.transport()):
            with accounts.transfer_account_client(self.f.tenant, account["id"], self.f.path, self.f.vault) as handle:
                handle.client._request("POST", PROFILE, {})
        payload = self.f.vault.decrypt(self.f.raw(account["id"]))
        self.assertEqual("placeholder", payload["credential"])
        self.assertEqual({"refresh_token": "new-token", "client_id": "keep"}, payload["extra_data"])
        self.assertEqual("new-token", _aliyun_refresh_token(payload["credential"], payload["extra_data"]))

    def test_invalid_exchange_fields_cannot_be_cached_or_used(self):
        for changes in ({"expires_in": True}, {"expires_in": "3600"}, {"user_id": None},
                        {"refresh_token": "private\ninvalid"}, {"access_token": ""}, {"default_drive_id": "root"}):
            with self.subTest(changes=changes):
                self.calls.clear();_ALIYUN_ACCESS_TOKEN_CACHE.clear()
                client = AliyunPanClient("old-token");self.addCleanup(client.session.close)
                with patch("requests.sessions.Session.request", new=self.transport(token_changes=changes)):
                    with self.assertRaises(ValueError) as error:
                        client._request("POST", PROFILE, {})
                self.assertNotIn("private", str(error.exception))
                self.assertEqual([TOKEN_ENDPOINT], [c[0] for c in self.calls])
                self.assertEqual({}, _ALIYUN_ACCESS_TOKEN_CACHE)

    def test_cached_principal_cannot_be_used_for_a_different_bound_identity(self):
        client = AliyunPanClient("old-token");self.addCleanup(client.session.close)
        with patch("requests.sessions.Session.request", new=self.transport()):
            client._refresh_access_token()
        other = AliyunPanClient("new-token");self.addCleanup(other.session.close)
        other.expected_provider_subject = "another-subject"
        with patch("requests.sessions.Session.request", side_effect=AssertionError("No request after cache identity mismatch")):
            with self.assertRaises(ValueError):
                other._request("POST", PROFILE, {})
