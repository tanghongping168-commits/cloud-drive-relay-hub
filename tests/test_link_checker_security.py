"""Probe-boundary regression tests; all transports are synthetic, never live."""
from concurrent.futures import ThreadPoolExecutor
from collections import namedtuple
import gzip
import io
import threading
import unittest
from unittest.mock import MagicMock, patch

from flask import Flask
import dns.resolver
import requests

from src.routes.search_routes import search_bp
from src.services.link_checker.detectors import ALL_DETECTORS, CMCCDetector, UCDetector
from src.services.link_checker.engine import LinkCheckEngine
from src.services.link_checker import engine as engine_module
from src.services.link_checker import transport


def response(url="https://drive.uc.cn/s/test", body=b"files", status=200, location=None):
    result = requests.Response()
    result.status_code = status
    result.url = url
    result.raw = io.BytesIO(body)
    if location:
        result.headers["Location"] = location
    return result


class ProbeBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.engine = LinkCheckEngine()
        self.engine.clear_cache()

    def test_platform_hint_or_embedded_domain_cannot_select_private_destination(self):
        for url, hint in (("http://127.0.0.1/?next=139.com", "移动云盘"),
                          ("http://169.254.169.254/pan.wo.cn/s/test", "联通云盘"),
                          ("http://127.0.0.1/drive.uc.cn/s/test", "UC网盘")):
            with self.subTest(url=url), patch("requests.Session.get") as remote:
                remote.return_value = MagicMock(status_code=200, text="文件 分享")
                result = self.engine.check_link(url, disk_type=hint, force_refresh=True)
                remote.assert_not_called()
                self.assertNotEqual("ok", result["state"])
                self.assertNotEqual("bad", result["state"])

    def test_detector_matches_hostname_not_path_query_credentials_or_suffix(self):
        detector = UCDetector()
        for url in ("https://evil.test/drive.uc.cn/s/test", "https://drive.uc.cn.evil.test/s/test",
                    "https://drive.uc.cn@evil.test/s/test", "file://drive.uc.cn/s/test",
                    "https://drive.uc.cn:8443/s/test", "https://drive.uc.cn\\@evil.test/s/test"):
            self.assertFalse(detector.can_handle(url, "UC网盘"), url)
        self.assertTrue(detector.can_handle("https://drive.uc.cn/s/test", "wrong hint"))
        self.assertTrue(CMCCDetector().can_handle("https://yun.139.com/shareweb/#/w/i/test"))

    def test_direct_engine_invalid_field_types_return_uncertain_without_network(self):
        with patch("requests.Session.request") as remote:
            for fields in ({"url": {}}, {"url": "https://pan.quark.cn/s/test", "password": []},
                           {"url": "https://pan.quark.cn/s/test", "disk_type": {}},
                           {"url": "https://pan.quark.cn/s/test", "force_refresh": "false"}):
                with self.subTest(fields=fields):
                    self.assertIn(self.engine.check_link(**fields)["state"], {"unsupported", "uncertain"})
            remote.assert_not_called()

    def test_probe_sessions_are_closed_and_never_share_cookies(self):
        sessions = []
        def inspect(url, password=None, session=None):
            self.assertFalse(session.trust_env)
            self.assertEqual({}, session.cookies.get_dict())
            session.cookies.set("isolated-test", "not-a-real-token")
            sessions.append(session)
            return {"state": "ok", "summary": "valid"}
        with patch.object(self.engine._detectors[0], "check", side_effect=inspect), patch.object(transport.ProbeSession, "close", autospec=True) as closed:
            for index in range(2):
                self.assertEqual("ok", self.engine.check_link("https://pan.quark.cn/s/test" + str(index))["state"])
            self.assertIsNot(sessions[0], sessions[1])
            self.assertEqual(2, closed.call_count)

    def test_cache_evicts_lru_and_expired_entries(self):
        with patch.object(engine_module, "CACHE_MAX_ENTRIES", 2), patch.object(self.engine._detectors[0], "check", return_value={"state": "ok"}) as probe:
            for suffix in ("one", "two", "one", "three", "one", "two"):
                self.engine.check_link("https://pan.quark.cn/s/" + suffix)
            self.assertEqual(4, probe.call_count)
            self.assertEqual(2, len(self.engine._cache))
            for key, (value, _) in list(self.engine._cache.items()):
                self.engine._cache[key] = (value, 0)
            self.engine.check_link("https://pan.quark.cn/s/four")
            self.assertEqual(1, len(self.engine._cache))

    def test_mutating_caller_result_cannot_poison_shared_cache(self):
        with patch.object(self.engine._detectors[0], "check", return_value={"state": "ok"}):
            result = self.engine.check_link("https://pan.quark.cn/s/cache-copy")
            result["state"] = "bad"
            self.assertEqual("ok", self.engine.check_link("https://pan.quark.cn/s/cache-copy")["state"])

    def test_surrogate_parameters_never_escape_as_runtime_errors(self):
        with patch("requests.Session.request") as remote:
            for fields in ({"url": "https://pan.quark.cn/s/\ud800"},
                           {"url": "https://pan.quark.cn/s/test", "password": "\ud800"},
                           {"url": "https://pan.quark.cn/s/test", "disk_type": "\ud800"}):
                self.assertEqual("uncertain", self.engine.check_link(**fields)["state"])
            remote.assert_not_called()

    def test_embedded_share_url_cannot_poison_other_platform_cache_or_flight(self):
        quark = ALL_DETECTORS[0]
        uc = next(item for item in ALL_DETECTORS if isinstance(item, UCDetector))
        with patch.object(quark, "check", return_value={"state": "ok"}) as valid, patch.object(uc, "check", return_value={"state": "bad"}):
            forged = "https://drive.uc.cn/s/other?target=https://pan.quark.cn/s/victim"
            self.assertEqual("bad", self.engine.check_link(forged, disk_type="夸克网盘")["state"])
            self.assertEqual("ok", self.engine.check_link("https://pan.quark.cn/s/victim", disk_type="夸克网盘")["state"])
            valid.assert_called_once()

    def test_excess_global_probes_do_not_queue_network_work(self):
        entered = threading.Event()
        release = threading.Event()
        def inspect(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test barrier")
            return {"state": "ok"}
        with patch.object(self.engine, "_probe_slots", threading.BoundedSemaphore(1)), patch.object(self.engine._detectors[0], "check", side_effect=inspect) as probe:
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(self.engine.check_link, "https://pan.quark.cn/s/one")
                try:
                    self.assertTrue(entered.wait(3))
                    other = self.engine.check_link("https://pan.quark.cn/s/two")
                    self.assertEqual("uncertain", other["state"])
                    self.assertEqual(1, probe.call_count)
                    self.assertEqual(0, len(self.engine._cache))
                finally:
                    release.set()
                self.assertEqual("ok", first.result(3)["state"])
            self.assertFalse(self.engine._inflight)

    def test_failed_refresh_never_returns_expired_success_to_follower(self):
        url = "https://pan.quark.cn/s/same"
        with patch.object(self.engine._detectors[0], "check", return_value={"state": "ok"}):
            self.engine.check_link(url)
        for key, (value, _) in list(self.engine._cache.items()):
            self.engine._cache[key] = (value, 0)
        entered = threading.Event()
        release = threading.Event()
        def fail(*args, **kwargs):
            entered.set()
            release.wait(5)
            raise RuntimeError("synthetic failure")
        with patch.object(self.engine._detectors[0], "check", side_effect=fail) as probe:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.engine.check_link, url, force_refresh=True)
                self.assertTrue(entered.wait(3))
                flight = next(iter(self.engine._inflight.values()))
                original_result = flight.result
                follower_waiting = threading.Event()
                def wait_for_leader(timeout):
                    follower_waiting.set()
                    return original_result(timeout=timeout)
                with patch.object(flight, "result", side_effect=wait_for_leader):
                    follower = pool.submit(self.engine.check_link, url, force_refresh=True)
                    try:
                        self.assertTrue(follower_waiting.wait(3))
                    finally:
                        release.set()
                    self.assertEqual("uncertain", follower.result(3)["state"])
                self.assertEqual("uncertain", first.result(3)["state"])
                self.assertEqual(1, probe.call_count)
        self.assertFalse(self.engine._inflight)

    def test_bad_internal_batch_entries_preserve_positions(self):
        with patch.object(self.engine, "check_link", return_value={"state": "ok"}):
            values = self.engine.check_links_batch([None, {"url": "https://pan.quark.cn/s/test"}, 3])
        self.assertEqual(["uncertain", "ok", "uncertain"], [value["state"] for value in values])


class ProbeApiBoundaryTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.config["TESTING"] = True
        app.register_blueprint(search_bp)
        self.client = app.test_client()

    def test_bad_batch_shape_is_400_and_never_scheduled(self):
        with patch("src.routes.search_routes.check_links_batch") as probe:
            for payload in ([1], "text", {"items": [None]}, {"items": [{"url": {}}]},
                            {"items": [{"url": "https://pan.quark.cn/s/test", "password": 12}]},
                            {"items": [{"url": "https://pan.quark.cn/s/test"}] * 101}):
                with self.subTest(payload=str(payload)[:70]):
                    self.assertEqual(400, self.client.post("/api/check/links", json=payload).status_code)
            probe.assert_not_called()

    def test_oversize_malformed_json_and_wrong_content_type_do_not_probe(self):
        with patch("src.routes.search_routes.check_links_batch") as probe:
            for body in (b"null", b'{"items":', b"[" * 1200, b"\xff"):
                self.assertEqual(400, self.client.post("/api/check/links", data=body, content_type="application/json").status_code)
            self.assertEqual(400, self.client.post("/api/check/links", data="items=x").status_code)
            self.assertEqual(413, self.client.post("/api/check/links", data=b" " * (512 * 1024 + 1), content_type="application/json").status_code)
            probe.assert_not_called()

    def test_public_batch_aliases_and_100_item_boundary_remain_supported(self):
        items = [{"share_link": "https://pan.quark.cn/s/test", "cloud_name": "夸克网盘", "pwd": "abcd", "id": i} for i in range(100)]
        with patch("src.routes.search_routes.check_links_batch", return_value=[{"state": "ok"}] * 100) as probe:
            result = self.client.post("/api/check/links", json={"items": items})
            self.assertEqual(200, result.status_code)
            self.assertEqual(100, result.json["total"])
            probe.assert_called_once_with(items)

    def test_single_probe_rejects_ambiguous_and_oversize_parameters(self):
        with patch("src.routes.search_routes.check_link") as probe:
            for query in ({"url": ["https://pan.quark.cn/s/one", "https://pan.quark.cn/s/two"]},
                          {"url": "x" * 4097}, {"url": "https://pan.quark.cn/s/test", "password": "x" * 257},
                          {"url": "https://pan.quark.cn/s/test", "refresh": "perhaps"}):
                self.assertEqual(400, self.client.get("/api/check/link", query_string=query).status_code)
            probe.assert_not_called()

    def test_public_private_address_never_reaches_transport(self):
        with patch("requests.Session.request") as remote:
            for url in ("http://127.0.0.1/?139.com", "http://[::1]/pan.wo.cn/s/test"):
                result = self.client.get("/api/check/link", query_string={"url": url, "disk_type": "移动云盘"})
                self.assertEqual(200, result.status_code)
                self.assertEqual("unsupported", result.json["data"]["state"])
            remote.assert_not_called()


