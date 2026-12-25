"""Runtime dependency closure must be bounded, unresolved imports must fail."""
from pathlib import Path
import unittest
import tempfile

from scripts.build_runtime_root import shared_paths, elf_metadata, resolve_library, apk_records, omitted_files, PROJECT_DIRECTORIES, PROJECT_SCRIPTS


class RuntimeRootTests(unittest.TestCase):
    def test_project_bytecode_is_excluded_recursively_without_dropping_source_or_licenses(self):
        names=["__pycache__","adapter.py","adapter.pyc","adapter.pyo","native.pyd","LICENSE","NOTICE","data.json"]
        for folder in ("/app", "/app/src", "/app/src/vendor/package", "/app/themes/classic"):
            self.assertEqual({"__pycache__","adapter.pyc","adapter.pyo","native.pyd"}, omitted_files(folder,names))
        self.assertEqual(set(),omitted_files("/usr/local/lib/python3.11/package",names))
        self.assertEqual({"_bz2.cpython-311.so"},omitted_files("/usr/local/lib/python3.11/lib-dynload",
            ["_bz2.cpython-311.so","_ssl.cpython-311.so"]))

    def test_both_build_contexts_exclude_nested_host_bytecode(self):
        root=Path(__file__).resolve().parents[1]
        for path in (root/".dockerignore",root/"deploy/Dockerfile.verify.dockerignore"):
            patterns=set(path.read_text(encoding="utf-8").splitlines())
            self.assertTrue({"**/__pycache__","**/*.py[cod]"} <= patterns)

    def test_loader_and_shared_dependencies_are_preserved_without_copying_vdso(self):
        paths=shared_paths("linux-vdso.so.1 (0x0001)\nlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x002)\n/lib64/ld-linux-x86-64.so.2 (0x003)\n")
        self.assertEqual({Path('/lib/x86_64-linux-gnu/libc.so.6'),Path('/lib64/ld-linux-x86-64.so.2')},paths)

    def test_unknown_and_outside_libraries_do_not_produce_an_incomplete_root(self):
        for output in ('libmissing.so => not found','libunknown.so => /tmp/unknown.so (0x001)',
                       'libescape.so => /usr/local/lib/../../../tmp/unknown.so (0x001)'):
            with self.assertRaises(ValueError):shared_paths(output)

    def test_python_origin_relative_library_path_is_normalized(self):
        self.assertEqual({Path('/usr/local/lib/libpython3.11.so.1.0')},
                         shared_paths('libpython3.11.so.1.0 => /usr/local/bin/../lib/libpython3.11.so.1.0 (0x001)'))

    def test_runtime_sources_exclude_private_state_and_retain_original_ui_and_operations(self):
        self.assertTrue({'src','templates','themes','static/vendor','static/images'}<=set(PROJECT_DIRECTORIES))
        self.assertFalse({'data','logs','static/uploads','.env','reports','tests'}&set(PROJECT_DIRECTORIES))
        self.assertTrue({'check_worker_health.py','distribution_monitor.py','migrate_distribution.py'}<=set(PROJECT_SCRIPTS))

    def test_musl_metadata_keeps_needed_loader_and_runpath_without_loading_extensions(self):
        self.assertEqual((['libsqlite3.so.0'],['$ORIGIN/../lib'],['/lib/ld-musl-x86_64.so.1']),
            elf_metadata('0x01 (NEEDED) Shared library: [libsqlite3.so.0]\n0x1d (RUNPATH) Library runpath: [$ORIGIN/../lib]',
                ' [Requesting program interpreter: /lib/ld-musl-x86_64.so.1]'))
        self.assertEqual(([],[],[]),elf_metadata('There is no dynamic section in this file.',''))
        with self.assertRaises(ValueError):elf_metadata('0x01 (NEEDED) malformed','')

    def test_pinned_library_precedes_system_fallback_and_unknown_names_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            pinned,system=Path(folder)/'pinned',Path(folder)/'system'
            pinned.mkdir();system.mkdir()
            for directory in (pinned,system):(directory/'libsqlite3.so.0').write_bytes(b'isolated test file')
            self.assertEqual(pinned/'libsqlite3.so.0',resolve_library('libsqlite3.so.0',[pinned,system]))
            for value in ('missing.so','../escape.so','/tmp/outside.so',''):
                with self.assertRaises(ValueError):resolve_library(value,[pinned,system])

    def test_apk_records_preserve_original_version_license_checksum_and_file_inventory(self):
        stanza='C:Q1original\nP:musl\nV:1.2.6-r3\nL:MIT\no:musl\nF:lib\nR:ld-musl-x86_64.so.1'
        records=apk_records(stanza+'\n\n')
        self.assertEqual(stanza,records['musl'][1])
        self.assertEqual('1.2.6-r3',records['musl'][0]['V'])
        self.assertEqual('MIT',records['musl'][0]['L'])
        for value in ('','P:musl\n',stanza+'\n\n'+stanza):
            with self.assertRaises(ValueError):apk_records(value)


if __name__=='__main__':unittest.main()
