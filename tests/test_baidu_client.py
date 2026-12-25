import unittest
from unittest.mock import MagicMock, patch

import requests

from src.clients.baidu_client import BaiduPanClient, BaiduTransferUnconfirmed
from src.pan_operator import _handle_netdisk_operation, create_share


class TestBaiduPanClient(unittest.TestCase):
    @patch.object(BaiduPanClient, "_get_bdstoken", return_value="mock_bdstoken")
    def test_init_cookies(self, mock_bdstoken):
        credential = "BAIDUID=test_baiduid; BDUSS=test_bduss"
        client = BaiduPanClient(credential)

        # Cookie should not be in headers as a fixed string
        self.assertNotIn("Cookie", client.session.headers)
        # Cookies should be loaded into session.cookies
        cookies = client.session.cookies.get_dict()
        self.assertEqual(cookies.get("BAIDUID"), "test_baiduid")
        self.assertEqual(cookies.get("BDUSS"), "test_bduss")

    @patch.object(BaiduPanClient, "_get_bdstoken", return_value="mock_bdstoken")
    def test_parse_share_url(self, mock_bdstoken):
        client = BaiduPanClient("BDUSS=123")

        # Standard url with pwd parameter
        url1 = "https://pan.baidu.com/s/12QWCylk4Cwl2KDuDyosxpw?pwd=lcfl"
        surl1, pwd1 = client._parse_share_url(url1)
        self.assertEqual(surl1, "2QWCylk4Cwl2KDuDyosxpw")
        self.assertEqual(pwd1, "lcfl")

        # Standard url with chinese extraction code
        url2 = "https://pan.baidu.com/s/12QWCylk4Cwl2KDuDyosxpw 提取码: lcfl"
        surl2, pwd2 = client._parse_share_url(url2)
        self.assertEqual(surl2, "2QWCylk4Cwl2KDuDyosxpw")
        self.assertEqual(pwd2, "lcfl")

        # Share init url
        url3 = "https://pan.baidu.com/share/init?surl=2QWCylk4Cwl2KDuDyosxpw&pwd=abcd"
        surl3, pwd3 = client._parse_share_url(url3)
        self.assertEqual(surl3, "2QWCylk4Cwl2KDuDyosxpw")
        self.assertEqual(pwd3, "abcd")

    @patch.object(BaiduPanClient, "_get_bdstoken", return_value="mock_bdstoken")
    def test_verify_pwd_and_transfer(self, mock_bdstoken):
        client = BaiduPanClient("BDUSS=123")

        # Mock requests
        def mock_request(method, url, params=None, data=None, headers=None):
            if "share/verify" in url:
                return {"errno": 0, "randsk": "test_randsk_value"}
            if "share/transfer" in url:
                return {"errno": 0, "extra": {"list": [{"to_fs_id": 999888, "to": "/FaceFusion"}]}}
            if "api/list" in url:
                return {
                    "errno": 0,
                    "list": [{"server_filename": "FaceFusion", "fs_id": 999888}],
                }
            if "share/set" in url:
                return {"errno": 0, "shorturl": "https://pan.baidu.com/s/1newshare"}
            return {}

        client._request = MagicMock(side_effect=mock_request)

        # Mock _get_share_page_info
        client._get_share_page_info = MagicMock(
            return_value=("123456", "654321", ["111222"], ["FaceFusion"])
        )

        full_path, file_name, new_share_link = client.store(
            "https://pan.baidu.com/s/12QWCylk4Cwl2KDuDyosxpw?pwd=lcfl"
        )

        self.assertEqual(file_name, "FaceFusion")
        self.assertEqual(full_path, "/FaceFusion")
        self.assertTrue(new_share_link.startswith("https://pan.baidu.com/s/1newshare?pwd="))
        self.assertEqual(client.randsk, "test_randsk_value")

    @patch.object(BaiduPanClient, "_get_bdstoken", return_value="mock_bdstoken")
    def test_unconfirmed_transfer_cannot_share_or_clean_a_preexisting_same_name(self, _):
        client = BaiduPanClient("BDUSS=synthetic")
        self.addCleanup(client.session.close)
        client._get_share_page_info = MagicMock(return_value=("share", "owner", [123], ["file.txt"]))
        client._get_file_id_by_path = MagicMock(return_value=456)
        client._clean_ad_files = MagicMock(return_value=True)
        client.add_ad = MagicMock()
        client._create_share = MagicMock(return_value="https://pan.baidu.com/s/1unrelated")
        for reply in (
            {"errno": 0, "task_id": 789, "extra": {}},
            {"errno": 0, "extra": {}},
            {"errno": False, "extra": {"list": [{"to_fs_id": 456, "to": "/file.txt"}]}},
            {"errno": 0, "extra": {"list": [{"to_fs_id": 123, "to": "/file.txt"}]}},
            {"errno": 0, "extra": {"list": [{"to_fs_id": 456, "to": "/another-folder/file.txt"}]}},
            {"errno": 0, "extra": {"list": [{"to_fs_id": 456, "to": "/file.txt", "errno": 12}]}},
        ):
            with self.subTest(reply=reply), patch.object(client, "_request", return_value=reply) as request:
                client.begin_transfer_trace()
                receipt = MagicMock()
                with client._transfer_file_receipts(receipt), self.assertRaises(BaiduTransferUnconfirmed):
                    client.store("https://pan.baidu.com/s/1source")
                request.assert_called_once()
                self.assertEqual([("intent", None)], [call.args for call in receipt.call_args_list])
        for unsafe_step in (client._get_file_id_by_path, client._clean_ad_files, client.add_ad, client._create_share):
            unsafe_step.assert_not_called()

    @patch.object(BaiduPanClient, "_get_bdstoken", return_value="mock_bdstoken")
    def test_unknown_ad_transfer_never_falls_back_to_a_second_write(self, _):
        client = BaiduPanClient("BDUSS=synthetic")
        self.addCleanup(client.session.close)
        client._get_share_page_info = MagicMock(return_value=("share", "owner", [123], ["file.txt"]))
        client.copy_file = MagicMock(return_value=True)
        with patch.object(client, "_request", side_effect=requests.ConnectionError("synthetic lost response")) as request:
            self.assertFalse(client.add_ad("/test", "https://pan.baidu.com/s/1source"))
        request.assert_called_once()
        client.copy_file.assert_not_called()

    @patch.object(BaiduPanClient, "_get_bdstoken", return_value="mock_bdstoken")
    def test_transfer_redirect_is_not_followed_or_treated_as_a_receipt(self, _):
        client = BaiduPanClient("BDUSS=synthetic")
        self.addCleanup(client.session.close)
        response = requests.Response()
        response.status_code = 307
        response.headers["Location"] = "https://pan.baidu.com/share/transfer"
        response._content = b'{"errno":0,"extra":{"list":[{"to_fs_id":456,"to":"/file.txt"}]}}'
        response._content_consumed = True
        with patch.object(client.session, "request", return_value=response) as request:
            with self.assertRaises(BaiduTransferUnconfirmed):
                client._transfer_file("share", "owner", [123], "/")
        request.assert_called_once()
        self.assertIs(request.call_args.kwargs["allow_redirects"], False)

    @patch.object(BaiduPanClient, "_get_bdstoken", return_value="mock_bdstoken")
    def test_legacy_account_pool_never_switches_after_lost_baidu_write_response(self, _):
        client = BaiduPanClient("BDUSS=synthetic")
        self.addCleanup(client.session.close)
        client._get_share_page_info = MagicMock(return_value=("share", "owner", [123], ["file.txt"]))
        backup = MagicMock()
        primary_row, backup_row = {"id": 1}, {"id": 2}
        pool = MagicMock()
        pool.get_candidate_accounts.return_value = [primary_row, backup_row]
        pool.select_account_for_transfer.return_value = (primary_row, client)
        pool.create_client_for_account.return_value = backup
        with patch("src.services.account_pool_manager.AccountPoolManager.get_instance", return_value=pool), \
             patch("src.services.system_config_service.get_transfer_target_dir", return_value=""), \
             patch("src.pan_operator.check_link", return_value={"state": "ok"}), \
             patch("src.pan_operator.get_resource_by_share_link", return_value=None), \
             patch.object(client, "_request", side_effect=requests.ConnectionError("synthetic lost response")) as request:
            self.assertIsNone(create_share({"share_url": "https://pan.baidu.com/s/1baidu-isolated",
                "save_to_netdisk": {"baidu": True}}))
        request.assert_called_once()
        backup.store.assert_not_called()
        pool.report_failure.assert_not_called()

    @patch.object(BaiduPanClient, "del_file", return_value=True)
    def test_handle_netdisk_operation_delete(self, mock_del_file):
        status = _handle_netdisk_operation(
            client_class=BaiduPanClient,
            client_credential="BDUSS=123",
            share_url="https://pan.baidu.com/s/1abc",
            operation="delete",
            file_id="/test_file.txt",
        )
        self.assertTrue(status)
        mock_del_file.assert_called_once_with(["/test_file.txt"])


if __name__ == "__main__":
    unittest.main()
