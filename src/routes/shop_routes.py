"""Anonymous storefront API. No arbitrary URL or owner/account parameters."""
from functools import wraps
import hashlib
import hmac
import json
import sqlite3
import time

from flask import Blueprint, Response, current_app, g, jsonify, request, render_template, stream_with_context

from src.db.distribution import DistributionError, read_connection, rate_limit_many
from src.db.wallets import wallet_summary
from src.services.agent_auth_service import csrf_token
from src.services.shop_ticket_service import create_visitor, renew_visitor, visitor_ref
from src.services import delivery_service, shop_search_service

shop_bp = Blueprint("shops", __name__)


@shop_bp.before_request
def only_shop_host():
    if (not current_app.config.get("DISTRIBUTION_ENABLED") or not current_app.config.get("DISTRIBUTION_SHOPS_READY")
            or not getattr(g, "distribution_context", None) or g.distribution_context.tenant_id == "MAIN"):
        raise DistributionError("NOT_FOUND", "店铺入口不存在", 404)
    origin = request.headers.get("Origin")
    if ((origin and origin != request.host_url.rstrip("/")) or request.headers.get("Sec-Fetch-Site") == "cross-site"):
        raise DistributionError("CSRF_FAILED", "请在本站完成操作", 403)


def visitor_required(function):
    @wraps(function)
    def run(*args, **kwargs):
        raw = request.cookies.get(current_app.config["DISTRIBUTION_VISITOR_COOKIE_NAME"])
        with read_connection() as conn:
            g.visitor_ref = visitor_ref(conn, g.distribution_context.tenant_id, raw, int(time.time()))
        g.visitor_token = raw
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            supplied = request.headers.get("X-CSRF-Token", "")
            expected = csrf_token(raw, current_app.config["DISTRIBUTION_SECRET"])
            if not isinstance(supplied, str) or len(supplied) != 64 or not supplied.isascii() or not hmac.compare_digest(supplied, expected):
                raise DistributionError("CSRF_FAILED", "操作校验已失效，请刷新页面", 403)
            renew_visitor(g.distribution_context.tenant_id, raw)
            g.renew_visitor_cookie = True
        return function(*args, **kwargs)
    return run


def _success(data, status=200):
    return jsonify(success=True, data=data), status


def _limited(scope, limit, *, window=300):
    ip = hashlib.sha256((request.remote_addr or "unknown").encode()).hexdigest()
    prefix = "shop-" + scope
    budgets = [(prefix + "-ip", ip, limit),
               (prefix + "-tenant", g.distribution_context.tenant_id, limit * 20)]
    if getattr(g, "visitor_ref", None):
        budgets.append((prefix + "-visitor", g.visitor_ref, limit))
    rate_limit_many(budgets, window, int(time.time()))


@shop_bp.post("/shop-api/v1/session")
def session():
    from src.routes.agent_routes import json_fields
    json_fields(set())
    _limited("session", 30)
    owner = g.distribution_context.tenant_id
    raw = request.cookies.get(current_app.config["DISTRIBUTION_VISITOR_COOKIE_NAME"])
    try:
        renew_visitor(owner, raw)
    except DistributionError as exc:
        if exc.code not in {"INVALID_TOKEN", "VISITOR_EXPIRED"}:
            raise
        raw = create_visitor(owner)
    response = jsonify(success=True, data={"csrf_token": csrf_token(raw, current_app.config["DISTRIBUTION_SECRET"])})
    response.set_cookie(current_app.config["DISTRIBUTION_VISITOR_COOKIE_NAME"], raw, max_age=86400,
                        httponly=True, secure=current_app.config["DISTRIBUTION_COOKIE_SECURE"], samesite="Strict", path="/")
    return response


@shop_bp.after_request
def refresh_visitor_cookie(response):
    if getattr(g, "renew_visitor_cookie", False):
        response.set_cookie(current_app.config["DISTRIBUTION_VISITOR_COOKIE_NAME"], g.visitor_token, max_age=86400,
                            httponly=True, secure=current_app.config["DISTRIBUTION_COOKIE_SECURE"], samesite="Strict", path="/")
    return response


