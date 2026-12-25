"""Selected public Aliyun file only; no private inventory, deletion or write retry."""
from datetime import datetime, timedelta, timezone
from contextlib import closing
import json
import logging
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from urllib.parse import urlsplit, parse_qs

from scripts.run_quark_live_acceptance import ROOT, LiveScope, ScopeBlocked, identifier
from src.clients.aliyun_client import AliyunPanClient, TOKEN_ENDPOINT
from src.clients.aliyun_qr_client import LOGIN_ENDPOINTS, AUTH_STAGES, PROFILE
from src.clients.quark_qr_client import _subject
from src.utils.netdisk_utils import attach_share_password

BASE = "https://api.aliyundrive.com"
SOURCE = {
    "url": "https://www.alipan.com/s/39BcJezgsBC",
    "share_id": "39BcJezgsBC",
    "parent": "67e6958096cf4a57b62848389f67022ca526a01b",
    "fid": "67e69580ad0241ddf41246de8c8154b50a571dda",
    "file_name": "2024-11-12T10-32-30-lightning.yaml",
    "size": 810,
    "reference": "https://github.com/Ly403/EMRDM",
}


class AliyunLiveClient(AliyunPanClient):
    """Mark the real adapter transport; blank credentials are public reads only."""
    def __init__(self, credential):
        super().__init__(credential)
        self.session.trust_env = False
        self.session._pan_live_acceptance = True
        self.session.headers["X-Requested-With"] = "XMLHttpRequest"

    def _refresh_access_token(self, force=False):
        if self.refresh_token:
            return super()._refresh_access_token(force)


def checked(value):
    if not isinstance(value, dict) or value.get("code"):
        error = ScopeBlocked("Aliyun response is not successful")
        if isinstance(value, dict):
            error.provider_error_code = safe_error_code(value.get("code"))
        raise error
    return value


def safe_error_code(code):
    known = {"AccessTokenInvalid", "InvalidParameter", "ForbiddenNoPermission", "NotFound",
        "TooManyRequests", "UserDeviceOffline", "ShareLinkCreateForbidden", "ShareForbidden"}
    if isinstance(code, str) and (code in known or re.fullmatch(r"[A-Z][A-Za-z]{1,39}(?:\.[A-Z][A-Za-z]{1,39}){1,4}", code)):
        return code
    return "unrecognized"


def safe_http_failure(error):
    details = {}
    response = getattr(error, "response", None)
    if response is not None:
        status = getattr(response, "status_code", None)
        if type(status) is int and 100 <= status <= 599:
            details["http_status"] = status
        try:
            raw = response.content
            if len(raw) <= 262144:
                value = json.loads(raw)
                if isinstance(value, dict):
                    details["provider_error_code"] = safe_error_code(value.get("code"))
        except (ValueError, TypeError, RecursionError):
            pass
    elif hasattr(error, "provider_error_code"):
        details["provider_error_code"] = safe_error_code(error.provider_error_code)
    return details


def prepare_existing_copy(scope, report_path, account_database):
    report_path, account_database = Path(report_path).resolve(), Path(account_database).resolve()
    if (not report_path.is_relative_to(ROOT / "output") or account_database.name != "review.db"
            or not account_database.parent.name.startswith("pan-live-review-")
            or not account_database.is_relative_to(Path(tempfile.gettempdir()).resolve())):
        raise ScopeBlocked("Only the previous isolated copy proof may be reused")
    raw = report_path.read_bytes()
    if len(raw) > 131072:
        raise ScopeBlocked("Copy proof exceeds budget")
    report = json.loads(raw)
    if (report.get("provider") != "aliyun" or report.get("source") != SOURCE
            or report.get("production_modified") is not False or report.get("file_deletions") is not False
            or any(step.get("stage") in {"share_created", "passed"} for step in report.get("steps", []))):
        raise ScopeBlocked("Copy proof does not describe this isolated file")
    directories = [s for s in report.get("steps", []) if s.get("stage") == "directory_created"]
    copies = [s for s in report.get("steps", []) if s.get("stage") == "copy_verified"]
    if (len(directories) != 1 or len(copies) != 1 or copies[0].get("file_size") != SOURCE["size"]
            or re.fullmatch(r"PanRelayLive_[0-9]{8}_[0-9a-f]{8}", report.get("directory", "")) is None):
        raise ScopeBlocked("A complete selected copy receipt is required")
    parent, saved = identifier(directories[0].get("directory_id")), identifier(copies[0].get("saved_file_id"))
    if saved == SOURCE["fid"]:
        raise ScopeBlocked("The original source is not an owned copy")
    with closing(sqlite3.connect(account_database.as_uri()+"?mode=ro", uri=True, timeout=.25)) as conn:
        subjects = conn.execute("SELECT provider_subject FROM cloud_accounts WHERE cloud_name='阿里云盘' AND is_valid=1").fetchall()
    if len(subjects) != 1 or not isinstance(subjects[0][0], str) or not subjects[0][0]:
        raise ScopeBlocked("The previous copy account must have one verified principal")
    scope.directory, scope.parent, scope.saved = report["directory"], parent, [saved]
    scope.reuse_copy, scope.required_subject = True, subjects[0][0]


