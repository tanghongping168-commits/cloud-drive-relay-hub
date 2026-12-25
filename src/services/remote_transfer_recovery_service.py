"""Read-only bounded provider queries; no store/share/delete retry capability."""
import json
import os
import re
import time
from datetime import datetime

from src.db import transfer_checkpoints as checkpoints, transfer_recovery as recovery
from src.db.distribution import DistributionError
from src.services.agent_account_service import transfer_account_client
from src.services.credential_vault import private_cloud_operation
from src.services.distribution_provider_policy import approved_recovery
from src.utils.netdisk_utils import attach_share_password, extract_password_from_url

SWITCH = "DISTRIBUTION_REMOTE_RECOVERY_ENABLED"
PROTOCOL = {"夸克网盘": ("https://drive-pc.quark.cn/1/clouddrive", "https://pan.quark.cn/account/info", "ucpro"),
            "UC网盘": ("https://pc-api.uc.cn/1/clouddrive", "https://drive.uc.cn/account/info", "UCBrowser")}
MAX_BODY = 1024 * 1024
QUERY_SECONDS = 60
INTERVAL_SECONDS = 15


class ProbeError(Exception):
    def __init__(self, code, retry=False):
        self.code, self.retry = code, retry


def configured(settings=None):
    value = (os.environ if settings is None else settings).get(SWITCH, "false")
    if not isinstance(value, str) or value not in {"true", "false"}:
        raise DistributionError("INSECURE_CONFIGURATION", "远端恢复开关必须明确为 true 或 false", 503)
    return value == "true"


def _request(client, method, url, *, params, payload=None, fence, monotonic, deadline, headers=None):
    fence()
    if monotonic() >= deadline:
        raise ProbeError("QUERY_TIME_BUDGET", True)
    # Fixed official URLs only; redirects cannot forward the account Cookie.
    response = client.session.request(method, url, params=params, json=payload, stream=True,
                                      allow_redirects=False, verify=True, timeout=(5, 10),
                                      **({"headers": headers} if headers is not None else {}))
    try:
        if response.status_code != 200:
            raise ProbeError("QUERY_HTTP_ERROR", response.status_code in {429, 500, 502, 503, 504})
        chunks, size = [], 0
        for chunk in response.iter_content(chunk_size=16384):
            if not isinstance(chunk, bytes):
                raise ProbeError("QUERY_RESPONSE_INVALID")
            size += len(chunk)
            if size > MAX_BODY:
                raise ProbeError("QUERY_RESPONSE_LIMIT")
            if monotonic() >= deadline:
                raise ProbeError("QUERY_TIME_BUDGET", True)
            chunks.append(chunk)
        data = json.loads(b"".join(chunks))
        if not isinstance(data, dict):
            raise ProbeError("QUERY_RESPONSE_INVALID")
        return data
    except (ValueError, UnicodeError, RecursionError):
        raise ProbeError("QUERY_RESPONSE_INVALID") from None
    finally:
        response.close()


def _payload(response):
    if type(response.get("status")) is not int or response["status"] != 200 or not isinstance(response.get("data"), dict):
        raise ProbeError("QUERY_PROVIDER_ERROR", True)
    return response["data"]


