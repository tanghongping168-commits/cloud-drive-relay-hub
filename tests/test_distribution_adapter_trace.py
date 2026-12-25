"""Exercise the existing adapters without sessions, credentials or network I/O."""
import json
import unittest
from unittest.mock import Mock

from src.clients.aliyun_client import AliyunPanClient
from src.clients.baidu_client import BaiduPanClient
from src.clients.caiyun_client import CaiyunPanClient
from src.clients.guangya_client import GuangyaPanClient
from src.clients.quark_client import QuarkPanClient
from src.clients.uc_client import UcPanClient
from src.clients.wukong_client import WukongPanClient
from src.clients.xunlei_client import XunleiPanClient


class DistributionAdapterTraceTests(unittest.TestCase):
    def adapters(self, *, preflight_failure=False):
        empty = (None, None, None)
        quark = object.__new__(QuarkPanClient)
        quark._extract_pwd_id = Mock(return_value="source")
        quark.get_stoken = Mock(return_value="" if preflight_failure else "token")
        quark.detail = Mock(return_value={"title": "file", "list": [{"fid": "f", "share_fid_token": "t"}]})
        quark.save_task_id = Mock(return_value=None)
        yield quark, quark.save_task_id, empty

        uc = object.__new__(UcPanClient)
        uc._extract_pwd_id = Mock(return_value="source")
        uc._request = Mock(side_effect=[None] if preflight_failure else [
            {"status": 200, "data": {"token_info": {"stoken": "t"}}},
            {"status": 200, "data": {"list": [{"fid": "f", "share_fid_token": "t"}]}}, None])
        yield uc, uc._request, empty

        ali = self.aliyun()
        if preflight_failure:
            ali._post_anonymous.return_value = None
        else:
            ali._request.side_effect = [{"share_token": "t"}, None]
        yield ali, ali._request, empty

        baidu = object.__new__(BaiduPanClient)
        baidu._parse_share_url = Mock(return_value=("source", ""))
        baidu._get_share_page_info = Mock(return_value=None if preflight_failure else ("sid", "uk", [1], ["file.mkv"]))
        baidu._transfer_file = Mock(return_value=None)
        yield baidu, baidu._transfer_file, empty

        xunlei = object.__new__(XunleiPanClient)
        xunlei._parse_share_url = Mock(return_value=("source", ""))
        xunlei._get_access_token = Mock(return_value="token")
        xunlei._request_pan = Mock(side_effect=[None] if preflight_failure else [
            {"files": [{"id": "f", "name": "file.mkv"}], "pass_code_token": "t"}, None])
        yield xunlei, xunlei._request_pan, empty

        for cls in (GuangyaPanClient, WukongPanClient):
            client = object.__new__(cls)
            client._parse_share_url = Mock(return_value=("source", ""))
            client._request_api = Mock(side_effect=[None] if preflight_failure else [
                {"files": [{"id": "f", "name": "file.mkv"}], "pass_code_token": "t"}, None])
            yield client, client._request_api, empty

        caiyun = object.__new__(CaiyunPanClient)
        caiyun._share_entries = Mock(return_value=None if preflight_failure else ({}, [{"caName": "file.mkv"}]))
        caiyun._list_personal = Mock(return_value=[])
        caiyun._transfer = Mock(return_value=False)
        yield caiyun, caiyun._transfer, empty

    def test_all_eight_readonly_failures_prove_no_mutation(self):
        for client, _, empty in self.adapters(preflight_failure=True):
            with self.subTest(client=type(client).__name__):
                client.begin_transfer_trace()
                self.assertEqual(empty, client.store("https://www.alipan.com/s/source", "/"))
                self.assertIs(False, client.distribution_mutation_started)

    def test_all_eight_mark_before_first_write_even_when_transport_fails(self):
        for client, transport, _ in self.adapters():
            with self.subTest(client=type(client).__name__):
                original = transport.side_effect
                replies = iter(original) if isinstance(original, list) else original
                if original is not None and not callable(original):
                    # Mock converts a list side_effect to an iterator.
                    replies = iter(original)
                    def request(*args, _replies=replies, _client=client, **kwargs):
                        value = next(_replies)
                        if value is None:
                            self.assertIs(True, _client.distribution_mutation_started)
                            raise RuntimeError("isolated write timeout")
                        return value
                    transport.side_effect = request
                else:
                    def write(*args, _client=client, **kwargs):
                        self.assertIs(True, _client.distribution_mutation_started)
                        raise RuntimeError("isolated write timeout")
                    transport.side_effect = write
                client.begin_transfer_trace()
                try:
                    client.store("https://www.alipan.com/s/source", "/")
                except RuntimeError:
                    pass
                self.assertIs(True, client.distribution_mutation_started)
                transport.assert_called()

    def aliyun(self):
        client = object.__new__(AliyunPanClient)
        client.drive_id = "drive"
        client._extract_share_id = Mock(return_value="source")
        client._post_anonymous = Mock(return_value={"file_infos": [{"file_id": "a", "name": "file.mkv"}]})
        client._request = Mock()
        client._clean_ad_files_and_folders = Mock(return_value=["saved-a"])
        client.add_ad = Mock()
        return client

    def test_aliyun_complete_transfer_uses_cleaned_ids_for_share(self):
        client = self.aliyun()
        client._request.side_effect = [{"share_token": "t"},
            {"responses": [{"status": 201, "body": {"file_id": "saved-a"}}]},
            {"share_url": "https://www.alipan.com/s/owned"}]
        result = client.store("https://www.alipan.com/s/source")
        self.assertEqual(["saved-a"], json.loads(result[0]))
        self.assertEqual("https://www.alipan.com/s/owned", result[2])
        self.assertEqual(["saved-a"], client._request.call_args.args[2]["file_id_list"])
        client._clean_ad_files_and_folders.assert_called_once_with(["saved-a"])

    def test_aliyun_partial_batch_does_not_publish_incomplete_resource(self):
        for responses in ([], [{"status": 500, "body": {"file_id": "saved-a"}}], [{"body": {}}]):
            with self.subTest(responses=responses):
                client = self.aliyun()
                client._request.side_effect = [{"share_token": "t"}, {"responses": responses}]
                self.assertEqual((None, None, None), client.store("https://www.alipan.com/s/source"))
                client.add_ad.assert_not_called()
                client._clean_ad_files_and_folders.assert_not_called()

    def test_aliyun_missing_response_for_one_of_multiple_files_is_failure(self):
        client = self.aliyun()
        client._post_anonymous.return_value["file_infos"].append({"file_id": "b", "name": "two.mkv"})
        client._request.side_effect = [{"share_token": "t"}, {"responses": [{"body": {"file_id": "saved-a"}}]}]
        self.assertEqual((None, None, None), client.store("https://www.alipan.com/s/source"))

    def test_aliyun_partial_response_is_saved_before_incomplete_batch_returns(self):
        client=self.aliyun();client.begin_transfer_trace()
        client._post_anonymous.return_value["file_infos"].append({"file_id":"b","name":"two.mkv"})
        client._request.side_effect=[{"share_token":"t"},{"responses":[{"status":500,"body":{}},{"status":201,"body":{"file_id":"saved-a"}}]}]
        recorder=Mock()
        with client._transfer_file_receipts(recorder):
            self.assertEqual((None,None,None),client.store("https://www.alipan.com/s/source"))
        self.assertEqual("intent",recorder.call_args_list[0].args[0])
        self.assertEqual(("files",["saved-a"]),recorder.call_args_list[1].args)
        client.add_ad.assert_not_called()

    def test_guangya_wukong_never_use_source_ids_when_copy_ids_are_missing(self):
        for cls in (GuangyaPanClient,WukongPanClient):
            for saved in ({"code":0},{"code":0,"data":{"file_ids":[]}}):
                client=object.__new__(cls);client.begin_transfer_trace()
                client._parse_share_url=Mock(return_value=("source",""))
                client._request_api=Mock(side_effect=[{"files":[{"id":"private-source","name":"movie.mkv"}],"pass_code_token":"token"},saved])
                client.add_ad=Mock()
                self.assertEqual((None,None,None),client.store("https://provider.invalid/source"))
                self.assertEqual(2,client._request_api.call_count)
                client.add_ad.assert_not_called()

    def test_guangya_wukong_partial_save_has_receipt_but_never_new_share(self):
        for cls in (GuangyaPanClient,WukongPanClient):
            client=object.__new__(cls);client.begin_transfer_trace()
            client._parse_share_url=Mock(return_value=("source",""))
            client._request_api=Mock(side_effect=[{"files":[{"id":"one","name":"movie.mkv"},{"id":"two","name":"two.mkv"}]},{"code":0,"data":{"file_ids":["saved-one"]}}])
            client.add_ad=Mock();recorder=Mock()
            with client._transfer_file_receipts(recorder):
                self.assertEqual((None,None,None),client.store("https://provider.invalid/source"))
            self.assertEqual(("files",["saved-one"]),recorder.call_args_list[-1].args)
            client.add_ad.assert_not_called()

    def test_intent_persistence_failure_stops_all_eight_before_the_first_write(self):
        for client, transport, _ in self.adapters():
            self.assertEqual(1,client.distribution_file_receipt_version)
            client.begin_transfer_trace()
            def refuse(event, values, **kwargs):
                self.assertEqual("intent",event)
                raise RuntimeError("isolated intent write failure")
            with client._transfer_file_receipts(refuse):
                try:client.store("https://www.alipan.com/s/source","/")
                except RuntimeError:pass
            self.assertFalse(client.distribution_mutation_started)
            if type(client) in (QuarkPanClient,BaiduPanClient,CaiyunPanClient):
                transport.assert_not_called()

    def test_saved_receipt_failure_prevents_aliyun_share_and_ad_mutations(self):
        client=self.aliyun();client.begin_transfer_trace()
        client._request.side_effect=[{"share_token":"t"},{"responses":[{"status":201,"body":{"file_id":"saved-a"}}]}]
        def record(event, values, **kwargs):
            if event=="files":raise RuntimeError("isolated disk error")
        with client._transfer_file_receipts(record), self.assertRaises(RuntimeError):
            client.store("https://www.alipan.com/s/source")
        self.assertEqual(2,client._request.call_count)
        client.add_ad.assert_not_called()

    def test_baidu_path_is_recorded_before_share_failure(self):
        client=object.__new__(BaiduPanClient);client.begin_transfer_trace()
        client._parse_share_url=Mock(return_value=("source",""))
        client._get_share_page_info=Mock(return_value=("sid","uk",[1],["movie.mkv"]))
        client._transfer_file=Mock(return_value={"fs_id":101,"path":"/saved.mkv"})
        client._clean_ad_files=Mock(return_value=True);client.add_ad=Mock();client._create_share=Mock(return_value=None)
        recorder=Mock()
        with client._transfer_file_receipts(recorder):
            self.assertEqual(("/saved.mkv","movie.mkv",""),client.store("https://pan.baidu.com/s/source"))
        self.assertEqual(("files",["/saved.mkv"]),recorder.call_args_list[-1].args)
        self.assertEqual("path",recorder.call_args_list[-1].kwargs["kind"])
        self.assertEqual("provider_response",recorder.call_args_list[-1].kwargs["provenance"])

    def test_xunlei_target_trace_is_recorded_before_share_failure(self):
        client=object.__new__(XunleiPanClient);client.begin_transfer_trace()
        client._parse_share_url=Mock(return_value=("source",""));client._get_access_token=Mock(return_value="token")
        client._request_pan=Mock(side_effect=[{"files":[{"id":"source-one","name":"movie.mkv"}],"pass_code_token":"token"},{"restore_task_id":"save-task"},None])
        client._wait_task=Mock(return_value={"progress":100,"params":{"trace_file_ids":{"source-one":"saved-one"}}})
        client._clean_ad_files_and_folders=Mock(return_value=["saved-one"]);client.add_ad=Mock();recorder=Mock()
        with client._transfer_file_receipts(recorder):
            self.assertEqual((None,None,None),client.store("https://pan.xunlei.com/s/source"))
        self.assertEqual(("files",["saved-one"]),recorder.call_args_list[-1].args)
        self.assertEqual("provider_response",recorder.call_args_list[-1].kwargs["provenance"])

    def test_caiyun_listing_difference_remains_candidate_when_share_fails(self):
        client=object.__new__(CaiyunPanClient);client.begin_transfer_trace()
        client._share_entries=Mock(return_value=({},[{"coName":"movie.mkv"}]))
        client._list_personal=Mock(side_effect=[[],[{"fileId":"saved-one","name":"movie.mkv","type":"file"}]])
        client._transfer=Mock(return_value=True);client._create_share=Mock(return_value=None);recorder=Mock()
        with client._transfer_file_receipts(recorder):
            result=client.store("https://yun.139.com/shareweb/#/w/i/source")
        self.assertEqual(["saved-one"],json.loads(result[0]));self.assertIsNone(result[2])
        self.assertEqual(("files",["saved-one"]),recorder.call_args_list[-1].args)
        self.assertEqual("listing_candidate",recorder.call_args_list[-1].kwargs["provenance"])


if __name__ == "__main__":
    unittest.main()
