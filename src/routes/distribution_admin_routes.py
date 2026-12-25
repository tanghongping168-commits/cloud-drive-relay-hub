"""Existing MAIN administrator identity plus session-bound mutation CSRF."""
import hashlib
import hmac
import sqlite3

from flask import Blueprint,current_app,g,jsonify,render_template,request

from src.db.distribution import DistributionError
from src.routes.agent_routes import json_fields,success
from src.services import distribution_admin_service as admin

admin_bp = Blueprint("distribution_admin",__name__)


def admin_csrf(token):
    return hmac.new(current_app.config["DISTRIBUTION_SECRET"].encode(),("distribution-admin:"+token).encode(),hashlib.sha256).hexdigest()


@admin_bp.before_request
def authorize():
    if not current_app.config.get("DISTRIBUTION_ENABLED"):
        raise DistributionError("NOT_FOUND","代理功能尚未启用",404)
    if not getattr(g,"distribution_context",None) or g.distribution_context.tenant_id!="MAIN":
        raise DistributionError("FORBIDDEN","请从总站管理",403)
    from src.utils.auth_utils import validate_jwt_token
    import jwt
    token = request.cookies.get("token","")
    try:
        payload = validate_jwt_token(token)
    except (jwt.InvalidTokenError,ValueError,TypeError):
        raise DistributionError("AUTH_REQUIRED","请先登录总站管理后台",401)
    g.distribution_admin_actor = "admin:"+hashlib.sha256(payload["sub"].encode()).hexdigest()[:24]
    if request.method not in {"GET","HEAD","OPTIONS"}:
        supplied = request.headers.get("X-Distribution-Admin-CSRF","")
        if (not supplied.isascii() or not hmac.compare_digest(supplied,admin_csrf(token))
                or request.headers.get("Sec-Fetch-Site")=="cross-site"
                or (request.headers.get("Origin") and request.headers["Origin"]!=request.host_url.rstrip("/"))):
            raise DistributionError("CSRF_FAILED","请求验证失败，请刷新页面",403)


@admin_bp.errorhandler(sqlite3.Error)
def database_error(exc):
    return jsonify(success=False,code="TEMPORARILY_UNAVAILABLE",message="服务暂时不可用，请稍后重试"),503


@admin_bp.get("/admin/distribution")
def page():
    return render_template("distribution/admin.html",csrf_token=admin_csrf(request.cookies["token"]))


@admin_bp.get("/admin/api/distribution/request-shops")
def request_shops():
    from src.db.resource_requests import pending_request_shops
    page = request.args.get("page", "1")
    if (set(request.args) - {"page"} or len(request.args.getlist("page")) > 1
            or not (1 <= len(page) <= 7 and page.isascii() and page.isdecimal() and int(page) > 0)):
        raise DistributionError("INVALID_ARGUMENT", "分页参数无效")
    return success(pending_request_shops(int(page)))


@admin_bp.get("/admin/api/distribution/tenants")
def tenants():
    return success(admin.list_tenants(query=request.args.get("q",""),status=request.args.get("status",""),after=request.args.get("after","")))


@admin_bp.get("/admin/api/distribution/tenants/<tenant_id>")
def tenant(tenant_id):
    return success(admin.tenant_detail(tenant_id))


@admin_bp.patch("/admin/api/distribution/tenants/<tenant_id>/status")
def status(tenant_id):
    data = json_fields({"expected","status","reason"})
    return success(admin.change_status(tenant_id,data["expected"],data["status"],data["reason"],g.distribution_admin_actor,request.headers.get("Idempotency-Key")))


@admin_bp.post("/admin/api/distribution/point-adjustments")
def adjustments():
    data = json_fields({"tenant_id","amount","reason"})
    return success(admin.adjust_points(data["tenant_id"],data["amount"],data["reason"],g.distribution_admin_actor,request.headers.get("Idempotency-Key")))


@admin_bp.get("/admin/api/distribution/pricing")
def pricing():
    return success({"items":admin.pricing_history()})


@admin_bp.post("/admin/api/distribution/pricing")
def publish_price():
    data = json_fields({"expected","points_per_yuan","delivery_cost_points","reason"})
    return success(admin.change_pricing(data["expected"],data["points_per_yuan"],data["delivery_cost_points"],data["reason"],g.distribution_admin_actor,request.headers.get("Idempotency-Key")))


@admin_bp.get("/admin/api/distribution/policy")
def policy():
    from src.services.distribution_policy_service import current_policy
    return success(current_policy())


@admin_bp.post("/admin/api/distribution/policy")
def publish_policy():
    from src.services.distribution_policy_service import publish_policy as publish
    data = json_fields({"expected", "depleted_notice_hours", "reason"})
    return success(publish(data["expected"], data["depleted_notice_hours"], data["reason"],
                           g.distribution_admin_actor, request.headers.get("Idempotency-Key")))


@admin_bp.get("/admin/api/distribution/tenants/<tenant_id>/entries")
def entries(tenant_id):
    admin.tenant_detail(tenant_id)
    return success({"items":admin.wallets.ledger_entries(tenant_id)})


@admin_bp.get("/admin/api/distribution/capacity")
def capacity():
    from src.services.distribution_limits_service import current_capacity
    if request.args:
        raise DistributionError("INVALID_ARGUMENT", "容量策略不接受筛选参数")
    return success(current_capacity())


@admin_bp.post("/admin/api/distribution/capacity")
def publish_capacity():
    from src.db.distribution import rate_limit
    from src.services.distribution_limits_service import publish_capacity as publish
    import time
    rate_limit("admin-capacity", g.distribution_admin_actor, 20, 300, int(time.time()))
    data = json_fields({"expected", "overrides", "reason"})
    return success(publish(data["expected"], data["overrides"], data["reason"],
                           g.distribution_admin_actor, request.headers.get("Idempotency-Key")))