def _probe(job, handle, path, clock, monotonic, checker):
    if job.get("cloud_name") == "阿里云盘":
        return _probe_aliyun(job, handle, path, clock, monotonic, checker)
    if job.get("cloud_name") == "迅雷网盘":
        return _probe_xunlei(job, handle, path, clock, monotonic)
    base, account_url, platform = PROTOCOL[job["cloud_name"]]
    deadline = monotonic() + QUERY_SECONDS
    def fence():
        recovery.assert_current(job, handle, path, now=int(clock()))
    def read(route, method="GET", payload=None, **params):
        return _request(handle.client, method, route, payload=payload, params={"pr": platform, "fr": "pc", **params},
                        fence=fence, monotonic=monotonic, deadline=deadline)
    subject = job["expected_subject"]
    if not isinstance(subject, str) or not subject or len(subject) > 320:
        raise ProbeError("QUERY_IDENTITY_UNPROVEN")
    identity = read(account_url).get("data")
    if not isinstance(identity, dict):
        raise ProbeError("QUERY_IDENTITY_UNPROVEN")
    uid = identity.get("user_id") or identity.get("uid")
    if not isinstance(uid, (str, int)) or isinstance(uid, bool) or str(uid) != subject:
        raise ProbeError("QUERY_IDENTITY_MISMATCH")
    by_phase = {entry["phase"]: entry["evidence"] for entry in job["checkpoints"]}
    share = by_phase.get("share_submitted")
    evidence = share or by_phase.get("share_prepared") or by_phase.get("saved") or by_phase["save_submitted"]
    files = evidence["file_ids"]
    share_id = None
    if share or files is None:
        task_id = evidence["task_id"]
        task = _payload(read(base+"/task", task_id=task_id, retry_index=0))
        if task.get("task_id") != task_id:
            raise ProbeError("QUERY_TASK_MISMATCH")
        state = task.get("status")
        if type(state) is not int or state not in {0, 1, 2, 3}:
            raise ProbeError("QUERY_TASK_INVALID")
        if state in {0, 1}:
            raise ProbeError("QUERY_TASK_PENDING", True)
        if state == 3:
            raise ProbeError("QUERY_TASK_FAILED")
        if share:
            share_id = task.get("share_id")
            if not checkpoints._identifier(share_id) or ("share_completed" in by_phase
                    and by_phase["share_completed"]["share_id"] != share_id):
                raise ProbeError("QUERY_SHARE_MISMATCH")
        else:
            save_as = task.get("save_as")
            files = save_as.get("save_as_top_fids") if isinstance(save_as, dict) else None
    checkpoints._validated("saved", {"task_id": "query", "file_ids": files, "name": "", "share_id": None})
    wanted, found = set(files), set()
    for page in range(1, 21):
        listing = _payload(read(base+"/file/sort", pdir_fid="0", _page=page, _size=100,
                                _sort="updated_at:desc", _fetch_total=1))
        entries = listing.get("list")
        if not isinstance(entries, list) or len(entries) > 100:
            raise ProbeError("QUERY_FILES_INVALID")
        for entry in entries:
            if not isinstance(entry, dict) or not checkpoints._identifier(entry.get("fid")):
                raise ProbeError("QUERY_FILES_INVALID")
            if entry["fid"] in wanted:
                found.add(entry["fid"])
        if found == wanted:
            break
        if len(entries) < 100 and not listing.get("has_more"):
            raise ProbeError("QUERY_FILES_NOT_OWNED")
    if found != wanted:
        raise ProbeError("QUERY_FILE_SCAN_LIMIT")
    if not share:
        recovery.finish(job, "QUERY_SHARE_UNKNOWN" if "share_prepared" in by_phase else "QUERY_ORPHAN_CANDIDATES",
                        path, now=int(clock()), candidates=files)
        return
    data = _payload(read(base+"/share/password", method="POST", payload={"share_id": share_id}))
    if data.get("share_id", share_id) != share_id:
        raise ProbeError("QUERY_SHARE_MISMATCH")
    password = data.get("pass_code")
    if password is not None and (not isinstance(password, str) or len(password) > 16 or not password.isascii()
                                 or password and not password.isalnum()):
        raise ProbeError("QUERY_RESPONSE_INVALID")
    url = data.get("share_url")
    from src.db.transfer_jobs import _validated_result
    result = _validated_result(job, {"file_id": files[0] if job["cloud_name"] == "夸克网盘" and len(files) == 1 else json.dumps(files, ensure_ascii=False),
        "name": evidence["name"] or job["title"], "share_link": attach_share_password(url, password),
        "credential_generation": job["credential_generation"]})
    fence()
    if monotonic() >= deadline:
        raise ProbeError("QUERY_TIME_BUDGET", True)
    health = checker(result["share_link"])
    count = health.get("file_count") if isinstance(health, dict) else None
    if (not isinstance(health, dict) or health.get("state") != "ok"
            or count is not None and (type(count) is not int or count <= 0)):
        raise ProbeError("QUERY_SHARE_UNVERIFIED", True)
    if monotonic() >= deadline:
        raise ProbeError("QUERY_TIME_BUDGET", True)
    recovery.finish(job, "", path, now=int(clock()), candidates=files, result=result, handle=handle)


