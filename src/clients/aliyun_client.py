import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.clients.base_client import BasePanClient
from src.utils.netdisk_utils import extract_password_from_url, attach_share_password

logger = logging.getLogger(__name__)
TOKEN_ENDPOINT = "https://pdsapi.aliyundrive.com/v2/account/token"
PROFILE_ENDPOINT = "https://user.aliyundrive.com/v2/user/get"

# 全局缓存，避免频繁刷新 Token 触发风控
# 结构: {refresh_token: {"access_token": str, "drive_id": str, "expires_at": float}}
_ALIYUN_ACCESS_TOKEN_CACHE: Dict[str, Dict[str, Any]] = {}


class AliyunPanClient(BasePanClient):
    distribution_transfer_trace_version = 1
    distribution_checkpoint_version = 2

    def _native_checkpoint(self, phase, evidence):
        recorder = getattr(self, "_distribution_checkpoint_recorder", None)
        if getattr(self, "_distribution_trace_enabled", False) and recorder is not None:
            recorder(phase, evidence)

    def __init__(self, refresh_token: str) -> None:
        self.refresh_token = refresh_token.strip()
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Origin": "https://www.alipan.com",
                "Referer": "https://www.alipan.com/",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0.0.0 Safari/537.36"
                ),
                "X-Canary": "client=web,app=share,version=v2.3.1",
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        self.access_token = ""
        self.drive_id = ""
        self._access_expires_at = 0
        self.authenticated_user_id = None
        self._auth_failed = False
        self._drive_verified = False
        # Account leases attach their identity check and durable rotation
        # callback before the first authenticated request can exchange a token.

    def store(
        self, share_url: str, to_dir: str = "root"
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        self._ensure_authentication()
        share_id = self._extract_share_id(share_url)
        if not share_id:
            logger.error("阿里云盘链接解析失败: %s", share_url)
            return None, None, None

        share_info = self._post_anonymous(
            "https://api.aliyundrive.com/adrive/v3/share_link/get_share_by_anonymous",
            {"share_id": share_id, "share_pwd": extract_password_from_url(share_url) or ""},
        )
        if not share_info or not share_info.get("file_infos"):
            err_msg = (share_info or {}).get("message") or (share_info or {}).get("code") or "分享链接无效或已过期"
            logger.error("阿里云盘获取分享信息失败: %s (share_id=%s)", err_msg, share_id)
            return None, None, None

        share_token_data = self._request(
            "POST",
            "https://api.aliyundrive.com/v2/share_link/get_share_token",
            {"share_id": share_id, "share_pwd": extract_password_from_url(share_url) or ""},
        )
        share_token = (share_token_data or {}).get("share_token")
        if not share_token:
            err_msg = (share_token_data or {}).get("message") or "获取 share_token 失败"
            logger.error("阿里云盘获取 share_token 失败: %s (share_id=%s)", err_msg, share_id)
            return None, None, None

        from src.services.ad_filter_service import is_ad_filename

        raw_file_infos = share_info["file_infos"]
        file_infos = [f for f in raw_file_infos if not is_ad_filename(f.get("name", ""))]
        if not file_infos:
            logger.warning("阿里云盘分享内容全为广告，已终止转存与分享")
            return None, None, None

        title = share_info.get("share_name") or file_infos[0].get("name") or "阿里云盘资源"

        requests_payload = []
        for idx, file_info in enumerate(file_infos):
            requests_payload.append(
                {
                    "body": {
                        "auto_rename": True,
                        "file_id": file_info["file_id"],
                        "share_id": share_id,
                        "to_drive_id": self.drive_id,
                        "to_parent_file_id": to_dir or "root",
                    },
                    "headers": {"Content-Type": "application/json"},
                    "id": str(idx),
                    "method": "POST",
                    "url": "/file/copy",
                }
            )

        self._begin_transfer_mutation()
        self._native_checkpoint("copy_planned", {
            "drive_id": self.drive_id, "parent_id": to_dir or "root", "share_id": share_id, "name": title,
            "items": [{"request_id": entry["id"], "source_id": entry["body"]["file_id"]}
                      for entry in requests_payload]})
        batch_result = self._request(
            "POST",
            "https://api.aliyundrive.com/adrive/v4/batch",
            {"requests": requests_payload, "resource": "file"},
            extra_headers={"X-Share-Token": share_token},
        )
        responses = batch_result.get("responses") if isinstance(batch_result, dict) and not batch_result.get("code") else None
        if not isinstance(responses, list):
            return None, None, None
        new_file_ids: List[str] = []
        task_ids: List[str] = []
        response_ids = set()
        mapped_request_ids = []
        expected_response_ids = {entry["id"] for entry in requests_payload}
        complete = len(responses) == len(requests_payload)
        for item in responses:
            if not isinstance(item, dict) or not isinstance(item.get("body"), dict):
                complete = False
                continue
            body = item["body"]
            status = item.get("status", 200)
            if type(status) is not int or not 200 <= status < 300 or body.get("code"):
                complete = False
                continue
            file_id = body.get("file_id")
            if self._copy_identifier(file_id):
                # Persist each successful item even when another batch member failed.
                if file_id not in new_file_ids:
                    self._record_transfer_files([file_id], name=title)
                new_file_ids.append(file_id)
            else:
                complete = False
            identity = None
            if "id" in item:
                identity = item["id"]
                if not isinstance(identity, str) or identity not in expected_response_ids or identity in response_ids:
                    complete = False
                    identity = None
                else:
                    response_ids.add(identity)
            task = body.get("async_task_id", "")
            if status not in {200, 201, 202} or status == 202 and task == "":
                complete = False
            if task != "":
                if not self._copy_identifier(task) or task in task_ids:
                    complete = False
                else:
                    task_ids.append(task)
            if (identity is not None and self._copy_identifier(file_id) and status in {200, 201, 202}
                    and (task == "" and status != 202 or self._copy_identifier(task))):
                self._native_checkpoint("copy_received", {"request_id": identity, "file_id": file_id,
                                                         "task_id": task or None})
                mapped_request_ids.append(identity)

        if not complete or len(new_file_ids) != len(file_infos) or len(set(new_file_ids)) != len(new_file_ids):
            logger.error("阿里云盘未返回转存后的 file_id")
            return None, None, None

        if task_ids and not self._wait_copy_tasks(task_ids, share_token):
            logger.warning("阿里云盘异步复制尚未确认整批完成，停止后续分享")
            return None, None, None

        mapped = len(mapped_request_ids) == len(requests_payload)
        if mapped:
            self._native_checkpoint("copy_completed", {"request_ids": mapped_request_ids})

        cleaned_file_ids = self._clean_ad_files_and_folders(new_file_ids)
        if not cleaned_file_ids:
            return None, None, None

        # 尝试植入个人自定义引流广告 (若已配置并启用)
        for fid in cleaned_file_ids:
            try:
                self.add_ad(fid)
            except Exception:
                pass


        if mapped:
            self._native_checkpoint("share_prepared", {"file_ids": cleaned_file_ids, "name": title})
        share_result = self._request(
            "POST",
            "https://api.aliyundrive.com/adrive/v2/share_link/create",
            {
                "drive_id": self.drive_id,
                "expiration": "",
                "file_id_list": cleaned_file_ids,
            },
        )
        share_url_new = (share_result or {}).get("share_url")
        if not share_url_new:
            err_msg = (share_result or {}).get("message") or (share_result or {}).get("code") or "创建分享失败"
            logger.error("阿里云盘创建分享失败: %s", err_msg)
            return None, None, None
        password = share_result.get("share_pwd")
        if password not in (None, ""):
            if not isinstance(password, str) or re.fullmatch(r"[A-Za-z0-9]{4,6}", password) is None:
                return None, None, None
            share_url_new = attach_share_password(share_url_new, password)

        if mapped:
            self._native_checkpoint("share_received", {
                "share_id": share_result.get("share_id", self._extract_share_id(share_url_new)),
                "share_url": share_url_new})

        return json.dumps(cleaned_file_ids, ensure_ascii=False), title, share_url_new

    @staticmethod
    def _copy_identifier(value):
        return (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value) is not None
                and value.lower() not in {"0", "root"})

    @staticmethod
    def copy_task_states(data, expected):
        if not isinstance(data, dict) or data.get("code"):
            return None
        responses = data.get("responses")
        if not isinstance(responses, list) or len(responses) != len(expected):
            return None
        states = {}
        for item in responses:
            if not isinstance(item, dict) or type(item.get("status")) is not int or item["status"] != 200:
                return None
            identity, body = item.get("id"), item.get("body")
            if (not isinstance(identity, str) or identity not in expected or identity in states
                    or not isinstance(body, dict) or body.get("async_task_id", identity) != identity
                    or any(body.get(key) for key in ("code", "error_code", "err_code"))):
                return None
            state = body.get("state", body.get("status"))
            if (state not in ("Running", "Succeed")
                    or "state" in body and "status" in body and body["state"] != body["status"]):
                return None
            for key in ("failed_process", "skipped_process", "total_process", "consumed_process"):
                if key in body and (type(body[key]) is not int or body[key] < 0):
                    return None
            if body.get("failed_process", 0) or body.get("skipped_process", 0):
                return None
            if state == "Succeed" and ("total_process" in body or "consumed_process" in body) and (
                    "total_process" not in body or "consumed_process" not in body
                    or body["total_process"] != body["consumed_process"]):
                return None
            states[identity] = state
        return states

    def _wait_copy_tasks(self, task_ids, share_token):
        # Query envelopes adapted from tickstep/aliyunpan-api (Apache-2.0),
        # commit 84981629f078042e3d43b78964694eb6b55ce406. See THIRD-PARTY-NOTICES.md.
        # Read-only /async_task/get batches reuse the existing batch transport.
        # An allocated file ID alone does not prove that its copy has completed.
        pending = list(task_ids)
        deadline = time.monotonic() + 60
        for attempt in range(20):
            completed = set()
            for offset in range(0, len(pending), 100):
                if time.monotonic() >= deadline:
                    return False
                batch = pending[offset:offset+100]
                data = self._request("POST", "https://api.aliyundrive.com/adrive/v4/batch", {
                    "requests": [{"id": task, "method": "POST", "url": "/async_task/get",
                        "headers": {"Content-Type": "application/json"}, "body": {"async_task_id": task}}
                        for task in batch], "resource": "file"}, extra_headers={"X-Share-Token": share_token})
                if time.monotonic() >= deadline:
                    return False
                states = self.copy_task_states(data, batch)
                if states is None:
                    return False
                completed.update(identity for identity, state in states.items() if state == "Succeed")
            pending = [task for task in pending if task not in completed]
            if not pending:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if attempt < 19:
                time.sleep(min(1, remaining))
        return False

    def _clean_ad_files_and_folders(self, file_ids: List[str]) -> List[str]:
        """扫描阿里云盘转存后的文件，智能清理广告/引流文件"""
        from src.services.ad_filter_service import is_ad_filename

        valid_ids: List[str] = []
        ad_ids: List[str] = []

        for fid in file_ids:
            try:
                info = self._request(
                    "POST",
                    "https://api.aliyundrive.com/v2/file/get",
                    {"drive_id": self.drive_id, "file_id": fid},
                )
                name = (info or {}).get("name") or ""
                if name and is_ad_filename(name):
                    logger.info("阿里云盘转存项命中广告关键词，标记清理: %s (fid=%s)", name, fid)
                    ad_ids.append(fid)
                else:
                    valid_ids.append(fid)
            except Exception as exc:
                logger.warning("阿里云盘检测文件信息异常 (fid=%s): %s", fid, exc)
                valid_ids.append(fid)

        if ad_ids:
            try:
                self.del_file(ad_ids)
                logger.info("阿里云盘已清理广告文件 %d 项: %s", len(ad_ids), ad_ids)
            except Exception as exc:
                logger.error("阿里云盘清理广告文件失败: %s", exc)

        return valid_ids

    def add_ad(self, parent_file_id: str, ad_share_url: Optional[str] = None) -> bool:
        """向阿里云盘指定的目录植入个人自定义引流/宣传文件"""
        target_url = (ad_share_url or "").strip()
        if not target_url:
            from src.services.system_config_service import get_ad_share_url_for_disk
            target_url = get_ad_share_url_for_disk("aliyun")

        if not target_url:
            return False

        share_id = self._extract_share_id(target_url)
        if not share_id:
            logger.warning("阿里云盘广告植入链接无效: %s", target_url)
            return False

        try:
            share_info = self._post_anonymous(
                "https://api.aliyundrive.com/adrive/v3/share_link/get_share_by_anonymous",
                {"share_id": share_id},
            )
            file_infos = (share_info or {}).get("file_infos") or []
            if not file_infos:
                return False

            self._ensure_authentication()
            token_data = self._request(
                "POST",
                "https://api.aliyundrive.com/v2/share_link/get_share_token",
                {"share_id": share_id},
            )
            share_token = (token_data or {}).get("share_token")
            if not share_token:
                return False

            first_file = file_infos[0]
            copy_res = self._request(
                "POST",
                "https://api.aliyundrive.com/adrive/v4/batch",
                {
                    "requests": [
                        {
                            "body": {
                                "auto_rename": True,
                                "file_id": first_file["file_id"],
                                "share_id": share_id,
                                "to_drive_id": self.drive_id,
                                "to_parent_file_id": parent_file_id or "root",
                            },
                            "headers": {"Content-Type": "application/json"},
                            "id": "ad-copy-0",
                            "method": "POST",
                            "url": "/file/copy",
                        }
                    ],
                    "resource": "file",
                },
                extra_headers={"X-Share-Token": share_token},
            )
            if copy_res and (copy_res.get("responses") or []):
                logger.info("阿里云盘已向目录 %s 成功植入自定义引流文件 (share_id=%s)", parent_file_id, share_id)
                return True
        except Exception as exc:
            logger.error("阿里云盘植入自定义广告异常: %s", exc)
        return False


    def get_or_create_dir(self, dir_name: str, parent_file_id: str = "root") -> str:
        """获取指定名称的文件夹 file_id，若不存在则自动新建"""
        if not dir_name or dir_name.strip() in ("", "/"):
            return parent_file_id
        clean_name = dir_name.strip().strip("/")
        self._ensure_authentication()
        try:
            res = self._request(
                "POST",
                "https://api.aliyundrive.com/adrive/v2/file/create",
                {
                    "drive_id": self.drive_id,
                    "parent_file_id": parent_file_id,
                    "name": clean_name,
                    "type": "folder",
                    "check_name_mode": "refuse",
                },
            )
            file_id = (res or {}).get("file_id")
            if file_id:
                logger.info("阿里云盘新建/确认目录 [%s]: file_id=%s", clean_name, file_id)
                return str(file_id)

            # 查询目录列表兜底
            list_res = self._request(
                "POST",
                "https://api.aliyundrive.com/adrive/v3/file/list",
                {
                    "drive_id": self.drive_id,
                    "parent_file_id": parent_file_id,
                    "limit": 100,
                    "type": "folder",
                },
            )
            for item in (list_res or {}).get("items", []):
                if item.get("name") == clean_name:
                    found_id = str(item.get("file_id") or "")
                    if found_id:
                        logger.info("阿里云盘找到现有目录 [%s]: file_id=%s", clean_name, found_id)
                        return found_id
        except Exception as exc:
            logger.error("阿里云盘获取或创建目录异常: %s", exc)
        return parent_file_id

    def del_file(self, file_ids: List[str]) -> bool:
        if not file_ids:
            return False
        self._ensure_authentication()

        requests_payload = []
        for idx, file_id in enumerate(file_ids):
            requests_payload.append(
                {
                    "body": {"drive_id": self.drive_id, "file_id": file_id},
                    "headers": {"Content-Type": "application/json"},
                    "id": f"trash-{idx}",
                    "method": "POST",
                    "url": "/recyclebin/trash",
                }
            )

        result = self._request(
            "POST",
            "https://api.aliyundrive.com/adrive/v4/batch",
            {"requests": requests_payload, "resource": "file"},
        )
        responses = (result or {}).get("responses") or []
        if len(responses) != len(file_ids):
            logger.error("阿里云盘删除文件请求失败: %s", (result or {}).get("message") or "无响应")
            return False
        for response in responses:
            body = response.get("body") or {}
            status = response.get("status", 0)
            if body.get("code") in {"NotFound", "FileNotFound", "FileIdNotFound"}:
                continue  # 重试时已不存在的文件无需再次删除
            if not isinstance(status, int) or not 200 <= status < 300 or body.get("code"):
                logger.warning("阿里云盘文件删除未成功: %s", response)
                return False
        return True

    def _refresh_access_token(self, force: bool = False) -> None:
        global _ALIYUN_ACCESS_TOKEN_CACHE
        from src.clients.quark_qr_client import _subject
        now = time.time()
        cached = _ALIYUN_ACCESS_TOKEN_CACHE.get(self.refresh_token)
        if not force and cached and cached.get("access_token") and now < cached.get("expires_at", 0) - 60:
            expected = getattr(self, "expected_provider_subject", None)
            if not cached.get("user_id") or expected and cached["user_id"] != expected:
                self._auth_failed = True
                raise ValueError("阿里云盘缓存身份不匹配")
            self.access_token = cached["access_token"]
            self.drive_id = cached["drive_id"]
            self.authenticated_user_id = cached["user_id"]
            self._access_expires_at = cached["expires_at"]
            self._auth_failed = False
            self._drive_verified = cached.get("drive_verified", False)
            self.session.headers["Authorization"] = f"Bearer {self.access_token}"
            return
        old = self.refresh_token
        try:
            data = self._post_anonymous(
                TOKEN_ENDPOINT,
                {"refresh_token": old, "grant_type": "refresh_token"},
            )
            if not isinstance(data, dict) or data.get("code"):
                raise ValueError()
            access, refreshed = data.get("access_token"), data.get("refresh_token")
            if any(not isinstance(v, str) or not 1 <= len(v) <= 16384 or not v.isascii()
                   or any(ord(c) < 33 or ord(c) > 126 for c in v) for v in (access, refreshed)):
                raise ValueError()
            subject = _subject(data)
            expected = getattr(self, "expected_provider_subject", None)
            drive = data.get("resource_drive_id") or data.get("default_drive_id") or data.get("backup_drive_id")
            expires = data.get("expires_in")
            if (not subject or expected and subject != expected or drive not in (None, "") and not self._copy_identifier(drive)
                    or type(expires) is not int or not 60 < expires <= 7*86400):
                raise ValueError()
        except Exception:
            # Provider messages, headers and response objects can contain tokens.
            self._auth_failed = True
            raise ValueError("阿里云盘身份或凭证刷新失败") from None
        self.authenticated_user_id = subject
        handler = getattr(self, "credential_update_handler", None)
        if refreshed != old and handler is not None:
            try:
                accepted = handler(refreshed, old)
            except Exception:
                accepted = False
            if accepted is not True:
                self._auth_failed = True
                raise ValueError("阿里云盘新凭证未能安全保存，已停止操作") from None
        self.refresh_token, self.access_token, self.drive_id = refreshed, access, drive or ""
        self._access_expires_at = now + expires
        self._auth_failed = False
        self._drive_verified = False
        if refreshed != old:
            _ALIYUN_ACCESS_TOKEN_CACHE.pop(old, None)
        _ALIYUN_ACCESS_TOKEN_CACHE[refreshed] = {"access_token": access, "drive_id": self.drive_id,
            "expires_at": self._access_expires_at, "user_id": subject, "drive_verified": False}
        self.session.headers["Authorization"] = f"Bearer {self.access_token}"

    def _ensure_access_token(self):
        if not hasattr(self, "refresh_token"):
            return
        if self._auth_failed:
            raise ValueError("阿里云盘凭证刷新未完成，已停止操作")
        if not self.access_token or self._access_expires_at <= time.time() + 60:
            self._refresh_access_token()

    def _ensure_authentication(self):
        # Resolve the owned drive before callers build file payloads.
        if not hasattr(self, "refresh_token"):
            return
        self._ensure_access_token()
        if not self._drive_verified:
            self._request("POST", PROFILE_ENDPOINT, {})

    def _request(
        self,
        method: str,
        url: str,
        payload: Optional[Dict[str, Any]] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Optional[Dict[str, Any]]:
        self._ensure_access_token()
        headers = dict(self.session.headers)
        if extra_headers:
            headers.update(extra_headers)

        response = self.session.request(method, url, json=payload or {}, headers=headers, timeout=20,
                                        allow_redirects=False, verify=True)
        result = self._json_response(response)
        if url == PROFILE_ENDPOINT and getattr(self, "authenticated_user_id", None):
            from src.clients.quark_qr_client import _subject
            try:
                if result.get("code") or _subject(result) != self.authenticated_user_id:
                    raise ValueError()
                resource = result.get("resource_drive_id")
                if resource in (None, ""):
                    resource = result.get("default_drive_id") or result.get("backup_drive_id") or self.drive_id
                if not self._copy_identifier(resource):
                    raise ValueError()
                self.drive_id = resource
            except Exception:
                self._auth_failed = True
                _ALIYUN_ACCESS_TOKEN_CACHE.pop(self.refresh_token, None)
                raise ValueError("阿里云盘账号资料核对失败，已停止操作") from None
            self._drive_verified = True
            cached = _ALIYUN_ACCESS_TOKEN_CACHE.get(self.refresh_token)
            if cached and cached.get("user_id") == self.authenticated_user_id:
                cached.update(drive_id=self.drive_id, drive_verified=True)
        return result

    @staticmethod
    def _json_response(response):
        try:
            if not 200 <= response.status_code < 300:
                raise requests.HTTPError("Aliyun HTTP request failed", response=response)
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Aliyun response must be a JSON object")
            return data
        finally:
            response.close()

    def _post_anonymous(self, url: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        response = self.session.request("POST", url, json=payload, headers={"Authorization": None},
            timeout=20, allow_redirects=False, verify=True)
        return self._json_response(response)

    def get_user_and_space_info(self) -> Dict[str, Any]:
        """
        获取阿里云盘用户信息与空间容量配额。
        """
        info = {
            "username": "",
            "total_space_bytes": 0,
            "used_space_bytes": 0,
            "vip_status": 0,
        }
        try:
            cap_resp = self._request("POST", "https://api.aliyundrive.com/adrive/v1/user/driveCapacityDetails", {})
            if cap_resp:
                info["total_space_bytes"] = int(cap_resp.get("drive_total_size") or 0)
                info["used_space_bytes"] = int(cap_resp.get("drive_used_size") or 0)
        except Exception as e:
            logger.warning(f"阿里云盘获取空间容量异常: {e}")

        try:
            u_resp = self._request("POST", "https://user.aliyundrive.com/v2/user/get", {})
            if u_resp:
                if u_resp.get("user_id"):
                    info["provider_subject"] = str(u_resp["user_id"])
                name = u_resp.get("display_name") or u_resp.get("nick_name") or u_resp.get("user_name") or ""
                if name:
                    info["username"] = name
                vip_identity = str(u_resp.get("vip_identity") or "").lower()
                if "svip" in vip_identity:
                    info["vip_status"] = 2
                elif "vip" in vip_identity or "member" in vip_identity:
                    info["vip_status"] = 1
        except Exception as e:
            logger.warning(f"阿里云盘获取用户信息异常: {e}")

        return info

    @staticmethod
    def _extract_share_id(url: str) -> str:
        match = re.search(r"/s/([a-zA-Z0-9]+)", url)
        return match.group(1) if match else ""

