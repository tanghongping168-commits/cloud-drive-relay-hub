import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from src.db.accounts import (
    create_account,
    delete_account,
    get_account_by_id,
    get_accounts_by_cloud,
    get_all_accounts,
    rotate_main_credential,
    update_account,
)
from src.db.main_credentials import sealing_required

logger = logging.getLogger(__name__)


def get_all_cookies() -> List[Dict[str, Any]]:
    """Internal compatibility projection for the MAIN account pool."""
    accounts = sorted(get_all_accounts(), key=lambda row: (row["priority"], row["updated_at"] or ""))
    return [
        {**{key: row[key] for key in ("id", "cloud_name", "account_name", "is_active", "is_valid")},
         "cookie": row["credential"], "created_at": str(row["created_at"]), "updated_at": str(row["updated_at"])}
        for row in accounts
    ]


def _preferred_account(cloud_name):
    accounts = get_accounts_by_cloud(cloud_name, only_active=True, only_valid=False)
    return next((row for row in accounts if row["is_valid"]), accounts[0] if accounts else None)


def get_cookie_by_cloud_name(cloud_name: str) -> Optional[str]:
    account = _preferred_account(cloud_name)
    return account["credential"] or None if account else None


def save_cookie(cloud_name: str, cookie: str) -> Tuple[bool, str]:
    account = _preferred_account(cloud_name)
    if account:
        data = {"credential": cookie}
        if account["credential"] != cookie:
            data["extra_data"] = None
            if sealing_required():
                data.update(is_valid=0, invalid_reason="")
        success = update_account(account["id"], data, expected_generation=account["credential_generation"])
    else:
        success = bool(create_account({"cloud_name": cloud_name, "account_name": f"{cloud_name}-主号",
                                       "credential": cookie, "is_active": 1, "is_valid": int(not sealing_required())}))
    return success, "云盘凭证保存成功" if success else "云盘凭证保存失败"


def delete_cookie(cloud_name: str) -> Tuple[bool, str]:
    accounts = get_accounts_by_cloud(cloud_name, only_active=False, only_valid=False)
    success = bool(accounts and delete_account(accounts[0]["id"]))
    return success, "云盘凭证删除成功" if success else "云盘凭证删除失败"


def update_xunlei_refresh_token(new_refresh_token: str, account_id=None, old_refresh_token=None) -> bool:
    """Legacy rotation, fenced against the exact MAIN snapshot."""
    if not new_refresh_token or not new_refresh_token.strip() or sealing_required():
        return False

    if account_id is None:
        candidates = get_accounts_by_cloud("迅雷网盘")
        if len(candidates) != 1:
            return False
        account_id = candidates[0]["id"]
    account = get_account_by_id(account_id)
    if not account or account["cloud_name"] != "迅雷网盘" or not account["credential"]:
        return False

    def as_dict(raw):
        try:
            value = json.loads(raw or "{}")
            return value if isinstance(value, dict) else {}
        except ValueError:
            return {}

    credential = as_dict(account["credential"])
    extra = as_dict(account["extra_data"])
    current = extra.get("refresh_token") or credential.get("refresh_token") or account["credential"]
    if old_refresh_token is not None and current != old_refresh_token:
        return False
    if current == new_refresh_token.strip():
        return True
    credential["refresh_token"] = new_refresh_token.strip()
    extra.pop("refresh_token", None)
    success = rotate_main_credential(account, json.dumps(credential, ensure_ascii=False), extra, advance_generation=True)
    if success:
        logger.info("已持久化更新迅雷网盘凭证")
    return success
