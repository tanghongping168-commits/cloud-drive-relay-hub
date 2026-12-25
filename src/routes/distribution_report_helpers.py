"""Shared HTTP projections; authentication and scope stay with each blueprint."""
import time

from flask import Response, current_app, g, request, send_file
from werkzeug.datastructures import MultiDict

from src.db.distribution import DistributionError
from src.services import distribution_report_service as reports


def query_scope(*, administrator=False):
    args = request.args.copy()
    tenant_id = None
    if administrator:
        if "tenant_id" in args:
            if len(args.getlist("tenant_id")) != 1:
                raise DistributionError("INVALID_ARGUMENT", "代理筛选参数无效")
            tenant_id = args.pop("tenant_id") or None
    return tenant_id, args


def csv_response(dataset, tenant_id, arguments):
    body, snapshot = reports.export_csv(dataset, tenant_id, **reports.parse_options(arguments, export=True))
    response = Response(body, content_type="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = f'attachment; filename="distribution-{dataset}.csv"'
    response.headers["X-Report-Snapshot"] = snapshot
    return response


def _export_identity(administrator):
    if not current_app.config.get("DISTRIBUTION_REPORT_EXPORT_ENABLED"):
        raise DistributionError("EXPORT_DISABLED", "后台导出尚未启用", 403)
    return ("admin", g.distribution_admin_actor) if administrator else ("agent", g.agent_identity["id"])


def export_create(*, administrator=False):
    from src.db.distribution import rate_limit
    from src.routes.agent_routes import json_fields, success
    from src.services import report_export_service as exports
    kind, creator = _export_identity(administrator)
    if request.args:
        raise DistributionError("INVALID_ARGUMENT", "导出提交不接受查询参数")
    rate_limit("report-job-create:" + kind, creator, 10, 300, int(time.time()))
    data = json_fields({"dataset", "filters"})
    filters = data["filters"]
    if not isinstance(filters, dict) or any(not isinstance(v, str) or len(v)>256 for v in filters.values()):
        raise DistributionError("INVALID_ARGUMENT", "导出筛选无效")
    filters = MultiDict(filters)
    tenant_id = (filters.pop("tenant_id", None) or None) if administrator else None
    result = exports.create(kind, creator, data["dataset"], reports.parse_options(filters, export=True),
                            request.headers.get("Idempotency-Key"), tenant_id=tenant_id)
    return success(result, 202 if result["status"] in {"queued", "running"} else 200)


def export_list(*, administrator=False):
    from src.db.distribution import rate_limit
    from src.routes.agent_routes import success
    from src.services import report_export_service as exports
    kind, creator = _export_identity(administrator)
    if set(request.args) - {"before"} or any(len(request.args.getlist(k)) != 1 for k in request.args):
        raise DistributionError("INVALID_ARGUMENT", "导出分页无效")
    before = reports._number(request.args.get("before"))
    rate_limit("report-job-read:" + kind, creator, 120, 300, int(time.time()))
    return success(exports.listing(kind, creator, before=before))


def export_detail(identity, *, administrator=False):
    from src.db.distribution import rate_limit
    from src.routes.agent_routes import success
    from src.services import report_export_service as exports
    kind, creator = _export_identity(administrator)
    if request.args:
        raise DistributionError("INVALID_ARGUMENT", "导出任务不接受筛选参数")
    rate_limit("report-job-read:" + kind, creator, 120, 300, int(time.time()))
    return success(exports.detail(kind, creator, identity))


def export_cancel(identity, *, administrator=False):
    from src.db.distribution import rate_limit
    from src.routes.agent_routes import json_fields, success
    from src.services import report_export_service as exports
    kind, creator = _export_identity(administrator)
    json_fields(set())
    if request.args:
        raise DistributionError("INVALID_ARGUMENT", "导出任务不接受筛选参数")
    rate_limit("report-job-cancel:" + kind, creator, 20, 300, int(time.time()))
    return success(exports.cancel(kind, creator, identity))


def export_download(identity, *, administrator=False):
    from src.db.distribution import rate_limit
    from src.services import report_export_service as exports
    kind, creator = _export_identity(administrator)
    if request.args:
        raise DistributionError("INVALID_ARGUMENT", "下载不接受筛选参数")
    rate_limit("report-job-download:" + kind, creator, 10, 300, int(time.time()))
    stream, job = exports.open_download(kind, creator, identity)
    try:
        response = send_file(stream, as_attachment=True, download_name=f'distribution-{job["dataset"]}-{identity}.csv',
                             mimetype="text/csv", conditional=False, etag=job["artifact_digest"], max_age=0)
        response.content_length = job["byte_count"]
        response.headers["X-Report-Snapshot"] = str(job["snapshot_sequence"])
        response.call_on_close(stream.close)
        return response
    except BaseException:
        stream.close()
        raise
