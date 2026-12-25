import json
import unittest

from app import app
from src.db.connection import get_db_connection
from src.db.resource_requests import (
    create_resource_request,
    get_resource_requests,
    get_resource_request_counts,
    update_resource_request_status,
    delete_resource_request,
)
from src.utils.auth_utils import create_jwt_token


class ResourceRequestsTestCase(unittest.TestCase):
    def setUp(self):
        self.app = app
        self.client = self.app.test_client()
        self.token = create_jwt_token("admin")
        self.client.set_cookie("token", self.token)
        from src.routes.search_routes import _request_resource_rate_limit
        _request_resource_rate_limit.clear()

        # 清理测试数据
        conn = get_db_connection()
        if conn:
            conn.execute("DELETE FROM resource_requests WHERE resource_name LIKE '测试求片_%'")
            conn.commit()
            conn.close()

    def tearDown(self):
        conn = get_db_connection()
        if conn:
            conn.execute("DELETE FROM resource_requests WHERE resource_name LIKE '测试求片_%'")
            conn.commit()
            conn.close()

    def test_db_crud_operations(self):
        # 1. 插入求片需求
        ok, msg, req_id = create_resource_request(
            resource_name="测试求片_凡人修仙传4K",
            contact="test@example.com",
            note="希望有高码率杜比视界版本",
            client_ip="127.0.0.1",
        )
        self.assertTrue(ok)
        self.assertIsNotNone(req_id)

        # 2. 查询列表与计数
        items, total = get_resource_requests(keyword="测试求片_凡人修仙传")
        self.assertGreaterEqual(total, 1)
        self.assertEqual("测试求片_凡人修仙传4K", items[0]["resource_name"])
        self.assertEqual("pending", items[0]["status"])

        counts = get_resource_request_counts()
        self.assertGreaterEqual(counts["total"], 1)
        self.assertGreaterEqual(counts["pending"], 1)

        # 3. 更新状态
        updated = update_resource_request_status(req_id, "completed")
        self.assertTrue(updated)

        items_after, _ = get_resource_requests(status="completed", keyword="测试求片_凡人修仙传")
        self.assertEqual(1, len(items_after))
        self.assertEqual("completed", items_after[0]["status"])

        # 4. 删除求片
        deleted = delete_resource_request(req_id)
        self.assertTrue(deleted)

    def test_frontend_submit_api(self):
        # 空资源名称应返回 400
        resp = self.client.post(
            "/api/request_resource",
            data=json.dumps({"resource_name": ""}),
            content_type="application/json",
        )
        self.assertEqual(400, resp.status_code)
        self.assertFalse(resp.get_json()["success"])

        # 正常提交
        resp = self.client.post(
            "/api/request_resource",
            data=json.dumps({
                "resource_name": "测试求片_黑神话全集",
                "contact": "qq123456",
                "note": "最好是百度网盘",
            }),
            content_type="application/json",
        )
        self.assertEqual(200, resp.status_code)
        json_data = resp.get_json()
        self.assertTrue(json_data["success"])
        self.assertIn("request_id", json_data)

        # 立即再次提交触发 5 秒防刷限流 (429)
        resp_fast = self.client.post(
            "/api/request_resource",
            data=json.dumps({"resource_name": "测试求片_连击提交"}),
            content_type="application/json",
        )
        self.assertEqual(429, resp_fast.status_code)
        self.assertFalse(resp_fast.get_json()["success"])

    def test_admin_api_endpoints(self):
        # 先插入一条用于测试
        ok, _, req_id = create_resource_request(
            resource_name="测试求片_后台管理测试",
            contact="admin_test",
        )
        self.assertTrue(ok)

        headers = {"Authorization": f"Bearer {self.token}"}

        # 1. 访问后台管理页面
        page_resp = self.client.get("/admin/requests", headers=headers)
        self.assertEqual(200, page_resp.status_code)

        # 2. 请求后台列表接口
        list_resp = self.client.get("/admin/api/requests?search=后台管理测试", headers=headers)
        self.assertEqual(200, list_resp.status_code)
        list_data = list_resp.get_json()["data"]
        self.assertGreaterEqual(list_data["total"], 1)

        # 3. 修改状态接口
        status_resp = self.client.post(
            f"/admin/api/requests/{req_id}/status",
            data=json.dumps({"status": "completed"}),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(200, status_resp.status_code)
        self.assertTrue(status_resp.get_json()["success"])

        # 4. 删除接口
        del_resp = self.client.delete(f"/admin/api/requests/{req_id}", headers=headers)
        self.assertEqual(200, del_resp.status_code)
        self.assertTrue(del_resp.get_json()["success"])

    def test_admin_reopens_and_rejects_stale_status_and_delete(self):
        ok, _, req_id = create_resource_request("测试求片_状态并发")
        self.assertTrue(ok)
        path = f"/admin/api/requests/{req_id}"
        update = lambda old, new: self.client.post(path + "/status", json={"status": new, "expected_status": old})
        self.assertEqual(200, update("pending", "ignored").status_code)
        self.assertEqual(409, update("pending", "completed").status_code)
        self.assertEqual(409, self.client.delete(path + "?expected_status=pending").status_code)
        self.assertEqual(400, update(["ignored"], "pending").status_code)
        self.assertEqual(400, self.client.delete(path + "?expected_status=ignored&expected_status=pending").status_code)
        self.assertEqual(200, update("ignored", "pending").status_code)
        self.assertEqual(200, self.client.delete(path + "?expected_status=pending").status_code)
        self.assertEqual(404, update("pending", "completed").status_code)

    def test_admin_request_paging_after_removing_last_match(self):
        for _ in range(3):
            self.assertTrue(create_resource_request("测试求片_末页调整")[0])
        query = "/admin/api/requests?status=pending&search=末页调整&page_size=2&page=2"
        page = self.client.get(query).get_json()["data"]
        self.assertEqual((2, 3, 1), (page["page"], page["total"], len(page["items"])))
        row = page["items"][0]
        self.assertEqual(str(row["id"]), row["id_text"])
        self.assertTrue(update_resource_request_status(row["id"], "completed"))
        after = self.client.get(query).get_json()["data"]
        self.assertEqual((1, 2, 2), (after["page"], after["total"], len(after["items"])))
        self.assertEqual(page["counts"]["pending"] - 1, after["counts"]["pending"])
        self.assertEqual(400, self.client.get("/admin/api/requests?status=other").status_code)

    def test_admin_request_query_failure_is_not_an_empty_list(self):
        import sqlite3
        from unittest.mock import patch
        with patch("src.db.resource_requests.read_connection", side_effect=sqlite3.OperationalError("private")):
            response = self.client.get("/admin/api/requests")
        self.assertEqual(503, response.status_code)
        self.assertNotIn("private", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
