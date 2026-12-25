import requests

from src.clients.guangya_share import SHARE_HEADERS, ShareUnavailable, read_share, share_reference
from ..base import BaseDetector
from ..constants import STATE_BAD, STATE_LOCKED, STATE_OK, STATE_UNCERTAIN
from ..transport import ProbeSession


class GuangyaDetector(BaseDetector):
    platform_name = "光鸭云盘"
    domain_patterns = ["guangyapan.com"]
    supported_keywords = ["guangya", "光鸭", "光鸭云盘"]

    def check(self, url, password=None, session=None):
        try:
            share_id, code = share_reference(url, password)
            headers = self.get_headers(SHARE_HEADERS)
            if session is None:
                with ProbeSession(self.domain_patterns) as public:
                    files = read_share(public, share_id, code, headers)
            else:
                files = read_share(session, share_id, code, headers)
        except ShareUnavailable as error:
            if error.reason == "bad":
                return {"state": STATE_BAD, "summary": "光鸭云盘分享无效或已过期"}
            if error.reason == "locked":
                return {"state": STATE_LOCKED, "summary": "需要提取码或提取码错误"}
            return {"state": STATE_UNCERTAIN, "summary": "暂时无法确认光鸭云盘分享"}
        except (requests.RequestException, ValueError, RecursionError):
            return {"state": STATE_UNCERTAIN, "summary": "暂时无法确认光鸭云盘分享"}
        if not files:
            return {"state": STATE_BAD, "summary": "分享文件列表为空", "file_count": 0}
        return {"state": STATE_OK, "summary": "链接有效", "file_count": len(files)}
