"""Read-only tenant reports with bounded queries and private-field projections."""
from contextlib import contextmanager
import csv
from datetime import date, datetime, timedelta, timezone
import io
import re
import sqlite3
import time

from src.db.distribution import DistributionError, read_connection
from src.utils.csv_utils import csv_cell as _csv_cell

EXPORT_LIMIT = 10000
QUERY_SECONDS = 5
MAX_SEQUENCE = 2**63 - 1
STATES = {"pending", "succeeded", "failed", "reconciliation"}
MODES = {"agent", "platform", "original"}
KINDS = {"recharge", "reserve", "capture", "release", "reversal", "adjustment"}
FIELDS = {
    "deliveries": ("sequence", "id", "tenant_id", "status", "mode", "cost_points", "created_at", "updated_at"),
    "ledger": ("sequence", "id", "tenant_id", "kind", "price_version", "available_delta", "reserved_delta", "created_at"),
    "actions": ("sequence", "actor", "action", "target", "reason", "created_at"),
}


def _invalid(message="报表查询参数无效"):
    raise DistributionError("INVALID_ARGUMENT", message)


def _number(value, default=None):
    if value is None:
        return default
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,19}", value) or not 1 <= int(value) <= MAX_SEQUENCE:
        _invalid()
    return int(value)


def parse_options(arguments, *, summary=False, export=False):
    """Reject duplicate/unknown keys, including attempted agent tenant overrides."""
    allowed = {"start", "end"} if summary else {"start", "end", "status", "mode", "kind", "snapshot"}
    if not summary and not export:
        allowed |= {"limit", "before"}
    if set(arguments) - allowed:
        _invalid()
    if any(len(arguments.getlist(key)) != 1 for key in arguments):
        _invalid()
    options = dict(arguments)
    for key in ("limit", "before", "snapshot"):
        if key in options:
            options[key] = 0 if key == "snapshot" and options[key] == "0" else _number(options[key])
    return options