class ProbeTransportTests(unittest.TestCase):
    def test_original_12_platform_share_hosts_and_fixed_api_hosts_remain_allowed(self):
        cases = [
            ("https://pan.quark.cn/s/test", "https://drive-h.quark.cn/1/clouddrive/share/sharepage/token"),
            ("https://pan.baidu.com/s/1test", "https://pan.baidu.com/share/list"),
            ("https://www.alipan.com/s/test", "https://api.aliyundrive.com/adrive/v3/share_link/get_share_by_anonymous"),
            ("https://drive.uc.cn/s/test", "https://drive.uc.cn/s/test"),
            ("https://pan.xunlei.com/s/test", "https://xluser-ssl.xunlei.com/v1/shield/captcha/init"),
            ("https://www.123pan.com/s/test", "https://www.123pan.com/api/share/info"),
            ("https://cloud.189.cn/t/test", "https://cloud.189.cn/api/open/share/getShareInfoByCodeV2.action"),
            ("https://115.com/s/test", "https://115cdn.com/webapi/share/snap"),
            ("https://yun.139.com/shareweb/#/w/i/test", "https://yun.139.com/shareweb/"),
            ("https://pan.wo.cn/s/test", "https://pan.wo.cn/s/test"),
            ("https://pan.wkbrowser.com/s/test", "https://api.wkbrowser.com/netdisk_share/page"),
            ("https://www.guangyapan.com/s/test", "https://api.guangyapan.com/userres/v1/get_share_access_token")]
        selected = []
        for share, api in cases:
            with self.subTest(share=share):
                detector = next(item for item in ALL_DETECTORS if item.can_handle(share))
                selected.append(type(detector))
                with transport.ProbeSession(detector.domain_patterns) as session, patch("requests.adapters.HTTPAdapter.send", side_effect=lambda request, **kw: response(request.url)):
                    self.assertEqual(200, session.send(requests.Request("GET", api).prepare()).status_code)
        self.assertEqual(12, len(set(selected)))

    def test_mixed_dns_private_loopback_and_metadata_addresses_fail_closed(self):
        for address in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1", "::1", "fc00::1", "::ffff:8.8.8.8", "2002:0808:0808::1", "224.0.0.1", "ff02::1", "255.255.255.255", "fec0::1", "2606:4700:4700::1111%eth0", "192.88.99.1", "192.88.99.2"):
            with self.subTest(address=address), patch.object(transport.dns.resolver, "resolve", return_value=[MagicMock(address="8.8.8.8"), MagicMock(address=address)]):
                with self.assertRaises(transport.ProbeBlocked):
                    transport.public_addresses("drive.uc.cn")

    def test_dns_timeout_empty_invalid_or_excessive_reply_fails_closed(self):
        for value in (dns.resolver.LifetimeTimeout, [], [MagicMock(address="bad")],
                      [MagicMock(address="8.8.8." + str(i)) for i in range(1, 18)]):
            with self.subTest(value=str(value)[:60]), patch.object(transport.dns.resolver, "resolve") as resolve:
                if isinstance(value, type): resolve.side_effect = value
                else: resolve.return_value = value
                with self.assertRaises(transport.ProbeBlocked):
                    transport.public_addresses("drive.uc.cn")

    def test_public_a_aaaa_answers_have_bounded_absolute_dns_queries(self):
        with patch.object(transport.dns.resolver, "resolve", side_effect=[[MagicMock(address="8.8.8.8")], [MagicMock(address="2606:4700:4700::1111")]]) as resolve:
            self.assertEqual(["8.8.8.8", "2606:4700:4700::1111"], transport.public_addresses("drive.uc.cn"))
            self.assertEqual([(("drive.uc.cn.", kind), {"lifetime": 2, "search": False}) for kind in ("A", "AAAA")], [(call.args, call.kwargs) for call in resolve.call_args_list])

    def test_connection_uses_validated_numeric_address_and_keeps_tls_hostname(self):
        for connection_type in (transport._PublicHTTPConnection, transport._PublicHTTPSConnection):
            connection = connection_type("drive.uc.cn", port=443, timeout=8)
            with patch.object(transport, "public_addresses", return_value=["8.8.8.8"]), patch.object(transport, "create_connection") as connect:
                self.assertIs(connect.return_value, connection._new_conn())
                self.assertEqual(("8.8.8.8", 443), connect.call_args.args[0])
                self.assertEqual("drive.uc.cn", connection.host)
                self.assertLessEqual(connect.call_args.args[1], 3.05)

    def test_urllib3_tls_handshake_keeps_original_sni_and_required_verification(self):
        connection = transport._PublicHTTPSConnection("drive.uc.cn", cert_reqs="CERT_REQUIRED")
        wrapped = namedtuple("VerifiedSocket", ("socket", "is_verified"))(MagicMock(), True)
        with patch.object(connection, "_new_conn", return_value=MagicMock()), patch("urllib3.connection._ssl_wrap_socket_and_match_hostname", return_value=wrapped) as handshake:
            connection.connect()
            self.assertEqual("drive.uc.cn", handshake.call_args.kwargs["server_hostname"])
            self.assertEqual("CERT_REQUIRED", handshake.call_args.kwargs["cert_reqs"])
            self.assertIsNot(False, handshake.call_args.kwargs["assert_hostname"])
            self.assertTrue(connection.is_verified)

    def test_private_dns_never_creates_socket(self):
        with patch.object(transport.dns.resolver, "resolve", return_value=[MagicMock(address="127.0.0.1")]), patch.object(transport, "create_connection") as connect:
            with self.assertRaises(transport.ProbeBlocked):
                transport._PublicHTTPSConnection("drive.uc.cn")._new_conn()
            connect.assert_not_called()

    def test_numeric_addresses_are_not_resolved_again_after_validation(self):
        with patch.object(transport, "public_addresses", return_value=["8.8.8.8", "1.1.1.1"]) as resolve, patch.object(transport, "create_connection", side_effect=[OSError("first socket failed"), object()]) as connect:
            transport._PublicHTTPSConnection("drive.uc.cn", timeout=8)._new_conn()
            self.assertEqual([("8.8.8.8", 443), ("1.1.1.1", 443)], [call.args[0] for call in connect.call_args_list])
            resolve.assert_called_once_with("drive.uc.cn")

    def test_sessions_mount_private_pools_without_modifying_global_pools(self):
        from urllib3.poolmanager import pool_classes_by_scheme
        with transport.ProbeSession(("uc.cn",)) as session:
            self.assertIs(transport._PublicHTTPSPool, session.get_adapter("https://drive.uc.cn").poolmanager.pool_classes_by_scheme["https"])
            self.assertIsNot(transport._PublicHTTPSPool, pool_classes_by_scheme["https"])
            self.assertEqual(3, session.max_redirects)
            self.assertFalse(session.trust_env)

    def test_adapter_blocks_untrusted_hosts_plaintext_proxies_and_disabled_tls(self):
        with transport.ProbeSession(("uc.cn",)) as session, patch("requests.adapters.HTTPAdapter.send") as remote:
            for url, options in (("https://evil.test/?drive.uc.cn", {}), ("https://drive.uc.cn:444/s/test", {}),
                                 ("http://drive.uc.cn/s/test", {}), ("https://drive.uc.cn/s/test", {"verify": False}),
                                 ("https://drive.uc.cn/s/test", {"proxies": {"https": "http://127.0.0.1:1"}})):
                with self.subTest(url=url, options=options), self.assertRaises(transport.ProbeBlocked):
                    session.send(requests.Request("GET", url).prepare(), **options)
            remote.assert_not_called()

    def test_safe_relative_redirect_is_followed_and_private_redirect_never_sent(self):
        for location, expected in (("/s/next", 2), ("http://127.0.0.1/", 1), ("https://evil.test/", 1), ("http://drive.uc.cn/s/next", 1)):
            calls = []
            def send(adapter, request, **options):
                calls.append(request.url)
                return response(request.url, status=302 if len(calls) == 1 else 200, location=location if len(calls) == 1 else None)
            with self.subTest(location=location), transport.ProbeSession(("uc.cn",)) as session, patch("requests.adapters.HTTPAdapter.send", autospec=True, side_effect=send):
                prepared = requests.Request("GET", "https://drive.uc.cn/s/test").prepare()
                if expected == 2:
                    result = session.send(prepared)
                    self.assertEqual(b"files", result.content)
                    self.assertEqual("https://drive.uc.cn/s/next", result.url)
                else:
                    with self.assertRaises(transport.ProbeBlocked): session.send(prepared)
                self.assertEqual(expected, len(calls))

    def test_redirect_loop_stops_at_limit(self):
        with transport.ProbeSession(("uc.cn",)) as session, patch("requests.adapters.HTTPAdapter.send", side_effect=lambda request, **kw: response(request.url, status=302, location="/again")) as remote:
            with self.assertRaises(requests.TooManyRedirects):
                session.send(requests.Request("GET", "https://drive.uc.cn/s/test").prepare())
            self.assertEqual(4, remote.call_count)

    def test_response_body_limit_closes_response_and_keeps_valid_json(self):
        for body, excessive in ((b'{"code":0}', False), (b"x" * (transport.MAX_RESPONSE_BYTES + 1), True)):
            original = response(body=body)
            with transport.ProbeSession(("uc.cn",)) as session, patch("requests.adapters.HTTPAdapter.send", return_value=original), patch.object(original, "close", wraps=original.close) as close:
                prepared = requests.Request("GET", "https://drive.uc.cn/s/test").prepare()
                if excessive:
                    with self.assertRaises(transport.ProbeBlocked): session.send(prepared)
                else:
                    self.assertEqual({"code": 0}, session.send(prepared).json())
                close.assert_called()
                if excessive:
                    self.assertTrue(original.raw.closed)

    def test_gzip_size_limit_applies_after_decompression(self):
        from urllib3.response import HTTPResponse
        original = response()
        original.raw = HTTPResponse(body=io.BytesIO(gzip.compress(b"x" * (transport.MAX_RESPONSE_BYTES + 1))),
                                    headers={"Content-Encoding": "gzip"}, preload_content=False)
        with transport.ProbeSession(("uc.cn",)) as session, patch("requests.adapters.HTTPAdapter.send", return_value=original):
            with self.assertRaises(transport.ProbeBlocked):
                session.send(requests.Request("GET", "https://drive.uc.cn/s/test").prepare())
            self.assertTrue(original.raw.closed)

    def test_upstream_auth_throttle_and_server_errors_never_look_like_dead_share(self):
        for status in (401, 403, 408, 425, 429, 500, 503):
            original = response(status=status, body=b"share missing")
            with self.subTest(status=status), transport.ProbeSession(("uc.cn",)) as session, patch("requests.adapters.HTTPAdapter.send", return_value=original):
                with self.assertRaises(transport.ProbeBlocked):
                    session.send(requests.Request("GET", "https://drive.uc.cn/s/test").prepare())
                self.assertTrue(original.raw.closed)

    def test_initial_legacy_http_share_is_upgraded_without_changing_path(self):
        with transport.ProbeSession(("uc.cn",)) as session, patch("requests.Session.request") as request:
            session.request("GET", "http://drive.uc.cn:80/s/test?pwd=abcd")
            self.assertEqual(("GET", "https://drive.uc.cn/s/test?pwd=abcd"), request.call_args.args)
