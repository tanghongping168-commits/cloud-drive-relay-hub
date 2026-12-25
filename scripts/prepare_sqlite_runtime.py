"""Explicit, pinned native SQLite preparation. Never modifies an existing runtime."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import ssl
import stat
import struct
import subprocess
import sys
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
LOCK_PATH = ROOT / "deploy/sqlite-runtime.lock.json"
FLAGS = ["-O2", "-fPIC", "-shared", "-fstack-protector-strong", "-D_FORTIFY_SOURCE=2",
         "-DSQLITE_THREADSAFE=1", "-DSQLITE_ENABLE_COLUMN_METADATA=1", "-DSQLITE_ENABLE_FTS5=1",
         "-DSQLITE_ENABLE_RTREE=1", "-DSQLITE_ENABLE_MATH_FUNCTIONS=1", "-DSQLITE_USE_URI=1",
         "-Wl,-soname,libsqlite3.so.0", "-Wl,-z,relro,-z,now"]


def lock_data():
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    if lock.get("schema_version") != 1 or lock.get("version") != "3.54.1":
        raise ValueError("Unreviewed SQLite release")
    for kind, filename in (("windows-x64", "sqlite-dll-win-x64-3540100.zip"),
                           ("amalgamation", "sqlite-amalgamation-3540100.zip")):
        record = lock["artifacts"][kind]
        if (record["url"] != "https://www.sqlite.org/2026/" + filename
                or type(record["size"]) is not int or not 0 < record["size"] < 4*1024*1024
                or len(record["sha3_256"]) != 64 or any(c not in "0123456789abcdef" for c in record["sha3_256"])):
            raise ValueError("Invalid native artifact lock")
    return lock


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("Native artifact redirects are forbidden")


def download(record):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    request = urllib.request.Request(record["url"], headers={"User-Agent":"Pan-Relay-native-build/1", "Accept-Encoding":"identity"})
    with opener.open(request, timeout=30) as response:
        if response.status != 200 or response.geturl() != record["url"]:
            raise ValueError("Unexpected native artifact response")
        raw = response.read(record["size"] + 1)
    if len(raw) != record["size"] or hashlib.sha3_256(raw).hexdigest() != record["sha3_256"]:
        raise ValueError("Native artifact size/hash mismatch")
    return raw


def verified_members(raw, record, kind, lock):
    if len(raw) != record["size"] or hashlib.sha3_256(raw).hexdigest() != record["sha3_256"]:
        raise ValueError("Native archive hash mismatch")
    expected = ({"sqlite3.dll", "sqlite3.def"} if kind == "windows-x64" else
                {"sqlite-amalgamation-3540100/" + name for name in ("sqlite3.c", "sqlite3.h", "sqlite3ext.h", "shell.c")})
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = [info.filename for info in archive.infolist() if not info.is_dir()]
        if len(names) != len(set(names)) or set(names) != expected:
            raise ValueError("Unexpected native archive members")
        files = {}
        for name in names:
            info = archive.getinfo(name)
            mode = info.external_attr >> 16
            if (info.file_size > 12*1024*1024 or info.flag_bits & 1 or stat.S_ISLNK(mode)
                    or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}):
                raise ValueError("Unsafe native archive member")
            files[Path(name).name] = archive.read(info)
    if kind == "amalgamation" and hashlib.sha3_256(files["sqlite3.c"]).hexdigest() != lock["source_c_sha3_256"]:
        raise ValueError("SQLite source identity mismatch")
    if kind == "windows-x64":
        dll = files["sqlite3.dll"]
        if len(dll) < 128 or dll[:2] != b"MZ":
            raise ValueError("Invalid SQLite PE image")
        offset = struct.unpack_from("<I", dll, 0x3c)[0]
        if offset+6 > len(dll) or dll[offset:offset+4] != b"PE\0\0" or struct.unpack_from("<H", dll, offset+4)[0] != 0x8664:
            raise ValueError("SQLite DLL is not Windows x64")
    return files


def extract_pinned(kind, destination):
    lock = lock_data()
    record = lock["artifacts"][kind]
    raw = download(record)
    files = verified_members(raw, record, kind, lock)
    destination.mkdir(mode=0o700, parents=False, exist_ok=False)
    hashes = {}
    for name, data in files.items():
        target = destination / name
        with target.open("xb") as output:
            output.write(data)
        hashes[name] = hashlib.sha256(data).hexdigest()
    receipt = {"version":lock["version"], "source_id":lock["source_id"], "artifact":kind,
               "url":record["url"], "archive_sha3_256":record["sha3_256"], "files_sha256":hashes}
    (destination / "native-receipt.json").write_text(json.dumps(receipt, indent=2)+"\n", encoding="utf-8")
    return receipt


def clean_environment():
    remove = {"PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONUSERBASE", "LD_LIBRARY_PATH", "LD_PRELOAD",
              "CFLAGS", "CPPFLAGS", "LDFLAGS", "CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "LIBRARY_PATH"}
    return {k:v for k,v in os.environ.items() if k not in remove}


PROBE = """import json,sqlite3,sys
with sqlite3.connect(':memory:') as c:
 c.execute('PRAGMA foreign_keys=ON')
 assert c.execute('PRAGMA foreign_keys').fetchone()[0]==1
 assert c.execute(\"SELECT json_valid('{\\\"ok\\\":1}')\").fetchone()[0]==1
 assert sqlite3.threadsafety>0
 source=c.execute('SELECT sqlite_source_id()').fetchone()[0]
 print(json.dumps({'python':sys.version.split()[0],'executable':sys.executable,'sqlite':sqlite3.sqlite_version,'source_id':source,'threadsafety':sqlite3.threadsafety,'compile_options':[r[0] for r in c.execute('PRAGMA compile_options')]}))
"""


def probe(python, *, environment=None):
    result = subprocess.run([str(python), "-I", "-c", PROBE], env=environment or clean_environment(),
                            check=True, capture_output=True, text=True, timeout=30)
    data = json.loads(result.stdout)
    lock = lock_data()
    if data["sqlite"] != lock["version"] or data["source_id"] != lock["source_id"]:
        raise ValueError("Python did not load the pinned SQLite library")
    return data


def windows_python(destination):
    if sys.platform != "win32" or platform.machine().lower() not in {"amd64","x86_64"} or struct.calcsize("P") != 8:
        raise ValueError("Windows x64 Python required")
    base = Path(sys.base_prefix).resolve()
    if destination == base or destination.is_relative_to(base) or base.is_relative_to(destination):
        raise ValueError("New runtime must be disjoint from the original")
    destination.mkdir(mode=0o700, exist_ok=False)
    native = destination / "native"
    receipt = extract_pinned("windows-x64", native)
    target = destination / "python"
    # Only clone the current interpreter's standard runtime, not user site packages.
    def ignore(directory, names):
        ignored = {name for name in names if name in {"site-packages", "__pycache__", "Scripts", "Doc"} or name.endswith((".pyc", ".pyo"))}
        for name in names:
            info = (Path(directory)/name).lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info,"st_file_attributes",0) & 0x400:
                raise ValueError("Refuse to clone a linked runtime member")
        return ignored
    shutil.copytree(base, target, ignore=ignore)
    dll = target / "DLLs/sqlite3.dll"
    if not dll.is_file() or dll.is_symlink():
        raise ValueError("Expected CPython SQLite layout is absent")
    original_hash = hashlib.sha256((base / "DLLs/sqlite3.dll").read_bytes()).hexdigest()
    shutil.copyfile(native / "sqlite3.dll", dll)
    if hashlib.sha256(dll.read_bytes()).hexdigest() != receipt["files_sha256"]["sqlite3.dll"]:
        raise ValueError("Cloned DLL copy mismatch")
    data = probe(target / "python.exe")
    if hashlib.sha256((base / "DLLs/sqlite3.dll").read_bytes()).hexdigest() != original_hash:
        raise ValueError("Original runtime changed during clone")
    subprocess.run([str(target / "python.exe"), "-I", "-m", "venv", str(destination / "venv")],
                   env=clean_environment(), check=True, timeout=120)
    data.update(original_sqlite_dll_sha256=original_hash, sqlite_dll_sha256=receipt["files_sha256"]["sqlite3.dll"])
    (destination / "runtime-receipt.json").write_text(json.dumps(data,indent=2)+"\n",encoding="utf-8")
    return {"python":str(destination / "venv/Scripts/python.exe"),"runtime":data}


def linux_library(destination):
    if not sys.platform.startswith("linux"):
        raise ValueError("Linux compiler runtime required")
    compiler = shutil.which("cc")
    if not compiler:
        raise ValueError("A reviewed C compiler is required")
    destination.mkdir(mode=0o755, exist_ok=False)
    extract_pinned("amalgamation", destination / "source")
    library = destination / "lib"
    library.mkdir(mode=0o755)
    target = library / "libsqlite3.so.0"
    subprocess.run([compiler, *FLAGS, str(destination/"source/sqlite3.c"), "-o", str(target), "-pthread", "-ldl", "-lm"],
                   env=clean_environment(), check=True, timeout=180)
    target.chmod(0o755)
    environment = {**clean_environment(), "LD_LIBRARY_PATH":str(library)}
    data = probe(sys.executable, environment=environment)
    data.update(library_sha256=hashlib.sha256(target.read_bytes()).hexdigest(), compiler=compiler, flags=FLAGS)
    (destination / "runtime-receipt.json").write_text(json.dumps(data,indent=2)+"\n",encoding="utf-8")
    return {"library_directory":str(library),"runtime":data}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode",choices=("windows-python","linux-library","amalgamation"))
    parser.add_argument("--output",required=True,help="New absolute directory; parent must exist")
    args = parser.parse_args(argv)
    destination = Path(args.output)
    if not destination.is_absolute() or destination.exists() or destination.is_symlink() or not destination.parent.is_dir():
        raise ValueError("Output must be a new absolute directory with an existing parent")
    destination = destination.resolve()
    result = windows_python(destination) if args.mode == "windows-python" else linux_library(destination) if args.mode == "linux-library" else extract_pinned("amalgamation",destination)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
