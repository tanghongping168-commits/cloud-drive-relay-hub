"""Agent identity and shop onboarding, isolated from administrator routes."""
import hashlib
import json
import os
import sqlite3
import time
from urllib.parse import urlsplit

from flask import Blueprint, current_app, g, jsonify, render_template, request

from src.db.distribution import DistributionError, rate_limit, require_initialized
from src.services.agent_auth_service import (
    agent_required, change_password, csrf_token, login_agent, logout_agent,
)
from src.services.domain_service import resolve_host
from src.services.tenant_service import get_agent, register_agent, update_contact
from src.db.wallets import ledger_entries, wallet_summary
from src.services import agent_account_service as agent_accounts
from src.services.credential_vault import CredentialVault

agent_bp = Blueprint("agents", __name__)


def json_fields(required):
    if not request.is_json:
        raise DistributionError("INVALID_ARGUMENT", "请使用 JSON 请求")
    raw = request.stream.read(32769)
    if len(raw) > 32768:
        raise DistributionError("PAYLOAD_TOO_LARGE", "请求内容过大", 413)
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise DistributionError("INVALID_ARGUMENT", "JSON 格式无效") from exc
    if not isinstance(data, dict) or set(data) != set(required):
        raise DistributionError("INVALID_ARGUMENT", "请求字段不正确")
    return data


def success(data, status=200):
    response = jsonify(success=True, data=data)
    response.status_code = status
    return response


def limited(scope, limit=20, window=3600):
    # Only Flask's trusted remote address; never take arbitrary forwarded headers.
    identity = hashlib.sha256((request.remote_addr or "unknown").encode()).hexdigest()
    rate_limit(scope, identity, limit, window, int(time.time()))


def session_response(raw, status=200):
    response = success({"csrf_token": csrf_token(raw, current_app.config["DISTRIBUTION_SECRET"])}, status)
    response.set_cookie(current_app.config["DISTRIBUTION_COOKIE_NAME"], raw,
                        max_age=86400, httponly=True, secure=current_app.config["DISTRIBUTION_COOKIE_SECURE"],
                        samesite="Lax", path="/")
    return response


@agent_bp.before_request
def only_control_host():
    if not current_app.config.get("DISTRIBUTION_ENABLED"):
        raise DistributionError("NOT_FOUND", "代理功能尚未启用", 404)
    if not getattr(g, "distribution_context", None) or g.distribution_context.tenant_id != "MAIN":
        raise DistributionError("FORBIDDEN", "请从总站进入代理管理", 403)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("Origin")
        if ((origin and origin != request.host_url.rstrip("/"))
                or request.headers.get("Sec-Fetch-Site") == "cross-site"):
            raise DistributionError("CSRF_FAILED", "请在本站完成操作", 403)


@agent_bp.get("/agent")
def console():
    return render_template("agent/console.html", has_agent_session=bool(
        request.cookies.get(current_app.config["DISTRIBUTION_COOKIE_NAME"])))


@agent_bp.post("/agent-api/v1/registrations")
def registration():
    if not current_app.config["DISTRIBUTION_REGISTRATION_ENABLED"]:
        raise DistributionError("REGISTRATION_CLOSED", "注册暂时关闭", 403)
    limited("registration")
    rate_limit("registration-global", "all", 1000, 3600, int(time.time()))
    data = json_fields({"login_name", "password"})
    user = register_agent(data["login_name"], data["password"], request.headers.get("Idempotency-Key"),
                          current_app.config["DISTRIBUTION_MANAGED_DOMAIN"],
                          current_app.config["DISTRIBUTION_SECRET"],
                          current_app.config["DISTRIBUTION_MANAGED_DOMAINS_READY"])
    response = session_response(login_agent(user["login_name"], data["password"]), 201)
    return response


@agent_bp.post("/agent-api/v1/sessions")
def login():
    limited("login", 10, 300)
    data = json_fields({"login_name", "password"})
    return session_response(login_agent(data["login_name"], data["password"]))


@agent_bp.delete("/agent-api/v1/session")
@agent_required
def logout():
    logout_agent(request.cookies.get(current_app.config["DISTRIBUTION_COOKIE_NAME"]))
    response = success({})
    response.delete_cookie(current_app.config["DISTRIBUTION_COOKIE_NAME"], path="/",
                           secure=current_app.config["DISTRIBUTION_COOKIE_SECURE"], httponly=True, samesite="Lax")
    return response


