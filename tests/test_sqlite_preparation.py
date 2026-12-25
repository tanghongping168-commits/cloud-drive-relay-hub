"""Offline integrity/containment contracts for the explicit native build tool."""
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import prepare_sqlite_runtime as prepare


class SqlitePreparationTests(unittest.TestCase):
    def archive(self, kind="windows-x64", *, extra=None, duplicate=False, dll=None, source=None, linked=False):
        fake_dll = bytearray(256)
        fake_dll[:2] = b"MZ"
        struct.pack_into("<I", fake_dll, 0x3c, 128)
        fake_dll[128:132] = b"PE\0\0"
        struct.pack_into("<H", fake_dll, 132, 0x8664)
        lock = prepare.lock_data()
        source = b"synthetic-reviewed-source" if source is None else source
        files = {"sqlite3.dll":bytes(fake_dll) if dll is None else dll, "sqlite3.def":b"synthetic-exports"} if kind == "windows-x64" else {
            "sqlite-amalgamation-3540100/"+name: source if name == "sqlite3.c" else b"header"
            for name in ("sqlite3.c","sqlite3.h","sqlite3ext.h","shell.c")}
        if extra: files.update(extra)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer,"w") as archive:
            for name, data in files.items():
                info = zipfile.ZipInfo(name)
                if linked: info.external_attr = 0o120777 << 16
                archive.writestr(info,data)
            if duplicate:
                import warnings
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    archive.writestr(next(iter(files)),b"duplicate")
        raw = buffer.getvalue()
        record = {"size":len(raw),"sha3_256":hashlib.sha3_256(raw).hexdigest(),"url":"https://www.sqlite.org/synthetic-test-only"}
        lock["source_c_sha3_256"] = hashlib.sha3_256(source).hexdigest()
        lock["artifacts"][kind] = record
        return raw, record, lock

    def test_lock_has_reviewed_release_ids_and_official_artifacts_only(self):
        lock = prepare.lock_data()
        self.assertEqual("3.54.1",lock["version"])
        self.assertEqual(64,len(lock["source_c_sha3_256"]))
        self.assertTrue(lock["source_id"].endswith("555e07ef33f69a0957d24d8e555b702464a131d6f1607f4c3c1e4551e8e6ca76"))
        self.assertEqual({"windows-x64","amalgamation"},set(lock["artifacts"]))

    def test_archive_hash_and_size_must_match_before_extraction(self):
        raw, record, lock = self.archive()
        for bad in (raw+b"extra",raw[:-1],raw.replace(b"MZ",b"NZ",1)):
            with self.assertRaises(ValueError): prepare.verified_members(bad,record,"windows-x64",lock)

    def test_exact_member_allowlist_rejects_traversal_extra_and_duplicate_files(self):
        for options in ({"extra":{"../outside.dll":b"escape"}}, {"extra":{"C:/outside.dll":b"escape"}},
                        {"extra":{"sqlite3.dll/child":b"escape"}}, {"duplicate":True}):
            with self.subTest(options=options):
                raw,record,lock = self.archive(**options)
                with self.assertRaises(ValueError): prepare.verified_members(raw,record,"windows-x64",lock)

    def test_link_entries_and_non_x64_pe_images_rejected(self):
        for options in ({"linked":True},{"dll":b"not-a-dll"},{"dll":b"MZ"+b"\0"*300}):
            raw,record,lock = self.archive(**options)
            with self.assertRaises(ValueError): prepare.verified_members(raw,record,"windows-x64",lock)

    def test_source_c_has_its_own_published_digest(self):
        raw,record,lock = self.archive("amalgamation")
        members = prepare.verified_members(raw,record,"amalgamation",lock)
        self.assertEqual({"sqlite3.c","sqlite3.h","sqlite3ext.h","shell.c"},set(members))
        lock["source_c_sha3_256"] = "0"*64
        with self.assertRaises(ValueError): prepare.verified_members(raw,record,"amalgamation",lock)

    def test_extraction_only_creates_new_destination_and_writes_receipt(self):
        raw,record,lock = self.archive()
        with tempfile.TemporaryDirectory(prefix="pan-native-extract-") as directory:
            output = Path(directory)/"new"
            with patch.object(prepare,"lock_data",return_value=lock), patch.object(prepare,"download",return_value=raw):
                receipt = prepare.extract_pinned("windows-x64",output)
                self.assertEqual(hashlib.sha256((output/"sqlite3.dll").read_bytes()).hexdigest(),receipt["files_sha256"]["sqlite3.dll"])
                before = (output/"sqlite3.dll").read_bytes()
                with self.assertRaises(FileExistsError): prepare.extract_pinned("windows-x64",output)
                self.assertEqual(before,(output/"sqlite3.dll").read_bytes())
                self.assertTrue((output/"native-receipt.json").is_file())

    def test_hash_failure_does_not_create_destination_or_leave_unverified_dll(self):
        raw,record,lock = self.archive()
        with tempfile.TemporaryDirectory(prefix="pan-native-hash-") as directory:
            output = Path(directory)/"new"
            with patch.object(prepare,"lock_data",return_value=lock),patch.object(prepare,"download",return_value=raw+b"bad"):
                with self.assertRaises(ValueError): prepare.extract_pinned("windows-x64",output)
            self.assertFalse(output.exists())

    def test_download_has_timeout_size_bound_no_proxy_and_no_redirect(self):
        raw,record,_ = self.archive()
        with patch.object(prepare.urllib.request,"build_opener") as build:
            response = build.return_value.open.return_value.__enter__.return_value
            response.status=200
            response.geturl.return_value=record["url"]
            response.read.return_value=raw
            self.assertEqual(raw,prepare.download(record))
            self.assertEqual(30,build.return_value.open.call_args.kwargs["timeout"])
            response.read.assert_called_once_with(record["size"]+1)
            self.assertEqual({},build.call_args.args[0].proxies)
            self.assertTrue(any(isinstance(h,prepare.NoRedirect) for h in build.call_args.args))
        with self.assertRaises(ValueError): prepare.NoRedirect().redirect_request(None,None,302,"redirect",{},"https://evil.invalid")

    def test_download_does_not_accept_http_failure_or_wrong_destination(self):
        raw,record,_=self.archive()
        for status,url in ((500,record["url"]),(200,"https://evil.invalid")):
            with patch.object(prepare.urllib.request,"build_opener") as build:
                response=build.return_value.open.return_value.__enter__.return_value
                response.status=status;response.geturl.return_value=url;response.read.return_value=raw
                with self.assertRaises(ValueError): prepare.download(record)

    def test_contaminating_build_and_python_environment_is_removed(self):
        with patch.dict(os.environ,{"PYTHONPATH":"untrusted","PYTHONHOME":"untrusted","LD_PRELOAD":"bad.so",
                                    "CPATH":"bad-header","CFLAGS":"bad-flags","PATH":"trusted-tools"}):
            clean=prepare.clean_environment()
        for name in ("PYTHONPATH","PYTHONHOME","LD_PRELOAD","CPATH","CFLAGS"):
            self.assertNotIn(name,clean)
        self.assertEqual("trusted-tools",clean["PATH"])

    def test_probe_uses_real_sqlite_memory_connection_and_rejects_wrong_source(self):
        # This invokes only the stdlib probe, never app/database initialization.
        raw=subprocess.run([sys.executable,"-I","-c",prepare.PROBE],capture_output=True,text=True,check=True,timeout=20)
        data=json.loads(raw.stdout)
        self.assertEqual(sqlite3.sqlite_version,data["sqlite"])
        lock=prepare.lock_data()
        with patch.object(prepare.subprocess,"run",return_value=subprocess.CompletedProcess([],0,json.dumps({**data,"source_id":"wrong"}),"")):
            with self.assertRaises(ValueError): prepare.probe(sys.executable)
        if data["sqlite"]==lock["version"] and data["source_id"]==lock["source_id"]:
            # Linux releases intentionally load a reviewed private library via
            # LD_LIBRARY_PATH. probe() clears inherited loader variables; its
            # explicit environment is the same contract used by linux_library().
            environment=prepare.clean_environment()
            if sys.platform.startswith("linux") and os.environ.get("LD_LIBRARY_PATH"):
                environment["LD_LIBRARY_PATH"]=os.environ["LD_LIBRARY_PATH"]
            self.assertEqual(data["source_id"],prepare.probe(sys.executable,environment=environment)["source_id"])
            clean=subprocess.run([sys.executable,"-I","-c",prepare.PROBE],env=prepare.clean_environment(),
                                 capture_output=True,text=True,timeout=20)
            if clean.returncode:
                # Minimal releases deliberately have no second system SQLite.
                # Stripping their explicit loader path must fail, not fall back.
                with self.assertRaises(subprocess.CalledProcessError):prepare.probe(sys.executable)
            else:
                clean_data=json.loads(clean.stdout)
                if clean_data["sqlite"]!=lock["version"] or clean_data["source_id"]!=lock["source_id"]:
                    with self.assertRaises(ValueError):prepare.probe(sys.executable)

    def test_cli_refuses_relative_existing_or_missing_parent_output_without_download(self):
        with tempfile.TemporaryDirectory(prefix="pan-native-cli-") as directory, patch.object(prepare,"download",side_effect=AssertionError("no download")):
            for output in ("relative",directory,str(Path(directory)/"missing-parent/out")):
                with self.assertRaises(ValueError): prepare.main(["amalgamation","--output",output])

    def test_windows_clone_refuses_overlap_with_original_before_writing(self):
        with patch.object(prepare.sys,"platform","win32"),patch.object(prepare.platform,"machine",return_value="AMD64"):
            for path in (Path(sys.base_prefix),Path(sys.base_prefix)/"child",Path(sys.base_prefix).parent):
                with self.assertRaises(ValueError): prepare.windows_python(path)

    def test_compiler_flags_keep_serialized_threads_and_fixed_shared_soname(self):
        self.assertIn("-DSQLITE_THREADSAFE=1",prepare.FLAGS)
        self.assertIn("-Wl,-soname,libsqlite3.so.0",prepare.FLAGS)
        self.assertIn("-DSQLITE_ENABLE_COLUMN_METADATA=1",prepare.FLAGS)
        self.assertNotIn("-DSQLITE_OMIT_FOREIGN_KEY",prepare.FLAGS)

    def test_docker_and_ci_use_same_reviewed_tool_and_lock(self):
        root=prepare.ROOT
        for name in ("Dockerfile","deploy/Dockerfile.distribution"):
            text=(root/name).read_text(encoding="utf-8")
            for item in ("AS sqlite-native","scripts/prepare_sqlite_runtime.py","deploy/sqlite-runtime.lock.json",
                         "--from=sqlite-native","LD_LIBRARY_PATH=/opt/pan-sqlite/lib","sqlite_source_id()"):
                self.assertIn(item,text)
        ci=(root/".github/workflows/checks.yml").read_text(encoding="utf-8")
        self.assertIn("windows-python --output",ci)
        self.assertIn("linux-library --output",ci)
        self.assertIn("require_wal_reset_fix()",ci)
