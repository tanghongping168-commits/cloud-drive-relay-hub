"""Versioned AES-GCM envelopes, bound to owner, row and credential generation."""
import base64
from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
import os
import re

from Crypto.Cipher import AES
from flask import current_app, has_app_context

from src.db.distribution import DistributionError

_private = ContextVar("private_agent_cloud_operation", default=False)


class _PrivateCloudFilter(logging.Filter):
    def filter(self, record):
        # Existing adapters may log full provider responses, including tokens.
        return not _private.get()


_filter = _PrivateCloudFilter()


@contextmanager
def private_cloud_operation():
    for module in ("aliyun", "baidu", "caiyun", "guangya", "quark", "uc", "wukong", "xunlei"):
        logging.getLogger(f"src.clients.{module}_client").addFilter(_filter)
    logging.getLogger("src.services.account_pool_manager").addFilter(_filter)
    logging.getLogger("urllib3.connectionpool").addFilter(_filter)
    token = _private.set(True)
    try:
        yield
    finally:
        _private.reset(token)


class CredentialVault:
    def __init__(self, keys, active):
        try:
            if isinstance(keys, str):
                keys = json.loads(keys)
            if not isinstance(keys, dict) or not 1 <= len(keys) <= 16:
                raise ValueError()
            self.keys = {}
            for version, encoded in keys.items():
                if not isinstance(version, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", version):
                    raise ValueError()
                if not isinstance(encoded, str):
                    raise ValueError()
                value = base64.b64decode(encoded, validate=True)
                if len(value) != 32:
                    raise ValueError()
                self.keys[version] = value
            if not isinstance(active, str) or active not in self.keys:
                raise ValueError()
            self.active = active
        except (ValueError, TypeError, UnicodeError) as exc:
            raise DistributionError("CREDENTIAL_KEYS_UNAVAILABLE", "网盘凭证加密配置尚未完成", 503) from exc

    @classmethod
    def configured(cls):
        def setting(name):
            return current_app.config.get(name, "") if has_app_context() else os.getenv(name, "")
        return cls(setting("DISTRIBUTION_CREDENTIAL_KEYS"), setting("DISTRIBUTION_CREDENTIAL_ACTIVE_KEY"))

    @staticmethod
    def _aad(tenant_id, account_id, generation, version):
        return json.dumps(["agent-credential-v1", tenant_id, account_id, generation, version],
                          separators=(",", ":"), ensure_ascii=True).encode("ascii")

    def encrypt(self, tenant_id, account_id, generation, payload):
        nonce = os.urandom(12)
        cipher = AES.new(self.keys[self.active], AES.MODE_GCM, nonce=nonce, mac_len=16)
        cipher.update(self._aad(tenant_id, account_id, generation, self.active))
        raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        encrypted, tag = cipher.encrypt_and_digest(raw)
        return "ag1:" + base64.b64encode(nonce + tag + encrypted).decode("ascii"), self.active

    def decrypt(self, row):
        try:
            version = row["credential_key_version"]
            envelope = row["credential"]
            if version not in self.keys or not isinstance(envelope, str) or not envelope.startswith("ag1:"):
                raise ValueError()
            raw = base64.b64decode(envelope[4:], validate=True)
            if not 29 <= len(raw) <= 65536:
                raise ValueError()
            cipher = AES.new(self.keys[version], AES.MODE_GCM, nonce=raw[:12], mac_len=16)
            cipher.update(self._aad(row["tenant_id"], row["id"], row["credential_generation"], version))
            result = json.loads(cipher.decrypt_and_verify(raw[28:], raw[12:28]))
            if (not isinstance(result, dict) or set(result) != {"credential", "extra_data"}
                    or not isinstance(result["credential"], str)
                    or (result["extra_data"] is not None and not isinstance(result["extra_data"], dict))):
                raise ValueError()
            return result
        except (ValueError, KeyError, TypeError, UnicodeError) as exc:
            raise DistributionError("CREDENTIAL_UNAVAILABLE", "该账号凭证不可用，请联系总站检查加密配置", 503) from exc