def execute_existing_copy(client, scope, record):
    profile = checked(client._request("POST", PROFILE, {}))
    if (not scope.reuse_copy or not scope.required_subject or scope.expected_subject != scope.required_subject
            or _subject(profile) != scope.required_subject):
        raise ScopeBlocked("The existing copy belongs to a different verified account")
    scope.drive = identifier(client.drive_id)
    result = checked(client._request("POST", BASE + "/adrive/v3/file/list", {"drive_id": scope.drive,
        "parent_file_id": scope.parent, "limit": 50, "order_by": "name", "order_direction": "ASC"}))
    if result.get("next_marker"):
        raise ScopeBlocked("Existing copy listing is incomplete")
    verify_copy(result.get("items"), scope)
    record("existing_copy_verified", directory_id=scope.parent, saved_file_id=scope.saved[0], file_size=SOURCE["size"])
    share_and_verify(client, scope, record)


class AliyunLiveScope(LiveScope):
    def __init__(self, directory):
        super().__init__(directory)
        self.drive = None
        self.expected_subject = None
        self.recipient_passcode = ""
        self.reuse_copy = False
        self.required_subject = None
        self.expiration = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def transport(self, original):
        guarded = super().transport(original)

        def request(session, method, url, *args, **options):
            try:
                return guarded(session, method, url, *args, **options)
            except ScopeBlocked:
                logging.getLogger(__name__).warning("Aliyun live scope refused request; stage=%s",
                    AUTH_STAGES.get(url, "file_or_unlisted"))
                raise
        return request

    def authorize(self, session, method, url, options):
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.port not in {None, 443} or parsed.username
                or parsed.password or parsed.query or parsed.fragment):
            raise ScopeBlocked("Fixed HTTPS endpoints required")
        method = method.upper()
        if getattr(session, "_pan_aliyun_qr_auth", False) and LOGIN_ENDPOINTS.get(url) == method:
            return "qr"
        if not getattr(session, "_pan_live_acceptance", False) or method != "POST":
            raise ScopeBlocked("Marked Aliyun POST session required")
        self.fence()
        if self.deadline is not None and time.monotonic() >= self.deadline or len(self.requests) >= 80:
            raise ScopeBlocked("Aliyun live request budget exhausted")
        body = options.get("json") or {}
        if not isinstance(body, dict) or options.get("params"):
            raise ScopeBlocked("Fixed JSON requests required")
        share_ids = {SOURCE["share_id"]}
        if self.recipient_pwd:
            share_ids.add(self.recipient_pwd)
        write = None
        if url == TOKEN_ENDPOINT:
            refresh = body.get("refresh_token")
            allowed = (set(body) == {"refresh_token", "grant_type"} and body.get("grant_type") == "refresh_token" and isinstance(refresh, str)
                       and 1 <= len(refresh) <= 16384 and refresh.isascii()
                       and all(33 <= ord(c) <= 126 for c in refresh))
        elif url == PROFILE:
            allowed = body == {}
        elif url in {BASE + "/v2/share_link/get_share_token", BASE + "/adrive/v3/share_link/get_share_by_anonymous"}:
            code = self.recipient_passcode if body.get("share_id") == self.recipient_pwd else ""
            allowed = body.get("share_id") in share_ids and body == {"share_id": body.get("share_id"), "share_pwd": code}
        elif url == BASE + "/adrive/v3/file/list":
            shared = body.get("share_id")
            parent = SOURCE["parent"] if shared == SOURCE["share_id"] else "root"
            public = shared in share_ids and body == {"share_id": shared, "parent_file_id": parent,
                "limit": 50, "order_by": "name", "order_direction": "ASC"}
            target = bool(self.drive and self.parent) and body == {"drive_id": self.drive,
                "parent_file_id": self.parent, "limit": 50, "order_by": "name", "order_direction": "ASC"}
            allowed = public or target
        elif url == BASE + "/adrive/v2/file/create":
            allowed = bool(self.drive) and body == {"drive_id": self.drive, "parent_file_id": "root",
                "name": self.directory, "type": "folder", "check_name_mode": "refuse"}
            write = "directory"
        elif url == BASE + "/adrive/v4/batch":
            expected = {"requests": [{"body": {"auto_rename": False, "file_id": SOURCE["fid"],
                "share_id": SOURCE["share_id"], "to_drive_id": self.drive, "to_parent_file_id": self.parent},
                "headers": {"Content-Type": "application/json"}, "id": "0", "method": "POST", "url": "/file/copy"}],
                "resource": "file"}
            if self.drive and self.parent and body == expected:
                allowed, write = True, "save"
            else:
                entries = body.get("requests")
                allowed = (body.get("resource") == "file" and set(body) == {"requests", "resource"}
                    and isinstance(entries, list) and 1 <= len(entries) <= len(self.tasks)
                    and len({e.get("id") for e in entries if isinstance(e, dict)}) == len(entries)
                    and all(isinstance(e, dict) and e.get("id") in self.tasks and e == {
                        "id": e.get("id"), "method": "POST", "url": "/async_task/get",
                        "headers": {"Content-Type": "application/json"}, "body": {"async_task_id": e.get("id")}}
                        for e in entries))
        elif url == BASE + "/adrive/v2/share_link/create":
            allowed = bool(self.drive and self.saved) and body == {"drive_id": self.drive,
                "expiration": self.expiration, "file_id_list": self.saved}
            write = "share"
        else:
            allowed = False
        if not allowed or write and self.writes[write] != 0 or self.reuse_copy and write in {"directory", "save"}:
            raise ScopeBlocked("Operation outside selected Aliyun test scope")
        if write:
            self.writes[write] += 1
        self.requests.append({"method": method, "path": parsed.path, "write": write})
        return "live"


