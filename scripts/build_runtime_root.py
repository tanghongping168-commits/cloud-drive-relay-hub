"""Build-only minimal Linux root with real dependency closure and package records.

Runs in the reviewed disposable application-build stage, never on a host or at
application startup. No network/app/config/DB import. Does not change its source.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import subprocess
import sys

EXCLUDED_EXTENSIONS = ("readline.", "_curses.", "_curses_panel.", "_tkinter.", "_uuid.", "_dbm.", "_gdbm.", "_bz2.")
PROJECT_DIRECTORIES = ("src", "templates", "themes", "static/css", "static/js", "static/images", "static/vendor")
PROJECT_SCRIPTS = ("migrate_distribution.py", "distribution_preflight.py", "distribution_restore_rehearsal.py",
                   "distribution_delivery_ops.py", "distribution_cleanup_ops.py", "rotate_agent_credentials.py",
                   "validate_distribution_manifest.py", "check_worker_health.py", "distribution_monitor.py")


def omitted_files(folder, names):
    path = Path(folder)
    omitted = set()
    if path.is_relative_to(Path("/app")):
        omitted.update(name for name in names if name == "__pycache__" or name.endswith((".pyc", ".pyo", ".pyd")))
    if path.name == "lib-dynload":
        omitted.update(name for name in names if name.endswith(".so") and name.startswith(EXCLUDED_EXTENSIONS))
    return omitted


def shared_paths(output):
    if "not found" in output:
        raise ValueError("RUNTIME_LIBRARY_UNRESOLVED")
    result = set()
    for line in output.splitlines():
        match = re.search(r"(?:=>\s+)?(/[^\s]+)", line)
        if match:
            value = Path(posixpath.normpath(match.group(1)))
            if not any(value.is_relative_to(root) for root in map(Path, ("/lib", "/lib64", "/usr/lib", "/usr/local/lib", "/opt/pan-sqlite"))):
                raise ValueError("RUNTIME_LIBRARY_OUTSIDE_TRUSTED_PREFIX")
            if sys.platform == "linux" and not any(value.resolve().is_relative_to(root) for root in map(Path, ("/lib", "/lib64", "/usr/lib", "/usr/local/lib", "/opt/pan-sqlite"))):
                raise ValueError("RUNTIME_LIBRARY_LINK_OUTSIDE_TRUSTED_PREFIX")
            result.add(value)
    return result


def elf_metadata(dynamic, headers):
    """Read GNU readelf output without loading modules or running constructors."""
    fields = {tag: [] for tag in ("NEEDED", "RPATH", "RUNPATH")}
    for line in dynamic.splitlines():
        for tag in fields:
            if "("+tag+")" not in line:
                continue
            match = re.search(r"\[([^\]]+)\]", line)
            if not match:
                raise ValueError("RUNTIME_ELF_METADATA_INVALID")
            fields[tag].append(match[1])
    interpreter = re.findall(r"\[Requesting program interpreter: ([^\]]+)\]", headers)
    if len(interpreter)>1 or len(fields["RPATH"])>1 or len(fields["RUNPATH"])>1:
        raise ValueError("RUNTIME_ELF_METADATA_INVALID")
    return fields["NEEDED"], fields["RUNPATH"] or fields["RPATH"], interpreter


def resolve_library(name, directories):
    if not isinstance(name,str) or re.fullmatch(r"[A-Za-z0-9_+.@-]+",name) is None:
        raise ValueError("RUNTIME_LIBRARY_NAME_INVALID")
    for directory in directories:
        candidate = Path(posixpath.normpath(str(Path(directory)/name)))
        if candidate.is_file():
            return candidate
    raise ValueError("RUNTIME_LIBRARY_UNRESOLVED:"+name)


def dependency_closure(roots):
    """Resolve the controlled musl runtime's LD_LIBRARY_PATH and ELF search paths.

    The shell lddtree shipped in Alpine 1.27 overwrites a successful environment
    lookup with the system fallback. Inspect dynamic tags directly so the pinned
    SQLite library is the dependency actually retained, matching the loader.
    """
    environment = os.environ.get("LD_LIBRARY_PATH", "").split(":")
    if environment != ["/opt/pan-sqlite/lib"]:
        raise ValueError("RUNTIME_LIBRARY_ENVIRONMENT_INVALID")
    libraries, inspected, pending = set(), set(), [(Path(p),[]) for p in roots]
    while pending:
        path, inherited = pending.pop()
        resolved = path.resolve()
        if resolved in inspected:
            continue
        inspected.add(resolved)
        if len(inspected)>4096:
            raise ValueError("RUNTIME_LIBRARY_LIMIT")
        outputs=[]
        for flag in ("-d", "-l"):
            result=subprocess.run(["readelf", "--wide", flag, str(path)],capture_output=True,text=True,timeout=15,env={**os.environ,"LC_ALL":"C"})
            if result.returncode:
                raise ValueError("RUNTIME_ELF_INSPECTION_FAILED")
            outputs.append(result.stdout)
        needed, rpaths, interpreters = elf_metadata(*outputs)
        expanded=[]
        for value in rpaths:
            for entry in value.split(":"):
                entry=entry.replace("${ORIGIN}",str(path.parent)).replace("$ORIGIN",str(path.parent))
                if not entry.startswith("/") or "$" in entry:
                    raise ValueError("RUNTIME_LIBRARY_SEARCH_PATH_INVALID")
                normalized=Path(posixpath.normpath(entry))
                shared_paths(str(normalized))
                expanded.append(normalized)
        directories=[*environment,*expanded,*inherited,"/usr/local/lib","/lib","/usr/lib"]
        dependencies=[resolve_library(name,directories) for name in needed]+[Path(p) for p in interpreters]
        for dependency in dependencies:
            libraries.update(shared_paths(str(dependency)))
            pending.append((dependency,[*expanded,*inherited]))
    return libraries


def apk_records(content):
    """Retain original APK records, including versions, checksums and file lists."""
    records = {}
    for stanza in content.split("\n\n"):
        if not stanza.strip():
            continue
        fields = {}
        for line in stanza.splitlines():
            if len(line) > 2 and line[1] == ":" and line[0] in "PVLoUc":
                fields.setdefault(line[0], line[2:])
        if not fields.get("P") or not fields.get("V") or fields["P"] in records:
            raise ValueError("RUNTIME_PACKAGE_RECORD_INVALID")
        records[fields["P"]] = (fields, stanza)
    if not records:
        raise ValueError("RUNTIME_PACKAGE_RECORD_MISSING")
    return records


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    root = Path(args.output)
    if (sys.platform != "linux" or os.getuid() != 0 or root != Path("/opt/pan-runtime-root")
            or root.exists() or not Path("/app/app.py").is_file()):
        raise ValueError("DISPOSABLE_BUILD_ROOT_REQUIRED")
    root.mkdir(mode=0o755)
    copied = set()
    def stage(source):
        source = Path(source)
        if not source.is_absolute() or not source.exists():
            raise ValueError("RUNTIME_SOURCE_MISSING")
        target = root / source.relative_to("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            return
        if source.is_dir():
            shutil.copytree(source, target, symlinks=True, ignore=omitted_files)
            copied.update(p.resolve() for p in source.rglob("*") if p.is_file())
        else:
            shutil.copy2(source, target, follow_symlinks=True)
            copied.add(source.resolve())
    stage("/usr/local")
    stage("/opt/pan-sqlite")
    for name in PROJECT_DIRECTORIES:
        stage("/app/"+name)
    for name in ("app.py", "serve.py", "schema_sqlite.sql", "schema_distribution.sql", "LICENSE", "THIRD-PARTY-NOTICES.md"):
        stage("/app/"+name)
    for path in Path("/app").glob("run_*.py"):
        stage(path)
    for name in PROJECT_SCRIPTS:
        stage("/app/scripts/"+name)
    # Docker's CLI health command uses /bin/sh. Retain its real BusyBox package
    # record, but no separately callable toolbox, package manager or build tools.
    stage("/bin/sh")
    roots = [Path("/usr/local/bin/python3.11"), Path("/bin/sh")]
    roots += [Path("/")/p.relative_to(root) for p in (root/"usr/local").rglob("*.so*") if p.is_file()]
    roots += list(Path("/opt/pan-sqlite/lib").glob("*.so*"))
    libraries = dependency_closure(roots)
    for path in sorted(libraries):
        stage(path)
    for name in ("/etc/os-release", "/etc/alpine-release", "/etc/ssl",
                 "/usr/share/ca-certificates", "/usr/share/zoneinfo"):
        stage(name)
    if Path("/usr/share/licenses").is_dir():
        stage("/usr/share/licenses")
    etc = root/"etc"
    (etc/"nsswitch.conf").write_text("passwd: files\ngroup: files\nhosts: files dns\n", encoding="ascii")
    (etc/"passwd").write_text("root:x:0:0:root:/root:/bin/sh\npanrelay:x:10001:10001:Pan-Relay:/nonexistent:/bin/sh\n", encoding="ascii")
    (etc/"group").write_text("root:x:0:\npanrelay:x:10001:\n", encoding="ascii")
    for directory in ("app/data", "app/logs", "app/static/uploads"):
        folder = root/directory
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)
        os.chown(folder,10001,10001)
    (root/"tmp").mkdir(mode=0o1777)
    (root/"tmp").chmod(0o1777)
    # Preserve real APK database stanzas for every copied OS dependency. Do not
    # rename versions, omit a vulnerable retained package, or add ignore rules.
    records = apk_records(Path("/lib/apk/db/installed").read_text(encoding="utf-8"))
    owned_names = {data[0]["P"]+"-"+data[0]["V"]:name for name,data in records.items()}
    package_names, known_sources = set(), set()
    os_sources = sorted(p for p in copied if any(p.is_relative_to(prefix) for prefix in
        ("/lib", "/usr/lib", "/usr/share", "/etc", "/bin", "/usr/bin")))
    owners = subprocess.run(["apk", "info", "--who-owns", *map(str, os_sources)],
        check=True, capture_output=True, text=True, timeout=30)
    for line in owners.stdout.splitlines():
        source, marker, owner = line.rpartition(" is owned by ")
        if not marker or owner not in owned_names:
            raise ValueError("RUNTIME_PACKAGE_OWNER_UNKNOWN")
        package_names.add(owned_names[owner])
        known_sources.add(Path(source))
    if set(os_sources) != known_sources:
        raise ValueError("RUNTIME_PACKAGE_OWNER_MISSING")
    status = root/"lib/apk/db"
    status.mkdir(parents=True)
    (status/"installed").write_text("\n\n".join(records[p][1] for p in sorted(package_names))+"\n\n",encoding="utf-8")
    versions = {name:records[name][0] for name in sorted(package_names)}
    if set(versions) & {"bzip2-libs","glibc","dash","sqlite-libs"}:
        raise ValueError("REMOVED_RUNTIME_DEPENDENCY_REINTRODUCED")
    inventory = {"packages": versions, "shared_libraries": {
        str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(libraries)},
        "excluded_optional_extensions": list(EXCLUDED_EXTENSIONS),
        "source": "Fixed official Python base, reviewed application wheels and SQLite lock; collected at image build"}
    (root/"app/runtime-inventory.json").write_text(json.dumps(inventory,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"packages":len(versions),"shared_libraries":len(libraries),"minimal_root_created":True}))


if __name__=="__main__":main()
