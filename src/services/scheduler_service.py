import atexit
import json
import logging
import os
from datetime import timedelta

from apscheduler.schedulers.background import BackgroundScheduler

from src.db import storage_cleanup_jobs
from src.db.system_configs import get_config_value, set_config_value
from src.services.resource_health_service import scheduled_resource_health_audit_job
from src.services.storage_cleanup_service import cleanup_all_storage
from src.services.system_config_service import get_storage_cleanup_config
from src.services.temp_share_service import cleanup_expired_temp_shares
from src.utils.process_lock import resource_lock

logger = logging.getLogger(__name__)

_scheduler = None
_leadership = None


def stop_scheduler():
    global _scheduler, _leadership
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
    if _leadership is not None:
        _leadership.__exit__(None, None, None)
        _leadership = None


def scheduled_temp_cleanup_job():
    config = get_storage_cleanup_config()
    if config.get("enabled", True) and config.get("clean_temp_shares", True):
        try:
            with resource_lock("main-storage-cleanup", timeout=0):
                return cleanup_expired_temp_shares(limit=config.get("limit_per_run", 100))
        except TimeoutError:
            pass
    return 0


def _get_cleanup_trigger_kwargs(config: dict) -> tuple:
    unit = str(config.get("cleanup_interval_unit", "hours")).strip().lower()
    val = config.get("cleanup_interval_value")
    if val is None:
        val = config.get("auto_cleanup_interval_hours", 12)
        unit = "hours"
    # Match the existing UI's upper bound, including values previously saved via the API.
    val = min(9999, int(val))

    if unit == "minutes":
        mins = max(15, val)
        return {"minutes": mins}, f"每 {mins} 分钟"
    elif unit == "days":
        days = max(1, val)
        return {"days": days}, f"每 {days} 天"
    else:
        hours = max(1, val)
        return {"hours": hours}, f"每 {hours} 小时"


def scheduled_storage_cleanup():
    try:
        with resource_lock("main-storage-cleanup", timeout=0):
            cleanup_all_storage()
    except TimeoutError:
        return


def run_requested_storage_cleanup():
    try:
        with resource_lock("main-storage-cleanup", timeout=0):
            claim = storage_cleanup_jobs.claim()
            if claim is None:
                return
            sequence, scope = claim
            try:
                result = cleanup_all_storage(scope=scope)
            except Exception as exc:
                logger.error("手动存储清理未完成 (%s)", type(exc).__name__)
                result = {"status": "failed", "steps": {}}
            storage_cleanup_jobs.finish(sequence, result)
    except TimeoutError:
        return


def reload_storage_cleanup_job(scheduler, *, acknowledge=False):
    """Apply changed DB intervals on the process that owns the APScheduler job."""
    trigger_kwargs, description = _get_cleanup_trigger_kwargs(get_storage_cleanup_config())
    interval = timedelta(**trigger_kwargs)
    job = scheduler.get_job("cleanup_all_storage")
    if job.trigger.interval != interval:
        scheduler.reschedule_job(job.id, trigger="interval", **trigger_kwargs)
        acknowledge = True
    effective = {"seconds": int(interval.total_seconds())}
    if acknowledge or applied_storage_cleanup_interval() != effective:
        if set_config_value("storage_cleanup_applied_interval", effective):
            logger.info("已采用存储定时清理计划: %s", description)


def applied_storage_cleanup_interval():
    try:
        data = json.loads(get_config_value("storage_cleanup_applied_interval") or "null")
    except (TypeError, ValueError):
        return None
    if isinstance(data, dict) and type(data.get("seconds")) is int and data["seconds"] > 0:
        return {"seconds": data["seconds"]}
    return None


def start_scheduler():
    global _scheduler, _leadership

    if _scheduler is not None:
        return _scheduler

    if os.environ.get("WERKZEUG_RUN_MAIN") == "false":
        return None

    lease = resource_lock("scheduler-leader", timeout=0)
    try:
        lease.__enter__()
    except TimeoutError:
        logger.info("另一进程正在运行定时任务")
        return None
    _leadership = lease
    atexit.register(stop_scheduler)

    scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    scheduler.add_job(
        scheduled_temp_cleanup_job,
        trigger="interval",
        minutes=30,
        id="cleanup_expired_temp_shares",
        max_instances=1,
        replace_existing=True,
    )

    config = get_storage_cleanup_config()
    trigger_kwargs, desc = _get_cleanup_trigger_kwargs(config)
    scheduler.add_job(
        scheduled_storage_cleanup,
        trigger="interval",
        **trigger_kwargs,
        id="cleanup_all_storage",
        max_instances=1,
        replace_existing=True,
    )

    # 每日自动执行一次入库资源全盘巡检与测活更新
    scheduler.add_job(
        scheduled_resource_health_audit_job,
        trigger="interval",
        hours=24,
        id="audit_resources_health",
        max_instances=1,
        replace_existing=True,
    )

    # 每日自动执行一次多网盘账号池凭证保活与续期任务
    scheduler.add_job(
        scheduled_account_keepalive_job,
        trigger="interval",
        hours=24,
        id="keepalive_cloud_accounts",
        max_instances=1,
        replace_existing=True,
    )
    scheduler.add_job(reload_storage_cleanup_job, trigger="interval", seconds=10,
                      args=[scheduler], id="refresh_storage_cleanup_schedule", max_instances=1, coalesce=True)
    scheduler.add_job(run_requested_storage_cleanup, trigger="interval", seconds=10,
                      id="manual_storage_cleanup", max_instances=1, coalesce=True)

    scheduler.start()
    reload_storage_cleanup_job(scheduler, acknowledge=True)
    logger.info(f"定时任务已启动: 每30分钟清理过期动态分享, {desc}清理存储, 每24小时执行资源健康巡检与多账号保活")
    _scheduler = scheduler
    return _scheduler


def scheduled_account_keepalive_job():
    """每日对多账号池中依赖 Token 自动轮转的账号执行保活与自检"""
    try:
        from src.services.account_pool_manager import AccountPoolManager
        res = AccountPoolManager.get_instance().keepalive_all_accounts()
        logger.info(f"多网盘账号定时保活完成: {res}")
    except Exception as exc:
        logger.error(f"多网盘账号定时保活异常: {exc}")

