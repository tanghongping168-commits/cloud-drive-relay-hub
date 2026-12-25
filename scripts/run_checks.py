"""Side-effect-free test entrypoint used locally and in CI."""
from contextlib import ExitStack
import ast
import importlib.util
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
output = Path(os.getenv("CHECK_OUTPUT_DIR", ROOT / "output/checks"))
output.mkdir(parents=True, exist_ok=True)


def main():
    # Windows pipes may default to GBK; test diagnostics contain Unicode symbols.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    with tempfile.TemporaryDirectory(prefix="pan-checks-") as directory:
        os.environ.update({"SQLITE_DB_PATH": str(Path(directory) / "isolated.db"),
                           "PYTHON_DOTENV_DISABLED": "1",
                           "WERKZEUG_RUN_MAIN": "false", "SECRET_KEY": "pan-isolated-test-secret-never-for-production-2026",
                           "ADMIN_USERNAME": "admin", "ADMIN_PASSWORD": "admin123",
                           "ADMIN_RESET_PASSWORD": "", "FORCE_RESET_PASSWORD": ""})
        logging.disable(logging.CRITICAL)
        import requests
        with ExitStack() as patches:
            patches.enter_context(patch("dotenv.load_dotenv", return_value=False))
            patches.enter_context(patch("src.configs.logging_setup.setup_logging"))
            patches.enter_context(patch("src.services.scheduler_service.start_scheduler"))
            patches.enter_context(patch("requests.sessions.Session.request", side_effect=requests.ConnectionError("Test blocked live network")))
            patches.enter_context(patch("curl_cffi.requests.Session.request", side_effect=requests.ConnectionError("Test blocked live network")))
            suite = unittest.defaultTestLoader.discover("tests")
            spec = importlib.util.spec_from_file_location("standalone_sensitive_tests", ROOT / "tests/test_sensitive_words.py")
            sensitive = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(sensitive)
            for name in ("test_dfa_performance", "test_input_keyword_blocking", "test_output_result_filtering", "test_search_service_integration", "test_dynamic_config_reload"):
                suite.addTest(unittest.FunctionTestCase(getattr(sensitive, name)))
            with (output / "tests.txt").open("w", encoding="utf-8") as log:
                result = unittest.TextTestRunner(stream=log, verbosity=2).run(suite)
            parsed = 0
            for directory in ("src", "tests", "scripts"):
                for path in (ROOT / directory).rglob("*.py"):
                    ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
                    parsed += 1
            entrypoints = {ROOT / "app.py", ROOT / "serve.py", *ROOT.glob("run_*.py")}
            for path in sorted(entrypoints):
                ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
                parsed += 1
            summary = {"tests": result.testsRun, "failures": len(result.failures), "errors": len(result.errors), "skipped": len(result.skipped), "python_files_parsed": parsed}
            from src.utils.sqlite_runtime import wal_reset_fixed
            summary.update(sqlite_runtime_version=sqlite3.sqlite_version, sqlite_wal_reset_fix=wal_reset_fixed())
            (output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
            print(json.dumps(summary))
            for test, trace in result.failures + result.errors:
                print(str(test) + "\n" + trace)
            return result.wasSuccessful()


if __name__ == "__main__":
    raise SystemExit(not main())
