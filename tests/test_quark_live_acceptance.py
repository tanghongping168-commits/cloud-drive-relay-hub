"""A real adapter with synthetic transport; never authorize or touch live files."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import requests

from scripts.run_quark_live_acceptance import LiveScope,SOURCE,BASE,ScopeBlocked,execute,identifier
from src.clients.quark_client import QuarkPanClient
from src.services.credential_vault import private_cloud_operation


class Response:
    def __init__(self,value,status=200):
        self.status_code=status;self._content=json.dumps(value).encode();self.closed=False
    def iter_content(self,size):
        yield self._content
    def close(self):
        self.closed=True
    def raise_for_status(self):
        if self.status_code!=200:
            raise requests.HTTPError("synthetic private response")
    def json(self):
        return json.loads(self._content)


class Transport:
    def __init__(self,changed=False,lose_save=False,recipient_wrong=False):
        self.calls=[];self.changed=changed;self.lose_save=lose_save;self.recipient_wrong=recipient_wrong
    def __call__(self,session,method,url,**options):
        self.calls.append((method,url,options,session.headers.get("cookie","")))
        path=url.split('/1/clouddrive',1)[1];body=options.get('json') or {};params=options.get('params') or {}
        item={"fid":SOURCE['fid'],"file_name":SOURCE['file_name'],"size":SOURCE['size'],"file":True,"share_fid_token":"private-file-grant"}
        if path=='/share/sharepage/token':
            result={"stoken":"private-access-grant"}
        elif path=='/share/sharepage/detail':
            if params['pwd_id']==SOURCE['pwd_id']:
                result={"list":[{**item,"size":1233 if self.changed else SOURCE['size']}]}
            else:
                result={"list":[{**item,"fid":"wrong-file" if self.recipient_wrong else "saved-file"}]}
        elif path=='/file':
            result={"fid":"new-directory","file_name":body['file_name']}
        elif path=='/share/sharepage/save':
            if self.lose_save:
                raise requests.ConnectionError("private-cookie-and-token")
            result={"task_id":"save-task"}
        elif path=='/task':
            result={"task_id":params['task_id'],"status":2}
            result.update({"save_as":{"save_as_top_fids":["saved-file"]}} if params['task_id']=='save-task' else {"share_id":"new-share"})
        elif path=='/file/sort':
            result={"list":[{**item,"fid":"saved-file"}]}
        elif path=='/share':
            result={"task_id":"share-task"}
        elif path=='/share/password':
            result={"share_url":"https://pan.quark.cn/s/new-test-share"}
        else:
            raise AssertionError("Unplanned synthetic endpoint")
        return Response({"status":200,"code":0,"data":result})


class QuarkLiveScopeTests(unittest.TestCase):
    def setup_flow(self,transport):
        scope=LiveScope('PanRelayLive_20261104_deadbeef');scope.deadline=time.monotonic()+90
        client=QuarkPanClient('private-account-cookie');client.session._pan_live_acceptance=True
        records=[]
        def record(stage,**values):
            records.append({"stage":stage,**values})
        return scope,client,records,record,patch('requests.sessions.Session.request',new=scope.transport(transport))

    def test_actual_adapter_copies_one_selected_file_and_verifies_share_without_account_cookie(self):
        transport=Transport();scope,client,records,record,patched=self.setup_flow(transport)
        with patched,private_cloud_operation():
            execute(client,scope,record)
        self.assertEqual('passed',records[-1]['stage'])
        self.assertEqual({"directory":1,"save":1,"share":1},scope.writes)
        save=next(c[2]['json'] for c in transport.calls if c[1].endswith('/sharepage/save'))
        self.assertEqual([SOURCE['fid']],save['fid_list'])
        self.assertEqual(SOURCE['parent'],save['pdir_fid'])
        self.assertEqual('new-directory',save['to_pdir_fid'])
        share=next(c[2]['json'] for c in transport.calls if c[1].endswith('/clouddrive/share'))
        self.assertEqual(2,share['expired_type'])
        self.assertEqual(['',''],[c[3] for c in transport.calls[-2:]])
        self.assertNotIn('private',json.dumps(records))
        self.assertTrue(all(c[2]['verify'] is True and c[2]['allow_redirects'] is False for c in transport.calls))

    def test_changed_source_stops_before_creating_any_directory_or_copy(self):
        transport=Transport(changed=True);scope,client,records,record,patched=self.setup_flow(transport)
        with patched,private_cloud_operation(),self.assertRaises(ScopeBlocked):
            execute(client,scope,record)
        self.assertEqual({"directory":0,"save":0,"share":0},scope.writes)

    def test_unknown_write_result_cannot_be_replayed_or_cause_sharing(self):
        transport=Transport(lose_save=True);scope,client,records,record,patched=self.setup_flow(transport)
        with patched,private_cloud_operation():
            with self.assertRaises(ScopeBlocked):
                execute(client,scope,record)
            with self.assertRaises(ScopeBlocked):
                execute(client,scope,record)
        self.assertEqual({"directory":1,"save":1,"share":0},scope.writes)
        self.assertEqual(1,sum(c[1].endswith('/sharepage/save') for c in transport.calls))
        self.assertNotIn('private',json.dumps(records))

    def test_recipient_mismatch_never_publishes_a_possibly_wrong_share_link(self):
        scope,client,records,record,patched=self.setup_flow(Transport(recipient_wrong=True))
        with patched,private_cloud_operation(),self.assertRaises(ScopeBlocked):
            execute(client,scope,record)
        self.assertFalse(any('share_url' in r for r in records))

    def test_private_inventory_other_hosts_deletion_and_unregistered_tasks_are_blocked(self):
        session=SimpleNamespace(_pan_live_acceptance=True)
        cases=[('GET',BASE+'/file/sort',{'params':{'pdir_fid':'0','_page':1,'_size':50}}),
               ('POST',BASE+'/file/delete',{'json':{'filelist':['private']}}),
               ('GET','http://drive-pc.quark.cn/1/clouddrive/task',{}),
               ('GET','https://drive-pc.quark.cn.evil.test/1/clouddrive/task',{}),
               ('GET',BASE+'/task',{'params':{'task_id':'not-owned'}}),
               ('POST',BASE+'/share',{'json':{'fid_list':['private'],'title':'x','url_type':1,'expired_type':1}})]
        for method,url,options in cases:
            with self.subTest(url=url),self.assertRaises(ScopeBlocked):
                LiveScope('test').authorize(session,method,url,options)

    def test_generation_or_lease_fence_stops_before_transport(self):
        scope=LiveScope('test');session=SimpleNamespace(_pan_live_acceptance=True)
        scope.fence=lambda:(_ for _ in ()).throw(ScopeBlocked('changed'))
        with self.assertRaises(ScopeBlocked):
            scope.authorize(session,'POST',BASE+'/share/sharepage/token',{'json':{'pwd_id':SOURCE['pwd_id'],'passcode':''}})
        self.assertEqual([],scope.requests)

    def test_time_and_request_budgets_and_root_identifiers_fail_closed(self):
        scope=LiveScope('test');session=SimpleNamespace(_pan_live_acceptance=True)
        scope.deadline=time.monotonic()-1
        with self.assertRaises(ScopeBlocked):
            scope.authorize(session,'POST',BASE+'/share/sharepage/token',{'json':{'pwd_id':SOURCE['pwd_id'],'passcode':''}})
        for bad in ('0','',None,'../private','x'*257):
            with self.subTest(bad=bad),self.assertRaises(ScopeBlocked):
                identifier(bad)

    def test_existing_adapter_defaults_stay_root_and_permanent_unless_explicit(self):
        client=QuarkPanClient('synthetic')
        with patch.object(client,'_request',return_value={'status':200,'data':{'task_id':'task'}}) as request:
            client.save_task_id('source','grant','fid','token')
            self.assertEqual('0',request.call_args.kwargs['payload']['pdir_fid'])
            self.assertEqual('0',request.call_args.kwargs['payload']['to_pdir_fid'])
            client.share_task_id('fid','test')
            self.assertEqual(1,request.call_args.kwargs['payload']['expired_type'])
            for value in (True,0,5,'2',None):
                with self.subTest(value=value),self.assertRaises(ValueError):
                    client.share_task_id('fid','test',expired_type=value)
            with self.assertRaises(ValueError):
                client.save_task_id('source','grant','fid','token',source_parent_id='../private')

    def test_fresh_process_bootstrap_uses_final_disposable_database_before_cached_imports(self):
        code = '''
import json, os, sys
from pathlib import Path
from unittest.mock import patch
import requests
from scripts import run_quark_live_acceptance as runner

def inspect_server(app, **options):
    from src.db import connection
    from src.db.distribution import read_connection
    database = app.config['DISTRIBUTION_DB_PATH']
    assert database == connection.SQLITE_DB_PATH == os.environ['SQLITE_DB_PATH']
    assert Path(database).is_file()
    assert Path(database).parent.name.startswith('pan-live-review-')
    assert options['host'] == '127.0.0.1' and options['port'] == 5072
    assert app.secret_key == os.environ['SECRET_KEY'] and len(app.secret_key) == 64
    with read_connection(database) as conn:
        assert conn.execute("SELECT count(*) FROM tenants WHERE kind='agent'").fetchone()[0] == 1
        assert conn.execute('SELECT count(*) FROM cloud_accounts').fetchone()[0] == 0
    print('BOOTSTRAP_VERIFIED')

with patch('requests.sessions.Session.request', side_effect=AssertionError('No live network')) as network, \\
     patch.object(runner, 'selected_source', return_value=('synthetic-grant', {})), \\
     patch('waitress.serve', side_effect=inspect_server):
    runner.main(['--output', sys.argv[1]])
    network.assert_not_called()
assert json.loads((Path(sys.argv[1]) / 'verification.json').read_text())['write_counts'] == {'directory': 0, 'save': 0, 'share': 0}
'''
        with tempfile.TemporaryDirectory(prefix='quark-bootstrap-test-') as directory:
            output = str(Path(directory) / 'new-evidence')
            result = subprocess.run([sys.executable, '-B', '-c', code, output],
                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
                encoding='utf-8', timeout=40,
                env={**os.environ, 'PYTHON_DOTENV_DISABLED': '1', 'PYTHONDONTWRITEBYTECODE': '1',
                     'PYTHONIOENCODING': 'utf-8'})
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn('BOOTSTRAP_VERIFIED', result.stdout)


if __name__=='__main__':
    unittest.main()