@agent_bp.get("/agent-api/v1/me")
@agent_required
def me():
    raw = request.cookies[current_app.config["DISTRIBUTION_COOKIE_NAME"]]
    data = get_agent(g.agent_identity["id"])
    data["csrf_token"] = csrf_token(raw, current_app.config["DISTRIBUTION_SECRET"])
    data["shop_url"] = None
    if (data["status"] == "active" and data["domain_status"] == "active"
            and current_app.config["DISTRIBUTION_SHOPS_READY"]):
        from src.services.system_config_service import is_frontend_enabled
        if is_frontend_enabled():
            try:
                target = resolve_host(data["hostname"])
            except DistributionError:
                pass  # A domain may still carry an expired validation receipt.
            else:
                if target.tenant_id == data["tenant_id"]:
                    scheme = "https" if current_app.config["DISTRIBUTION_COOKIE_SECURE"] or request.is_secure else "http"
                    # A loopback preview uses the dev server's port for each local shop.
                    control = urlsplit(request.host_url)
                    port = (f":{control.port}" if target.hostname.endswith(".localhost")
                            and control.hostname in {"localhost", "127.0.0.1", "::1"} and control.port else "")
                    data["shop_url"] = f"{scheme}://{target.hostname}{port}/"
    return success(data)


@agent_bp.put("/agent-api/v1/contact")
@agent_required
def contact():
    data = json_fields({"contact"})
    update_contact(g.agent_identity["tenant_id"], data, g.agent_identity["id"])
    return success({"contact": data["contact"]})


@agent_bp.post("/agent-api/v1/password")
@agent_required
def password():
    limited("change-password", 5, 300)
    data = json_fields({"old_password", "new_password"})
    change_password(g.agent_identity["id"], data["old_password"], data["new_password"])
    return _password_changed()


def _password_changed():
    response = success({"requires_login": True})
    response.delete_cookie(current_app.config["DISTRIBUTION_COOKIE_NAME"], path="/",
                           secure=current_app.config["DISTRIBUTION_COOKIE_SECURE"], httponly=True, samesite="Lax")
    return response


@agent_bp.post("/agent-api/v1/password/recovery-code")
@agent_required
def password_recovery_code():
    from src.services.agent_auth_service import issue_recovery_code
    limited("agent-recovery-issue", 5, 300)
    data = json_fields({"password"})
    return success({"code": issue_recovery_code(g.agent_identity["id"], data["password"])})


@agent_bp.post("/agent-api/v1/password/recovery")
def password_recovery():
    from src.services.agent_auth_service import recover_password
    limited("agent-recovery-use", 5, 300)
    data = json_fields({"login_name", "recovery_code", "new_password"})
    recover_password(data["login_name"], data["recovery_code"], data["new_password"])
    return _password_changed()


@agent_bp.get("/agent-api/v1/wallet")
@agent_required
def wallet():
    return success(wallet_summary(g.agent_identity["tenant_id"]))


@agent_bp.get("/agent-api/v1/dashboard")
@agent_required
def dashboard():
    from src.services import distribution_report_service as reports
    return success(reports.summary(g.agent_identity["tenant_id"], include_shop_visits=True,
                                   **reports.parse_options(request.args, summary=True)))


@agent_bp.get("/agent-api/v1/resources", defaults={"dataset": "resources"})
@agent_bp.get("/agent-api/v1/requests", defaults={"dataset": "requests"})
@agent_required
def inventory(dataset):
    from src.db.agent_inventory import inventory as list_inventory
    return success(list_inventory(dataset, g.agent_identity["tenant_id"], request.args))


@agent_bp.get("/agent-api/v1/deliveries")
@agent_required
def delivery_history():
    from src.services.distribution_admin_service import activity
    try:
        before = int(request.args["before"]) if "before" in request.args else None
    except (ValueError,TypeError) as exc:
        raise DistributionError("INVALID_ARGUMENT", "分页参数无效") from exc
    return success(activity(g.agent_identity["tenant_id"],before=before))


@agent_bp.get("/agent-api/v1/wallet/entries")
@agent_required
def entries():
    try:
        limit = int(request.args.get("limit", "50"))
        before = int(request.args["before"]) if "before" in request.args else None
    except (ValueError, TypeError) as exc:
        raise DistributionError("INVALID_ARGUMENT", "分页参数无效") from exc
    return success({"items": ledger_entries(g.agent_identity["tenant_id"], limit, before)})