def listing(client, share_id, parent, passcode=""):
    grant = checked(client._post_anonymous(BASE + "/v2/share_link/get_share_token",
        {"share_id": share_id, "share_pwd": passcode})).get("share_token")
    if not isinstance(grant, str) or not 1 <= len(grant) <= 16384:
        raise ScopeBlocked("Aliyun public share grant absent")
    result = checked(client._request("POST", BASE + "/adrive/v3/file/list", {
        "share_id": share_id, "parent_file_id": parent, "limit": 50, "order_by": "name", "order_direction": "ASC"},
        extra_headers={"X-Share-Token": grant}))
    if not isinstance(result.get("items"), list) or result.get("next_marker"):
        raise ScopeBlocked("Aliyun selected folder is not a complete bounded list")
    return grant, result["items"]


def selected_source(client):
    grant, files = listing(client, SOURCE["share_id"], SOURCE["parent"])
    matches = [item for item in files if isinstance(item, dict) and item.get("file_id") == SOURCE["fid"]]
    if len(matches) != 1:
        raise ScopeBlocked("Aliyun selected source absent or ambiguous")
    item = matches[0]
    if (item.get("name") != SOURCE["file_name"] or item.get("type") != "file"
            or type(item.get("size")) is not int or item["size"] != SOURCE["size"]):
        raise ScopeBlocked("Aliyun public source metadata changed")
    return grant, item


def verify_copy(files, scope):
    if (len(scope.saved) != 1 or scope.saved == [SOURCE["fid"]] or not isinstance(files, list) or len(files) != 1
            or not isinstance(files[0], dict) or files[0].get("file_id") != scope.saved[0]
            or files[0].get("name") != SOURCE["file_name"] or files[0].get("type") != "file"
            or type(files[0].get("size")) is not int or files[0]["size"] != SOURCE["size"]):
        raise ScopeBlocked("Aliyun recipient does not contain the selected copy")


