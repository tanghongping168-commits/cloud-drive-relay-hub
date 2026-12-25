"""Protocol contracts from pinned MIT source; synthetic responses, no live login."""
import json
import unittest
from unittest.mock import patch

import requests

from src.clients.quark_qr_client import QuarkQRClient, qr_url
from src.db.distribution import DistributionError


class Response:
    def __init__(self,data,status=200,raw=None,cookies=None):
        self.status_code=status
        self.raw=raw if raw is not None else json.dumps(data).encode()
        self.cookies=requests.cookies.RequestsCookieJar()
        for name,value in (cookies or {}).items():
            self.cookies.set(name,value,domain=".quark.cn",path="/",secure=True)

    def __enter__(self):
        return self

    def __exit__(self,*args):
        pass

    def iter_content(self,size):
        for index in range(0,len(self.raw),size):
            yield self.raw[index:index+size]


class Session:
    def __init__(self):
        self.headers={};self.cookies=requests.cookies.RequestsCookieJar();self.responses=[];self.calls=[];self.closed=False

    def get(self,url,**kwargs):
        self.calls.append((url,kwargs))
        value=self.responses.pop(0)
        if isinstance(value,Exception):
            raise value
        for name,content in value.get("cookies",{}).items():
            self.cookies.set(name,content,domain=".quark.cn",path="/",secure=True)
        return Response(value.get("data"),value.get("status",200),value.get("raw"),value.get("cookies"))

    def close(self):
        self.closed=True


