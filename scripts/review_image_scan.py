"""Require complete image coverage and zero findings at every severity."""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re

SUPPORTED_OS = {"debian": "13", "alpine": "3.24"}
MAX_DATABASE_AGE = timedelta(hours=24)


def _timestamp(value):
    if (not isinstance(value, str) or len(value) > 64
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})", value)):
        raise ValueError("IMAGE_DATABASE_TIME_INVALID")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _database_evidence(report, database, now):
    if not isinstance(database, dict) or type(database.get("Version")) is not int or database["Version"] != 2:
        raise ValueError("IMAGE_DATABASE_INVALID")
    checked = datetime.now(timezone.utc) if now is None else now
    if not isinstance(checked, datetime) or checked.tzinfo is None or checked.utcoffset() is None:
        raise ValueError("IMAGE_DATABASE_TIME_INVALID")
    checked = checked.astimezone(timezone.utc)
    updated = _timestamp(database.get("UpdatedAt"))
    downloaded = _timestamp(database.get("DownloadedAt"))
    next_update = _timestamp(database.get("NextUpdate"))
    scanned = _timestamp(report.get("CreatedAt"))
    if not updated <= downloaded <= scanned <= checked or next_update <= updated:
        raise ValueError("IMAGE_DATABASE_TIME_INVALID")
    if checked >= next_update or checked - updated >= MAX_DATABASE_AGE:
        raise ValueError("IMAGE_DATABASE_STALE")
    return {"version": 2, "updated_at": database["UpdatedAt"],
            "downloaded_at": database["DownloadedAt"], "next_update": database["NextUpdate"],
            "report_created_at": report["CreatedAt"], "max_age_hours": 24,
            "verified_at": checked.isoformat().replace("+00:00", "Z")}


def review(report, expected_tag, database_metadata=None, *, expected_image_id=None, now=None):
    if (not isinstance(report, dict) or type(report.get("SchemaVersion")) is not int or report["SchemaVersion"] != 2
            or report.get("ArtifactType") != "container_image"):
        raise ValueError("IMAGE_REPORT_INVALID")
    database = _database_evidence(report, database_metadata, now)
    metadata = report.get("Metadata", {})
    if not isinstance(metadata, dict) or not isinstance(metadata.get("OS"), dict):
        raise ValueError("IMAGE_IDENTITY_OR_OS_MISMATCH")
    family = metadata["OS"].get("Family")
    version = metadata["OS"].get("Name")
    tags = metadata.get("RepoTags")
    if (not isinstance(family, str) or not isinstance(version, str)
            or not isinstance(tags, list) or any(not isinstance(tag, str) or not tag for tag in tags)):
        raise ValueError("IMAGE_IDENTITY_OR_OS_MISMATCH")
    expected = SUPPORTED_OS.get(family)
    if (not isinstance(metadata.get("ImageID"), str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", metadata["ImageID"])
            or expected_image_id is not None and metadata["ImageID"] != expected_image_id
            or not isinstance(expected_tag, str) or not expected_tag or expected_tag not in tags
            or not expected or not (version == expected or version.startswith(expected+"."))):
        raise ValueError("IMAGE_IDENTITY_OR_OS_MISMATCH")
    results = report.get("Results")
    if not isinstance(results, list) or not results:
        raise ValueError("IMAGE_COVERAGE_MISSING")
    coverage = set()
    counts = Counter()
    packages = 0
    for result in results:
        if not isinstance(result, dict) or not isinstance(result.get("Type"), str):
            raise ValueError("IMAGE_INVENTORY_INVALID")
        inventory = result.get("Packages", [])
        if (not isinstance(inventory, list) or any(not isinstance(package, dict)
                or not isinstance(package.get("Name"), str) or not package["Name"].strip() for package in inventory)):
            raise ValueError("IMAGE_INVENTORY_INVALID")
        packages += len(inventory)
        if inventory:
            coverage.add(result.get("Type"))
        findings = result.get("Vulnerabilities", [])
        if findings is None:
            findings = []
        if not isinstance(findings, list):
            raise ValueError("IMAGE_FINDINGS_INVALID")
        for finding in findings:
            if not isinstance(finding, dict):
                raise ValueError("IMAGE_FINDING_INVALID")
            severity = finding.get("Severity")
            if (not isinstance(severity, str) or severity not in {"UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL"}
                    or not isinstance(finding.get("VulnerabilityID"), str) or not finding["VulnerabilityID"].strip()):
                raise ValueError("IMAGE_FINDING_INVALID")
            counts[severity] += 1
    if not {family, "python-pkg"} <= coverage:
        raise ValueError("IMAGE_COVERAGE_MISSING")
    return {"image_gate_passed": not any(counts.values()),
            "release_approved": False, "image_config_digest": metadata["ImageID"],
            "package_records": packages, "severity_counts": dict(counts), "advisory_exceptions": [],
            "policy": "ALL-SEVERITIES-FRESH-DB-20261025", "os_family":family, "os_version":version,
            "database": database}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True)
    parser.add_argument("--expected-tag", required=True)
    parser.add_argument("--expected-image-id")
    parser.add_argument("--database-metadata", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    target = Path(args.output)
    if target.exists():
        parser.error("output must be a new file")
    try:
        with Path(args.report).open("rb") as stream:
            raw = stream.read(32*1024*1024+1)
        if len(raw) > 32*1024*1024:
            raise ValueError("IMAGE_REPORT_TOO_LARGE")
        with Path(args.database_metadata).open("rb") as stream:
            database_raw = stream.read(8193)
        if len(database_raw) > 8192:
            raise ValueError("IMAGE_DATABASE_TOO_LARGE")
        result = review(json.loads(raw), args.expected_tag, json.loads(database_raw),
                        expected_image_id=args.expected_image_id)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
        result = {"image_gate_passed": False, "release_approved": False, "code": "IMAGE_REPORT_UNAVAILABLE"}
        if isinstance(exc, ValueError) and str(exc) in {
                "IMAGE_DATABASE_INVALID", "IMAGE_DATABASE_TIME_INVALID", "IMAGE_DATABASE_STALE", "IMAGE_DATABASE_TOO_LARGE"}:
            result["code"] = str(exc)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, indent=2)+"\n", encoding="utf-8")
    print(json.dumps(result))
    return 0 if result["image_gate_passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
