"""Keep complete native file groups through publication, cache and ownership checks."""
import base64
import json
import multiprocessing
import sqlite3
import unittest
from unittest.mock import Mock, patch

import test_transfer_token_rotation as rotation
import test_xunlei_source_completeness as source
from src.db import transfer_jobs as jobs
from src.db.distribution import transaction, read_connection, DistributionError
from src.services.credential_vault import CredentialVault
from src.services.transfer_worker_service import run_one


def pages_for(count, *, width=22):
    identities = [("file-"+str(i).zfill(4)).ljust(width, "x") for i in range(count)]
    return [source.page(identities[offset:offset+100], str(offset+100) if offset+100<count else "")
            for offset in range(0,count,100)]


def _paused_large_worker(path, keys, active, pipe, stopped):
    client, saved = source.source_client(pages_for(400))
    record = jobs.record_remote_result
    def recorded(*args, **kwargs):
        result = record(*args, **kwargs)
        pipe.send("remote_done")
        stopped.wait(45)
        raise RuntimeError("Isolated checkpoint released")
    try:
        with patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=client), \
             patch.object(CredentialVault, "configured", return_value=CredentialVault(keys,active)), \
             patch.object(jobs,"record_remote_result",side_effect=recorded):
            run_one(path,clock=lambda:1001,checker=lambda _: {"state":"ok","file_count":400})
        pipe.send("unexpected-completion")
    except BaseException as exc:
        pipe.send({"error_type":type(exc).__name__})
    finally:
        client.session.close()
        pipe.close()