class QuarkQRClientTests(unittest.TestCase):
    def setUp(self):
        self.session=Session()
        self.patch=patch("src.clients.quark_qr_client.requests.Session",return_value=self.session)
        self.patch.start();self.addCleanup(self.patch.stop)

    def client(self):
        return QuarkQRClient({"token":"isolated-token","cookies":[]})

    def success(self):
        return [
            {"data":{"status":2000000,"data":{"members":{"service_ticket":"private-ticket"}}}},
            {"data":{"success":True},"cookies":{"__pus":"private-pus"}},
            {"raw":b"local-html","cookies":{"__puus":"private-puus"}},
            {"data":{"success":True,"data":{"uid":"physical-123","nickname":"test user"}}},
            {"data":{"status":200,"data":{"total_capacity":1000,"use_capacity":200}}},
        ]

    def code(self,code,fn,*args):
        with self.assertRaises(DistributionError) as caught:
            fn(*args)
        self.assertEqual(code,caught.exception.code)

    def test_create_uses_official_endpoint_and_encodes_challenge(self):
        self.session.responses=[{"data":{"status":2000000,"data":{"members":{"token":"test&token=other"}}}}]
        client=QuarkQRClient();state=client.create()
        self.assertEqual("test&token=other",state["token"])
        self.assertIn("token=test%26token%3Dother",qr_url(state["token"]))
        self.assertEqual("https://uop.quark.cn/cas/ajax/getTokenForQrcodeLogin",self.session.calls[0][0])
        self.assertFalse(self.session.trust_env)
        for _,options in self.session.calls:
            self.assertIs(False,options["allow_redirects"])
            self.assertEqual((3.05,8),options["timeout"])
        client.close();self.assertTrue(self.session.closed)

    def test_complete_cookie_and_identity_stay_server_side(self):
        self.session.responses=self.success()
        result=self.client().poll()
        self.assertEqual("ready",result["status"])
        self.assertEqual("physical-123",result["state"]["subject"])
        self.assertEqual((1000,200),(result["state"]["total_space_bytes"],result["state"]["used_space_bytes"]))
        self.assertIn("__puus=private-puus",result["state"]["credential"])
        self.assertEqual(["https://uop.quark.cn/cas/ajax/getServiceTicketByQrcodeToken","https://pan.quark.cn/account/info",
            "https://pan.quark.cn/list","https://pan.quark.cn/account/info","https://drive.quark.cn/1/clouddrive/member"],[url for url,_ in self.session.calls])
        self.assertTrue(all("st" not in (options.get("params") or {}) for _,options in self.session.calls[2:]))

    def test_cookie_rotated_during_identity_and_quota_check_is_saved(self):
        self.session.responses=self.success()
        self.session.responses[3]["cookies"]={"__pus":"refreshed-pus"}
        self.session.responses[4]["cookies"]={"__puus":"refreshed-puus"}
        credential=self.client().poll()["state"]["credential"]
        self.assertIn("__pus=refreshed-pus",credential)
        self.assertIn("__puus=refreshed-puus",credential)
        self.assertNotIn("private-pus",credential)
        self.assertNotIn("private-puus",credential)

    def test_web_profile_without_uid_uses_only_fresh_official_identity_cookie(self):
        self.session.responses=self.success()
        self.session.responses[3]={"data":{"success":True,"data":{"nickname":"test user","mobilekps":"private-phone-token"}}}
        self.session.responses[1]["cookies"]["__uid"]="native-physical-123"
        result=self.client().poll()
        self.assertEqual("native-physical-123",result["state"]["subject"])
        self.assertNotIn("private-phone-token",repr(result))
        self.assertEqual(5,len(self.session.calls))

    def test_missing_uid_cannot_use_restored_cookie_display_name_or_phone_token(self):
        for restored_uid in (None,"untrusted-restored-user"):
            self.session.cookies.clear();self.session.responses=self.success()
            self.session.responses[3]={"data":{"success":True,"data":{"nickname":"test user","mobilekps":"private-phone-token"}}}
            if restored_uid:
                self.session.cookies.set("__uid",restored_uid,domain=".quark.cn",path="/",secure=True)
            self.code("QR_IDENTITY_UNAVAILABLE",self.client().poll)

    def test_identity_conflicts_or_invalid_explicit_ids_cannot_be_bound(self):
        for profile,exchange,cookies in (({"uid":True},{},{}),({"uid":"one","user_id":"two"},{},{}),
                                        ({"uid":"one"},{"uid":"two"},{}),({"uid":"one"},{},{"__uid":"two"})):
            self.session.cookies.clear();self.session.responses=self.success()
            self.session.responses[3]={"data":{"success":True,"data":{"nickname":"test user",**profile}}}
            self.session.responses[1]["data"]={"success":True,"data":exchange}
            self.session.responses[1]["cookies"].update(cookies)
            self.code("QR_IDENTITY_UNAVAILABLE",self.client().poll)

    def test_cookie_identity_change_during_verification_is_rejected(self):
        self.session.responses=self.success()
        self.session.responses[3]={"data":{"success":True,"data":{"nickname":"test user"}}}
        self.session.responses[1]["cookies"]["__uid"]="first-user"
        self.session.responses[4]["cookies"]={"__uid":"second-user"}
        self.code("QR_IDENTITY_UNAVAILABLE",self.client().poll)

    def test_verified_ticket_exchange_uid_survives_web_profile_omitting_it(self):
        self.session.responses=self.success()
        self.session.responses[1]["data"]={"success":True,"data":{"uid":"ticket-physical-123"}}
        self.session.responses[3]={"data":{"success":True,"data":{"nickname":"test user"}}}
        self.assertEqual("ticket-physical-123",self.client().poll()["state"]["subject"])
        self.assertEqual(5,len(self.session.calls))

    def test_invalid_cookie_from_final_verification_is_not_saved(self):
        self.session.responses=self.success()
        self.session.responses[4]["cookies"]={"__puus":"bad\r\nheader"}
        self.code("QR_PROVIDER_INVALID",self.client().poll)

    def test_falsey_malformed_quota_is_not_silently_changed_to_zero(self):
        for field in ("total_capacity","use_capacity"):
            for value in (False,"",None,[],{}):
                with self.subTest(field=field,value=value):
                    self.session.cookies.clear();self.session.responses=self.success()
                    self.session.responses[4]["data"]["data"][field]=value
                    self.code("QR_PROVIDER_INVALID",self.client().poll)

    def test_quota_error_cannot_be_overridden_by_success_in_another_field(self):
        for status,code in ((401,0),(200,1),(True,0),(200,False),(200,"0")):
            self.session.cookies.clear();self.session.responses=self.success()
            self.session.responses[4]["data"].update(status=status,code=code)
            self.code("QR_IDENTITY_UNAVAILABLE",self.client().poll)

    def test_missing_quota_can_use_documented_fallback_without_losing_zero(self):
        for quota,total,used in (({},0,0),({"secret_total_capacity":40},40,0),
                                 ({"total_capacity":0,"secret_total_capacity":40,"use_capacity":0},0,0)):
            with self.subTest(quota=quota):
                self.session.cookies.clear();self.session.responses=self.success()
                self.session.responses[4]["data"]["data"]=quota
                state=self.client().poll()["state"]
                self.assertEqual((total,used),(state["total_space_bytes"],state["used_space_bytes"]))

    def test_waiting_is_bounded_and_unknown_or_expired_status_is_not_success(self):
        self.session.responses=[{"data":{"status":50004001}}]
        self.assertEqual("waiting",self.client().poll()["status"])
        for code in (50004002,50004003,50004004,999999):
            self.session.responses=[{"data":{"status":code,"message":"private-error"}}]
            self.code("QR_PROVIDER_REJECTED",self.client().poll)

    def test_missing_puus_cannot_be_mistaken_for_ready(self):
        self.session.responses=[self.success()[0],self.success()[1],{"raw":b"html"},{"data":{}},{"data":{}}]
        self.code("QR_COOKIE_INCOMPLETE",self.client().poll)

    def test_http_error_redirect_json_error_and_network_error_are_redacted(self):
        for response in ({"status":302,"data":{}},{"raw":b"<html>private</html>"},{"raw":b"x"*262145},
                         requests.ConnectionError("private-ticket-in-url")):
            self.session.responses=[response]
            with self.assertRaises(DistributionError) as caught:
                self.client().poll()
            self.assertEqual("QR_PROVIDER_UNAVAILABLE",caught.exception.code)
            self.assertNotIn("private",str(caught.exception))

    def test_anonymous_user_missing_subject_or_invalid_quota_is_not_verified(self):
        for user in ({"success":False,"data":{"uid":"x","nickname":"u"}},
                     {"success":True,"data":{"nickname":"user"}},
                     {"success":True,"data":{"uid":True,"nickname":"user"}}):
            self.session.cookies.clear();self.session.responses=self.success()
            self.session.responses[3]={"data":user}
            self.code("QR_IDENTITY_UNAVAILABLE",self.client().poll)
        self.session.cookies.clear();self.session.responses=self.success()
        self.session.responses[4]={"data":{"status":200,"data":{"total_capacity":True,"use_capacity":0}}}
        self.code("QR_PROVIDER_INVALID",self.client().poll)

    def test_untrusted_cookie_domains_and_header_control_characters_rejected(self):
        for cookie in ({"name":"__pus","value":"private","domain":"evil.test"},
                       {"name":"__pus","value":"private\r\nInjected: yes","domain":".quark.cn"},
                       {"name":"a;b","value":"private","domain":".quark.cn"}):
            self.code("QR_PROVIDER_INVALID",QuarkQRClient,{"token":"test-token","cookies":[cookie]})

    def test_standard_cookie_name_punctuation_does_not_abort_scanned_login(self):
        self.session.responses=self.success()
        self.session.responses[1]["cookies"]["provider.session+v1"]="private-punctuation-cookie"
        result=self.client().poll()
        self.assertEqual("ready",result["status"])
        self.assertIn("provider.session+v1=private-punctuation-cookie",result["state"]["credential"])
        for character in "!#$%&'*+-.^_`|~":
            with self.subTest(character=character):
                QuarkQRClient._check_cookie({"name":"provider"+character+"session","value":"private","domain":".quark.cn"})

    def test_cookie_name_separators_still_fail_and_diagnostics_do_not_log_credentials(self):
        for name in ("a;b","a=b","a b","a\r\nb","a:b","a,b",'a"b',"a/b","a\\b","a(b)","a[b]","", "a"*81,"非ASCII"):
            with self.subTest(name=name),patch("src.clients.quark_qr_client.logging.getLogger") as logger:
                self.code("QR_PROVIDER_INVALID",QuarkQRClient._check_cookie,
                          {"name":name,"value":"private-cookie-never-log","domain":".quark.cn"})
            logger.return_value.warning.assert_called_once_with("Quark QR provider validation failed: %s","cookie_name")

    def test_identity_diagnostics_contain_only_fixed_labels_types_and_booleans(self):
        for user in ({"success":False,"data":{"uid":"private-user-id","nickname":"private-nickname"}},
                     {"success":True,"data":{"nickname":"private-nickname"}}):
            self.session.cookies.clear();self.session.responses=self.success()
            self.session.responses[3]={"data":user}
            with patch("src.clients.quark_qr_client.logging.getLogger") as logger:
                self.code("QR_IDENTITY_UNAVAILABLE",self.client().poll)
            args=logger.return_value.warning.call_args.args
            self.assertNotIn("private",repr(args))
            if len(args)>1:
                self.assertTrue(all(type(value) is bool or value in {"str","int","bool","NoneType","dict","list","float"}
                                    for value in args[1].values()))
            self.assertTrue(all(type(value) is bool for value in logger.return_value.info.call_args.args[1:]))

    def test_qr_preview_inspection_stops_before_changing_account_health(self):
        from scripts.run_distribution_admin_demo import deny_qr_demo_inspection
        with self.assertRaises(DistributionError) as caught:
            deny_qr_demo_inspection("synthetic-owner",1,2)
        self.assertEqual(("DEMO_OPERATION_DISABLED",503),(caught.exception.code,caught.exception.status))


if __name__=="__main__":
    unittest.main()
