"""No DNS or sockets: public numeric addresses are not the same as is_global."""
import ipaddress
import unittest
from unittest.mock import patch

from src.utils.network_utils import public_unicast_address


class PublicUnicastTests(unittest.TestCase):
    def test_normal_ipv4_and_ipv6_addresses_are_normalized_without_dns(self):
        with patch("socket.getaddrinfo", side_effect=AssertionError("No DNS allowed")):
            self.assertEqual("8.8.8.8", str(public_unicast_address("8.8.8.8")))
            self.assertEqual("2606:4700:4700::1111", str(public_unicast_address("2606:4700:4700:0:0:0:0:1111")))

    def test_private_reserved_multicast_local_and_shared_addresses_are_rejected(self):
        for value in ("0.0.0.0", "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
                      "100.64.0.1", "192.0.2.1", "198.51.100.1", "203.0.113.1", "224.0.0.1", "240.0.0.1", "255.255.255.255",
                      "::", "::1", "fc00::1", "fe80::1", "fec0::1", "2001:db8::1", "ff02::1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                public_unicast_address(value)

    def test_mapped_transition_and_scoped_ipv6_are_rejected(self):
        for value in ("::ffff:8.8.8.8", "::ffff:127.0.0.1", "2002:0808:0808::1", "2001:0000:4136:e378:8000:63bf:3fff:fdd2",
                      "2606:4700:4700::1111%eth0", "2606:4700:4700::1111%1", "64:ff9b::7f00:1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                public_unicast_address(value)

    def test_deprecated_ipv4_transition_relay_block_is_rejected_without_blocking_neighbors(self):
        for value in ("192.88.99.0", "192.88.99.1", "192.88.99.2", "192.88.99.255"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                public_unicast_address(value)
        for value in ("192.88.98.1", "192.88.100.1"):
            self.assertEqual(value, str(public_unicast_address(value)))

    def test_only_literal_strings_not_integer_packed_or_hostname_inputs_are_accepted(self):
        for value in (None, True, 134744072, b"\x08\x08\x08\x08", ipaddress.ip_address("8.8.8.8"),
                      "", " 8.8.8.8", "8.8.8.8 ", "008.8.8.8", "example.com", "https://8.8.8.8", "8.8.8.8:443", "x" * 65):
            with self.subTest(value=value), self.assertRaises(ValueError):
                public_unicast_address(value)