@agent_bp.get("/agent/reports")
@agent_required
def report_page():
    raw = request.cookies[current_app.config["DISTRIBUTION_COOKIE_NAME"]]
    return render_template("distribution/reports.html", is_admin=False,
        export_enabled=current_app.config["DISTRIBUTION_REPORT_EXPORT_ENABLED"],
        export_owner=g.agent_identity["id"], export_csrf=csrf_token(raw, current_app.config["DISTRIBUTION_SECRET"]))


@agent_bp.get("/agent-api/v1/reports/summary")
@agent_required
def report_summary():
    from src.services import distribution_report_service as reports
    return success(reports.summary(g.agent_identity["tenant_id"], **reports.parse_options(request.args, summary=True)))


@agent_bp.get("/agent-api/v1/reports/<dataset>")
@agent_required
def report_records(dataset):
    from src.services import distribution_report_service as reports
    return success(reports.records(dataset, g.agent_identity["tenant_id"], **reports.parse_options(request.args)))


@agent_bp.get("/agent-api/v1/reports/<dataset>/export")
@agent_required
def report_export(dataset):
    from src.routes.distribution_report_helpers import csv_response
    limited("report-export:" + g.agent_identity["id"], 10, 300)
    return csv_response(dataset, g.agent_identity["tenant_id"], request.args)


@agent_bp.post("/agent-api/v1/reports/exports")
@agent_required
def report_export_create():
    from src.routes.distribution_report_helpers import export_create
    return export_create()


@agent_bp.get("/agent-api/v1/reports/exports")
@agent_required
def report_export_list():
    from src.routes.distribution_report_helpers import export_list
    return export_list()


@agent_bp.get("/agent-api/v1/reports/exports/<identity>")
@agent_required
def report_export_detail(identity):
    from src.routes.distribution_report_helpers import export_detail
    return export_detail(identity)


@agent_bp.post("/agent-api/v1/reports/exports/<identity>/cancel")
@agent_required
def report_export_cancel(identity):
    from src.routes.distribution_report_helpers import export_cancel
    return export_cancel(identity)


@agent_bp.get("/agent-api/v1/reports/exports/<identity>/download")
@agent_required
def report_export_download(identity):
    from src.routes.distribution_report_helpers import export_download
    return export_download(identity)


@agent_bp.get("/agent-api/v1/accounts")
@agent_required
def accounts():
    from src.services.distribution_provider_policy import approved_transfers, approved_recovery
    from src.services.remote_transfer_recovery_service import configured as recovery_enabled
    ready = True
    try:
        CredentialVault.configured()
    except DistributionError:
        ready = False
    return success({"items": agent_accounts.list_accounts(g.agent_identity["tenant_id"], g.agent_identity["id"]),
                    "platforms": agent_accounts.PLATFORMS, "credential_storage_ready": ready,
                    "qr_login_platforms": qr_platforms() if ready else [],
                    "transfer_platforms": approved_transfers(),
                    "recovery_platforms": approved_recovery() if recovery_enabled() else []})


def qr_platforms():
    from src.services.agent_qr_service import CLOUD, UC_CLOUD, ALIYUN_CLOUD
    return [cloud for cloud, flag in ((CLOUD, "DISTRIBUTION_QR_LOGIN_ENABLED"),
                                      (UC_CLOUD, "DISTRIBUTION_UC_QR_LOGIN_ENABLED"),
                                      (ALIYUN_CLOUD, "DISTRIBUTION_ALIYUN_QR_LOGIN_ENABLED"))
            if current_app.config.get(flag) is True]


def qr_context(*, enabled=True):
    if enabled and not qr_platforms():
        raise DistributionError("QR_DISABLED", "扫码授权尚未启用，请使用手动凭证添加", 403)
    from src.services.agent_auth_service import digest_token
    return (g.agent_identity["tenant_id"],g.agent_identity["id"],
            digest_token(request.cookies[current_app.config["DISTRIBUTION_COOKIE_NAME"]]))


@agent_bp.post("/agent-api/v1/account-authorizations")
@agent_required
def qr_create():
    from src.services.agent_qr_service import create_authorization
    identity=qr_context()
    limited("qr-create:"+g.agent_identity["id"],10,300)
    rate_limit("qr-create-global","all",100,300,int(time.time()))
    return success(create_authorization(*identity,json_fields({"cloud_name","account_name"}),
        request.headers.get("Idempotency-Key"),current_app.config["DISTRIBUTION_SECRET"],enabled_clouds=qr_platforms()))


