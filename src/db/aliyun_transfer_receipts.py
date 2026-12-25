"""Immutable native Aliyun copy/share receipts; never fabricate provider task IDs."""
import json
import re
from urllib.parse import urlsplit

from src.db import transfer_jobs as jobs
from src.db.distribution import DistributionError, transaction
from src.db.transfer_remote_files import valid_ref
from src.services.share_source_service import validated_share_url

MAX_ITEMS = 1000
PHASES = ("context", "copy_plan", "copy_received", "copy_completed", "share_item", "share_prepared", "share_received")


def _invalid():
    raise DistributionError("INVALID_ALIYUN_RECEIPT", "阿里远端回执不完整或冲突，停止后续操作", 409)


def schema_present(conn):
    columns = {r["name"]: r for r in conn.execute("PRAGMA table_info(aliyun_transfer_receipts)")}
    triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='aliyun_transfer_receipts'")}
    return ({"job_id", "phase", "item_key", "owner_tenant_id", "account_id", "credential_generation", "evidence", "created_at"} <= columns.keys()
            and [columns[k]["pk"] for k in ("job_id", "phase", "item_key")] == [1, 2, 3]
            and {"aliyun_receipts_no_update", "aliyun_receipts_no_delete", "aliyun_receipts_no_replace"} <= triggers)


def _object(value, fields):
    if not isinstance(value, dict) or set(value) != set(fields):
        _invalid()


def _identifier(value):
    return valid_ref(value, "id")


def _sequence(value):
    return isinstance(value, str) and re.fullmatch(r"0|[1-9][0-9]{0,2}", value) is not None


def share_result(value):
    _object(value, ("share_id", "share_url"))
    identity = value["share_id"]
    if not isinstance(identity, str) or re.fullmatch(r"[A-Za-z0-9]{1,256}", identity) is None:
        _invalid()
    try:
        url, _ = validated_share_url(value["share_url"], "阿里云盘")
    except DistributionError:
        _invalid()
    if urlsplit(url).path.rstrip("/") != "/s/" + identity:
        _invalid()
    return {"share_id": identity, "share_url": url}


def _validated(phase, key, value):
    if phase not in PHASES or not isinstance(key, str) or not isinstance(value, dict):
        _invalid()
    if phase in {"context", "share_prepared", "share_received"}:
        if key != "":
            _invalid()
    elif not _sequence(key):
        _invalid()
    if phase == "context":
        _object(value, ("drive_id", "parent_id", "share_id", "name", "count"))
        if (not _identifier(value["drive_id"]) or not (value["parent_id"] == "root" or _identifier(value["parent_id"]))
                or not isinstance(value["share_id"], str) or re.fullmatch(r"[A-Za-z0-9]{1,256}", value["share_id"]) is None
                or not isinstance(value["name"], str) or len(value["name"]) > 1024
                or type(value["count"]) is not int or not 1 <= value["count"] <= MAX_ITEMS):
            _invalid()
    elif phase == "copy_plan":
        _object(value, ("source_id",))
        if not _identifier(value["source_id"]):
            _invalid()
    elif phase == "copy_received":
        _object(value, ("file_id", "task_id"))
        if not _identifier(value["file_id"]) or value["task_id"] is not None and not _identifier(value["task_id"]):
            _invalid()
    elif phase == "copy_completed":
        _object(value, ())
    elif phase == "share_item":
        _object(value, ("file_id",))
        if not _identifier(value["file_id"]):
            _invalid()
    elif phase == "share_prepared":
        _object(value, ("count",))
        if type(value["count"]) is not int or not 1 <= value["count"] <= MAX_ITEMS:
            _invalid()
    else:
        share_result(value)
    try:
        encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        encoded.encode("utf-8")
        if phase == "context":
            value["name"].encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError):
        _invalid()
    if len(encoded) > 16384:
        _invalid()
    return encoded


def listing(conn, job_id):
    rows = conn.execute("SELECT * FROM aliyun_transfer_receipts WHERE job_id=? ORDER BY phase,item_key LIMIT 4004", (job_id,)).fetchall()
    if len(rows) > 4003:
        _invalid()
    return [{**dict(row), "evidence": json.loads(row["evidence"])} for row in rows]


def snapshot(conn, job):
    rows = listing(conn, job["id"])
    if not rows:
        return None
    grouped = {phase: {} for phase in PHASES}
    for row in rows:
        if (row["owner_tenant_id"], row["account_id"], row["credential_generation"]) != (
                job["owner_tenant_id"], job["account_id"], job["credential_generation"]):
            _invalid()
        phase, key, value = row["phase"], row["item_key"], row["evidence"]
        _validated(phase, key, value)
        grouped[phase][key] = value
    context = grouped["context"].get("")
    if not context:
        _invalid()
    source = re.search(r"/s/([A-Za-z0-9]+)", job["source_url"])
    if not source or context["share_id"] != source.group(1):
        _invalid()
    keys = {str(i) for i in range(context["count"])}
    plans, copies, completed = (grouped[p] for p in ("copy_plan", "copy_received", "copy_completed"))
    if (set(plans) != keys or not set(copies) <= keys or not set(completed) <= set(copies)
            or len({v["source_id"] for v in plans.values()}) != len(plans)
            or len({v["file_id"] for v in copies.values()}) != len(copies)):
        _invalid()
    tasks = [v["task_id"] for v in copies.values() if v["task_id"] is not None]
    if len(set(tasks)) != len(tasks):
        _invalid()
    share_items, prepared = grouped["share_item"], grouped["share_prepared"].get("")
    if bool(share_items) != bool(prepared):
        _invalid()
    files = []
    if prepared:
        if set(completed) != keys or set(share_items) != {str(i) for i in range(prepared["count"])}:
            _invalid()
        files = [share_items[str(i)]["file_id"] for i in range(prepared["count"])]
        if (len(set(files)) != len(files) or not set(files) <= {v["file_id"] for v in copies.values()}
                or len(json.dumps(files)) > 8192):
            _invalid()
    shared = grouped["share_received"].get("")
    if shared and (not prepared or shared["share_id"] == context["share_id"]):
        _invalid()
    return {"context": context, "items": [{"request_id": str(i), **plans[str(i)], **copies.get(str(i), {}),
            "completed": str(i) in completed} for i in range(context["count"])],
            "share_files": files, "share_result": shared, "rows": rows}


