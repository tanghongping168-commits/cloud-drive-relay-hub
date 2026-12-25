"""The documented runner must fence dotenv before importing app configuration."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROBE = r'''
import json,os,subprocess,sys,unittest
from unittest.mock import patch
sys.path.insert(0,sys.argv[1])
os.environ["PYTHON_DOTENV_DISABLED"]="0"
import dotenv.main
def forbidden(*args,**kwargs):
    raise AssertionError("Runner tried to discover a dotenv file")
dotenv.main.find_dotenv=forbidden
from scripts import run_checks

def inherited_guard():
    assert os.environ["PYTHON_DOTENV_DISABLED"]=="1"
    child="""import os,sys;sys.path.insert(0,sys.argv[1])
import dotenv.main
def forbidden(*a,**k):
 raise AssertionError('Spawned child tried to discover dotenv')
dotenv.main.find_dotenv=forbidden
from src.configs import app_config
assert os.environ['PYTHON_DOTENV_DISABLED']=='1'
assert app_config.SQLITE_DB_PATH==os.environ['SQLITE_DB_PATH']
"""
    result=subprocess.run([sys.executable,"-I","-B","-c",child,sys.argv[1]],capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stdout+result.stderr

with patch.object(unittest.defaultTestLoader,"discover",return_value=unittest.TestSuite([
        unittest.FunctionTestCase(inherited_guard)])):
    assert run_checks.main()
print(json.dumps({"runner_guard":True,"child_guard":True,"dotenv_discovery":False}))
'''


class CheckRunnerIsolationTests(unittest.TestCase):
    def test_fresh_runner_and_spawned_child_disable_dotenv_before_config_import(self):
        environment = {key:value for key,value in os.environ.items()
                       if key.upper() in {"SYSTEMROOT","WINDIR","PATH","TEMP","TMP","TMPDIR","LD_LIBRARY_PATH"}}
        with tempfile.TemporaryDirectory(prefix="pan-runner-guard-") as directory:
            output = Path(directory)/"checks"
            environment["CHECK_OUTPUT_DIR"] = str(output)
            result = subprocess.run([sys.executable,"-I","-B","-c",PROBE,str(ROOT)],
                                    cwd=directory,env=environment,capture_output=True,text=True,encoding="utf-8",timeout=40)
            self.assertEqual(0,result.returncode,result.stdout+result.stderr)
            self.assertIn('"child_guard": true',result.stdout)
            summary=json.loads((output/"summary.json").read_text(encoding="utf-8"))
            self.assertEqual((6,0,0,0),(summary["tests"],summary["failures"],summary["errors"],summary["skipped"]))
            self.assertEqual({"checks"},{item.name for item in Path(directory).iterdir()})
