# src/services/link_checker/engine.py

import concurrent.futures
from collections import OrderedDict
import hashlib
import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from src.utils.netdisk_utils import (
    extract_canonical_resource_key,
    extract_password_from_url,
    match_netdisk_link,
)
from .constants import (
    CACHE_TTL_BAD,
    CACHE_TTL_OK,
    CACHE_TTL_OTHER,
    STATE_BAD,
    STATE_OK,
    STATE_UNCERTAIN,
    STATE_UNSUPPORTED,
)
from .detectors import ALL_DETECTORS
from .models import CheckResult
from .transport import ProbeSession, probe_hostname
from .validation import valid_probe_fields, valid_probe_item

logger = logging.getLogger(__name__)
CACHE_MAX_ENTRIES = 2048
MAX_ACTIVE_PROBES = 12


class LinkCheckEngine:
    """
    网盘健康检测统一调度引擎
    具备单例模式、SingleFlight 并发防击穿、三级 TTL 内存缓存与批量线程池并发。
    """

    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            with cls._lock:
                if not cls._instance:
                    cls._instance = super().__new__(cls)
                    cls._instance._init_engine()
        return cls._instance

    def _init_engine(self):
        self._detectors = list(ALL_DETECTORS)
        self._cache = OrderedDict()
        self._cache_lock = threading.Lock()
        self._inflight = {}
        self._inflight_lock = threading.Lock()
        self._probe_slots = threading.BoundedSemaphore(MAX_ACTIVE_PROBES)

    def clear_cache(self):
        """清空内存缓存（便于测试与热重载）"""
        with self._cache_lock:
            self._cache.clear()

    def check_link(
        self,
        url: str,
        password: Optional[str] = None,
        disk_type: Optional[str] = None,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """
        单条网盘链接检测。支持缓存复用与 SingleFlight 并发防击穿。
        """
        if not valid_probe_fields(url, password, disk_type, force_refresh):
            return CheckResult(STATE_UNCERTAIN, "检测参数无效", url if isinstance(url, str) else "", "", "").to_dict()
        url = url.strip()
        if not probe_hostname(url):
            return CheckResult(STATE_UNSUPPORTED, "链接不在安全检测范围", url, "", "").to_dict()

        canonical_key = extract_canonical_resource_key(url) or url
        pwd = password or extract_password_from_url(url)
        detected_type = disk_type or match_netdisk_link(url)
        parsed = urlsplit(url)
        if parsed.hostname in {"guangyapan.com", "www.guangyapan.com", "h5.guangyapan.com", "app.guangyapan.com"}:
            from src.clients.guangya_share import ShareUnavailable, share_reference
            try:
                _, pwd = share_reference(url, password)
            except (ShareUnavailable, ValueError):
                return CheckResult(STATE_UNCERTAIN, "光鸭云盘分享链接或提取码无效", url,
                                   detected_type, canonical_key).to_dict()
        cache_key = (parsed.hostname, parsed.path, parsed.fragment, canonical_key, detected_type,
                     hashlib.sha256((pwd or "").encode("utf-8")).hexdigest())
        now = time.time()

        # 1. 检查缓存
        if not force_refresh:
            with self._cache_lock:
                cached_entry = self._cache.get(cache_key)
                if cached_entry:
                    res_dict, expire_time = cached_entry
                    if now < expire_time:
                        self._cache.move_to_end(cache_key)
                        copy_res = dict(res_dict)
                        copy_res["cache_hit"] = True
                        copy_res["url"] = url
                        return copy_res

        # 2. SingleFlight 防击穿：如果相同 canonical_key 正在检测中，等待其完成并复用
        is_leader = False
        with self._inflight_lock:
            if cache_key in self._inflight:
                flight = self._inflight[cache_key]
            else:
                flight = concurrent.futures.Future()
                self._inflight[cache_key] = flight
                is_leader = True

        if not is_leader:
            # 伴随者等待领头请求完成
            try:
                copy_res = dict(flight.result(timeout=15))
                copy_res["cache_hit"] = True
                copy_res["url"] = url
                return copy_res
            except concurrent.futures.TimeoutError:
                pass
            return {
                "state": STATE_UNCERTAIN,
                "summary": "并发等待检测超时",
                "url": url,
                "disk_type": disk_type or match_netdisk_link(url),
                "canonical_key": canonical_key,
                "cache_hit": False,
            }

        res_dict = CheckResult(STATE_UNCERTAIN, "检测繁忙，请稍后重试", url,
                               detected_type, canonical_key, checked_at=int(now)).to_dict()
        acquired = False
        try:
            acquired = self._probe_slots.acquire(blocking=False)
            if not acquired:
                return res_dict
            # 路由匹配合适的探测器
            matched_detector = None
            for detector in self._detectors:
                if detector.can_handle(url, detected_type):
                    matched_detector = detector
                    break

            if matched_detector:
                domains = getattr(matched_detector, "domain_patterns", None)
                if not isinstance(domains, (list, tuple)) or not domains:
                    domains = (probe_hostname(url),)
                with ProbeSession(domains) as session:
                    raw_res = matched_detector.check(url, password=pwd, session=session)
            else:
                raw_res = {
                    "state": STATE_UNSUPPORTED,
                    "summary": f"暂不支持检测 {detected_type}",
                }

            if not isinstance(raw_res, dict) or raw_res.get("state") not in {"ok", "bad", "locked", "uncertain", "unsupported"}:
                raise ValueError("Invalid probe result")
            count = raw_res.get("file_count")
            result_obj = CheckResult(
                state=raw_res["state"],
                summary=str(raw_res.get("summary") or "")[:512],
                url=url,
                disk_type=detected_type,
                canonical_key=canonical_key,
                file_count=count if type(count) is int and count >= 0 else None,
                checked_at=int(now),
                cache_hit=False,
            )
            res_dict = result_obj.to_dict()

            # 计算缓存 TTL
            ttl = CACHE_TTL_OK if res_dict["state"] == STATE_OK else (
                CACHE_TTL_BAD if res_dict["state"] == STATE_BAD else CACHE_TTL_OTHER
            )
            cached_at = time.time()
            with self._cache_lock:
                for key in [key for key, (_, expires) in self._cache.items() if expires <= cached_at]:
                    self._cache.pop(key, None)
                self._cache[cache_key] = (dict(res_dict), cached_at + ttl)
                self._cache.move_to_end(cache_key)
                while len(self._cache) > CACHE_MAX_ENTRIES:
                    self._cache.popitem(last=False)

            return res_dict

        except Exception as exc:
            logger.warning("Link probe could not be completed (%s)", type(exc).__name__)
            res_dict = CheckResult(STATE_UNCERTAIN, "检测暂不可用，请稍后重试", url,
                                   detected_type, canonical_key, checked_at=int(now)).to_dict()
            return res_dict
        finally:
            if acquired:
                self._probe_slots.release()
            flight.set_result(dict(res_dict))
            with self._inflight_lock:
                self._inflight.pop(cache_key, None)

    def check_links_batch(
        self,
        items: List[Dict[str, Any]],
        max_workers: int = 6,
        force_refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        批量并发检测网盘链接。
        """
        if not items:
            return []

        if not isinstance(items, list) or type(max_workers) is not int or not 1 <= max_workers <= 32:
            raise ValueError("Invalid batch probe arguments")
        results = [None] * len(items)

        def _do_one(index: int, item: Dict[str, Any]):
            if not valid_probe_item(item):
                return index, CheckResult(STATE_UNCERTAIN, "检测参数无效", "", "", "").to_dict()
            url = item.get("url") or item.get("share_link") or ""
            pwd = item.get("password") or item.get("pwd")
            dtype = item.get("disk_type") or item.get("cloud_name")
            return index, self.check_link(url, password=pwd, disk_type=dtype, force_refresh=force_refresh)

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, MAX_ACTIVE_PROBES)) as executor:
            futures = [executor.submit(_do_one, i, item) for i, item in enumerate(items)]
            for future in concurrent.futures.as_completed(futures):
                try:
                    idx, res = future.result()
                    results[idx] = res
                except Exception as e:
                    logger.warning("Batch link probe failed (%s)", type(e).__name__)

        return [r if r is not None else {
            "state": STATE_UNCERTAIN, "summary": "检测异常，请稍后重试",
            "url": item.get("url") or item.get("share_link") or "",
            "disk_type": item.get("disk_type") or item.get("cloud_name") or "",
            "cache_hit": False,
        } for item, r in zip(items, results)]
