"""Exercise the adopted model closure in fresh, stdlib-only interpreters."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROBE = r'''
import importlib
import importlib.abc
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys

root, mode = sys.argv[1:]
sys.path.insert(0, root)
allowed = {
    "src", "src.models", "src.models.search_item", "src.models.point_posting",
    "src.utils", "src.utils.distribution_errors", "src.vendor",
    "src.vendor.neocore_subset", "src.vendor.neocore_subset.money",
    "src.vendor.neocore_subset.ledger_models", "src.vendor.neocore_subset.exceptions",
}
blocked = []


class ClosureGuard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        top = fullname.partition(".")[0]
        if fullname not in allowed and top not in sys.stdlib_module_names:
            blocked.append("import:" + fullname)
            raise RuntimeError("Forbidden model dependency: " + fullname)


mutations = {
    "os.mkdir", "os.remove", "os.rename", "os.rmdir", "os.link", "os.symlink",
    "os.truncate", "os.chmod", "os.chown", "os.utime", "os.putenv", "os.unsetenv",
    "os.system", "os.posix_spawn", "os.fork", "os.exec", "ctypes.dlopen",
}


def audit(event, args):
    forbidden = event in mutations or event.startswith(("sqlite3.", "socket.", "subprocess."))
    if event == "open":
        name, access, flags = args
        forbidden = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
        if isinstance(name, (str, bytes, os.PathLike)):
            name = os.fsdecode(name).replace("\\", "/").rsplit("/", 1)[-1].lower()
            forbidden |= name.startswith(".env") or name.endswith((".db", ".sqlite", ".sqlite3", "-wal", "-shm"))
    if forbidden:
        blocked.append(event)
        raise RuntimeError("Forbidden model side effect: " + event)


if mode == "guards":
    import socket
    import sqlite3
    import subprocess

sys.meta_path.insert(0, ClosureGuard())
sys.addaudithook(audit)

if mode == "guards":
    checks = [
        lambda: open("blocked-write.txt", "w"),
        lambda: open(".env", "r"),
        lambda: sqlite3.connect(":memory:"),
        lambda: socket.socket(),
        lambda: subprocess.Popen([sys.executable, "-c", "raise SystemExit(99)"]),
        lambda: os.mkdir("blocked-directory"),
        lambda: importlib.import_module("src.db"),
    ]
    for check in checks:
        try:
            check()
        except RuntimeError:
            pass
        else:
            raise AssertionError("Side-effect guard did not reject operation")
    assert len(blocked) == len(checks), blocked
else:
    from src.vendor.neocore_subset.money import CURRENCY_REGISTRY, Money
    from src.vendor.neocore_subset.ledger_models import Entry, EntryType, Transaction
    from src.vendor.neocore_subset.exceptions import UnbalancedTransactionError
    now = datetime.fromtimestamp(1000, timezone.utc)
    money = Money(Decimal("1.00"), "EUR")
    debit = Entry("d", "a", EntryType.DEBIT, money, "t", now)
    credit = Entry("c", "b", EntryType.CREDIT, money, "t", now)
    transaction = Transaction("t", "key", "isolated", (debit, credit), now, {})
    assert transaction.entries == (debit, credit)
    try:
        Transaction("t", "key", "unbalanced", (debit,), now, {})
    except UnbalancedTransactionError:
        pass
    else:
        raise AssertionError("Adopted model accepted an unbalanced transaction")
    try:
        transaction.description = "changed"
    except FrozenInstanceError:
        pass
    else:
        raise AssertionError("Adopted model is not immutable")
    if mode == "bridge":
        assert "PTS" not in CURRENCY_REGISTRY
        from src.models.point_posting import MAX_POINTS, integer_points, validate_posting
        from src.utils.distribution_errors import DistributionError
        posting = validate_posting("p", {"available":MAX_POINTS,"issuance":-MAX_POINTS}, 1000)
        assert posting.entries[0].amount.amount == Decimal(MAX_POINTS)
        assert posting.entries[0].entry_type is EntryType.DEBIT
        assert posting.entries[1].entry_type is EntryType.CREDIT
        assert posting.entries[0].amount.currency == "PTS"
        assert CURRENCY_REGISTRY["PTS"].decimal_places == 0
        for value in (True, False, 1.0, Decimal("1"), "1", MAX_POINTS+1):
            try:
                integer_points(value)
            except DistributionError as error:
                assert error.code == "INVALID_POINTS" and error.status == 400
            else:
                raise AssertionError("Invalid integer points accepted")
        try:
            validate_posting("p", {"a":1,"b":-2}, 1000)
        except DistributionError as error:
            assert error.code == "UNBALANCED_POSTING"
        else:
            raise AssertionError("Bridge accepted unbalanced points")
    assert not blocked, blocked
    assert not any(name in sys.modules for name in ("src.db", "src.configs.app_config", "dotenv", "flask", "neocore", "sqlite3"))
modules = sorted(name for name in sys.modules if name == "src" or name.startswith("src."))
assert set(modules) <= allowed, modules
print(json.dumps({"mode":mode,"python":sys.version.split()[0],"modules":modules,"blocked":blocked}))
'''


class PointModelIsolationTests(unittest.TestCase):
    def probe(self, mode):
        environment = {name: value for name, value in os.environ.items()
                       if name.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "TMPDIR", "LD_LIBRARY_PATH"}}
        with tempfile.TemporaryDirectory(prefix="pan-model-isolation-") as directory:
            result = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", PROBE, str(ROOT), mode],
                                    cwd=directory, env=environment, capture_output=True, text=True, timeout=20)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertEqual([], list(Path(directory).iterdir()))
            report = json.loads(result.stdout)
            self.assertEqual(mode, report["mode"])
            return report

    def test_adopted_models_construct_without_external_side_effects(self):
        self.assertEqual([], self.probe("vendor")["blocked"])

    def test_points_bridge_has_only_stdlib_and_pure_model_dependencies(self):
        self.assertEqual([], self.probe("bridge")["blocked"])

    def test_probe_guards_reject_effects_before_they_happen(self):
        self.assertEqual(7, len(self.probe("guards")["blocked"]))

    def test_existing_database_error_import_keeps_the_same_public_type(self):
        from src.db.distribution import DistributionError as existing
        from src.utils.distribution_errors import DistributionError as pure
        from src.models.point_posting import integer_points
        self.assertIs(existing, pure)
        with self.assertRaises(existing) as caught:
            integer_points(True)
        self.assertEqual(("INVALID_POINTS",400), (caught.exception.code,caught.exception.status))
