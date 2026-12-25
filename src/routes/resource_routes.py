from flask import Blueprint, current_app, jsonify, render_template, request
import logging

from src.utils.auth_utils import token_required
from src.services.resource_service import (
    list_resources,
    get_resource_detail,
    add_resource_and_share,
    update_resource_info,
    delete_resource_and_share,
)

logger = logging.getLogger(__name__)

resources_bp = Blueprint("resources", __name__)


def _bounded_integer(payload, name, default, maximum):
    value = payload.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"{name} 必须为整数")
    try:
        return max(1, min(int(value), maximum))
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须为整数") from None


@resources_bp.route("/admin/resources")
@token_required
def resources_page():
    """资源管理页面，需要JWT验证"""
    return render_template("resource.html")


@resources_bp.route("/admin/api/resources", methods=["GET"])
@token_required
def get_resources():
    """获取资源列表，支持分页、搜索与排序功能"""
    page = request.args.get("page", 1, type=int)
    page_size = request.args.get("page_size", 10, type=int)
    search = request.args.get("search", "", type=str)
    sort_by = request.args.get("sort_by", "id", type=str)
    order = request.args.get("order", "desc", type=str)

    success, message, data = list_resources(
        page=page, page_size=page_size, search=search, sort_by=sort_by, order=order
    )
    if not success:
        return jsonify({"success": False, "message": message}), 400 if "分页参数" in message else 500
    return jsonify({"success": True, "data": data})


@resources_bp.route("/admin/api/resources/<int:resource_id>", methods=["GET"])
@token_required
def get_resource(resource_id):
    """获取单个资源详情"""
    success, message, resource = get_resource_detail(resource_id)
    if not success:
        status = 404 if message == "资源不存在" else 500
        return jsonify({"success": False, "message": message}), status
    return jsonify({"success": True, "data": resource})


@resources_bp.route("/admin/api/resources", methods=["POST"])
@token_required
def add_resource():
    """添加新资源"""
    resource_data = request.get_json(silent=True)
    success, message, new_id = add_resource_and_share(resource_data)
    if not success:
        status = 400 if any(text in message for text in ("必填项", "格式无效", "JSON 对象")) else 500
        return jsonify({"success": False, "message": message, "id": new_id}), status
    return jsonify({"success": True, "message": message, "id": new_id}), 201


@resources_bp.route("/admin/api/resources/<int:resource_id>", methods=["PUT"])
@token_required
def update_resource(resource_id):
    """更新资源信息"""
    resource_data = request.get_json(silent=True)
    success, message = update_resource_info(resource_id, resource_data)
    if not success:
        status = 400 if any(text in message for text in ("必填项", "格式无效", "JSON 对象")) else 404 if message == "资源不存在" else 409 if message == "该分享链接已存在" else 500
        return jsonify({"success": False, "message": message}), status
    return jsonify({"success": True, "message": message})


@resources_bp.route("/admin/api/resources/<int:resource_id>", methods=["DELETE"])
@token_required
def delete_resource(resource_id):
    """删除资源"""
    raw_flag = request.args.get("delete_netdisk_file", None)
    if raw_flag is None:
        payload = request.get_json(silent=True)
        if payload is None and not request.get_data():
            payload = {}
        if not isinstance(payload, dict) or not isinstance(payload.get("delete_netdisk_file", False), bool):
            return jsonify({"success": False, "message": "delete_netdisk_file 必须为布尔值"}), 400
        delete_netdisk_file = payload.get("delete_netdisk_file", False)
    else:
        if raw_flag.lower() not in {"true", "1", "yes", "false", "0", "no"}:
            return jsonify({"success": False, "message": "delete_netdisk_file 必须为布尔值"}), 400
        delete_netdisk_file = raw_flag.lower() in ("true", "1", "yes")

    success, message = delete_resource_and_share(resource_id, delete_netdisk_file=delete_netdisk_file)
    if not success:
        status = 404 if message == "资源不存在" else 500
        return jsonify({"success": False, "message": message}), status
    return jsonify({"success": True, "message": message})


@resources_bp.route("/admin/api/resources/audit", methods=["POST"])
@token_required
def audit_resources_route():
    """批量巡检入库资源有效性与健康状态"""
    from src.services.resource_health_service import audit_resources_batch

    payload = request.get_json(silent=True)
    if payload is None and not request.get_data():
        payload = {}
    if not isinstance(payload, dict):
        return jsonify({"success": False, "message": "巡检参数必须为 JSON 对象"}), 400
    ids = payload.get("ids")
    try:
        limit = _bounded_integer(payload, "limit", 100, 500)
        max_workers = _bounded_integer(payload, "max_workers", 4, 10)
    except ValueError as error:
        return jsonify({"success": False, "message": str(error)}), 400

    if ids is not None and (not isinstance(ids, list) or not ids or any(type(item) is not int or item <= 0 for item in ids)):
        return jsonify({"success": False, "message": "ids 必须为非空正整数资源ID列表"}), 400

    result = audit_resources_batch(resource_ids=ids, limit=limit, max_workers=max_workers)
    return jsonify({"success": True, "message": "巡检完成", "data": result})