def _probe_xunlei(job, handle, path, clock, monotonic):
    """Read the exact saved task. Its output is evidence for operator review."""
    from src.utils.netdisk_utils import extract_canonical_resource_key

    subject = job["expected_subject"]
    if not isinstance(subject, str) or not subject or len(subject) > 320:
        raise ProbeError("QUERY_IDENTITY_UNPROVEN")
    deadline = monotonic() + QUERY_SECONDS

    def fence():
        recovery.assert_current(job, handle, path, now=int(clock()))
        if monotonic() >= deadline:
            raise ProbeError("QUERY_TIME_BUDGET", True)

    task_id = job["checkpoints"][0]["evidence"]["task_id"]
    client = handle.client
    fence()
    access_token = client._get_access_token()
    if not access_token or getattr(client, "authenticated_user_id", None) != subject:
        raise ProbeError("QUERY_IDENTITY_UNPROVEN")
    fence()
    captcha = client._get_captcha_token("GET:/drive/v1/tasks")
    if not captcha:
        raise ProbeError("QUERY_PROVIDER_AUTH_UNAVAILABLE", True)
    task = _request(client, "GET", "https://api-pan.xunlei.com/drive/v1/tasks/" + task_id,
                    params={}, fence=fence, monotonic=monotonic, deadline=deadline,
                    headers={"Authorization": "Bearer " + access_token, "x-captcha-token": captcha})
    if task.get("error_code") or task.get("error"):
        raise ProbeError("QUERY_PROVIDER_ERROR")
    if task.get("id") != task_id or "task_id" in task and task["task_id"] != task_id:
        raise ProbeError("QUERY_TASK_MISMATCH")
    if task.get("user_id") != subject:
        raise ProbeError("QUERY_IDENTITY_MISMATCH")
    params = task.get("params")
    source = extract_canonical_resource_key(job["source_url"])
    if (task.get("type") != "restore" or not isinstance(params, dict)
            or not checkpoints._identifier(params.get("share_id")) or source != "xunlei:" + params["share_id"]):
        raise ProbeError("QUERY_TASK_MISMATCH")
    phase = task.get("phase")
    if phase in ("PHASE_TYPE_RUNNING", "PHASE_TYPE_PENDING", "PHASE_TYPE_PAUSED"):
        raise ProbeError("QUERY_TASK_PENDING", True)
    if phase != "PHASE_TYPE_COMPLETE" or not client._task_completed(task, task_id):
        raise ProbeError("QUERY_TASK_FAILED")
    trace = params.get("trace_file_ids")
    if isinstance(trace, str):
        try:
            trace = json.loads(trace)
        except (ValueError, RecursionError):
            raise ProbeError("QUERY_FILES_INVALID") from None
    if not isinstance(trace, dict) or not 1 <= len(trace) <= 1000:
        raise ProbeError("QUERY_FILES_INVALID")
    if any(not checkpoints._identifier(fid) or fid.lower() in {"0", "root"} for fid in trace):
        raise ProbeError("QUERY_FILES_INVALID")
    files = list(trace.values())
    if (any(not checkpoints._identifier(fid) or fid.lower() in {"0", "root"} or fid in trace for fid in files)
            or len(set(files)) != len(files)):
        raise ProbeError("QUERY_FILES_INVALID")
    if len(json.dumps(files)) > 8192:
        raise ProbeError("QUERY_CANDIDATE_LIMIT")
    fence()
    recovery.finish(job, "QUERY_ORPHAN_CANDIDATES", path, now=int(clock()), candidates=files, handle=handle)


