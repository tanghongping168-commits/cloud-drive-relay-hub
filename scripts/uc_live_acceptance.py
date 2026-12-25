"""Bounded UC protocol checks used by the existing single-file acceptance runner."""
import re
import time
from urllib.parse import parse_qs, urlsplit

from scripts.run_quark_live_acceptance import LiveScope, ScopeBlocked, data, identifier
from src.clients.uc_client import UcPanClient
from src.clients.uc_qr_client import LOGIN_ENDPOINTS

BASE = "https://pc-api.uc.cn/1/clouddrive"
SOURCE = {
    "url": "https://drive.uc.cn/s/57f3859036e34",
    "pwd_id": "57f3859036e34",
    "parent": "3c4cf37190bf4592aac48a9333ecc63e",
    "fid": "2a86e6875fa841c4be6649f8cae3a0ba",
    "file_name": "说明.txt",
    "size": 242,
    "reference": "https://github.com/AI-wuji/wuji-AIMotionComic-PromptSet",
}


class UcLiveScope(LiveScope):
    def __init__(self, directory):
        super().__init__(directory)
        self.recipient_passcode = ""

    def authorize(self, session, method, url, options):
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.port not in {None, 443} or parsed.username
                or parsed.password or parsed.query or parsed.fragment):
            raise ScopeBlocked("Fixed HTTPS endpoints required")
        method = method.upper()
        if getattr(session, "_pan_uc_qr_auth", False) and method == "GET" and url in LOGIN_ENDPOINTS:
            return "qr"
        if not getattr(session, "_pan_live_acceptance", False):
            raise ScopeBlocked("Unmarked session")
        self.fence()
        if self.deadline is not None and time.monotonic() >= self.deadline or len(self.requests) >= 80:
            raise ScopeBlocked("UC live request budget exhausted")
        params, body = options.get("params") or {}, options.get("json") or {}
        if not isinstance(params, dict) or not isinstance(body, dict):
            raise ScopeBlocked("Structured requests required")
        source_ids = {SOURCE["pwd_id"]}
        if self.recipient_pwd:
            source_ids.add(self.recipient_pwd)
        write = None
        if url == BASE + "/share/sharepage/v2/detail" and method == "POST":
            passcode = self.recipient_passcode if body.get("pwd_id") == self.recipient_pwd else ""
            allowed = body.get("pwd_id") in source_ids and body == {"pwd_id": body.get("pwd_id"), "passcode": passcode}
        elif url == BASE + "/share/sharepage/detail" and method == "GET":
            parent = SOURCE["parent"] if params.get("pwd_id") == SOURCE["pwd_id"] else "0"
            allowed = (params.get("pwd_id") in source_ids and params.get("pdir_fid") == parent
                       and params.get("_page") == 1 and params.get("_size") == 50)
        elif url == BASE + "/file" and method == "POST":
            allowed = body == {"pdir_fid": "0", "file_name": self.directory, "dir_path": "", "dir_init_lock": False}
            write = "directory"
        elif url == BASE + "/share/sharepage/save" and method == "POST":
            allowed = (self.parent not in {None, "0"}
                       and set(body) == {"fid_list", "fid_token_list", "to_pdir_fid", "pwd_id", "stoken", "pdir_fid", "scene"}
                       and body.get("fid_list") == [SOURCE["fid"]] and body.get("to_pdir_fid") == self.parent
                       and body.get("pwd_id") == SOURCE["pwd_id"] and body.get("pdir_fid") == SOURCE["parent"]
                       and body.get("scene") == "link" and isinstance(body.get("stoken"), str)
                       and 1 <= len(body["stoken"]) <= 4096 and isinstance(body.get("fid_token_list"), list)
                       and len(body["fid_token_list"]) == 1 and isinstance(body["fid_token_list"][0], str)
                       and 1 <= len(body["fid_token_list"][0]) <= 4096)
            write = "save"
        elif url == BASE + "/task" and method == "GET":
            allowed = params.get("task_id") in self.tasks
        elif url == BASE + "/file/sort" and method == "GET":
            allowed = (self.parent not in {None, "0"} and params.get("pdir_fid") == self.parent
                       and params.get("_page") == 1 and params.get("_size") == 50)
        elif url == BASE + "/share" and method == "POST":
            allowed = bool(self.saved) and body == {"fid_list": self.saved, "title": self.directory, "url_type": 1, "expired_type": 2}
            write = "share"
        elif url == BASE + "/share/password" and method == "POST":
            allowed = bool(self.share_id) and body == {"share_id": self.share_id}
        else:
            allowed = False
        if not allowed or write and self.writes[write] != 0:
            raise ScopeBlocked("Operation outside selected UC test scope")
        if write:
            self.writes[write] += 1
        self.requests.append({"method": method, "path": parsed.path, "write": write})
        return "live"


def listing(client, pwd_id, parent, passcode=""):
    token_info = data(client._request("POST", BASE + "/share/sharepage/v2/detail",
        {"pwd_id": pwd_id, "passcode": passcode}, params={"pr": "UCBrowser", "fr": "pc"})).get("token_info")
    if not isinstance(token_info, dict):
        raise ScopeBlocked("UC public grant unavailable")
    token = token_info.get("stoken")
    if not isinstance(token, str) or not 1 <= len(token) <= 4096:
        raise ScopeBlocked("UC public grant invalid")
    value = data(client._request("GET", BASE + "/share/sharepage/detail", params={
        "pr": "UCBrowser", "fr": "pc", "pwd_id": pwd_id, "stoken": token,
        "pdir_fid": parent, "_page": 1, "_size": 50}))
    if not isinstance(value.get("list"), list):
        raise ScopeBlocked("UC public list invalid")
    return token, value["list"]