@agent_bp.post("/agent-api/v1/account-authorizations/<identity>/poll")
@agent_required
def qr_poll(identity):
    from src.services.agent_qr_service import poll_authorization
    context=qr_context()
    limited("qr-poll:"+g.agent_identity["id"],180,300)
    json_fields(set())
    return success(poll_authorization(*context,identity,current_app.config["DISTRIBUTION_SECRET"],enabled_clouds=qr_platforms()))


@agent_bp.post("/agent-api/v1/account-authorizations/<identity>/cancel")
@agent_required
def qr_cancel(identity):
    from src.services.agent_qr_service import cancel_authorization
    context=qr_context(enabled=False)
    json_fields(set())
    return success(cancel_authorization(*context,identity))


@agent_bp.post("/agent-api/v1/account-authorizations/<identity>/commit")
@agent_required
def qr_commit(identity):
    from src.services.agent_qr_service import commit_authorization
    context=qr_context()
    data=json_fields({"confirmed"})
    return success(commit_authorization(*context,identity,data["confirmed"],current_app.config["DISTRIBUTION_SECRET"],enabled_clouds=qr_platforms()))


@agent_bp.get("/agent-api/v1/notifications")
@agent_required
def notifications():
    from src.services.notification_service import list_notifications
    try:
        limit = int(request.args.get("limit", "30"))
        before = int(request.args["before"]) if "before" in request.args else None
    except (ValueError,TypeError) as exc:
        raise DistributionError("INVALID_ARGUMENT", "分页参数无效") from exc
    return success(list_notifications(g.agent_identity["tenant_id"], g.agent_identity["id"], limit=limit, before=before))


@agent_bp.post("/agent-api/v1/notifications/read")
@agent_required
def notifications_read():
    from src.services.notification_service import mark_read
    data = json_fields({"through"})
    return success({"updated": mark_read(g.agent_identity["tenant_id"], g.agent_identity["id"], data["through"])})


@agent_bp.post("/agent-api/v1/accounts")
@agent_required
def account_create():
    limited("account-create", 30, 300)
    data = json_fields({"cloud_name", "account_name", "credential", "extra_data"})
    return success(agent_accounts.create_account(g.agent_identity["tenant_id"], data, g.agent_identity["id"],
                   request_key=request.headers.get("Idempotency-Key"),
                   request_secret=current_app.config["DISTRIBUTION_SECRET"]), 201)


@agent_bp.patch("/agent-api/v1/accounts/<int:account_id>")
@agent_required
def account_update(account_id):
    data = json_fields({"credential_generation", "changes"})
    return success(agent_accounts.update_account(g.agent_identity["tenant_id"], account_id,
                   data["credential_generation"], data["changes"], g.agent_identity["id"]))


@agent_bp.delete("/agent-api/v1/accounts/<int:account_id>")
@agent_required
def account_delete(account_id):
    data = json_fields({"credential_generation"})
    agent_accounts.delete_account(g.agent_identity["tenant_id"], account_id, data["credential_generation"], g.agent_identity["id"])
    return success({})


@agent_bp.post("/agent-api/v1/accounts/<int:account_id>/inspection")
@agent_required
def account_inspect(account_id):
    json_fields(set())
    rate_limit("account-inspect", g.agent_identity["id"], 10, 300, int(time.time()))
    rate_limit("account-inspect-global", "all", 200, 300, int(time.time()))
    return success(agent_accounts.inspect_account(g.agent_identity["tenant_id"], account_id, g.agent_identity["id"]))