def public(state):
    if state is None:
        return None
    items = [{"request_id": item["request_id"], "file_id": item.get("file_id"),
              "task_id": item.get("task_id"), "received": "file_id" in item, "completed": item["completed"]}
             for item in state["items"]]
    return {"drive_id": state["context"]["drive_id"], "parent_id": state["context"]["parent_id"],
            "planned": len(items), "received": sum(item["received"] for item in items),
            "completed": sum(item["completed"] for item in items), "items": items,
            "share_file_ids": state["share_files"],
            "share_id": state["share_result"]["share_id"] if state["share_result"] else None}


def record(job_id, token, event, evidence, path=None, *, now=None, handle=None):
    timestamp = jobs._now(now)
    with transaction(path) as conn:
        job = jobs._leased(conn, job_id, token, timestamp)
        if job["cloud_name"] != "阿里云盘" or job["stage"] != "remote_started":
            _invalid()
        if not jobs._owner_current(conn, job):
            raise DistributionError("RESOURCE_OWNER_CHANGED", "阿里回执归属已变化", 409)
        if (handle is None or (handle.tenant_id, handle.account_id, handle.generation) != (
                job["owner_tenant_id"], job["account_id"], job["credential_generation"])
                or not conn.execute("SELECT 1 FROM agent_account_leases WHERE account_id=? AND tenant_id=? AND token=? AND expires_at>?",
                    (handle.account_id, handle.tenant_id, handle.lease, timestamp)).fetchone()):
            raise DistributionError("ACCOUNT_LEASE_LOST", "阿里账号操作权已变化", 409)
        intent = conn.execute("SELECT * FROM transfer_remote_intents WHERE job_id=?", (job_id,)).fetchone()
        subject = conn.execute("SELECT provider_subject FROM cloud_accounts WHERE id=?", (job["account_id"],)).fetchone()[0]
        if not intent or (intent["owner_tenant_id"], intent["account_id"], intent["credential_generation"], intent["provider_subject"]) != (
                job["owner_tenant_id"], job["account_id"], job["credential_generation"], subject):
            _invalid()
        state = snapshot(conn, job)

        def put(phase, key, value):
            encoded = _validated(phase, key, value)
            old = conn.execute("SELECT evidence FROM aliyun_transfer_receipts WHERE job_id=? AND phase=? AND item_key=?",
                               (job_id, phase, key)).fetchone()
            if old:
                if old[0] != encoded:
                    _invalid()
                return
            conn.execute("INSERT INTO aliyun_transfer_receipts VALUES(?,?,?,?,?,?,?,?)", (
                job_id, phase, key, job["owner_tenant_id"], job["account_id"], job["credential_generation"], encoded, timestamp))

        if event == "copy_planned":
            _object(evidence, ("drive_id", "parent_id", "share_id", "name", "items"))
            if evidence["drive_id"] != getattr(getattr(handle, "client", None), "drive_id", None):
                _invalid()
            items = evidence["items"]
            if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
                _invalid()
            put("context", "", {k: v for k, v in evidence.items() if k != "items"} | {"count": len(items)})
            for i, item in enumerate(items):
                _object(item, ("request_id", "source_id"))
                if item["request_id"] != str(i):
                    _invalid()
                put("copy_plan", str(i), {"source_id": item["source_id"]})
        elif not state:
            _invalid()
        elif event == "copy_received":
            _object(evidence, ("request_id", "file_id", "task_id"))
            put("copy_received", evidence["request_id"], {k: v for k, v in evidence.items() if k != "request_id"})
        elif event == "copy_completed":
            _object(evidence, ("request_ids",))
            keys = evidence["request_ids"]
            if (not isinstance(keys, list) or any(not _sequence(k) for k in keys)
                    or len(keys) != state["context"]["count"] or set(keys) != {item["request_id"] for item in state["items"]}):
                _invalid()
            for key in keys:
                put("copy_completed", key, {})
        elif event == "share_prepared":
            _object(evidence, ("file_ids", "name"))
            files = evidence["file_ids"]
            if (evidence["name"] != state["context"]["name"] or not isinstance(files, list)
                    or not 1 <= len(files) <= MAX_ITEMS or any(not _identifier(f) for f in files)
                    or state["share_files"] and state["share_files"] != files):
                _invalid()
            for i, file in enumerate(files):
                put("share_item", str(i), {"file_id": file})
            put("share_prepared", "", {"count": len(files)})
        elif event == "share_received":
            put("share_received", "", share_result(evidence))
        else:
            _invalid()
        snapshot(conn, job)
