"""Keyset-paged, read-only projections of resources and requests for one agent."""
import re

from src.db.distribution import DistributionError, read_connection
from src.db.resource_requests import REQUEST_STATUSES


QUERIES = {
    "resources": ("resources", "id,name,cloud_name,created_at"),
    "requests": ("resource_requests", "id,resource_name,status,created_at,updated_at"),
}


def inventory(dataset, owner, arguments, path=None):
    allowed = {"before", "status"} if dataset == "requests" else {"before"}
    if set(arguments) - allowed or any(len(arguments.getlist(key)) > 1 for key in allowed):
        raise DistributionError("INVALID_ARGUMENT", "分页参数无效")
    status = arguments.get("status")
    if status is not None and status not in REQUEST_STATUSES:
        raise DistributionError("INVALID_ARGUMENT", "求片状态无效")
    before = arguments.get("before")
    if before is not None and (not re.fullmatch(r"[0-9]{1,19}", before)
                               or not 1 <= int(before) <= 2**63 - 1):
        raise DistributionError("INVALID_ARGUMENT", "分页参数无效")
    table, fields = QUERIES[dataset]
    conditions, params = ["tenant_id=?"], [owner]
    if status:
        conditions.append("status=?")
        params.append(status)
    if before is not None:
        conditions.append("id<?")
        params.append(int(before))
    with read_connection(path) as conn:
        rows = conn.execute(f"""SELECT {fields} FROM {table} WHERE {' AND '.join(conditions)}
            ORDER BY id DESC LIMIT 31""", params).fetchall()
    items = [dict(row) for row in rows[:30]]
    # IDs are cursors and can exceed Number.MAX_SAFE_INTEGER in JS.
    for item in items:
        item["id"] = str(item["id"])
    return {"items": items, "next_before": items[-1]["id"] if len(rows) > 30 else None}
