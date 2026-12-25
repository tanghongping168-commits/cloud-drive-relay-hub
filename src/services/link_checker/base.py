# src/services/link_checker/base.py

import logging
import random
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

import requests

from src.configs.app_config import user_agents
from .constants import STATE_OK, STATE_BAD, STATE_LOCKED, STATE_UNCERTAIN, STATE_UNSUPPORTED
from .models import CheckResult
from .transport import matches_domains, probe_hostname

logger = logging.getLogger(__name__)


def contains_any(text: Optional[str], targets: List[str]) -> bool:
    """检查文本是否包含 targets 列表中的任意一个子串 (忽略大小写)"""
    if not text:
        return False
    lower = str(text).lower()
    return any(t.lower() in lower for t in targets)


class BaseDetector(ABC):
    """
    网盘免登录探测器基类
    """
    platform_name: str = "unknown"
    domain_patterns: List[str] = []
    supported_keywords: List[str] = []

    def get_headers(self, custom: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        ua = random.choice(user_agents) if user_agents else (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
        headers = {"User-Agent": ua}
        if custom:
            headers.update(custom)
        return headers

    def can_handle(self, url: str, disk_type: Optional[str] = None) -> bool:
        """
        判断当前探测器是否支持该链接或指定网盘类型
        """
        # Display hints must never authorize a network destination.
        return matches_domains(probe_hostname(url), self.domain_patterns)

    @abstractmethod
    def check(
        self,
        url: str,
        password: Optional[str] = None,
        session: Optional[requests.Session] = None,
    ) -> Dict[str, Any]:
        """
        执行具体探测逻辑，返回状态字典 (包含 state, summary, 可选 file_count 等)
        """
        pass
