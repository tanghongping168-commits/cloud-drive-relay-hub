"""Small immutable provider receipts, fenced by the live transfer lease."""
import json
import re

from src.db.distribution import DistributionError, transaction
from src.db import transfer_jobs as jobs

PHASES = ("save_submitted", "saved", "share_prepared", "share_submitted", "share_completed")
CLOUDS = frozenset({"夸克网盘", "UC网盘"})
TASK_ONLY_CLOUDS = frozenset({"迅雷网盘"})


def schema_present(conn):
    columns = {row["name"]: row for row in conn.execute("PRAGMA table_info(transfer_checkpoints)")}
    triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='transfer_checkpoints'")}
    return ({"job_id", "phase", "owner_tenant_id", "account_id", "credential_generation", "evidence", "created_at"} <= columns.keys()
            and columns["job_id"]["pk"] == 1 and columns["phase"]["pk"] == 2
            and {"transfer_checkpoints_no_update", "transfer_checkpoints_no_delete", "transfer_checkpoints_no_replace"} <= triggers)


def _invalid():
    raise DistributionError("INVALID_REMOTE_CHECKPOINT", "远端任务证据无效，停止后续操作", 409)


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value) is not None


def _validated(phase, evidence):
    if (not isinstance(phase, str) or phase not in PHASES or not isinstance(evidence, dict)
            or set(evidence) != {"task_id", "file_ids", "name", "share_id"}):
        _invalid()
    task, files, name, share = (evidence[key] for key in ("task_id", "file_ids", "name", "share_id"))
    if not isinstance(name, str) or len(name) > 1024:
        _invalid()
    if phase == "share_prepared":
        if task is not None:
            _invalid()
    elif not _identifier(task):
        _invalid()
    if phase == "save_submitted":
        if files is not None:
            _invalid()
    elif (not isinstance(files, list) or not 1 <= len(files) <= 1000
          or any(not _identifier(fid) or fid.lower() in {"0", "root"} for fid in files)
          or len(set(files)) != len(files)):
        _invalid()
    if phase == "share_completed":
        if not _identifier(share):
            _invalid()
    elif share is not None:
        _invalid()
    try:
        encoded = json.dumps(evidence, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        name.encode("utf-8")
    except (ValueError, UnicodeError):
        _invalid()
    if len(encoded) > 16384 or files is not None and len(json.dumps(files)) > 8192:
        _invalid()
    return encoded


def listing(conn, job_id):
    rows = conn.execute("SELECT * FROM transfer_checkpoints WHERE job_id=?", (job_id,)).fetchall()
    by_phase = {row["phase"]: row for row in rows}
    return [{"phase": phase, "owner_tenant_id": by_phase[phase]["owner_tenant_id"],
             "account_id": by_phase[phase]["account_id"],
             "credential_generation": by_phase[phase]["credential_generation"],
             "created_at": by_phase[phase]["created_at"],
             "evidence": json.loads(by_phase[phase]["evidence"])}
            for phase in PHASES if phase in by_phase]


def record(job_id, lease_token, phase, evidence, path=None, *, now=None, handle=None):
    encoded = _validated(phase, evidence)
    now = jobs._now(now)
    with transaction(path) as conn:
        job = jobs._leased(conn, job_id, lease_token, now)
        task_only = job["cloud_name"] in TASK_ONLY_CLOUDS and phase == "save_submitted"
        if job["stage"] != "remote_started" or (job["cloud_name"] not in CLOUDS and not task_only):
            _invalid()
        if not jobs._owner_current(conn, job):
            raise DistributionError("RESOURCE_OWNER_CHANGED", "账号状态已变化，停止记录远端证据", 409)
        if task_only:
            from src.db.transfer_recovery import _account_lease
            _account_lease(conn, job, handle, now)
            if not conn.execute("SELECT 1 FROM transfer_remote_intents WHERE job_id=?", (job_id,)).fetchone():
                _invalid()
        previous = conn.execute("SELECT * FROM transfer_checkpoints WHERE job_id=? AND phase=?",
                                (job_id, phase)).fetchone()
        if previous:
            if previous["evidence"] != encoded:
                _invalid()
            return
        history = listing(conn, job_id)
        index = PHASES.index(phase)
        if len(history) != index or [entry["phase"] for entry in history] != list(PHASES[:index]):
            _invalid()
        if history:
            before = history[-1]["evidence"]
            if before["name"] != evidence["name"]:
                _invalid()
            if phase == "saved" and before["task_id"] != evidence["task_id"]:
                _invalid()
            if phase == "share_prepared" and not set(evidence["file_ids"]).issubset(before["file_ids"]):
                _invalid()
            if phase in {"share_submitted", "share_completed"} and before["file_ids"] != evidence["file_ids"]:
                _invalid()
            if phase == "share_completed" and before["task_id"] != evidence["task_id"]:
                _invalid()
        conn.execute("""INSERT INTO transfer_checkpoints(job_id,phase,owner_tenant_id,account_id,
            credential_generation,evidence,created_at) VALUES(?,?,?,?,?,?,?)""",
            (job_id, phase, job["owner_tenant_id"], job["account_id"], job["credential_generation"], encoded, now))