@resources_bp.route("/admin/api/resources/<int:resource_id>/check", methods=["POST"])
@token_required
def check_single_resource_route(resource_id):
    """单条资源实时健康测活与更新"""
    from src.services.resource_health_service import audit_single_resource

    success, message, result = audit_single_resource(resource_id)
    if not success:
        status = 404 if message == "资源不存在" else 500
        return jsonify({"success": False, "message": message}), status
    return jsonify({"success": True, "message": message, "data": result})


@resources_bp.route("/admin/api/resources/cleanup-dead", methods=["POST"])
@token_required
def cleanup_dead_resources_route():
    """一键清理标记为失效 (bad) 的死链资源"""
    from src.services.resource_health_service import cleanup_dead_resources

    payload = request.get_json(silent=True)
    if payload is None and not request.get_data():
        payload = {}
    if not isinstance(payload, dict) or not isinstance(payload.get("dry_run", False), bool):
        return jsonify({"success": False, "message": "清理参数必须为 JSON 对象，dry_run 必须为布尔值"}), 400
    dry_run = payload.get("dry_run", False)
    try:
        limit = _bounded_integer(payload, "limit", 100, 500)
    except ValueError as error:
        return jsonify({"success": False, "message": str(error)}), 400

    result = cleanup_dead_resources(dry_run=dry_run, limit=limit)
    msg = f"成功检测到 {result['total_found']} 条失效资源，已清理 {result['cleaned_count']} 条"
    return jsonify({"success": True, "message": msg, "data": result})


@resources_bp.route("/admin/api/resources/health-stats", methods=["GET"])
@token_required
def get_resource_health_stats_route():
    """获取资源库各健康状态数据统计"""
    from src.services.resource_health_service import get_resource_health_overview

    stats = get_resource_health_overview()
    return jsonify({"success": True, "data": stats})


# ==================== 用户求片需求后台管理 ====================

def _request_scope():
    owner = request.args.get("shop")
    if owner is None:
        return "MAIN", None
    from src.db.distribution import DistributionError, read_connection
    if (not current_app.config.get("DISTRIBUTION_ENABLED") or len(request.args.getlist("shop")) != 1
            or not 1 <= len(owner) <= 64):
        raise DistributionError("NOT_FOUND", "店铺不存在", 404)
    with read_connection() as conn:
        row = conn.execute("SELECT slug FROM tenants WHERE kind='agent' AND id=?", (owner,)).fetchone()
    if not row:
        raise DistributionError("NOT_FOUND", "店铺不存在", 404)
    return owner, row["slug"]


@resources_bp.route("/admin/requests")
@token_required
def requests_page():
    """用户求片需求管理页面"""
    owner, slug = _request_scope()
    return render_template("admin_requests.html", active_page="requests",
                           show_shop_queue=current_app.config.get("DISTRIBUTION_ENABLED", False),
                           shop_id=owner if slug else None, shop_slug=slug)


@resources_bp.route("/admin/api/requests", methods=["GET"])
@token_required
def get_requests_api():
    """获取用户求片列表及统计"""
    from src.db.resource_requests import admin_request_page, REQUEST_STATUSES

    page = request.args.get("page", 1, type=int)
    page_size = request.args.get("page_size", 20, type=int)
    status = request.args.get("status", "all", type=str)
    search = request.args.get("search", "", type=str)

    if status not in REQUEST_STATUSES | {"all"} or len(search) > 500:
        return jsonify(success=False, message="求片筛选条件无效"), 400
    owner, _ = _request_scope()
    data = admin_request_page(status, search, page, page_size, tenant_id=owner)
    for item in data["items"]:
        item["id_text"] = str(item["id"])  # Preserve 64-bit IDs without changing the original API type.
    return jsonify(success=True, data=data)


@resources_bp.route("/admin/api/requests/<int:req_id>/status", methods=["POST"])
@token_required
def update_request_status_api(req_id: int):
    """更新求片状态 (pending / completed / ignored)"""
    from src.db.resource_requests import update_resource_request_status, REQUEST_STATUSES

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"success": False, "message": "无效的状态值"}), 400
    status = str(payload.get("status", "")).strip()

    expected = payload.get("expected_status")
    if (status not in REQUEST_STATUSES or "expected_status" in payload
            and (not isinstance(expected, str) or expected not in REQUEST_STATUSES)):
        return jsonify({"success": False, "message": "无效的状态值"}), 400

    owner, _ = _request_scope()
    ok = update_resource_request_status(req_id, status, tenant_id=owner, expected_status=expected)
    if not ok:
        return jsonify({"success": False, "message": "状态更新失败或记录不存在"}), 404

    return jsonify({"success": True, "message": "状态更新成功"})


@resources_bp.route("/admin/api/requests/<int:req_id>", methods=["DELETE"])
@token_required
def delete_request_api(req_id: int):
    """删除求片记录"""
    from src.db.resource_requests import delete_resource_request, REQUEST_STATUSES

    owner, _ = _request_scope()
    expected = request.args.get("expected_status")
    if expected is not None and (expected not in REQUEST_STATUSES or len(request.args.getlist("expected_status")) != 1):
        return jsonify(success=False, message="无效的状态值"), 400
    ok = delete_resource_request(req_id, tenant_id=owner, expected_status=expected)
    if not ok:
        return jsonify({"success": False, "message": "删除失败或记录不存在"}), 404

    return jsonify({"success": True, "message": "删除成功"})