def init_distribution(app):
    def env_bool(name, default=False):
        return os.getenv(name, "true" if default else "false").lower() == "true"

    app.config.setdefault("DISTRIBUTION_ENABLED", env_bool("DISTRIBUTION_ENABLED"))
    app.config.setdefault("DISTRIBUTION_SECRET", os.getenv("DISTRIBUTION_SECRET", ""))
    app.config.setdefault("DISTRIBUTION_MANAGED_DOMAIN", os.getenv("DISTRIBUTION_MANAGED_DOMAIN", ""))
    app.config.setdefault("DISTRIBUTION_REGISTRATION_ENABLED", env_bool("DISTRIBUTION_REGISTRATION_ENABLED", True))
    app.config.setdefault("DISTRIBUTION_MANAGED_DOMAINS_READY", env_bool("DISTRIBUTION_MANAGED_DOMAINS_READY"))
    app.config.setdefault("DISTRIBUTION_SHOPS_READY", env_bool("DISTRIBUTION_SHOPS_READY"))
    app.config.setdefault("DISTRIBUTION_INGRESS_IPS", os.getenv("DISTRIBUTION_INGRESS_IPS", ""))
    app.config.setdefault("DISTRIBUTION_CREDENTIAL_KEYS", os.getenv("DISTRIBUTION_CREDENTIAL_KEYS", ""))
    app.config.setdefault("DISTRIBUTION_CREDENTIAL_ACTIVE_KEY", os.getenv("DISTRIBUTION_CREDENTIAL_ACTIVE_KEY", ""))
    app.config.setdefault("DISTRIBUTION_COOKIE_SECURE", env_bool("DISTRIBUTION_COOKIE_SECURE", True))
    app.config.setdefault("DISTRIBUTION_QR_LOGIN_ENABLED", env_bool("DISTRIBUTION_QR_LOGIN_ENABLED"))
    app.config.setdefault("DISTRIBUTION_UC_QR_LOGIN_ENABLED", env_bool("DISTRIBUTION_UC_QR_LOGIN_ENABLED"))
    app.config.setdefault("DISTRIBUTION_ALIYUN_QR_LOGIN_ENABLED", env_bool("DISTRIBUTION_ALIYUN_QR_LOGIN_ENABLED"))
    app.config.setdefault("DISTRIBUTION_REPORT_EXPORT_ENABLED", env_bool("DISTRIBUTION_REPORT_EXPORT_ENABLED"))
    app.config.setdefault("DISTRIBUTION_COOKIE_NAME", "__Host-agent_session" if app.config["DISTRIBUTION_COOKIE_SECURE"] else "agent_session")
    app.config.setdefault("DISTRIBUTION_VISITOR_COOKIE_NAME", "__Host-shop_visitor" if app.config["DISTRIBUTION_COOKIE_SECURE"] else "shop_visitor")
    app.register_blueprint(agent_bp)
    from src.routes.agent_domain_routes import domain_bp
    app.register_blueprint(domain_bp)
    from src.routes.distribution_admin_routes import admin_bp
    app.register_blueprint(admin_bp)
    from src.routes.shop_routes import shop_bp
    app.register_blueprint(shop_bp)

    @app.errorhandler(DistributionError)
    def distribution_error(exc):
        response = jsonify(success=False, code=exc.code, message=exc.message)
        response.status_code = exc.status
        if exc.status == 429 or exc.status == 503 and hasattr(exc, "retry_after"):
            response.headers["Retry-After"] = str(getattr(exc, "retry_after", 300))
        return response

    @app.before_request
    def identify_distribution_host():
        if not app.config["DISTRIBUTION_ENABLED"] or request.path == "/healthz":
            return None
        if not isinstance(app.config["DISTRIBUTION_SECRET"], str) or len(app.config["DISTRIBUTION_SECRET"]) < 32:
            raise DistributionError("INSECURE_CONFIGURATION", "代理系统安全配置未完成", 503)
        require_initialized()
        try:
            context = resolve_host(request.host)
        except sqlite3.Error as exc:
            raise DistributionError("TEMPORARILY_UNAVAILABLE", "服务暂时不可用", 503) from exc
        g.distribution_context = context
        if context.tenant_id != "MAIN":
            if request.path.startswith(("/static/", "/themes/")) or request.path == "/favicon.ico":
                return None
            if not app.config["DISTRIBUTION_SHOPS_READY"]:
                raise DistributionError("SHOP_NOT_READY", "店铺出链功能尚未启用", 503)
            if request.blueprint == "shops":
                return None
            if request.path in {"/", "/search"} and request.method in {"GET", "HEAD"}:
                from src.routes.shop_routes import render_shop
                try:
                    return render_shop()
                except sqlite3.Error as exc:
                    raise DistributionError("TEMPORARILY_UNAVAILABLE", "店铺暂时不可用", 503) from exc
            # Never expose legacy global APIs or MAIN's private resource hall.
            raise DistributionError("NOT_FOUND", "店铺入口不存在", 404)

    @app.after_request
    def protect_agent_responses(response):
        context = getattr(g, "distribution_context", None)
        if request.path.startswith(("/agent", "/shop-api/", "/payments/", "/admin/distribution", "/admin/api/distribution/",
                                    "/admin/requests", "/admin/api/requests")) or (context and context.tenant_id != "MAIN"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Content-Security-Policy"] = "frame-ancestors 'none'; object-src 'none'; base-uri 'self'"
        return response


@agent_bp.errorhandler(sqlite3.Error)
def agent_database_error(exc):
    current_app.logger.error("Agent database operation failed", exc_info=True)
    return jsonify(success=False, code="TEMPORARILY_UNAVAILABLE", message="服务暂时不可用，请稍后重试"), 503
