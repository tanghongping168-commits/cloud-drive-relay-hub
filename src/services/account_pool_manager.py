import json
import logging
import threading
from typing import Any, Dict, List, Optional, Tuple, Type

from src.clients import (
    AliyunPanClient,
    BaiduPanClient,
    CaiyunPanClient,
    GuangyaPanClient,
    QuarkPanClient,
    UcPanClient,
    WukongPanClient,
    XunleiPanClient,
)
from src.db.accounts import (
    get_account_by_id,
    get_accounts_by_cloud,
    record_account_keepalive,
    record_account_transfer,
    update_account,
    rotate_main_credential,
    update_account_space,
    update_account_status,
)

logger = logging.getLogger(__name__)


def _aliyun_refresh_token(credential, extra_data=None):
    """Read the same effective token for the factory and lease-bound CAS."""
    extra = json.loads(extra_data) if isinstance(extra_data, str) and extra_data else extra_data
    if isinstance(extra, dict) and "refresh_token" in extra:
        token = extra["refresh_token"]
    else:
        value = json.loads(credential) if isinstance(credential, str) and credential.lstrip().startswith("{") else credential
        token = value.get("refresh_token") if isinstance(value, dict) else value
    if (not isinstance(token, str) or not 1 <= len(token.strip()) <= 16384 or not token.strip().isascii()
            or any(ord(c) < 33 or ord(c) > 126 for c in token.strip())):
        raise ValueError("阿里云盘凭证格式无效")
    return token.strip()


def _aliyun_rotated_fields(credential, extra_data, old_token, new_token):
    if _aliyun_refresh_token(credential, extra_data) != old_token:
        raise ValueError("阿里云盘凭证已更新")
    extra = json.loads(extra_data) if isinstance(extra_data, str) and extra_data else extra_data
    if isinstance(extra, dict) and "refresh_token" in extra:
        extra = {**extra, "refresh_token": new_token}
    elif credential.lstrip().startswith("{"):
        credential = json.dumps({**json.loads(credential), "refresh_token": new_token}, ensure_ascii=True)
    else:
        credential = new_token
    return credential, extra

# 云盘名称与客户端映射关系
CLOUD_CLIENT_MAP: Dict[str, Type] = {
    "夸克网盘": QuarkPanClient,
    "百度网盘": BaiduPanClient,
    "阿里云盘": AliyunPanClient,
    "UC网盘": UcPanClient,
    "迅雷网盘": XunleiPanClient,
    "光鸭云盘": GuangyaPanClient,
    "悟空网盘": WukongPanClient,
    "移动云盘": CaiyunPanClient,
}


def _parse_xunlei_credential_dict(raw_credential: str, extra_data: Optional[str] = None) -> Dict[str, str]:
    """解析迅雷网盘凭据"""
    result = {
        "refresh_token": "",
        "captcha_sign": "",
        "user_id": "",
        "client_id": "",
        "device_id": "",
    }
    # 优先检查 extra_data
    if extra_data:
        try:
            extra = json.loads(extra_data) if isinstance(extra_data, str) else extra_data
            if isinstance(extra, dict):
                for k in result.keys():
                    if extra.get(k):
                        result[k] = str(extra[k]).strip()
        except Exception:
            pass

    # 其次检查 credential 字段
    if raw_credential:
        try:
            parsed = json.loads(raw_credential)
            if isinstance(parsed, dict):
                for k in result.keys():
                    if parsed.get(k) and not result[k]:
                        result[k] = str(parsed[k]).strip()
        except Exception:
            if not result["refresh_token"]:
                result["refresh_token"] = raw_credential.strip()

    return result


