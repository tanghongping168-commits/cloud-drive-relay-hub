"""Local upstream-security regressions; no application DB or live HTTP access."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from flask import Flask, session
import jwt
from requests.utils import get_netrc_auth


def segment(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def signed_token(header, payload, secret):
    message = segment(header) + "." + segment(payload)
    return message + "." + segment(hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest())


class DependencySecurityTests(unittest.TestCase):
    def test_dns_name_decompression_rejects_excessive_pointer_chains(self):
        import dns.exception
        import dns.name

        wire = bytearray(b"\x00")
        previous = 0
        for index in range(17):
            offset = len(wire)
            wire.extend((0xC000 | previous).to_bytes(2, "big"))
            previous = offset
            if index == 15:
                self.assertEqual((dns.name.root, 2), dns.name.from_wire(bytes(wire), offset))
        with self.assertRaises(dns.exception.DNSException):
            dns.name.from_wire(bytes(wire), previous)

    def test_session_membership_sets_vary_cookie_without_modifying_session(self):
        app = Flask(__name__)
        app.secret_key = secrets.token_hex(32)

        @app.get("/membership")
        def membership():
            return {"present": "operator" in session}

        client = app.test_client()
        with client.session_transaction() as current:
            current["operator"] = "synthetic-user"
        response = client.get("/membership")
        self.assertEqual({"present": True}, response.json)
        self.assertIn("Cookie", response.vary)
        self.assertNotIn("Set-Cookie", response.headers)

    def test_deep_jwt_header_is_a_catchable_auth_error_before_signature_verification(self):
        header = b'{"alg":"HS256","x":' + b"[" * 1200 + b"0" + b"]" * 1200 + b"}"
        token = segment(header) + ".e30.invalid"
        with self.assertRaises(jwt.InvalidTokenError):
            jwt.decode(token, "synthetic-strong-key-" + "x" * 32, algorithms=["HS256"])

    def test_signed_payload_parser_recursion_is_a_catchable_auth_error(self):
        secret = "synthetic-strong-key-" + "y" * 32
        payload = b'{"nested":' + b"[" * 1200 + b"0" + b"]" * 1200 + b"}"
        token = signed_token(b'{"alg":"HS256","typ":"JWT"}', payload, secret)
        # Patch only the payload parser, not api_jws's real header/signature path.
        with patch("jwt.api_jwt.json") as parser:
            parser.loads.side_effect = RecursionError("Synthetic parser exhaustion")
            with self.assertRaises(jwt.InvalidTokenError):
                jwt.decode(token, secret, algorithms=["HS256"])

    def test_real_deep_payload_is_preserved_or_raises_only_an_auth_error(self):
        secret = "synthetic-strong-key-" + "p" * 32
        payload = b'{"nested":' + b"[" * 1200 + b"0" + b"]" * 1200 + b"}"
        token = signed_token(b'{"alg":"HS256","typ":"JWT"}', payload, secret)
        try:
            result = jwt.decode(token, secret, algorithms=["HS256"])
        except jwt.InvalidTokenError:
            return
        current = result["nested"]
        for _ in range(1200):
            self.assertIsInstance(current, list)
            self.assertEqual(1, len(current))
            current = current[0]
        self.assertEqual(0, current)

    def test_original_admin_guard_returns_401_for_deep_header_without_running_business(self):
        from src.utils.auth_utils import token_required

        header = b'{"alg":"HS256","x":' + b"[" * 1200 + b"0" + b"]" * 1200 + b"}"
        token = segment(header) + ".e30.invalid"
        app, business = Flask(__name__), Mock(return_value={"should_not_run": True})
        app.testing = True
        app.add_url_rule("/api/private", "private", token_required(business))
        client = app.test_client()
        client.set_cookie("token", token)
        with patch("src.services.admin_auth_service.get_admin_auth_config") as config:
            response = client.get("/api/private")
        self.assertEqual(401, response.status_code)
        self.assertFalse(response.json["success"])
        business.assert_not_called()
        config.assert_not_called()

    def test_unknown_critical_jwt_header_is_rejected(self):
        secret = "synthetic-strong-key-" + "z" * 32
        header = b'{"alg":"HS256","crit":["unsupported"],"unsupported":true}'
        token = signed_token(header, b'{"sub":"operator"}', secret)
        with self.assertRaises(jwt.InvalidTokenError):
            jwt.decode(token, secret, algorithms=["HS256"])

    def test_existing_hs256_claims_and_signature_remain_compatible(self):
        secret = "synthetic-strong-key-" + "a" * 32
        payload = {"sub": "operator", "ver": "old-auth-version", "iat": int(time.time()) - 10,
                   "exp": int(time.time()) + 3600}
        token = signed_token(b'{"alg":"HS256","typ":"JWT"}', json.dumps(payload).encode(), secret)
        self.assertEqual(payload, jwt.decode(token, secret, algorithms=["HS256"]))
        with self.assertRaises(jwt.InvalidTokenError):
            jwt.decode(token, secret + "changed", algorithms=["HS256"])

    def test_netrc_uses_actual_hostname_not_userinfo_prefix(self):
        with tempfile.TemporaryDirectory(prefix="pan-netrc-regression-") as directory:
            path = Path(directory) / "synthetic-netrc"
            path.write_text("machine trusted.example login synthetic password dummy-not-a-secret\n", encoding="ascii")
            path.chmod(0o600)
            with patch.dict(os.environ, {"NETRC": str(path)}):
                self.assertEqual(("synthetic", "dummy-not-a-secret"), get_netrc_auth("https://trusted.example:443/"))
                self.assertIsNone(get_netrc_auth("https://trusted.example:443@untrusted.example/"))


if __name__ == "__main__":
    unittest.main()
