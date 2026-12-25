"""Real query-style share URLs cannot collide on the literal 'netdisk' path."""
import unittest

from src.clients.wukong_client import WukongPanClient
from src.db.distribution import DistributionError
from src.db import transfer_jobs
from src.services.share_source_service import validated_share_url
from src.utils.netdisk_utils import extract_canonical_resource_key,extract_wukong_share_id,share_request_key


class WukongShareIdentityTests(unittest.TestCase):
    def test_legacy_job_keys_do_not_allow_the_original_share_as_a_new_result(self):
        row={"cloud_name":"悟空网盘","source_url":"https://pan.wkbrowser.com/netdisk/share?share_id=original-ID",
             "source_key":"historical-canonical-key-before-query-support"}
        result={"file_id":"saved","name":"example","share_link":row["source_url"],"credential_generation":1}
        with self.assertRaises(DistributionError) as caught:transfer_jobs._validated_result(row,result)
        self.assertEqual("INVALID_REMOTE_RESULT",caught.exception.code)
        result["share_link"]="https://pan.wkbrowser.com/s/owned-ID"
        self.assertEqual(result["share_link"],transfer_jobs._validated_result(row,result)["share_link"])

    def test_query_shares_have_distinct_cache_and_operation_keys(self):
        first="https://pan.wkbrowser.com/netdisk/share?share_id=first-ID&app_source=wukong"
        other="https://pan.wkbrowser.com/netdisk/share?share_id=second-ID&app_source=wukong"
        self.assertEqual("wukong:first-ID",extract_canonical_resource_key(first))
        self.assertEqual("wukong:second-ID",extract_canonical_resource_key(other))
        self.assertNotEqual(share_request_key(first),share_request_key(other))
        self.assertEqual("悟空网盘",validated_share_url(first)[1])

    def test_aliases_and_tracking_do_not_create_new_resource_identities(self):
        for url in ("https://pan.wkbrowser.com/s/own-ID","https://pan.wkbrowser.com/share/own-ID",
            "https://pan.wkbrowser.com/own-ID","https://pan.wkbrowser.com/netdisk/share?app_source=wukong&share_id=own-ID",
            "https://pan.wkbrowser.com/netdisk/share?share_id=own-ID&pwd=aB12"):
            with self.subTest(url=url):
                self.assertEqual("wukong:own-ID",extract_canonical_resource_key(url))
                self.assertEqual("own-ID",extract_wukong_share_id(url))

    def test_adapter_uses_the_actual_query_id_and_keeps_the_extraction_code(self):
        client=object.__new__(WukongPanClient)
        self.assertEqual(("real-ID","aB12"),client._parse_share_url(
            "https://pan.wkbrowser.com/netdisk/share?share_id=real-ID&app_source=wukong 提取码：aB12"))

    def test_spoofed_hosts_homepages_conflicts_and_duplicate_query_ids_are_rejected(self):
        for url in ("https://pan.wkbrowser.com.evil.test/s/ID","https://evil.test/pan.wkbrowser.com/s/ID",
            "https://user@pan.wkbrowser.com/s/ID","https://pan.wkbrowser.com/netdisk/share",
            "https://pan.wkbrowser.com/netdisk/share?share_id=one&share_id=two",
            "https://pan.wkbrowser.com/netdisk/share?share_id=one&share_id=one",
            "https://pan.wkbrowser.com/s/one?share_id=two","https://pan.wkbrowser.com/netdisk/share?share_id=%2Froot"):
            with self.subTest(url=url):
                self.assertEqual("",extract_wukong_share_id(url))
                with self.assertRaises(DistributionError):validated_share_url(url,"悟空网盘")
