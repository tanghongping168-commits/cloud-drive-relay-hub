"""MAIN account credentials share the versioned account vault in the release."""
import json
import os

from src.services.credential_vault import CredentialVault
from src.utils.distribution_errors import DistributionError


def sealing_required():
    return os.environ.get("PAN_RELAY_RELEASE_CREDENTIALS") == "1"


def credential_payload(credential, extra_data):
    if isinstance(extra_data, str):
        extra_data = json.loads(extra_data) if extra_data else None
    if extra_data is not None and not isinstance(extra_data, dict):
        raise ValueError("账号凭证元数据格式无效")
    if not isinstance(credential, str):
        raise ValueError("账号凭证格式无效")
    payload = {"credential": credential, "extra_data": extra_data}
    if len(json.dumps(payload, ensure_ascii=True, separators=(",", ":"))) > 65536 - 28:
        raise ValueError("账号凭证体积超限")
    return payload


def read_main_payload(row, *, vault=None):
    if row["credential_key_version"] is not None:
        return (vault or CredentialVault.configured()).decrypt(row)
    if sealing_required():
        raise DistributionError("MAIN_CREDENTIAL_MIGRATION_REQUIRED", "总站凭证尚未加密迁移", 503)
    return {"credential": row["credential"], "extra_data": row["extra_data"]}


def plain_main_row(row):
    if row is None:
        return None
    payload = read_main_payload(row)
    if isinstance(payload["extra_data"], dict):
        payload["extra_data"] = json.dumps(payload["extra_data"], ensure_ascii=True)
    return {**row, **payload}


def stored_main_payload(account_id, generation, credential, extra_data, *, existing_version=None, vault=None):
    if not (sealing_required() or existing_version is not None or vault is not None):
        extra = json.dumps(extra_data, ensure_ascii=True) if isinstance(extra_data, dict) else extra_data
        return credential, extra, None
    vault = vault or CredentialVault.configured()
    payload = credential_payload(credential, extra_data)
    encrypted, version = vault.encrypt("MAIN", account_id, generation, payload)
    return encrypted, None, version