def _search_keyword():
    if set(request.args) != {"q"} or len(request.args.getlist("q")) != 1:
        raise DistributionError("INVALID_ARGUMENT", "搜索参数无效")
    return request.args["q"]


@shop_bp.get("/shop-api/v1/search")
@visitor_required
def search():
    keyword = _search_keyword()
    _limited("search", 20)
    return _success({"items": shop_search_service.search_shop(g.distribution_context.tenant_id, g.visitor_token, keyword)})


@shop_bp.get("/shop-api/v1/search/stream")
@visitor_required
def search_stream():
    keyword = _search_keyword()
    _limited("search", 20)
    batches = shop_search_service.stream_shop(g.distribution_context.tenant_id, g.visitor_token, keyword)

    def event(data):
        return "data: " + json.dumps(data, ensure_ascii=True, separators=(",", ":")) + "\n\n"

    def generate():
        total = 0
        try:
            yield event({"type": "start"})
            for batch in batches:
                if batch is None:
                    yield ": ping\n\n"
                else:
                    total += len(batch)
                    yield event({"type": "update", "items": batch})
            yield event({"type": "complete", "count": total})
        except DistributionError as exc:
            if exc.code in {"VISITOR_EXPIRED", "SHOP_UNAVAILABLE", "KEYWORD_BLOCKED"}:
                yield event({"type": "error", "code": exc.code, "message": exc.message})
            else:
                yield event({"type": "error", "code": "SEARCH_FAILED", "message": "搜索暂不可用，请稍后重试"})
        except Exception:
            current_app.logger.error("Storefront search stream failed")
            yield event({"type": "error", "code": "SEARCH_FAILED", "message": "搜索暂不可用，请稍后重试"})
        finally:
            batches.close()
    response = Response(stream_with_context(generate()), mimetype="text/event-stream", headers={"X-Accel-Buffering": "no"})
    response.call_on_close(batches.close)
    return response


@shop_bp.post("/shop-api/v1/deliveries")
@visitor_required
def receive():
    from src.routes.agent_routes import json_fields
    data = json_fields({"result_id", "action"})
    if data["action"] != "receive":
        raise DistributionError("INVALID_ARGUMENT", "领取操作无效")
    _limited("receive", 60)
    result = delivery_service.request_delivery(g.distribution_context.tenant_id, g.visitor_token, data["result_id"], request.headers.get("Idempotency-Key"))
    return _success(result, 200 if result["status"] in {"succeeded", "failed"} else 202)


@shop_bp.get("/shop-api/v1/deliveries")
@visitor_required
def recent_deliveries():
    from src.services.system_config_service import is_frontend_enabled
    if not is_frontend_enabled():
        raise DistributionError("SHOP_UNAVAILABLE", "店铺暂不可用", 503)
    if request.args:
        raise DistributionError("INVALID_ARGUMENT", "领取记录查询参数无效")
    _limited("recent-deliveries", 30)
    return _success({"items": delivery_service.recent_deliveries(g.distribution_context.tenant_id, g.visitor_token)})


@shop_bp.get("/shop-api/v1/deliveries/<delivery_id>")
@visitor_required
def delivery(delivery_id):
    _limited("poll", 240)
    result = delivery_service.get_delivery(g.distribution_context.tenant_id, g.visitor_token, delivery_id)
    return _success(result, 200 if result["status"] in {"succeeded", "failed"} else 202)


def _require_shop_requests():
    from src.services.system_config_service import is_frontend_enabled, is_resource_request_enabled
    if not is_frontend_enabled() or not is_resource_request_enabled():
        raise DistributionError("FEATURE_DISABLED", "求片功能当前已关闭", 403)


