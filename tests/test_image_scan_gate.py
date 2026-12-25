"""Image scan coverage, identity and severity cannot be silently discarded."""
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.review_image_scan import main, review


class ImageScanGateTests(unittest.TestCase):
    def setUp(self):
        self.tag="pan-relay:synthetic-review"
        self.now=datetime(2026,10,25,12,tzinfo=timezone.utc)
        self.database={"Version":2,"UpdatedAt":"2026-10-25T01:00:00Z",
            "DownloadedAt":"2026-10-25T02:00:00Z","NextUpdate":"2026-10-26T01:00:00Z"}
        self.data={"SchemaVersion":2,"ArtifactType":"container_image",
            "CreatedAt":"2026-10-25T03:00:00Z",
            "Metadata":{"ImageID":"sha256:"+"a"*64,"RepoTags":[self.tag],"OS":{"Family":"debian","Name":"13.2"}},
            "Results":[{"Type":"debian","Packages":[{"Name":"libc6"}],"Vulnerabilities":[]},
                       {"Type":"python-pkg","Packages":[{"Name":"flask"}],"Vulnerabilities":[]}]}

    def check(self, report=None, tag=None, database=None, now=None):
        return review(self.data if report is None else report, tag or self.tag,
                      self.database if database is None else database, now=now or self.now)

    def test_complete_clean_scan_passes_image_gate_without_granting_release_approval(self):
        result=self.check()
        self.assertTrue(result["image_gate_passed"])
        self.assertFalse(result["release_approved"])
        self.assertEqual(2,result["package_records"])
        self.assertEqual([],result["advisory_exceptions"])

    def test_retagged_image_cannot_satisfy_another_image_attestation(self):
        with self.assertRaisesRegex(ValueError, "IMAGE_IDENTITY_OR_OS_MISMATCH"):
            review(self.data, self.tag, self.database, expected_image_id="sha256:" + "b" * 64, now=self.now)

    def test_every_severe_or_unknown_finding_blocks_even_without_a_fix(self):
        for severity in ("LOW","MEDIUM","HIGH","CRITICAL","UNKNOWN"):
            data=copy.deepcopy(self.data)
            data["Results"][0]["Vulnerabilities"]=[{"VulnerabilityID":"synthetic-id","Severity":severity}]
            self.assertFalse(self.check(data)["image_gate_passed"])

    def test_medium_and_low_findings_are_retained_in_the_report(self):
        self.data["Results"][0]["Vulnerabilities"]=[{"VulnerabilityID":"a","Severity":"LOW"},{"VulnerabilityID":"b","Severity":"MEDIUM"}]
        result=self.check()
        self.assertEqual({"LOW":1,"MEDIUM":1},result["severity_counts"])
        self.assertFalse(result["image_gate_passed"])

    def test_alpine_requires_its_own_package_inventory_and_reviewed_release(self):
        self.data["Metadata"]["OS"]={"Family":"alpine","Name":"3.24.3"}
        self.data["Results"][0]["Type"]="alpine"
        result=self.check()
        self.assertTrue(result["image_gate_passed"])
        self.assertEqual("ALL-SEVERITIES-FRESH-DB-20261025",result["policy"])
        self.data["Results"][0]["Type"]="debian"
        with self.assertRaises(ValueError):self.check()
        self.data["Results"][0]["Type"]="alpine"
        self.data["Metadata"]["OS"]["Name"]="3.23.5"
        with self.assertRaises(ValueError):self.check()

    def test_missing_os_python_or_package_inventory_is_rejected(self):
        for results in ([],self.data["Results"][:1],self.data["Results"][1:],[{"Type":"debian"},{"Type":"python-pkg"}]):
            data=copy.deepcopy(self.data);data["Results"]=results
            with self.assertRaises(ValueError):self.check(data)

    def test_wrong_image_unsupported_os_and_malformed_severity_are_rejected(self):
        with self.assertRaises(ValueError):self.check(tag="another:tag")
        self.data["Metadata"]["OS"]["Name"]="12.15"
        with self.assertRaises(ValueError):self.check()
        self.data["Metadata"]["OS"]["Name"]="13.2"
        self.data["Results"][0]["Vulnerabilities"]=[{"VulnerabilityID":"a","Severity":"NEW_UNKNOWN_SEVERITY"}]
        with self.assertRaises(ValueError):self.check()

    def test_metadata_is_required_even_for_zero_findings(self):
        for database in (None, [], {}, {**self.database,"Version":True}, {**self.database,"Version":1}):
            with self.subTest(database=database), self.assertRaises(ValueError):
                review(self.data,self.tag,database,now=self.now)

    def test_metadata_and_scan_timestamps_must_be_valid_and_timezone_aware(self):
        for value in (None, 1, True, "2026-10-25", "2026-10-25T01:00:00", "2026-02-30T01:00:00Z", "x"*65):
            for field in ("UpdatedAt","DownloadedAt","NextUpdate"):
                with self.subTest(value=value,field=field), self.assertRaises(ValueError):
                    self.check(database={**self.database,field:value})
            with self.subTest(scan=value), self.assertRaises(ValueError):
                self.check({**self.data,"CreatedAt":value})
        with self.assertRaises(ValueError):self.check(now=self.now.replace(tzinfo=None))

    def test_database_expiry_is_exact_and_old_publication_cannot_extend_it(self):
        self.assertTrue(self.check(now=datetime(2026,10,26,0,59,59,999999,tzinfo=timezone.utc))["image_gate_passed"])
        for now in (datetime(2026,10,26,1,tzinfo=timezone.utc),self.now+timedelta(days=2)):
            with self.assertRaisesRegex(ValueError,"IMAGE_DATABASE_STALE"):self.check(now=now)
        with self.assertRaisesRegex(ValueError,"IMAGE_DATABASE_STALE"):
            self.check(database={**self.database,"UpdatedAt":"2026-10-23T01:00:00Z","NextUpdate":"2099-01-01T00:00:00Z"})

    def test_future_or_reordered_metadata_and_old_scan_with_new_metadata_are_rejected(self):
        for change in ({"UpdatedAt":"2026-10-25T04:00:00Z"},{"DownloadedAt":"2026-10-25T04:00:00Z"},
                       {"NextUpdate":"2026-10-25T01:00:00Z"},{"NextUpdate":"2026-10-24T01:00:00Z"}):
            with self.subTest(change=change), self.assertRaises(ValueError):self.check(database={**self.database,**change})
        for created in ("2026-10-25T13:00:00Z","2026-10-24T03:00:00Z"):
            with self.subTest(created=created), self.assertRaises(ValueError):self.check({**self.data,"CreatedAt":created})

    def test_rfc3339_offsets_and_real_scanner_nanoseconds_are_supported(self):
        self.database.update(UpdatedAt="2026-10-25T09:00:00.123456789+08:00",
                             DownloadedAt="2026-10-25T10:00:00.234567891+08:00")
        self.data["CreatedAt"]="2026-10-25T11:00:00.345678912+08:00"
        result=self.check()
        self.assertEqual(self.data["CreatedAt"],result["database"]["report_created_at"])
        self.assertEqual(24,result["database"]["max_age_hours"])

    def test_cli_fresh_metadata_writes_evidence_and_does_not_grant_release_approval(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);report=root/"scan.json";database=root/"metadata.json";output=root/"review.json"
            report.write_text(json.dumps(self.data),encoding="utf-8")
            database.write_text(json.dumps(self.database),encoding="utf-8")
            self.assertEqual(0,self.run_cli(report,database,output))
            result=json.loads(output.read_text())
            self.assertTrue(result["image_gate_passed"])
            self.assertFalse(result["release_approved"])
            self.assertEqual(self.database["UpdatedAt"],result["database"]["updated_at"])

    def run_cli(self,report,database,output,now=None):
        current=now or self.now
        class FixedDatetime(datetime):
            @classmethod
            def now(cls,tz=None):
                return cls.fromtimestamp(current.timestamp(),tz=tz)
        with patch("scripts.review_image_scan.datetime",FixedDatetime):
            return main(["--report",str(report),"--expected-tag",self.tag,
                         "--database-metadata",str(database),"--output",str(output)])

    def test_cli_expired_database_is_a_failure_not_a_zero_finding_success(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);report=root/"scan.json";database=root/"metadata.json";output=root/"review.json"
            report.write_text(json.dumps(self.data),encoding="utf-8")
            database.write_text(json.dumps(self.database),encoding="utf-8")
            self.assertEqual(2,self.run_cli(report,database,output,now=self.now+timedelta(days=2)))
            result=json.loads(output.read_text())
            self.assertEqual("IMAGE_DATABASE_STALE",result["code"])
            self.assertFalse(result["image_gate_passed"])

    def test_cli_missing_malformed_and_oversized_database_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);report=root/"scan.json";database=root/"metadata.json"
            report.write_text(json.dumps(self.data),encoding="utf-8")
            for index,raw in enumerate((None,b"not JSON",b"{}",b" "*8193)):
                if raw is not None:database.write_bytes(raw)
                output=root/f"review-{index}.json"
                self.assertEqual(2,self.run_cli(report,database,output))
                self.assertFalse(json.loads(output.read_text())["image_gate_passed"])

    def test_cli_metadata_argument_is_mandatory_and_existing_evidence_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);report=root/"scan.json";database=root/"metadata.json";output=root/"review.json"
            with self.assertRaises(SystemExit) as caught:
                main(["--report",str(report),"--expected-tag",self.tag,"--output",str(output)])
            self.assertEqual(2,caught.exception.code)
            self.assertFalse(output.exists())
            output.write_text("preserve existing",encoding="utf-8")
            with self.assertRaises(SystemExit):self.run_cli(report,database,output)
            self.assertEqual("preserve existing",output.read_text())

    def test_naive_report_time_and_json_invalid_objects_never_grant_a_gate(self):
        for report in (None,[],True,{**self.data,"CreatedAt":"2026-10-25 03:00:00Z"}):
            with self.subTest(report=report),self.assertRaises(ValueError):
                review(report,self.tag,self.database,now=self.now)

    def test_metadata_and_exact_tag_list_cannot_be_replaced_by_substring_or_wrong_types(self):
        for metadata in (None,[],{"OS":[]},{**self.data["Metadata"],"RepoTags":self.tag},
                         {**self.data["Metadata"],"RepoTags":[self.tag,1]},
                         {**self.data["Metadata"],"ImageID":None},
                         {**self.data["Metadata"],"OS":{"Family":[],"Name":"13.2"}}):
            with self.subTest(metadata=metadata),self.assertRaises(ValueError):
                self.check({**self.data,"Metadata":metadata})

    def test_inventory_requires_named_packages_in_object_results(self):
        for entry in (None,[],{"Type":[],"Packages":[{"Name":"libc6"}]},
                      {"Type":"debian","Packages":[None]},
                      {"Type":"debian","Packages":[{}]},
                      {"Type":"debian","Packages":[{"Name":" "}]},
                      {"Type":"debian","Packages":[{"Name":True}]}):
            data=copy.deepcopy(self.data);data["Results"][0]=entry
            with self.subTest(entry=entry),self.assertRaises(ValueError):self.check(data)

    def test_falsey_malformed_findings_and_invalid_records_are_not_zero_findings(self):
        for findings in ({},False,0,"",[None],[{}],[{"Severity":[],"VulnerabilityID":"id"}],
                         [{"Severity":"HIGH","VulnerabilityID":True}],
                         [{"Severity":"HIGH","VulnerabilityID":" "}]):
            data=copy.deepcopy(self.data);data["Results"][0]["Vulnerabilities"]=findings
            with self.subTest(findings=findings),self.assertRaises(ValueError):self.check(data)

    def test_schema_version_must_be_an_integer_not_a_numeric_lookalike(self):
        for version in (2.0,True,"2",None):
            with self.subTest(version=version),self.assertRaises(ValueError):
                self.check({**self.data,"SchemaVersion":version})

    def test_omitted_or_null_optional_empty_findings_remain_compatible(self):
        for entry in self.data["Results"]:entry.pop("Vulnerabilities")
        self.assertTrue(self.check()["image_gate_passed"])
        for entry in self.data["Results"]:entry["Vulnerabilities"]=None
        self.assertTrue(self.check()["image_gate_passed"])



if __name__=="__main__":unittest.main()
