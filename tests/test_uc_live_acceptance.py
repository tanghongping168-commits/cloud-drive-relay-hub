"""Verify the UC live scope against the actual adapter with synthetic transport."""
import json
import unittest
from unittest.mock import patch

import requests

from scripts.uc_live_acceptance import BASE, SOURCE, UcLiveScope, ScopeBlocked, execute
from src.clients.uc_client import UcPanClient
from src.services.credential_vault import private_cloud_operation
import test_quark_live_acceptance as fixtures


class UcLiveScopeTests(unittest.TestCase):
    def setup_flow(self, *, lose_save=False):
        scope = UcLiveScope("PanRelayLive_test")
        client = UcPanClient("test-private-cookie")
        self.addCleanup(client.session.close)
        client.session._pan_live_acceptance = True
        records, calls = [], []
        item = {"fid": SOURCE["fid"], "file_name": SOURCE["file_name"], "size": SOURCE["size"],
                "file": True, "share_fid_token": "test-private-grant"}

        def respond(session, method, url, **options):
            calls.append((url, session.headers.get("cookie", ""), options))
            params, body = options.get("params") or {}, options.get("json") or {}
            if url == BASE + "/share/sharepage/v2/detail":
                value = {"token_info": {"stoken": "test-token"}}
            elif url == BASE + "/share/sharepage/detail":
                value = {"list": [item if params["pwd_id"] == SOURCE["pwd_id"] else {**item, "fid": "new-file"}]}
            elif url == BASE + "/file":
                value = {"fid": "new-directory", "file_name": body["file_name"]}
            elif url == BASE + "/share/sharepage/save":
                if lose_save:
                    raise requests.ConnectionError("private-provider-message")
                value = {"task_id": "save-task"}
            elif url == BASE + "/task":
                value = {"task_id": params["task_id"], "status": 2}
                value.update({"save_as": {"save_as_top_fids": ["new-file"]}}
                             if params["task_id"] == "save-task" else {"share_id": "new-share"})
            elif url == BASE + "/file/sort":
                value = {"list": [{**item, "fid": "new-file"}]}
            elif url == BASE + "/share":
                value = {"task_id": "share-task"}
            elif url == BASE + "/share/password":
                value = {"share_url": "https://drive.uc.cn/s/new-test-share?public=1", "pass_code": ""}
            else:
                raise AssertionError("Unexpected synthetic UC request")
            return fixtures.Response({"status": 200, "code": 0, "data": value})

        return scope, client, records, calls, scope.transport(respond)

    def test_selected_uc_text_is_copied_and_anonymous_recipient_verified(self):
        scope, client, records, calls, transport = self.setup_flow()
        with patch("requests.sessions.Session.request", new=transport), private_cloud_operation():
            execute(client, scope, lambda stage, **details: records.append({"stage": stage, **details}))
        self.assertEqual("passed", records[-1]["stage"])
        self.assertEqual({"directory": 1, "save": 1, "share": 1}, scope.writes)
        self.assertEqual(["", ""], [entry[1] for entry in calls[-2:]])
        self.assertNotIn("private", json.dumps(records))
        self.assertTrue(all(entry[2]["allow_redirects"] is False and entry[2]["verify"] is True for entry in calls))
        save = next(entry[2]["json"] for entry in calls if entry[0].endswith("/sharepage/save"))
        self.assertEqual([SOURCE["fid"]], save["fid_list"])
        self.assertEqual(SOURCE["parent"], save["pdir_fid"])

    def test_unknown_save_response_is_consumed_and_cannot_be_replayed(self):
        scope, client, records, calls, transport = self.setup_flow(lose_save=True)
        with patch("requests.sessions.Session.request", new=transport), private_cloud_operation():
            with self.assertRaises(requests.ConnectionError):
                execute(client, scope, lambda stage, **details: records.append(stage))
            self.assertEqual({"directory": 1, "save": 1, "share": 0}, scope.writes)
            with self.assertRaises(ScopeBlocked):
                execute(client, scope, lambda *args, **kwargs: None)
        self.assertEqual(1, sum(entry[0].endswith("/sharepage/save") for entry in calls))

    def test_uc_scope_refuses_private_root_inventory_and_deletion(self):
        scope, client, _, _, _ = self.setup_flow()
        for method, url, body in (
            ("GET", BASE + "/file/sort", {"params": {"pdir_fid": "0", "_page": 1, "_size": 50}}),
            ("POST", BASE + "/file/delete", {"json": {"filelist": ["private"]}}),
            ("GET", "https://pc-api.uc.cn.evil.test/1/clouddrive/task", {}),
        ):
            with self.subTest(url=url), self.assertRaises(ScopeBlocked):
                scope.authorize(client.session, method, url, body)
