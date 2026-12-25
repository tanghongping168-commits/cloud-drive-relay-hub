"""The public Guangya share grant and directory API."""
import re
from time import monotonic
from urllib.parse import parse_qsl, urlsplit


API_BASE = "https://api.guangyapan.com/userres/v1"
SHARE_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.guangyapan.com",
    "Referer": "https://www.guangyapan.com/",
}
PAGE_SIZE = 50
MAX_FILES = 1000


class ShareUnavailable(Exception):
    def __init__(self, reason="uncertain"):
        self.reason = reason


def share_reference(url, password=None):
    parts = urlsplit(url)
    match = re.fullmatch(r"/s/([A-Za-z0-9_-]{1,256})/?", parts.path)
    if (parts.scheme not in {"http", "https"} or parts.hostname not in {
            "guangyapan.com", "www.guangyapan.com", "h5.guangyapan.com", "app.guangyapan.com"}
            or parts.username is not None or parts.password is not None
            or parts.port not in {None, 443 if parts.scheme == "https" else 80} or not match):
        raise ShareUnavailable()
    supplied = [value for key, value in parse_qsl(parts.query, keep_blank_values=True, max_num_fields=32)
                if key in {"pwd", "code", "passcode"} and value]
    if password:
        supplied.append(password)
    if supplied and (any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9]{4,16}", value)
                         for value in supplied) or len(set(supplied)) != 1):
        raise ShareUnavailable()
    return match[1], supplied[0] if supplied else ""


def _payload(response):
    if not isinstance(response, dict):
        raise ShareUnavailable()
    code, message = response.get("code"), response.get("msg")
    if ("code" not in response and message == "success") or type(code) is int and code == 0:
        if isinstance(response.get("data"), dict):
            return response["data"]
        raise ShareUnavailable()
    if isinstance(message, str):
        if any(word in message for word in ("提取码", "访问码", "密码")):
            raise ShareUnavailable("locked")
        if any(word in message for word in ("分享链接错误", "分享不存在", "分享已失效", "分享已过期", "分享已取消")):
            raise ShareUnavailable("bad")
    raise ShareUnavailable()


def read_share(session, share_id, password, headers):
    deadline = monotonic() + 12

    def read(route, body):
        if monotonic() >= deadline:
            raise ShareUnavailable()
        with session.post(API_BASE + route, json=body, headers=headers,
                          timeout=(3.05, 8), allow_redirects=False, verify=True) as response:
            if response.status_code != 200 or monotonic() >= deadline:
                raise ShareUnavailable()
            return _payload(response.json())

    grant = read("/get_share_access_token", {"shareId": share_id, "code": password}).get("accessToken")
    if not isinstance(grant, str) or not re.fullmatch(r"[\x21-\x7e]{1,8192}", grant):
        raise ShareUnavailable()
    files, seen_ids, seen_cursors = [], set(), set()
    total, cursor = None, None
    for page in range(1, MAX_FILES // PAGE_SIZE + 1):
        body = {"accessToken": grant, "parentId": "", "page": page,
                "pageSize": PAGE_SIZE, "orderBy": 0, "sortType": 0}
        if cursor is not None:
            body["cursor"] = cursor
        listing = read("/get_share_page_files_list", body)
        entries, count = listing.get("list"), listing.get("total")
        if (type(count) is not int or not 0 <= count <= MAX_FILES
                or total is not None and count != total
                or not isinstance(entries, list) or len(entries) > PAGE_SIZE
                or len(files) + len(entries) > count):
            raise ShareUnavailable()
        total = count
        for entry in entries:
            if not isinstance(entry, dict):
                raise ShareUnavailable()
            fid, name = entry.get("fileId"), entry.get("fileName")
            if (not isinstance(fid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", fid)
                    or fid.lower() in {"0", "root"} or fid in seen_ids
                    or not isinstance(name, str) or not 1 <= len(name) <= 1024):
                raise ShareUnavailable()
            seen_ids.add(fid)
            files.append(entry)
        if len(files) == total:
            return files
        cursor = listing.get("cursor")
        if not entries or type(cursor) is not int or cursor <= 0 or cursor in seen_cursors:
            raise ShareUnavailable()
        seen_cursors.add(cursor)
    raise ShareUnavailable()
