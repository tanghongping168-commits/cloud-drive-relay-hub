import logging
from typing import Dict

from src.db.resources import delete_by_file_id, delete_by_share_link
from src.db.temp_shares import (
    create_temp_share_record,
    get_active_temp_share,
    list_expired_temp_shares,
    mark_temp_share_deleted,
    touch_temp_share,
    renew_temp_share, has_live_temp_reference, get_expired_temp_share,
)
from src.pan_operator import create_share, del_share, get_and_validate_credential
from src.utils.netdisk_utils import match_netdisk_link, share_request_key
from src.utils.process_lock import resource_lock, object_lock_key

logger = logging.getLogger(__name__)

TEMP_SHARE_EXPIRE_HOURS = 6
SUPPORTED_DYNAMIC_NETDISKS = {
    "百度网盘": "baidu",
    "夸克网盘": "quark",
    "阿里云盘": "aliyun",
    "UC网盘": "uc",
    "迅雷网盘": "xunlei",
    "光鸭云盘": "guangya",
    "悟空网盘": "wukong",
    "移动云盘": "caiyun",
}


def resolve_view_url(title: str, original_url: str, netdisk_name: str = "") -> Dict[str, str]:
    resolved_netdisk_name = netdisk_name or match_netdisk_link(original_url)
    fallback = {
        "url": original_url,
        "mode": "original",
        "netdisk_name": resolved_netdisk_name,
    }

    save_to_key = SUPPORTED_DYNAMIC_NETDISKS.get(resolved_netdisk_name)
    if not save_to_key:
        return fallback

    from src.services.system_config_service import (
        get_frontend_link_mode,
        get_allowed_dynamic_transfer_netdisks,
    )
    if get_frontend_link_mode() != "view":
        return fallback

    if resolved_netdisk_name not in get_allowed_dynamic_transfer_netdisks():
        return fallback

    try:
        with resource_lock("temp-share:" + resolved_netdisk_name + ":" + share_request_key(original_url)):
            return _resolve_locked(title, original_url, resolved_netdisk_name, save_to_key, fallback)
    except TimeoutError:
        return fallback


def _resolve_locked(title, original_url, resolved_netdisk_name, save_to_key, fallback):
    from src.services.system_config_service import get_storage_cleanup_config
    cleanup_cfg = get_storage_cleanup_config()
    expire_minutes = max(30, int(cleanup_cfg.get("retention_minutes", TEMP_SHARE_EXPIRE_HOURS * 60)))
    active_record = get_active_temp_share(original_url, resolved_netdisk_name, include_expired=True)
    if active_record:
        with resource_lock(object_lock_key(resolved_netdisk_name, active_record.get("account_id"), active_record["file_id"])):
            if renew_temp_share(active_record["id"], expire_minutes):
                return {"url": active_record["temp_share_url"], "mode": "temp_share", "netdisk_name": resolved_netdisk_name}

    from src.services.account_pool_manager import AccountPoolManager
    if not AccountPoolManager.get_instance().get_candidate_accounts(resolved_netdisk_name):
        return fallback

    share_result = create_share(
        {
            "share_url": original_url,
            "title": title,
            "name": title,
            "cloud_name": resolved_netdisk_name,
            "remark": f"转存自: {original_url}",
            "save_to_netdisk": {save_to_key: True},
        }
    )

    if not share_result:
        return fallback

    new_share_url = share_result.get("share_url") or share_result.get("share_link")
    file_id = share_result.get("file_id")
    if not new_share_url or not file_id:
        return fallback

    account_id = share_result.get("account_id")

    try:
        with resource_lock(object_lock_key(resolved_netdisk_name, account_id, file_id)):
            if share_result.get("reused"):
                from src.db.resources import get_resource_by_share_link
                if not get_resource_by_share_link(new_share_url):
                    return fallback
            record_id = create_temp_share_record(
                original_url=original_url, title=title, cloud_name=resolved_netdisk_name,
                temp_share_url=new_share_url, file_id=file_id,
                expires_in_minutes=expire_minutes, account_id=account_id,
            )
    except Exception as exc:
        logger.error("临时分享登记失败，将撤销新副本: %s", exc)
        record_id = None

    if not record_id:
        # create_share 已持久化 resources；登记失败时撤销新副本，失败则写入独立重试日志。
        if not share_result.get("reused"):
            payload = {"share_url": new_share_url, "file_id": file_id,
                       "cloud_name": resolved_netdisk_name, "account_id": account_id}
            try:
                deleted = del_share(payload)
            except Exception:
                deleted = False
            if not deleted:
                from src.services.cleanup_recovery_service import enqueue_cleanup
                enqueue_cleanup(payload)
        return fallback

    return {
        "url": new_share_url,
        "mode": "temp_share",
        "netdisk_name": resolved_netdisk_name,
    }


def cleanup_expired_temp_shares(limit: int = 50, *, on_failure=None) -> int:
    expired_records = list_expired_temp_shares(limit=limit, strict=on_failure is not None)
    from src.services.cleanup_recovery_service import retry_pending_cleanup
    cleaned_count = retry_pending_cleanup(limit, on_failure=on_failure)

    for record in expired_records:
        try:
            share_key = "temp-share:" + record.get("cloud_name", "") + ":" + share_request_key(record["original_url"])
            object_key = object_lock_key(record.get("cloud_name"), record.get("account_id"), record.get("file_id"))
            with resource_lock(share_key), resource_lock(object_key):
                current = get_expired_temp_share(record["id"], strict=on_failure is not None)
                if current is None:
                    continue
                cleaned = _cleanup_record(current)
        except Exception as exc:
            logger.warning("无法清理过期临时分享 ID=%s (%s)", record.get("id"), type(exc).__name__)
            cleaned = 0
        cleaned_count += cleaned
        if not cleaned and on_failure:
            on_failure()

    if cleaned_count:
        logger.info(f"本次清理过期临时分享及关联资源数量: {cleaned_count}")
    return cleaned_count


def _cleanup_record(record):
    temp_url = record.get("temp_share_url")
    file_id = record.get("file_id")
    account_id = record.get("account_id")
    cloud_name = record.get("cloud_name")
    if has_live_temp_reference(file_id, cloud_name, account_id, exclude_id=record["id"]):
        return int(mark_temp_share_deleted(record["id"]))
    if not del_share({"share_url": temp_url, "file_id": file_id, "cloud_name": cloud_name,
                      "account_id": account_id, "delete_local": False}):
        logger.warning("过期分享删除失败，保留记录待重试: id=%s", record["id"])
        return 0
    if not mark_temp_share_deleted(record["id"]):
        return 0
    if temp_url:
        delete_by_share_link(temp_url)
    if file_id:
        delete_by_file_id(file_id, account_id=account_id, cloud_name=cloud_name)
    return 1