def _aliyun_pages(read, route, payload, code):
    marker, seen = "", {""}
    for _ in range(20):
        data = read(route, {**payload, **({"marker": marker} if marker else {})})
        entries, following = data.get("items"), data.get("next_marker")
        if (not isinstance(entries, list) or len(entries) > 100 or not isinstance(following, str)
                or len(following) > 2048 or not following.isascii() or any(ord(c) < 33 for c in following)):
            raise ProbeError(code+"_INVALID")
        if following and following in seen:
            raise ProbeError(code+"_LOOP")
        yield entries
        if not following:
            return
        seen.add(following)
        marker = following
    raise ProbeError(code+"_LIMIT")


def _aliyun_candidate(entry, wanted, context, subject, now):
    from src.db.aliyun_transfer_receipts import share_result
    files = entry.get("file_id_list")
    if (not isinstance(files, list) or len(files) > 1000 or any(not checkpoints._identifier(f) or f.lower() in {"0", "root"} for f in files)
            or len(set(files)) != len(files)):
        raise ProbeError("QUERY_SHARES_INVALID")
    if set(files) != wanted:
        return None
    if (entry.get("creator") != subject or entry.get("drive_id") != context["drive_id"]
            or entry["share_id"] == context["share_id"]):
        raise ProbeError("QUERY_SHARE_MISMATCH")
    if type(entry.get("expired")) is not bool or not isinstance(entry.get("status"), str):
        raise ProbeError("QUERY_SHARES_INVALID")
    expiration = entry.get("expiration")
    expires = None
    if not isinstance(expiration, str):
        raise ProbeError("QUERY_SHARES_INVALID")
    if expiration:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})", expiration) is None:
            raise ProbeError("QUERY_SHARES_INVALID")
        try:
            expires = datetime.fromisoformat(expiration.replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError, OSError):
            raise ProbeError("QUERY_SHARES_INVALID") from None
        if expires <= now:
            return None
    if entry["expired"] or entry["status"] != "enabled":
        return None
    password = entry.get("share_pwd", "")
    if (not isinstance(password, str) or len(password) > 16 or not password.isascii()
            or password and not password.isalnum()):
        raise ProbeError("QUERY_SHARES_INVALID")
    proof = share_result({"share_id": entry["share_id"], "share_url": entry.get("share_url")})
    existing = extract_password_from_url(proof["share_url"])
    if password and existing and existing != password:
        raise ProbeError("QUERY_SHARE_MISMATCH")
    return {**proof, "share_url": attach_share_password(proof["share_url"], password), "expires_at": expires}


