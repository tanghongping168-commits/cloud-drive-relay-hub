"""Choose which distribution providers may write or perform read-only recovery."""
import os

from src.db.distribution import DistributionError

TRANSFER_SETTING = "DISTRIBUTION_TRANSFER_APPROVED_CLOUDS"
RECOVERY_SETTING = "DISTRIBUTION_RECOVERY_APPROVED_CLOUDS"
RECOVERY_PLATFORMS = ("夸克网盘", "UC网盘", "阿里云盘", "迅雷网盘")


def _allowed(name, supported, settings, release):
    settings = os.environ if settings is None else settings
    if release is None:
        release = settings.get("PAN_RELAY_RELEASE_CREDENTIALS") == "1"
    value = settings.get(name, "" if release else ",".join(supported))
    if not isinstance(value, str):
        raise DistributionError("INSECURE_CONFIGURATION", "网盘开放范围配置不合法", 503)
    requested = [part.strip() for part in value.split(",")] if value.strip() else []
    if set(requested) - set(supported) or len(set(requested)) != len(requested):
        raise DistributionError("INSECURE_CONFIGURATION", "网盘开放范围包含不支持或重复的名称", 503)
    return tuple(name for name in supported if name in requested)


def approved_transfers(settings=None, *, release=None):
    from src.services.agent_account_service import PLATFORMS
    return _allowed(TRANSFER_SETTING, PLATFORMS, settings, release)


def approved_recovery(settings=None, *, release=None):
    return _allowed(RECOVERY_SETTING, RECOVERY_PLATFORMS, settings, release)