class LargeXunleiResultTests(unittest.TestCase):
    def scenario(self, count=400, *, width=22):
        fixture = rotation.TransferTokenRotationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        f,vault,owner,account,receipt,original = fixture.scenario()
        client,saved = source.source_client(pages_for(count,width=width))
        self.addCleanup(client.session.close)
        return fixture,f,vault,owner,account,receipt,client,saved

    def test_complete_large_batch_is_published_and_each_new_cached_delivery_is_still_charged(self):
        fixture,f,vault,owner,account,receipt,client,saved = self.scenario()
        fixture.work(f,vault,client)
        self.assertEqual(rotation.OWNED,f.row("deliveries",receipt["delivery_id"])["result_url"])
        with read_connection(f.path) as conn:
            group = conn.execute("SELECT file_id FROM resources").fetchone()[0]
        self.assertGreater(len(group),8192)
        self.assertEqual(["saved-"+value for value in saved],group.split(","))
        self.assertEqual(400,f.count("transfer_remote_files"))
        self.assertEqual((9,0),f.balance())
        ticket=f.ticket_for(source_url=rotation.SOURCE,cloud_name="迅雷网盘")
        first=f.receive("large-group-cache-key-1",ticket=ticket,now=1002)
        self.assertEqual(first,f.receive("large-group-cache-key-1",ticket=ticket,now=1002))
        self.assertEqual((8,0),f.balance())
        self.assertEqual(2,f.count("point_journals WHERE kind='capture'"))
        self.assertEqual(1,sum(call.args[1].endswith("/share/restore") for call in client._request_pan.call_args_list))
        rotation.accounts.update_account(owner,account,1,{"credential":"manual-replacement"},None,f.path,vault)
        replaced=f.receive(ticket=ticket,now=1003)
        self.assertEqual(rotation.SOURCE,replaced["url"])
        self.assertEqual((8,0),f.balance())

    def test_maximum_native_group_stays_complete_in_resources_and_temporary_share(self):
        fixture,f,vault,owner,account,receipt,client,saved = self.scenario(1000,width=250)
        fixture.work(f,vault,client)
        self.assertEqual(rotation.OWNED,f.row("deliveries",receipt["delivery_id"])["result_url"])
        with read_connection(f.path) as conn:
            group=conn.execute("SELECT file_id FROM resources").fetchone()[0]
            temporary=conn.execute("SELECT file_id FROM temp_share").fetchone()[0]
        self.assertEqual(256999,len(group))
        self.assertEqual(group,temporary)
        self.assertEqual(1000,len(group.split(",")))
        self.assertEqual(1000,f.count("transfer_remote_files"))
        self.assertEqual((9,0),f.balance())

    def test_settlement_failure_keeps_the_complete_result_and_retries_without_a_second_restore(self):
        fixture,f,vault,owner,account,receipt,client,saved = self.scenario()
        with transaction(f.path) as conn:
            conn.execute("""CREATE TRIGGER reject_large_settlement BEFORE INSERT ON distribution_outbox
                WHEN NEW.event_type='delivery.succeeded' BEGIN SELECT RAISE(ABORT,'synthetic'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            fixture.work(f,vault,client)
        self.assertEqual((9,1),f.balance())
        self.assertEqual(0,f.count("resources"))
        job=f.row("transfer_jobs",f.row("deliveries",receipt["delivery_id"])["transfer_job_id"])
        self.assertEqual("remote_done",job["stage"])
        self.assertEqual(400,len(json.loads(job["remote_result"])["file_id"].split(",")))
        with transaction(f.path) as conn:
            conn.execute("DROP TRIGGER reject_large_settlement")
        no_cloud=Mock(side_effect=AssertionError("Persisted results must not repeat cloud mutations"))
        self.assertTrue(run_one(f.path,clock=lambda:1200,client_context=no_cloud,
                                checker=lambda _: {"state":"ok","file_count":400}))
        no_cloud.assert_not_called()
        self.assertEqual((9,0),f.balance())
        self.assertEqual(1,f.count("point_journals WHERE kind='capture'"))
        self.assertEqual(1,sum(call.args[1].endswith("/share/restore") for call in client._request_pan.call_args_list))

    def test_large_group_references_block_orphan_cleanup_without_granting_bulk_delete_permission(self):
        from src.services.transfer_orphan_service import _refs
        from src.services.agent_cleanup_service import targets
        group=",".join("file-"+str(i).zfill(4)+"x"*20 for i in range(400))
        self.assertEqual(group.split(","),_refs(group,"id","迅雷网盘"))
        self.assertIsNone(_refs(group,"id","UC网盘"))
        self.assertIsNone(targets(group))

    def test_real_orphan_view_protects_large_references_and_disables_actions_when_the_scan_is_incomplete(self):
        from src.services import transfer_orphan_service as orphans
        fixture,f,vault,owner,account,receipt,client,saved = self.scenario()
        fixture.work(f,vault,client)
        with read_connection(f.path) as conn:
            identity=str(conn.execute("SELECT id FROM transfer_remote_files ORDER BY id LIMIT 1").fetchone()[0])
        view=orphans.case_detail(identity,"isolated-secret-"+"s"*40,f.path,now=1001+7*86400,settings={})
        self.assertIn("ORPHAN_REFERENCED",view["reasons"])
        self.assertNotIn("ORPHAN_REFERENCE_UNKNOWN",view["reasons"])
        self.assertFalse(view["cleanup_allowed"])
        with patch.object(orphans,"MAX_REFERENCE_BYTES",1):
            limited=orphans.case_detail(identity,"isolated-secret-"+"s"*40,f.path,now=1001+7*86400,settings={})
        self.assertIn("ORPHAN_REFERENCE_LIMIT",limited["reasons"])
        self.assertFalse(limited["cleanup_allowed"])
        self.assertFalse(limited["adopt_allowed"])
        self.assertFalse(limited["absent_allowed"])

    def test_other_platforms_invalid_large_groups_duplicates_and_roots_are_still_rejected(self):
        valid=",".join("file-"+str(i).zfill(4)+"x"*20 for i in range(400))
        cases=[("UC网盘",valid),("迅雷网盘","x"*8193),
               ("迅雷网盘",valid+",root"),("迅雷网盘",valid+",file-0000"+"x"*20),
               ("迅雷网盘",valid+",bad\nvalue"),("迅雷网盘",",".join("x"+str(i).zfill(5)+"y"*10 for i in range(1001)))]
        row={"cloud_name":"迅雷网盘","source_key":"different-source","source_url":rotation.SOURCE}
        for cloud,value in cases:
            with self.subTest(cloud=cloud,tail=value[-30:]):
                with self.assertRaises(DistributionError):
                    jobs._validated_result({**row,"cloud_name":cloud},{"file_id":value,"share_link":rotation.OWNED,
                        "name":"test","credential_generation":1})

    def test_spawned_worker_killed_after_large_result_commit_resumes_once(self):
        fixture,f,vault,owner,account,receipt,client,saved=self.scenario()
        context=multiprocessing.get_context("spawn")
        parent,child=context.Pipe(duplex=False)
        stopped=context.Event()
        keys={key:base64.b64encode(value).decode() for key,value in vault.keys.items()}
        process=context.Process(target=_paused_large_worker,args=(f.path,keys,vault.active,child,stopped))
        process.start(); child.close()
        try:
            self.assertTrue(parent.poll(25),"Real worker must commit the large result")
            self.assertEqual("remote_done",parent.recv())
            self.assertTrue(process.is_alive())
            self.assertEqual((9,1),f.balance())
            process.kill(); process.join(10)
            self.assertFalse(process.is_alive())
        finally:
            if process.is_alive():
                process.kill(); process.join(10)
            parent.close(); process.close()
        no_cloud=Mock(side_effect=AssertionError("Large committed result must not restore again"))
        self.assertTrue(run_one(f.path,clock=lambda:1200,client_context=no_cloud,
                                checker=lambda _: {"state":"ok","file_count":400}))
        self.assertEqual(rotation.OWNED,f.row("deliveries",receipt["delivery_id"])["result_url"])
        self.assertEqual((9,0),f.balance())
        self.assertEqual(1,f.count("point_journals WHERE kind='capture'"))
        no_cloud.assert_not_called()
        with read_connection(f.path) as conn:
            self.assertEqual("ok",conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([],conn.execute("PRAGMA foreign_key_check").fetchall())