def _probe_aliyun(job, handle, path, clock, monotonic, checker):
    from src.clients.aliyun_client import AliyunPanClient
    context = job["native_receipts"]["context"]
    native = job["native_receipts"]
    deadline = monotonic() + QUERY_SECONDS
    def fence():
        recovery.assert_current(job, handle, path, now=int(clock()))
    def read(route, payload, *, user=False, headers=None):
        base = "https://user.aliyundrive.com" if user else "https://api.aliyundrive.com"
        data = _request(handle.client, "POST", base+route, params=None, payload=payload, headers=headers,
                        fence=fence, monotonic=monotonic, deadline=deadline)
        for key in ("code", "error_code", "err_code"):
            if data.get(key) not in (None, ""):
                raise ProbeError("QUERY_PROVIDER_ERROR", data[key] in ("TooManyRequests", "Throttling", "InternalError"))
        return data
    subject = job["expected_subject"]
    if not isinstance(subject, str) or not 1 <= len(subject) <= 320:
        raise ProbeError("QUERY_IDENTITY_UNPROVEN")
    fence()
    if monotonic() >= deadline:
        raise ProbeError("QUERY_TIME_BUDGET", True)
    # Recovery uses the bounded transport directly, so initialize its leased
    # session before the first provider read.
    handle.client._ensure_access_token()
    identity = read("/v2/user/get", {}, user=True).get("user_id")
    if isinstance(identity, bool) or not isinstance(identity, (str, int)) or str(identity) != subject:
        raise ProbeError("QUERY_IDENTITY_MISMATCH")
    items = native["items"]
    if any("file_id" not in item for item in items):
        recovery.finish(job, "QUERY_COPY_RECEIPT_MISSING", path, now=int(clock()))
        return
    tasks = [item["task_id"] for item in items if item["task_id"] is not None and not item["completed"]]
    if tasks:
        token = read("/v2/share_link/get_share_token", {"share_id": context["share_id"],
                     "share_pwd": extract_password_from_url(job["source_url"]) or ""}).get("share_token")
        if not isinstance(token, str) or not 1 <= len(token) <= 8192 or any(not 33 <= ord(c) <= 126 for c in token):
            raise ProbeError("QUERY_SOURCE_TOKEN_INVALID")
        for offset in range(0, len(tasks), 100):
            batch = tasks[offset:offset+100]
            data = read("/adrive/v4/batch", {"resource":"file", "requests":[
                {"id": task, "method":"POST", "url":"/async_task/get", "headers":{"Content-Type":"application/json"},
                 "body":{"async_task_id": task}} for task in batch]}, headers={"X-Share-Token":token})
            states = AliyunPanClient.copy_task_states(data, batch)
            if states is None:
                raise ProbeError("QUERY_TASK_INVALID")
            if "Running" in states.values():
                raise ProbeError("QUERY_TASK_PENDING", True)
    files = native["share_files"] or [item["file_id"] for item in items]
    wanted, found, observed = set(files), set(), set()
    # Listing payloads adapted from the pinned Apache-2.0 tickstep source.
    # Pagination is bounded and the original drive is never replaced by today's default.
    for entries in _aliyun_pages(read, "/adrive/v3/file/list", {"drive_id":context["drive_id"],
            "parent_file_id":context["parent_id"], "limit":100, "all":False, "fields":"*",
            "order_by":"updated_at", "order_direction":"DESC"}, "QUERY_FILES"):
        for entry in entries:
            if (not isinstance(entry, dict) or not AliyunPanClient._copy_identifier(entry.get("file_id"))
                    or entry["file_id"] in observed):
                raise ProbeError("QUERY_FILES_INVALID")
            identity = entry["file_id"]
            observed.add(identity)
            if identity in wanted:
                if (entry.get("drive_id") != context["drive_id"] or entry.get("parent_file_id") != context["parent_id"]
                        or entry.get("status") != "available" or entry.get("type") not in ("file", "folder")
                        or "trashed" in entry and (type(entry["trashed"]) is not bool or entry["trashed"])
                        or "punish_flag" in entry and (type(entry["punish_flag"]) is not int or entry["punish_flag"] != 0)):
                    raise ProbeError("QUERY_FILES_NOT_OWNED")
                found.add(identity)
        if found == wanted:
            break
    if found != wanted:
        raise ProbeError("QUERY_FILES_NOT_OWNED")
    if not native["share_files"]:
        candidates = []
        for file in files:
            if len(json.dumps([*candidates, file])) > 8192:
                break
            candidates.append(file)
        recovery.finish(job, "QUERY_ORPHAN_CANDIDATES" if len(candidates) == len(files) else "QUERY_CANDIDATE_LIMIT",
                        path, now=int(clock()), candidates=candidates)
        return
    known = native["share_result"]["share_id"] if native["share_result"] else None
    candidates, observed_shares = [], set()
    for entries in _aliyun_pages(read, "/adrive/v3/share_link/list", {"category":"file,album", "creator":subject,
            "include_canceled":False, "order_by":"created_at", "order_direction":"DESC", "limit":100}, "QUERY_SHARES"):
        for entry in entries:
            identity = entry.get("share_id") if isinstance(entry, dict) else None
            if not isinstance(identity, str) or re.fullmatch(r"[A-Za-z0-9]{1,256}", identity) is None or identity in observed_shares:
                raise ProbeError("QUERY_SHARES_INVALID")
            observed_shares.add(identity)
            if known and identity != known:
                continue
            candidate = _aliyun_candidate(entry, wanted, context, subject, int(clock()))
            if candidate is not None:
                candidates.append(candidate)
                if len(candidates) > 1:
                    raise ProbeError("QUERY_SHARE_AMBIGUOUS")
        if known and candidates:
            break
    if len(candidates) != 1:
        raise ProbeError("QUERY_SHARE_UNKNOWN")
    result = recovery.jobs._validated_result(job, {"file_id":json.dumps(files, ensure_ascii=False),
        "name":context["name"] or job["title"], "share_link":candidates[0]["share_url"],
        "credential_generation":job["credential_generation"]})
    fence()
    if monotonic() >= deadline:
        raise ProbeError("QUERY_TIME_BUDGET", True)
    health = checker(result["share_link"])
    count = health.get("file_count") if isinstance(health, dict) else None
    if (not isinstance(health, dict) or health.get("state") != "ok"
            or count is not None and (type(count) is not int or count <= 0)):
        raise ProbeError("QUERY_SHARE_UNVERIFIED", True)
    if monotonic() >= deadline:
        raise ProbeError("QUERY_TIME_BUDGET", True)
    if candidates[0]["expires_at"] is not None and candidates[0]["expires_at"] <= int(clock()):
        raise ProbeError("QUERY_SHARE_EXPIRED")
    recovery.finish(job, "", path, now=int(clock()), candidates=files, result=result, handle=handle)


