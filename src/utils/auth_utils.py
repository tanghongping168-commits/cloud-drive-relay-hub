import datetime
import hashlib
import hmac
from functools import wraps
from urllib.parse import urlsplit

import jwt
from flask import current_app, jsonify, redirect, request, url_for

from src.configs.app_config import SECRET_KEY

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def admin_request_csrf(token):
    return hmac.new(SECRET_KEY.encode(), ("legacy-admin:" + token).encode(), hashlib.sha256).hexdigest()


def admin_request_origin_allowed(require_origin=False):
    if request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}:
        return False
    expected = request.host_url.rstrip("/")
    origin = request.headers.get("Origin")
    if origin is not None:
        return origin == expected
    referer = request.headers.get("Referer")
    if referer:
        try:
            parsed = urlsplit(referer)
            return f"{parsed.scheme}://{parsed.netloc}" == expected
        except ValueError:
            return False
    return not require_origin


def create_jwt_token(username=None):
    """创建 JWT 令牌，有效期 24 小时"""
    now = datetime.datetime.now(datetime.timezone.utc)
    expiration = now + datetime.timedelta(hours=24)
    from src.services.admin_auth_service import get_admin_auth_config
    config = get_admin_auth_config()
    payload = {
        "exp": expiration,
        "iat": now,
        "sub": username or config.get("username", "admin"),
        "ver": config.get("auth_version", "legacy"),
    }
    token = jwt.encode(payload, SECRET_KEY, algorithm="HS256")
    return token


def validate_jwt_token(token):
    from src.services.admin_auth_service import get_admin_auth_config
    payload = jwt.decode(token, SECRET_KEY, algorithms=["HS256"])
    config = get_admin_auth_config()
    if not config.get("auth_version") or payload.get("ver") != config["auth_version"] or payload.get("sub") != config.get("username"):
        raise jwt.InvalidTokenError("登录态已撤销")
    return payload


def token_required(f):
    """JWT 令牌验证装饰器"""

    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.cookies.get("token")

        def _handle_unauthorized():
            is_api_request = (
                request.path.startswith("/admin/api/")
                or request.path.startswith("/api/")
                or request.is_json
                or request.headers.get("X-Requested-With") == "XMLHttpRequest"
                or "application/json" in request.headers.get("Accept", "")
            )
            if is_api_request:
                return jsonify({"success": False, "message": "未登录或登录态已失效，请重新登录"}), 401
            return redirect(url_for("auth.login"))

        if not token:
            return _handle_unauthorized()

        try:
            validate_jwt_token(token)
        except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
            return _handle_unauthorized()

        if request.method not in SAFE_METHODS:
            supplied = request.headers.get("X-Admin-CSRF", "")
            if request.endpoint == "auth.logout" and not supplied:
                supplied = request.form.get("admin_csrf", "")
            strict = current_app.config.get("ADMIN_COOKIE_SECURE") or current_app.config.get("ADMIN_CSRF_REQUIRED")
            if (not admin_request_origin_allowed()
                    or ((strict or supplied) and (not supplied.isascii()
                        or not hmac.compare_digest(supplied, admin_request_csrf(token))))):
                return jsonify(success=False, message="请求验证失败，请刷新页面"), 403

        return f(*args, **kwargs)

    return decorated

