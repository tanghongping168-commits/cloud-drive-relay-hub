"""Read Docker Compose's resolved JSON; never read runtime secrets or deploy."""
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
import sys

EXPECTED = {"web": ("web", None), "delivery": ("delivery", "distribution"),
            "maintenance": ("maintenance", "distribution"), "notifications": ("notifications", "distribution"),
            "domain-worker": ("domains", "domains"), "tls-permission": ("permission", "domains"),
            "scheduler": ("scheduler", "scheduler"), "cleanup": ("cleanup", "cleanup"),
            "report-worker": ("reports", "reports")}


def _path(value):
    if not isinstance(value, str):
        raise ValueError("Invalid path")
    result = PureWindowsPath(value) if PureWindowsPath(value).drive else PurePosixPath(value)
    if not result.is_absolute() or ".." in result.parts:
        raise ValueError("Absolute paths required")
    return result


def inspect_manifest(manifest):
    checks = []
    def check(name, okay):
        checks.append({"check": name, "status": "PASS" if okay else "FAIL"})
    try:
        services = manifest["services"]
        check("all_roles", set(services) == set(EXPECTED))
        if set(services) != set(EXPECTED):
            raise ValueError("Incomplete service graph")
        images = {service.get("image", "") for service in services.values()}
        check("one_immutable_image", len(images) == 1 and bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}", next(iter(images)))))
        sources = {}
        for name, (role, profile) in EXPECTED.items():
            service = services[name]
            environment = service.get("environment", {})
            check(name + ".entrypoint", not service.get("entrypoint") and not service.get("build") and service.get("command") == [role])
            check(name + ".hardening", service.get("user") == "10001:10001" and service.get("init") is True
                  and service.get("read_only") is True and "ALL" in service.get("cap_drop", [])
                  and "no-new-privileges:true" in service.get("security_opt", [])
                  and not any(service.get(key) for key in ("cap_add", "devices", "device_cgroup_rules", "pid", "ipc", "volumes_from")))
            check(name + ".private_ports", not service.get("ports") and not service.get("privileged")
                  and (service.get("network_mode") == "host" if name in {"web", "tls-permission"} else not service.get("network_mode")))
            check(name + ".profile", set(service.get("profiles", [])) == ({profile} if profile else set()))
            check(name + ".environment", set(environment) == {"RELEASE_IMAGE", "SQLITE_DB_PATH", "DISTRIBUTION_DB_PATH", "RELEASE_WEB_PORT", "RELEASE_PERMISSION_PORT"}
                  and environment["RELEASE_IMAGE"] == service["image"]
                  and environment["SQLITE_DB_PATH"] == environment["DISTRIBUTION_DB_PATH"] == "/app/data/pan_relay.db")
            mounts = service.get("volumes", [])
            targets = {mount["target"] for mount in mounts}
            check(name + ".mounts", len(mounts) == len(targets) and targets == {"/app/data", "/app/logs", *({"/app/static/uploads"} if name == "web" else set())}
                  and all(mount.get("type") == "bind" and mount.get("bind", {}).get("create_host_path") is False
                          and not mount.get("read_only") for mount in mounts))
            for mount in mounts:
                path = _path(mount["source"])
                check(name + ".shared" + mount["target"], sources.setdefault(mount["target"], path) == path)
            secrets = service.get("secrets", [])
            check(name + ".secret", len(secrets) == 1 and secrets[0].get("source") == "pan_relay_runtime"
                  and secrets[0].get("target", "pan_relay_runtime") in {"pan_relay_runtime", "/run/secrets/pan_relay_runtime"} and not service.get("env_file"))
            if name != "web":
                check(name + ".web_dependency", service.get("depends_on", {}).get("web", {}).get("condition") == "service_healthy")
                probe = service.get("healthcheck", {})
                expected_probe = ["CMD", "python", "scripts/check_worker_health.py", "--role", role]
                if role == "permission":
                    command = probe.get("test", [])
                    own_probe = len(command) == 4 and command[:3] == ["CMD", "python", "-c"] and "RELEASE_PERMISSION_PORT" in command[3] and "/healthz" in command[3] and "RELEASE_WEB_PORT" not in command[3]
                else:
                    own_probe = probe.get("test") == expected_probe
                check(name + ".own_health_probe", own_probe and probe.get("disable") is not True)
        roots = list(sources.values())
        check("mount_roots_disjoint", all(not left.is_relative_to(right) and not right.is_relative_to(left)
              for i, left in enumerate(roots) for right in roots[i + 1:]))
        secret = _path(manifest["secrets"]["pan_relay_runtime"]["file"])
        check("secret_outside_data_and_public_uploads", all(not secret.is_relative_to(root) for root in roots))
        web_probe = services["web"].get("healthcheck", {}).get("test", [])
        check("web_health", len(web_probe) == 4 and web_probe[:3] == ["CMD", "python", "-c"]
              and "/internal/readyz" in web_probe[3] and "RELEASE_WEB_PORT" in web_probe[3])
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        check("manifest_structure", False)
    return {"static_ok": bool(checks) and all(item["status"] == "PASS" for item in checks),
            "release_approved": False, "checks": checks}


def main():
    try:
        raw = sys.stdin.buffer.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError()
        result = inspect_manifest(json.loads(raw.decode("utf-8-sig")))
    except (ValueError, UnicodeError, RecursionError):
        result = {"static_ok": False, "release_approved": False, "code": "MANIFEST_INVALID"}
    print(json.dumps(result))
    return 0 if result["static_ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