class AccountPoolManager:
    """
    网盘多账号池管理与智能调度器。
    支持同网盘多账号优先级管理、容量过滤、加权轮询分流、故障自动转移以及定期保活。
    """

    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super(AccountPoolManager, cls).__new__(cls)
                cls._instance._rr_indices = {}  # cloud_name -> int (用于同优先级账号轮询)
                cls._instance._rr_lock = threading.Lock()
            return cls._instance

    @classmethod
    def get_instance(cls) -> "AccountPoolManager":
        if cls._instance is None:
            cls._instance = AccountPoolManager()
        return cls._instance

    def create_client_for_account(self, account: Dict[str, Any]) -> Optional[Any]:
        """
        根据账号记录实例化对应的网盘客户端对象。
        """
        cloud_name = account.get("cloud_name")
        client_cls = CLOUD_CLIENT_MAP.get(cloud_name)
        if not client_cls:
            logger.error(f"不支持的网盘平台: {cloud_name}")
            return None

        credential = account.get("credential", "")
        extra_data = account.get("extra_data")

        try:
            if cloud_name == "迅雷网盘":
                cred_dict = _parse_xunlei_credential_dict(credential, extra_data)
                if not cred_dict.get("refresh_token"):
                    logger.error(f"迅雷账号(id={account.get('id')})缺少 refresh_token")
                    return None
                client = client_cls(cred_dict)
                client.account_id = account.get("id")
                client.expected_provider_subject = account.get("provider_subject")
                return client
            elif cloud_name == "阿里云盘":
                client = client_cls(_aliyun_refresh_token(credential, extra_data))
                client.expected_provider_subject = account.get("provider_subject")
                return client
            else:
                return client_cls(credential.strip())
        except Exception as exc:
            logger.error(f"实例化网盘客户端异常 (cloud={cloud_name}, account_id={account.get('id')}): {exc}")
            return None

    def get_client_by_account_id(self, account_id: int) -> Optional[Any]:
        """
        按 account_id 查询并实例化客户端（常用于按账号精准清理删除过期分享）。
        """
        account = get_account_by_id(account_id)
        if not account:
            return None
        return self.create_client_for_account(account)

    def get_candidate_accounts(
        self, cloud_name: str, min_left_space_bytes: int = 0
    ) -> List[Dict[str, Any]]:
        """
        获取指定平台所有符合条件（激活、有效、剩余空间足够）的可用候选账号列表。
        """
        accounts = get_accounts_by_cloud(cloud_name, only_active=True, only_valid=True)
        if not accounts:
            return []

        required = max(1, min_left_space_bytes)
        return [acc for acc in accounts
                if (acc.get("total_space_bytes", 0) <= 0 and acc.get("left_space_bytes", 0) <= 0)
                or acc.get("left_space_bytes", 0) >= required]

    def select_account_for_transfer(
        self, cloud_name: str, min_left_space_bytes: int = 0
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Any]]:
        """
        调度选取一个最适合进行转存的账号并返回 (account, client)。
        调度策略：
        1. 过滤有效且空间充裕的账号池；
        2. 按 priority (优先级，越小越优先) 分组；
        3. 同一优先级内采用 Round-Robin (轮询) 平摊并发与风控压力。
        4. 若无多账号池配置，平滑回退至单凭据配置。
        """
        candidates = self.get_candidate_accounts(cloud_name, min_left_space_bytes)

        if candidates:
            # 找到最高优先级 (min priority)
            top_priority = min(acc.get("priority", 0) for acc in candidates)
            top_group = [acc for acc in candidates if acc.get("priority", 0) == top_priority]

            # 轮询选择
            with self._rr_lock:
                weights = [max(1, int(acc.get("weight", 10))) for acc in top_group]
                total_weight = sum(weights)
                idx = self._rr_indices.get(cloud_name, 0) % total_weight
                self._rr_indices[cloud_name] = (idx + 1) % total_weight
                for selected_account, weight in zip(top_group, weights):
                    if idx < weight:
                        break
                    idx -= weight

            client = self.create_client_for_account(selected_account)
            if client:
                return selected_account, client

            # 如果当前选中的账号创建客户端失败，尝试备选账号
            for fallback_acc in candidates:
                if fallback_acc.get("id") == selected_account.get("id"):
                    continue
                client = self.create_client_for_account(fallback_acc)
                if client:
                    return fallback_acc, client

        return None, None

    def report_success(self, account_id: Optional[int], used_delta_bytes: int = 0):
        """
        上报一次转存成功，更新账号使用计数与容量。
        """
        if not account_id:
            return
        record_account_transfer(account_id)
        if used_delta_bytes > 0:
            account = get_account_by_id(account_id)
            if account and account.get("left_space_bytes", 0) > 0:
                new_used = account.get("used_space_bytes", 0) + used_delta_bytes
                update_account_space(
                    account_id,
                    total_space=account.get("total_space_bytes", 0),
                    used_space=new_used,
                )

    def report_failure(self, account_id: Optional[int], error_msg: str, is_fatal: bool = False):
        """
        上报账号操作异常。若为严重凭据失效或被封控，自动将 is_valid 标记为 0。
        """
        if not account_id:
            return
        logger.warning(f"账号池上报失败 (account_id={account_id}, fatal={is_fatal}): {error_msg}")
        if is_fatal:
            update_account_status(account_id, is_valid=False, invalid_reason=error_msg)
        else:
            update_account_status(account_id, is_valid=True, invalid_reason=f"最近偶发警告: {error_msg}")

    def inspect_and_refresh_account(self, account_id: int) -> Tuple[bool, str, Dict[str, Any]]:
        """
        主动自检账号有效性并自动更新空间配额与用户名。
        """
        account = get_account_by_id(account_id)
        if not account:
            return False, "账号不存在", {}

        if account["cloud_name"] in {"阿里云盘", "迅雷网盘"}:
            from src.db.connection import db_cursor
            from src.db.distribution import DistributionError
            from src.services.agent_account_service import inspect_account
            from src.utils.process_lock import resource_lock
            with db_cursor() as cursor:
                cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_account_leases'")
                has_leases = bool(cursor.fetchone())
            try:
                if has_leases and account["is_active"]:
                    result = inspect_account("MAIN", account_id, "main-keepalive", main=True)
                    return result["verified"], result["message"], result["info"]
                with resource_lock(f"main-keepalive:{account_id}", timeout=1):
                    latest = get_account_by_id(account_id)
                    if not latest or (has_leases and latest["is_active"]):
                        return False, "账号状态已变更，请重新检测", {}
                    return self._inspect_legacy_account(latest)
            except DistributionError as exc:
                return False, exc.message, {}
            except TimeoutError:
                return False, "账号正在检测，请稍后重试", {}
        return self._inspect_legacy_account(account)

    def _inspect_legacy_account(self, account):
        account_id = account["id"]
        generation = account["credential_generation"]
        client = self.create_client_for_account(account)
        if not client:
            update_account(account_id, {"is_valid": 0, "invalid_reason": "初始化客户端失败，凭证格式错误"},
                           expected_generation=generation)
            return False, "初始化客户端失败", {}

        cloud_name = account.get("cloud_name")
        info = {
            "username": account.get("username") or "",
            "total_space_bytes": account.get("total_space_bytes", 0),
            "used_space_bytes": account.get("used_space_bytes", 0),
            "left_space_bytes": account.get("left_space_bytes", 0),
            "vip_status": account.get("vip_status", 0),
        }

        try:
            verified = False
            live_info = {}
            # 1. 针对不同客户端的专项刷新与校验
            if cloud_name == "阿里云盘":
                if hasattr(client, "_refresh_access_token"):
                    def persist_rotation(new, old):
                        subject = client.authenticated_user_id
                        if not subject or (account.get("provider_subject") and subject != account["provider_subject"]):
                            return False
                        credential, extra = _aliyun_rotated_fields(account["credential"], account["extra_data"], old, new)
                        return rotate_main_credential(account, credential, extra)

                    client.credential_update_handler = persist_rotation
                    client._refresh_access_token(force=True)
                    verified = bool(client.access_token)

            elif cloud_name == "迅雷网盘":
                if hasattr(client, "_get_access_token"):
                    token = client._get_access_token()
                    if not token:
                        raise ValueError("迅雷 refresh_token 已过期或无效，请重新授权")
                    verified = True
                    # 客户端已按 account_id 和旧版本完成凭据轮换，不能再用旧快照覆盖。

            elif cloud_name == "光鸭云盘":
                if hasattr(client, "_get_access_token"):
                    token = client._get_access_token()
                    if not token:
                        raise ValueError("光鸭云盘 Token 已过期或无效，请重新授权")
                    verified = True

            # 2. 获取实时用户信息与空间容量配额
            if hasattr(client, "get_user_and_space_info"):
                live_info = client.get_user_and_space_info()
                if live_info:
                    verified = verified or bool(live_info.get("username") or live_info.get("total_space_bytes", 0) > 0 or live_info.get("authenticated") is True)
                    if live_info.get("username"):
                        info["username"] = live_info["username"]
                    if live_info.get("total_space_bytes"):
                        info["total_space_bytes"] = int(live_info["total_space_bytes"])
                    if "used_space_bytes" in live_info:
                        info["used_space_bytes"] = int(live_info["used_space_bytes"])
                    if "vip_status" in live_info:
                        info["vip_status"] = int(live_info["vip_status"])
                    info["left_space_bytes"] = max(0, info["total_space_bytes"] - info["used_space_bytes"])

            if not verified:
                raise ValueError("未取得有效的认证响应，请检查凭证或网络后重试")

            # 3. 持久化同步信息至数据库
            update_data = {
                "username": info["username"],
                "total_space_bytes": info["total_space_bytes"],
                "used_space_bytes": info["used_space_bytes"],
                "left_space_bytes": info["left_space_bytes"],
                "vip_status": info["vip_status"],
                "is_valid": 1,
                "invalid_reason": "",
            }
            if isinstance(live_info, dict) and live_info.get("provider_subject"):
                update_data["provider_subject"] = str(live_info["provider_subject"])
            if not update_account(account_id, update_data, expected_generation=generation):
                raise ValueError("账号状态同步失败，账号归属可能冲突")
            record_account_keepalive(account_id)
            if cloud_name in ("悟空网盘", "移动云盘", "迅雷网盘", "迅雷"):
                return True, "凭证有效，账号状态就绪（该平台暂不支持容量探测）", info
            return True, "凭证有效，空间配额与账号信息已同步", info

        except Exception as exc:
            message = "测试失败，请检查凭证或网络后重试"
            logger.warning("自检网盘账号(id=%s)失败 (%s)", account_id, type(exc).__name__)
            update_account(account_id, {"is_valid": 0, "invalid_reason": message},
                           expected_generation=generation)
            return False, message, info

    def keepalive_all_accounts(self) -> Dict[str, Any]:
        """
        后台保活与续期任务：遍历所有启用的账号，执行检测、静默续期并同步空间状态。
        """
        from src.db.accounts import get_all_accounts
        all_active = [acc for acc in get_all_accounts() if acc.get("is_active")]

        refreshed = 0
        failed = 0

        for acc in all_active:
            try:
                success, msg, _ = self.inspect_and_refresh_account(acc["id"])
                if success:
                    refreshed += 1
                else:
                    failed += 1
            except Exception as exc:
                logger.warning(f"账号保活异常 (id={acc['id']}): {exc}")
                failed += 1

        return {"total_checked": len(all_active), "refreshed": refreshed, "failed": failed}