def run_one(path=None, *, clock=None, monotonic=None, client_context=None, checker=None, settings=None):
    if not configured(settings):
        return False
    platforms = approved_recovery(settings)
    if not platforms:
        return False
    clock = time.time if clock is None else clock
    monotonic = time.monotonic if monotonic is None else monotonic
    from src.utils.sqlite_runtime import require_wal_reset_fix
    from src.db.distribution import require_initialized
    require_wal_reset_fix()
    require_initialized(path)
    job = recovery.claim(path, now=int(clock()), platforms=platforms)
    if job is None:
        return False
    try:
        with (client_context or transfer_account_client)(job["owner_tenant_id"], job["account_id"], path=path) as handle:
            with private_cloud_operation():
                if checker is None:
                    from src.services.transfer_worker_service import _check_source
                    checker = _check_source
                _probe(job, handle, path, clock, monotonic, checker)
    except Exception as exc:
        if isinstance(exc, ProbeError):
            code, retry, busy = exc.code, exc.retry, False
        elif isinstance(exc, DistributionError):
            busy = exc.code == "ACCOUNT_BUSY"
            code, retry = ("QUERY_ACCOUNT_BUSY", True) if busy else (
                "QUERY_RESULT_INVALID" if exc.code in {"INVALID_REMOTE_RESULT", "INVALID_SHARE_URL", "INVALID_REMOTE_CHECKPOINT", "INVALID_ALIYUN_RECEIPT"}
                else "QUERY_OBJECT_CHANGED", False)
        else:
            code, retry, busy = "QUERY_TRANSPORT_ERROR", True, False
        try:
            recovery.finish(job, code, path, now=int(clock()), retry=retry, busy=busy)
        except DistributionError:
            recovery.abandon(job, path, now=int(clock()))
    return True