def selected_source(client):
    token, files = listing(client, SOURCE["pwd_id"], SOURCE["parent"])
    matches = [item for item in files if isinstance(item, dict) and item.get("fid") == SOURCE["fid"]]
    if len(matches) != 1:
        raise ScopeBlocked("Selected UC text missing or ambiguous")
    item = matches[0]
    if (item.get("file_name") != SOURCE["file_name"] or item.get("file") is not True
            or type(item.get("size")) is not int or item["size"] != SOURCE["size"]
            or not isinstance(item.get("share_fid_token"), str) or not item["share_fid_token"]):
        raise ScopeBlocked("Selected UC text metadata changed")
    return token, item


def completed(client, scope, task_id):
    task_id = identifier(task_id)
    scope.tasks.add(task_id)
    task = client._wait_task(task_id)
    if not isinstance(task, dict) or task.get("status") != 2 or task.get("task_id") not in {None, task_id}:
        raise ScopeBlocked("UC task did not confirm completion")
    return task


def execute(client, scope, record):
    token, item = selected_source(client)
    record("source_verified")
    params = {"pr": "UCBrowser", "fr": "pc"}
    created = data(client._request("POST", BASE + "/file", {
        "pdir_fid": "0", "file_name": scope.directory, "dir_path": "", "dir_init_lock": False}, params=params))
    if "file_name" in created and created["file_name"] != scope.directory:
        raise ScopeBlocked("UC directory name mismatch")
    scope.parent = identifier(created.get("fid"))
    record("directory_created", directory_id=scope.parent)
    saved = data(client._request("POST", BASE + "/share/sharepage/save", {
        "fid_list": [SOURCE["fid"]], "fid_token_list": [item["share_fid_token"]],
        "to_pdir_fid": scope.parent, "pwd_id": SOURCE["pwd_id"], "stoken": token,
        "pdir_fid": SOURCE["parent"], "scene": "link"}, params={**params, "entry": "update_share"}))
    task_id = identifier(saved.get("task_id"))
    scope.tasks.add(task_id)
    record("save_submitted", save_task_id=task_id)
    result = completed(client, scope, task_id)
    file_ids = (result.get("save_as") or {}).get("save_as_top_fids")
    if not isinstance(file_ids, list) or len(file_ids) != 1:
        raise ScopeBlocked("UC saved file receipt incomplete")
    scope.saved = [identifier(file_ids[0])]
    files = client.get_dir_file(scope.parent, page=1, size=50)
    verify_copy(files, scope)
    record("copy_verified", saved_file_id=scope.saved[0], file_size=SOURCE["size"])
    shared = data(client._request("POST", BASE + "/share", {
        "fid_list": scope.saved, "title": scope.directory, "url_type": 1, "expired_type": 2}, params=params))
    task_id = identifier(shared.get("task_id"))
    scope.tasks.add(task_id)
    record("share_submitted", share_task_id=task_id)
    scope.share_id = identifier(completed(client, scope, task_id).get("share_id"))
    link_data = data(client._request("POST", BASE + "/share/password", {"share_id": scope.share_id}, params=params))
    url = link_data.get("share_url")
    if not isinstance(url, str):
        raise ScopeBlocked("UC share URL absent")
    parsed = urlsplit(url)
    match = re.fullmatch(r"/s/([A-Za-z0-9_-]{1,128})", parsed.path)
    if (parsed.scheme != "https" or parsed.netloc != "drive.uc.cn" or parsed.fragment or not match
            or match[1] == SOURCE["pwd_id"]):
        raise ScopeBlocked("UC share URL invalid")
    query = parse_qs(parsed.query, keep_blank_values=True)
    if set(query) - {"public", "pwd"} or any(len(values) != 1 for values in query.values()):
        raise ScopeBlocked("UC share URL query invalid")
    scope.recipient_pwd = match[1]
    passcode = link_data.get("pass_code") or (query.get("pwd") or [""])[0]
    if not isinstance(passcode, str) or not re.fullmatch(r"[A-Za-z0-9]{0,32}", passcode):
        raise ScopeBlocked("UC share passcode invalid")
    scope.recipient_passcode = passcode
    record("share_created", requested_expiry_days=1)
    recipient = UcPanClient("")
    recipient.session.trust_env = False
    recipient.session._pan_live_acceptance = True
    try:
        _, files = listing(recipient, scope.recipient_pwd, "0", passcode)
        verify_copy(files, scope)
        record("passed", recipient_verified=True, share_url=url, requested_expiry_days=1)
    finally:
        recipient.session.close()


def verify_copy(files, scope):
    if (scope.saved == [SOURCE["fid"]] or not isinstance(files, list) or len(files) != 1
            or not isinstance(files[0], dict) or files[0].get("fid") != scope.saved[0]
            or files[0].get("file_name") != SOURCE["file_name"]
            or type(files[0].get("size")) is not int or files[0]["size"] != SOURCE["size"]):
        raise ScopeBlocked("UC copy does not match the selected text")
