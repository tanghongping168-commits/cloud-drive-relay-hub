"""Exercise pip's real hash/resolve checks on tiny offline wheels, never install."""
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
OFFLINE_PIP = """import runpy,socket
def blocked(*args, **kwargs):
    raise AssertionError('Dependency-lock tests forbid network')
socket.getaddrinfo = blocked
socket.socket.connect = blocked
runpy.run_module('pip', run_name='__main__')
"""


class OfflinePipHashTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="pan-lock-tests-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def wheel(self, name="pan_lock_fixture", requires=None):
        path = self.root / (name + "-1.0-py3-none-any.whl")
        metadata = "Metadata-Version: 2.3\nName: " + name + "\nVersion: 1.0\n"
        if requires:
            metadata += "Requires-Dist: " + requires + "\n"
        # A synthetic metadata-only wheel is enough for pip download/resolution.
        with zipfile.ZipFile(path, "w") as archive:
            prefix = name + "-1.0.dist-info/"
            archive.writestr(prefix + "METADATA", metadata)
            archive.writestr(prefix + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            archive.writestr(prefix + "RECORD", "")
        return path

    def download(self, locked, roots="pan_lock_fixture==1.0\n"):
        lock, source = self.root / "fixture.lock", self.root / "fixture.txt"
        lock.write_text(locked, encoding="ascii")
        source.write_text(roots, encoding="ascii")
        return subprocess.run([sys.executable, "-c", OFFLINE_PIP, "--isolated", "download", "--no-index",
            "--find-links", str(self.root), "--require-hashes", "--only-binary=:all:", "--disable-pip-version-check",
            "--dest", str(self.root / "downloaded"), "-r", str(lock), "-r", str(source)],
            capture_output=True, text=True, timeout=30)

    def test_lock_and_matching_direct_input_download_without_installing(self):
        wheel = self.wheel()
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        result = self.download("pan_lock_fixture==1.0 --hash=sha256:" + digest + "\n")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(wheel.read_bytes(), (self.root / "downloaded" / wheel.name).read_bytes())

    def test_modified_artifact_is_refused(self):
        wheel = self.wheel()
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        with zipfile.ZipFile(wheel, "a") as archive:
            archive.writestr("changed.txt", "not the locked artifact")
        result = self.download("pan_lock_fixture==1.0 --hash=sha256:" + digest + "\n")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("hashes", result.stderr.lower())

    def test_unhashed_artifact_is_refused(self):
        self.wheel()
        result = self.download("pan_lock_fixture==1.0\n")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("hashes", result.stderr.lower())

    def test_direct_input_drift_cannot_silently_replace_lock(self):
        wheel = self.wheel()
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        result = self.download("pan_lock_fixture==1.0 --hash=sha256:" + digest + "\n", "pan_lock_fixture==2.0\n")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("conflict", result.stderr.lower())

    def test_missing_transitive_pin_is_refused(self):
        wheel = self.wheel(requires="pan_lock_child>=1.0")
        self.wheel("pan_lock_child")
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        result = self.download("pan_lock_fixture==1.0 --hash=sha256:" + digest + "\n")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("pinned", result.stderr.lower())


class BuildLockContractTests(unittest.TestCase):
    def test_both_docker_entries_enforce_complete_hashed_binary_installs(self):
        for name in ("Dockerfile", "deploy/Dockerfile.distribution"):
            with self.subTest(name=name):
                value = (ROOT / name).read_text(encoding="utf-8")
                self.assertIn("COPY requirements.txt requirements.lock requirements-build.txt requirements-build.lock", value)
                self.assertIn("--require-hashes --only-binary=:all: -r requirements.lock -r requirements.txt", value)
                self.assertIn("--require-hashes --only-binary=:all: -r requirements-build.lock -r requirements-build.txt", value)
                self.assertIn("python -m pip check", value)
                self.assertNotIn("requirements-tooling", value)

    def test_ci_pins_actions_and_separates_audit_tools_from_application(self):
        value = (ROOT / ".github/workflows/checks.yml").read_text(encoding="utf-8")
        actions = re.findall(r"uses:\s+(\S+)", value)
        self.assertEqual(7, len(actions))
        self.assertTrue(all(re.fullmatch(r"actions/[a-z-]+@[a-f0-9]{40}", item) for item in actions))
        self.assertIn("contents: read", value)
        self.assertIn("persist-credentials: false", value)
        self.assertIn('python -m venv "$RUNNER_TEMP/pan-audit"', value)
        self.assertIn('"$audit_python" -m pip install --require-hashes --only-binary=:all: -r requirements-tooling.lock -r requirements-tooling.txt', value)
        self.assertIn("pip_audit --strict --require-hashes --disable-pip", value)
        self.assertNotIn("--ignore-vuln", value)


if __name__ == "__main__":
    unittest.main()