@shop_bp.get("/shop-api/v1/requests")
@visitor_required
def recent_requests():
    from src.db.resource_requests import recent_shop_requests
    _require_shop_requests()
    if request.args:
        raise DistributionError("INVALID_ARGUMENT", "求片记录查询参数无效")
    _limited("recent-requests", 30)
    return _success({"items": recent_shop_requests(g.distribution_context.tenant_id, g.visitor_token)})


@shop_bp.post("/shop-api/v1/requests")
@visitor_required
def submit_resource_request():
    from src.db.resource_requests import submit_shop_request
    from src.routes.agent_routes import json_fields
    _require_shop_requests()
    data = json_fields({"resource_name", "contact", "note"})
    _limited("request", 6, window=300)
    created = submit_shop_request(g.distribution_context.tenant_id, g.visitor_token,
                                  request.headers.get("Idempotency-Key"), data)
    return _success({"submitted": True}, 201 if created else 200)


def _public_config():
    from src.services import system_config_service as config
    if not config.is_frontend_enabled():
        raise DistributionError("SHOP_UNAVAILABLE", "店铺暂不可用", 503)
    owner = g.distribution_context.tenant_id
    theme = config.get_active_theme()
    if theme not in {"classic", "aurora", "cinema"}:
        theme = "classic"
    wallet = wallet_summary(owner)
    with read_connection() as conn:
        shop = conn.execute("SELECT contact FROM tenants WHERE id=? AND status='active'", (owner,)).fetchone()
        main = conn.execute("SELECT hostname FROM tenant_domains WHERE tenant_id='MAIN' AND status='active' AND kind='main' ORDER BY id LIMIT 1").fetchone()
        if shop is None or main is None:
            raise DistributionError("SHOP_UNAVAILABLE", "店铺暂不可用", 503)
        contact, main_host = shop["contact"], main["hostname"]
    main_url = ("https://" if current_app.config["DISTRIBUTION_COOKIE_SECURE"] else "http://") + main_host + "/"
    data = {"theme": theme, "contact": contact, "main_entry": main_url if wallet["show_main_entry"] else None,
            "pc_qr_code": config.is_pc_qr_code_enabled(), "search": {"stream": True, "max_results": 50}}
    data["version"] = hashlib.sha256(json.dumps(data, ensure_ascii=True, sort_keys=True).encode()).hexdigest()[:16]
    return data


@shop_bp.get("/shop-api/v1/bootstrap")
def bootstrap():
    if request.args:
        raise DistributionError("INVALID_ARGUMENT", "配置参数无效")
    _limited("bootstrap", 60)
    return _success(_public_config())


def render_shop():
    from src.services import system_config_service as config
    from src.services.theme_service import build_theme_netdisks
    public = _public_config()
    theme = public["theme"]
    query = request.args.get("q") or request.args.get("keyword") or ""
    if len(query) > 80:
        query = ""
    return render_template("classic/templates/index.html" if theme == "classic" else theme + "/templates/search.html",
        distribution_shop=True, is_logged_in=False, shop_contact=public["contact"], shop_main_entry=public["main_entry"],
        query=query, seo_meta=config.build_frontend_seo_meta("search" if query else "home", query),
        frontend_link_mode="view", allow_excel_download=False, enable_link_check=False, enabled_check_pans=[],
        enabled_dynamic_transfer_pans=[], enable_pc_qr_code=public["pc_qr_code"],
        enable_resource_request=False, enable_hot_searches=config.is_hot_searches_enabled(), hot_search_words=config.get_hot_search_words(),
        shop_request_enabled=config.is_resource_request_enabled(),
        frontend_theme_netdisks=build_theme_netdisks(config.get_frontend_display_netdisk_config().get("enabled_netdisks", []), limit=None, include_icons=theme != "cinema"))


@shop_bp.errorhandler(sqlite3.Error)
def database_error(exc):
    current_app.logger.error("Storefront database operation failed")
    return jsonify(success=False, code="TEMPORARILY_UNAVAILABLE", message="服务暂时不可用，请稍后重试"), 503