@admin_bp.get("/admin/api/distribution/tenants/<tenant_id>/deliveries")
def deliveries(tenant_id):
    return success(admin.activity(tenant_id))


@admin_bp.get("/admin/api/distribution/public-access")
def public_access():
    from src.services.public_access_service import current_policy
    if request.args:
        raise DistributionError("INVALID_ARGUMENT", "访问预算不接受筛选参数")
    return success(current_policy())


@admin_bp.post("/admin/api/distribution/public-access")
def publish_public_access():
    from src.db.distribution import rate_limit
    from src.services.public_access_service import publish_policy
    import time
    rate_limit("admin-public-access", g.distribution_admin_actor, 20, 300, int(time.time()))
    data = json_fields({"expected", "overrides", "reason"})
    return success(publish_policy(data["expected"], data["overrides"], data["reason"],
                                 g.distribution_admin_actor, request.headers.get("Idempotency-Key")))


@admin_bp.get("/admin/api/distribution/operations")
def operations():
    return success(admin.operations())


@admin_bp.get("/admin/api/distribution/actions")
def actions():
    return success({"items":admin.action_history()})


@admin_bp.get("/admin/api/distribution/outbox/quarantined")
def quarantine():
    try:
        before = int(request.args["before"]) if "before" in request.args else None
    except (ValueError,TypeError) as exc:
        raise DistributionError("INVALID_ARGUMENT","分页参数无效") from exc
    return success(admin.quarantined_events(before=before))


@admin_bp.post("/admin/api/distribution/outbox/<event_id>/retry")
def retry_notification(event_id):
    data = json_fields({"reason"})
    return success(admin.retry_notification(event_id,data["reason"],g.distribution_admin_actor,request.headers.get("Idempotency-Key")))


@admin_bp.get("/admin/distribution/reports")
def report_page():
    return render_template("distribution/reports.html", is_admin=True,
        export_enabled=current_app.config["DISTRIBUTION_REPORT_EXPORT_ENABLED"],
        export_owner=g.distribution_admin_actor, export_csrf=admin_csrf(request.cookies["token"]))


@admin_bp.get("/admin/api/distribution/reports/summary")
def report_summary():
    from src.routes.distribution_report_helpers import query_scope
    from src.services import distribution_report_service as reports
    tenant_id, arguments = query_scope(administrator=True)
    return success(reports.summary(tenant_id, **reports.parse_options(arguments, summary=True)))


@admin_bp.get("/admin/api/distribution/reports/<dataset>")
def report_records(dataset):
    from src.routes.distribution_report_helpers import query_scope
    from src.services import distribution_report_service as reports
    tenant_id, arguments = query_scope(administrator=True)
    return success(reports.records(dataset, tenant_id, **reports.parse_options(arguments)))


@admin_bp.get("/admin/api/distribution/reports/<dataset>/export")
def report_export(dataset):
    from src.db.distribution import rate_limit
    from src.routes.distribution_report_helpers import csv_response, query_scope
    import time
    rate_limit("admin-report-export", g.distribution_admin_actor, 10, 300, int(time.time()))
    tenant_id, arguments = query_scope(administrator=True)
    return csv_response(dataset, tenant_id, arguments)


@admin_bp.post("/admin/api/distribution/reports/exports")
def report_export_create():
    from src.routes.distribution_report_helpers import export_create
    return export_create(administrator=True)


@admin_bp.get("/admin/api/distribution/reports/exports")
def report_export_list():
    from src.routes.distribution_report_helpers import export_list
    return export_list(administrator=True)


@admin_bp.get("/admin/api/distribution/reports/exports/<identity>")
def report_export_detail(identity):
    from src.routes.distribution_report_helpers import export_detail
    return export_detail(identity, administrator=True)


@admin_bp.post("/admin/api/distribution/reports/exports/<identity>/cancel")
def report_export_cancel(identity):
    from src.routes.distribution_report_helpers import export_cancel
    return export_cancel(identity, administrator=True)


@admin_bp.get("/admin/api/distribution/reports/exports/<identity>/download")
def report_export_download(identity):
    from src.routes.distribution_report_helpers import export_download
    return export_download(identity, administrator=True)


@admin_bp.get("/admin/api/distribution/recovery/<kind>")
def recovery_list(kind):
    from src.services.distribution_recovery_service import list_cases
    if set(request.args) - {"before"} or ("before" in request.args and len(request.args.getlist("before")) != 1):
        raise DistributionError("INVALID_ARGUMENT", "核对分页参数无效")
    value = request.args.get("before")
    if value is not None and (not value.isascii() or not value.isdigit() or len(value) > 19):
        raise DistributionError("INVALID_ARGUMENT", "核对分页参数无效")
    return success(list_cases(kind, before=int(value) if value is not None else None))


@admin_bp.get("/admin/api/distribution/recovery/<kind>/<identity>")
def recovery_detail(kind, identity):
    from src.services.distribution_recovery_service import case_detail
    return success(case_detail(kind, identity, current_app.config["DISTRIBUTION_SECRET"]))


@admin_bp.post("/admin/api/distribution/recovery/<kind>/<identity>/resolve")
def recovery_resolve(kind, identity):
    from src.db.distribution import rate_limit
    from src.services.distribution_recovery_service import reconcile_case
    import time
    rate_limit("admin-recovery", g.distribution_admin_actor, 20, 300, int(time.time()))
    data = json_fields({"expected","confirmation","reviewed","outcome","evidence","reason"})
    return success(reconcile_case(kind, identity, data, current_app.config["DISTRIBUTION_SECRET"],
                                  g.distribution_admin_actor, request.headers.get("Idempotency-Key")))
