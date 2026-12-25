from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.utils import tls_utils


class CurlCertificatePathTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pan-tls-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.source = self.root / "中文路径" / "cacert.pem"
        self.source.parent.mkdir()
        self.source.write_bytes(b"test CA bundle version 1")
        for item in (patch.object(tls_utils, "_IS_WINDOWS", True),
                     patch.object(tls_utils.certifi, "where", return_value=str(self.source)),
                     patch.dict(tls_utils.os.environ, {"PAN_RELAY_CA_CACHE_DIR": str(self.root / "cache"),
                                                       "REQUESTS_CA_BUNDLE": "", "CURL_CA_BUNDLE": ""})):
            item.start()
            self.addCleanup(item.stop)

    def test_unicode_source_uses_ascii_copy_with_identical_content(self):
        path = Path(tls_utils.get_curl_ca_bundle())
        self.assertTrue(str(path).isascii())
        self.assertNotEqual(self.source, path)
        self.assertEqual(self.source.read_bytes(), path.read_bytes())

    def test_changed_certificates_produce_a_new_bundle(self):
        first = tls_utils.get_curl_ca_bundle()
        self.source.write_bytes(b"test CA bundle version 2")
        second = tls_utils.get_curl_ca_bundle()
        self.assertNotEqual(first, second)
        self.assertEqual(self.source.read_bytes(), Path(second).read_bytes())

    def test_corrupt_cached_bundle_is_repaired(self):
        target = Path(tls_utils.get_curl_ca_bundle())
        target.write_bytes(b"corrupt")
        self.assertEqual(str(target), tls_utils.get_curl_ca_bundle())
        self.assertEqual(self.source.read_bytes(), target.read_bytes())

    def test_parallel_requests_publish_complete_bundle(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            paths = list(executor.map(lambda _: tls_utils.get_curl_ca_bundle(), range(8)))
        self.assertEqual(1, len(set(paths)))
        self.assertEqual(self.source.read_bytes(), Path(paths[0]).read_bytes())
        self.assertEqual([], list(Path(paths[0]).parent.glob("*.tmp")))

    def test_ascii_installation_uses_existing_ca_file(self):
        source = self.root / "ascii.pem"
        source.write_bytes(b"test CA")
        with patch.object(tls_utils.certifi, "where", return_value=str(source)):
            self.assertEqual(str(source.resolve()), tls_utils.get_curl_ca_bundle())

    def test_unicode_cache_path_has_actionable_error(self):
        with patch.dict(tls_utils.os.environ, {"PAN_RELAY_CA_CACHE_DIR": str(self.root / "中文缓存")}):
            with self.assertRaisesRegex(RuntimeError, "PAN_RELAY_CA_CACHE_DIR"):
                tls_utils.get_curl_ca_bundle()

    def test_user_ca_bundle_is_preserved(self):
        custom = self.root / "custom.pem"
        custom.write_bytes(b"custom trust store")
        with patch.dict(tls_utils.os.environ, {"REQUESTS_CA_BUNDLE": str(custom)}):
            self.assertEqual(str(custom.resolve()), tls_utils.get_curl_ca_bundle())
