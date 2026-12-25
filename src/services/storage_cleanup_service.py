import logging
import time
from typing import Any, Dict, Optional

from src.db.resources import (
    count_expired_resources,
    delete_resource_by_id,
    list_expired_resources,
)
from src.pan_operator import del_share
from src.services.system_config_service import get_storage_cleanup_config
from src.services.temp_share_service import cleanup_expired_temp_shares
from src.db.temp_shares import has_live_temp_reference
from src.utils.process_lock import resource_lock, object_lock_key

logger = logging.getLogger(__name__)


def cleanup_expired_resources(
    retention_days: Optional[int] = None,
    retention_minutes: Optional[int] = None,
    limit: int = 100,
    *,
    on_failure=None,
) -> int:
    """
    清理创建时间超过指定保留期的转存资源（物理删除网盘文件并清理数据库记录）
    """
    if retention_minutes is not None:
        expired_items = list_expired_resources(minutes=retention_minutes, limit=limit, strict=on_failure is not None)
        retention_desc = f"{retention_minutes}分钟"
    else:
        days_val = retention_days if retention_days is not None else 15
        expired_items = list_expired_resources(days=days_val, limit=limit, strict=on_failure is not None)
        retention_desc = f"{days_val}天"

    if not expired_items:
        return 0

    cleaned_count = 0
    logger.info(
        f"开始执行过期转存资源清理，扫描到 {len(expired_items)} 条待清理记录 (保留期: {retention_desc})..."
    )

    for item in expired_items:
        try:
            with resource_lock(object_lock_key(item.get("cloud_name"), item.get("account_id"), item.get("file_id"))):
                if has_live_temp_reference(item.get("file_id"), item.get("cloud_name"), item.get("account_id")):
                    continue
                cleaned = _cleanup_resource(item)
        except Exception as exc:
            logger.warning("无法锁定或核对过期资源 ID=%s (%s)", item.get("id"), type(exc).__name__)
            cleaned = 0
        cleaned_count += cleaned
        if not cleaned and on_failure:
            on_failure()

    logger.info(f"过期转存资源清理完成，共清理 {cleaned_count} 条记录")
    return cleaned_count


def _cleanup_resource(item):
    share_url = item.get("share_link")
    file_id = item.get("file_id")
    resource_id = item.get("id")
    cloud = item.get("cloud_name")
    account = item.get("account_id")
    if not del_share({"share_url": share_url, "file_id": file_id, "account_id": account,
                      "cloud_name": cloud, "delete_local": False}):
        logger.warning("网盘清理失败，保留过期资源待重试: ID=%s", resource_id)
        return 0
    from src.db.temp_shares import mark_temp_share_deleted_by_url_or_file
    mark_temp_share_deleted_by_url_or_file(url=share_url, file_id=file_id, account_id=account, cloud_name=cloud, strict=True)
    success, _, _ = delete_resource_by_id(resource_id)
    if not success:
        return 0
    logger.info("已清理过期资源 ID=%s", resource_id)
    return 1


def cleanup_all_storage(*, scope="all") -> Dict[str, Any]:
    """
    统一存储清理入口：按配置自动清理过期临时分享与过期转存资源
    """
    config = get_storage_cleanup_config()
    if not config.get("enabled", True):
        logger.info("存储自动清理策略已禁用，跳过本次执行。")
        return {
            "status": "disabled",
            "temp_shares_cleaned": 0,
            "resources_cleaned": 0,
            "executed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    limit = config.get("limit_per_run", 100)
    steps = {}

    def run_step(name, enabled, operation, **kwargs):
        step = {"cleaned": 0, "failures": 0, "status": "skipped"}
        steps[name] = step
        if not enabled:
            return

        def failed_item():
            step["failures"] += 1

        try:
            step["cleaned"] = operation(limit=limit, on_failure=failed_item, **kwargs)
        except Exception as exc:
            logger.error("存储清理步骤 %s 未完成 (%s)", name, type(exc).__name__)
            failed_item()
        step["status"] = ("partial" if step["cleaned"] else "failed") if step["failures"] else "success"

    run_step("temp_shares", config.get("clean_temp_shares", True), cleanup_expired_temp_shares)
    run_step("resources", scope == "all" and config.get("clean_old_resources", True), cleanup_expired_resources,
             retention_days=config.get("retention_days", 15), retention_minutes=config.get("retention_minutes"))
    temp_cleaned, res_cleaned = (steps[name]["cleaned"] for name in ("temp_shares", "resources"))
    failures = sum(step["failures"] for step in steps.values())
    result = {
        "status": ("partial" if temp_cleaned + res_cleaned else "failed") if failures else "success",
        "temp_shares_cleaned": temp_cleaned,
        "resources_cleaned": res_cleaned,
        "steps": steps,
        "executed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    logger.info(f"统一存储清理任务执行完毕: {result}")
    return result


def get_storage_stats() -> Dict[str, Any]:
    """获取当前存储概览统计信息"""
    config = get_storage_cleanup_config()
    retention_minutes = config.get("retention_minutes")
    if retention_minutes is not None:
        expired_res_count = count_expired_resources(minutes=retention_minutes)
    else:
        retention_days = config.get("retention_days", 15)
        expired_res_count = count_expired_resources(days=retention_days)

    return {
        "config": config,
        "expired_resources_count": expired_res_count,
    }