def _dates(start, end, *, required=False, now=None):
    if required and not start and not end:
        today = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc).date()
        start, end = (today - timedelta(days=29)).isoformat(), today.isoformat()
    if bool(start) != bool(end):
        _invalid("请同时填写起止日期（UTC）")
    if not start and not end:
        return None, None, None, None
    try:
        if not all(isinstance(v, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", v) for v in (start, end)):
            _invalid()
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if last < first or (last - first).days >= 366:
            _invalid("查询日期范围为 1-366 天（UTC）")
        begin = int(datetime.combine(first, datetime.min.time(), timezone.utc).timestamp())
        finish = int(datetime.combine(last + timedelta(days=1), datetime.min.time(), timezone.utc).timestamp())
        return begin, finish, start, end
    except (ValueError, OverflowError, TypeError) as exc:
        raise DistributionError("INVALID_ARGUMENT", "查询日期无效") from exc


def _scope(conn, tenant_id):
    # None means a caller-authorized MAIN report, never an agent-supplied scope.
    if tenant_id is None:
        return
    if not isinstance(tenant_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tenant_id):
        _invalid()
    if not conn.execute("SELECT 1 FROM tenants WHERE id=? AND kind='agent'", (tenant_id,)).fetchone():
        raise DistributionError("NOT_FOUND", "代理不存在", 404)


@contextmanager
def _snapshot(path, *, query_seconds=None):
    with read_connection(path) as conn:
        deadline = time.monotonic() + (QUERY_SECONDS if query_seconds is None else query_seconds)
        if time.monotonic() > deadline:
            raise sqlite3.OperationalError("Report query budget exceeded")
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        conn.execute("BEGIN")
        yield conn


def _query(conn, dataset, tenant_id, options, maximum, *, frozen=False):
    if not isinstance(dataset, str) or dataset not in FIELDS:
        _invalid()
    if dataset == "actions" and tenant_id is not None:
        raise DistributionError("FORBIDDEN", "操作审计仅供总站查询", 403)
    _scope(conn, tenant_id)
    allowed = {"start", "end", "snapshot", "before", "limit"}
    allowed |= {"status", "mode"} if dataset == "deliveries" else {"kind"} if dataset == "ledger" else set()
    if set(options) - allowed:
        _invalid()
    begin, end, _, _ = _dates(options.get("start"), options.get("end"))
    table, sequence, tenant = {
        "deliveries": ("deliveries", "rowid", "request_tenant_id"),
        "ledger": ("point_journals", "sequence", "tenant_id"),
        "actions": ("distribution_admin_actions", "rowid", None),
    }[dataset]
    latest_where = "" if dataset == "actions" else f" WHERE {tenant}<> 'MAIN'" if tenant_id is None else f" WHERE {tenant}=?"
    latest_args = (tenant_id,) if tenant_id is not None and dataset != "actions" else ()
    latest = (options["snapshot"] if frozen else conn.execute(
        f"SELECT COALESCE(MAX({sequence}),0) FROM {table}{latest_where}", latest_args).fetchone()[0])
    snapshot = options.get("snapshot", latest)
    before = options.get("before")
    if type(snapshot) is not int or not 0 <= snapshot <= MAX_SEQUENCE or (before is not None and (type(before) is not int or not 1 <= before <= MAX_SEQUENCE)):
        _invalid()
    snapshot = min(snapshot, latest)
    conditions, parameters = [f"j.{sequence}<=?"], [snapshot]
    if dataset != "actions":
        conditions.append(f"j.{tenant}<> 'MAIN'" if tenant_id is None else f"j.{tenant}=?")
        if tenant_id is not None:
            parameters.append(tenant_id)
    if before is not None:
        conditions.append(f"j.{sequence}<?")
        parameters.append(before)
    if begin is not None:
        conditions.extend(["j.created_at>=?", "j.created_at<?"])
        parameters.extend([begin, end])
    for key, permitted in (("status", STATES), ("mode", MODES), ("kind", KINDS)):
        if key in options and options[key] != "":
            if not isinstance(options[key], str) or options[key] not in permitted:
                _invalid()
            conditions.append(f"j.{key}=?")
            parameters.append(options[key])
    where = " AND ".join(conditions)
    if dataset == "ledger":
        query = f"""SELECT j.sequence,j.id,j.tenant_id,j.kind,j.price_version,j.created_at,
            COALESCE((SELECT e.delta_points FROM point_entries e JOIN point_accounts a ON a.id=e.account_id
                WHERE e.journal_id=j.id AND a.tenant_id=j.tenant_id AND a.kind='available'),0) AS available_delta,
            COALESCE((SELECT e.delta_points FROM point_entries e JOIN point_accounts a ON a.id=e.account_id
                WHERE e.journal_id=j.id AND a.tenant_id=j.tenant_id AND a.kind='reserved'),0) AS reserved_delta
            FROM point_journals j WHERE {where} ORDER BY j.sequence DESC LIMIT ?"""
    else:
        columns = ("j.rowid AS sequence,j.id,j.request_tenant_id AS tenant_id,j.status,j.mode,j.cost_points,j.created_at,j.updated_at"
                   if dataset == "deliveries" else "j.rowid AS sequence,j.actor,j.action,j.target,j.reason,j.created_at")
        query = f"SELECT {columns} FROM {table} j WHERE {where} ORDER BY j.{sequence} DESC LIMIT ?"
    rows = [dict(row) for row in conn.execute(query, (*parameters, maximum))]
    for row in rows:
        # SQLite integers may exceed JavaScript's exact range. Never round points.
        for key in ("sequence", "cost_points", "available_delta", "reserved_delta"):
            if key in row:
                row[key] = str(row[key])
    return rows, str(snapshot)


def records(dataset, tenant_id, path=None, **options):
    limit = options.get("limit", 30)
    if type(limit) is not int or not 1 <= limit <= 100:
        _invalid()
    with _snapshot(path) as conn:
        rows, snapshot = _query(conn, dataset, tenant_id, options, limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    return {"items": rows, "snapshot": snapshot, "next_before": rows[-1]["sequence"] if more else None}



def export_csv(dataset, tenant_id, path=None, **options):
    if "before" in options or "limit" in options:
        _invalid()
    with _snapshot(path) as conn:
        rows, snapshot = _query(conn, dataset, tenant_id, options, EXPORT_LIMIT + 1)
    if len(rows) > EXPORT_LIMIT:
        raise DistributionError("EXPORT_TOO_LARGE", "导出超过 10000 条，请缩小日期或筛选范围", 413)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(FIELDS[dataset])
    write_csv_rows(writer, dataset, rows)
    return "\ufeff" + output.getvalue(), snapshot


def write_csv_rows(writer, dataset, rows):
    for row in rows:
        writer.writerow([_csv_cell(row.get(field), field in {"sequence", "cost_points", "available_delta", "reserved_delta", "price_version", "created_at", "updated_at"}) for field in FIELDS[dataset]])


def summary(tenant_id, path=None, *, start=None, end=None, now=None, include_shop_visits=False):
    begin, finish, start, end = _dates(start, end, required=True, now=now)
    with _snapshot(path) as conn:
        _scope(conn, tenant_id)
        scope = "request_tenant_id<> 'MAIN'" if tenant_id is None else "request_tenant_id=?"
        values = () if tenant_id is None else (tenant_id,)
        groups = [dict(row) for row in conn.execute(f"""SELECT status,mode,count(*) AS count
            FROM deliveries WHERE {scope} AND created_at>=? AND created_at<? GROUP BY status,mode""", (*values, begin, finish))]
        points = {kind: 0 for kind in KINDS}
        ledger_scope = "j.tenant_id<> 'MAIN'" if tenant_id is None else "j.tenant_id=?"
        # Start with the date-scoped journals, then read postings through their journal index.
        # Python integer accumulation avoids SQLite SUM overflow across tenants.
        for row in conn.execute(f"""SELECT j.kind,e.delta_points FROM point_journals j
                CROSS JOIN point_entries e ON e.journal_id=j.id CROSS JOIN point_accounts a ON a.id=e.account_id
                WHERE {ledger_scope} AND j.created_at>=? AND j.created_at<?
                    AND a.tenant_id=j.tenant_id AND a.kind IN ('available','reserved')""", (*values, begin, finish)):
            points[row["kind"]] += row["delta_points"]
        holdings_scope = "w.tenant_id<> 'MAIN'" if tenant_id is None else "w.tenant_id=?"
        available = reserved = locked = 0
        for row in conn.execute(f"""SELECT a.balance_points AS available,r.balance_points AS reserved,w.locked_reason
                FROM wallets w JOIN point_accounts a ON a.id=w.available_account_id
                JOIN point_accounts r ON r.id=w.reserved_account_id WHERE {holdings_scope}""", values):
            available += row["available"]
            reserved += row["reserved"]
            locked += bool(row["locked_reason"])
        visits = None
        if include_shop_visits and tenant_id is not None:
            visits = sum(row[0] for row in conn.execute("""SELECT started FROM shop_visitor_days
                WHERE tenant_id=? AND day>=? AND day<?""", (tenant_id, begin // 86400, finish // 86400)))
    captured, reversed_points = -points["capture"], points["reversal"]
    result = {"start": start, "end": end, "timezone": "UTC", "deliveries": groups,
            "captured_points": str(captured), "reversed_points": str(reversed_points),
            "net_consumed_points": str(captured - reversed_points), "credited_points": str(points["recharge"]),
            "adjustment_points": str(points["adjustment"]), "available_now": str(available),
            "reserved_now": str(reserved), "locked_wallets_now": locked}
    if visits is not None:
        result["visitor_sessions_started"] = str(visits)
    return result
