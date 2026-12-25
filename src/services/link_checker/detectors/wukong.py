import requests

from src.utils.netdisk_utils import extract_wukong_share_id
from ..base import BaseDetector
from ..constants import STATE_BAD, STATE_LOCKED, STATE_OK, STATE_UNCERTAIN
from ..transport import MAX_RESPONSE_BYTES, ProbeSession


SHARE_PAGE = "https://api.wkbrowser.com/netdisk_share/page"
PAGE_SIZE = 20


class WukongDetector(BaseDetector):
    platform_name = "悟空网盘"
    domain_patterns = ["wkbrowser.com"]
    supported_keywords = ["wukong", "悟空", "悟空网盘", "悟空浏览器"]

    def check(self, url, password=None, session=None):
        share_id = extract_wukong_share_id(url)
        if not share_id:
            return {"state": STATE_UNCERTAIN, "summary": "无法解析悟空网盘分享码"}
        if session is None:
            with ProbeSession(self.domain_patterns) as public:
                return self.check(url, password, session=public)

        uncertain = {"state": STATE_UNCERTAIN, "summary": "暂时无法确认悟空网盘分享"}
        params = {"share_id": share_id, "app_source": "wukong", "father_id": 0, "page": 1,
                  "size": PAGE_SIZE, "aid": "590353", "device_platform": "web", "language": "zh"}
        headers = self.get_headers({"Origin": "https://pan.wkbrowser.com", "Referer": "https://pan.wkbrowser.com/"})
        try:
            with session.get(SHARE_PAGE, params=params, headers=headers, timeout=(3.05, 8),
                             allow_redirects=False, verify=True) as response:
                if response.status_code != 200 or len(response.content) > MAX_RESPONSE_BYTES:
                    return uncertain
                data = response.json()
        except (requests.RequestException, ValueError, RecursionError):
            return uncertain
        if not isinstance(data, dict) or type(data.get("code")) is not int or data["code"] != 0:
            return uncertain
        content = data.get("data")
        if not isinstance(content, dict):
            return uncertain
        if "block_info" in content:
            block = content["block_info"]
            message = block.get("content") if isinstance(block, dict) and block.get("is_block") is True else None
            if message in ("链接已失效", "分享已取消", "分享链接不存在"):
                return {"state": STATE_BAD, "summary": "悟空网盘分享无效或已过期"}
            if isinstance(message, str) and any(word in message for word in ("提取码", "访问码", "密码")):
                return {"state": STATE_LOCKED, "summary": "需要提取码或提取码错误"}
            return uncertain

        files, has_more = content.get("list"), content.get("has_more")
        if (type(content.get("page")) is not int or content["page"] != 1
                or type(content.get("father_id")) is not int or content["father_id"] != 0
                or type(has_more) is not bool or not isinstance(files, list) or len(files) > PAGE_SIZE):
            return uncertain
        if not files:
            return uncertain if has_more else {"state": STATE_BAD, "summary": "分享文件列表为空", "file_count": 0}
        if any(not isinstance(item, dict) or not isinstance(item.get("file_name"), str)
               or not item["file_name"].strip() or type(item.get("file_id")) is not int
               or item["file_id"] <= 0 for item in files):
            return uncertain
        result = {"state": STATE_OK, "summary": "链接有效"}
        if not has_more:
            result["file_count"] = len(files)
        return result