def execute(client, scope, record):
    profile = checked(client._request("POST", PROFILE, {}))
    if not scope.expected_subject or _subject(profile) != scope.expected_subject:
        raise ScopeBlocked("Aliyun bound account identity changed")
    scope.drive = identifier(client.drive_id)
    grant, _ = selected_source(client)
    record("source_verified")
    scope.parent = identifier(client.get_or_create_dir(scope.directory))
    if scope.parent in {"root", "0"}:
        raise ScopeBlocked("Aliyun did not create the dedicated directory")
    record("directory_created", directory_id=scope.parent)
    response = checked(client._request("POST", BASE + "/adrive/v4/batch", {"requests": [{
        "body": {"auto_rename": False, "file_id": SOURCE["fid"], "share_id": SOURCE["share_id"],
                 "to_drive_id": scope.drive, "to_parent_file_id": scope.parent},
        "headers": {"Content-Type": "application/json"}, "id": "0", "method": "POST", "url": "/file/copy"}],
        "resource": "file"}, extra_headers={"X-Share-Token": grant}))
    entries = response.get("responses")
    if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
        raise ScopeBlocked("Aliyun copy receipt incomplete")
    entry = entries[0]
    if entry.get("id") != "0" or type(entry.get("status")) is not int or entry["status"] not in {200, 201, 202}:
        raise ScopeBlocked("Aliyun copy receipt not successful")
    copied = checked(entry.get("body"))
    scope.saved = [identifier(copied.get("file_id"))]
    task = copied.get("async_task_id")
    if task:
        scope.tasks.add(identifier(task))
        record("save_submitted", save_task_id=task)
        if not client._wait_copy_tasks([task], grant):
            raise ScopeBlocked("Aliyun async copy did not confirm completion")
    elif entry["status"] == 202:
        raise ScopeBlocked("Aliyun accepted copy without a task receipt")
    result = checked(client._request("POST", BASE + "/adrive/v3/file/list", {"drive_id": scope.drive,
        "parent_file_id": scope.parent, "limit": 50, "order_by": "name", "order_direction": "ASC"}))
    if result.get("next_marker"):
        raise ScopeBlocked("Aliyun destination list is incomplete")
    verify_copy(result.get("items"), scope)
    record("copy_verified", saved_file_id=scope.saved[0], file_size=SOURCE["size"])
    share_and_verify(client, scope, record)


def share_and_verify(client, scope, record):
    scope.expiration = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    shared = checked(client._request("POST", BASE + "/adrive/v2/share_link/create", {"drive_id": scope.drive,
        "expiration": scope.expiration, "file_id_list": scope.saved}))
    url = shared.get("share_url")
    if not isinstance(url, str):
        raise ScopeBlocked("Aliyun share URL absent")
    parsed = urlsplit(url)
    match = re.fullmatch(r"/s/([A-Za-z0-9]{1,128})", parsed.path)
    query = parse_qs(parsed.query, keep_blank_values=True)
    if (parsed.scheme != "https" or parsed.netloc not in {"www.alipan.com", "www.aliyundrive.com"}
            or set(query) - {"pwd"} or any(len(v) != 1 for v in query.values())
            or parsed.fragment or not match or match[1] == SOURCE["share_id"]):
        raise ScopeBlocked("Aliyun share URL is not the new official share")
    scope.recipient_pwd = match[1]
    scope.share_id = identifier(shared.get("share_id"))
    if scope.share_id != scope.recipient_pwd:
        raise ScopeBlocked("Aliyun share receipt identity mismatch")
    password = shared.get("share_pwd") or (query.get("pwd") or [""])[0]
    if not isinstance(password, str) or password and re.fullmatch(r"[A-Za-z0-9]{4,6}", password) is None:
        raise ScopeBlocked("Aliyun share password is invalid")
    scope.recipient_passcode = password
    url = attach_share_password(url, password)
    record("share_created", share_url=url, requested_expiry_days=1)
    recipient = AliyunLiveClient("")
    try:
        metadata = checked(recipient._post_anonymous(BASE + "/adrive/v3/share_link/get_share_by_anonymous",
            {"share_id": scope.recipient_pwd, "share_pwd": password}))
        _, files = listing(recipient, scope.recipient_pwd, "root", password)
        verify_copy(files, scope)
        expiry = metadata.get("expiration")
        if not isinstance(expiry, str) or datetime.fromisoformat(expiry.replace("Z", "+00:00")) != datetime.fromisoformat(scope.expiration.replace("Z", "+00:00")):
            raise ScopeBlocked("Aliyun one-day expiry not confirmed by anonymous metadata")
        record("passed", recipient_verified=True, share_url=url, requested_expiry_days=1, expiry_confirmed=True)
    finally:
        recipient.session.close()
