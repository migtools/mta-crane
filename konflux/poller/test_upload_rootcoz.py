import io
import json
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import Mock

from upload_rootcoz import (
    build_payload,
    extract_mta_ops_version,
    snapshot_for_pipeline_run,
    upload_report,
)


PIPELINE_RUN = {
    "metadata": {"labels": {"appstudio.openshift.io/snapshot": "mta-8-3-snapshot-123"}}
}
SNAPSHOT = {
    "metadata": {"name": "mta-8-3-snapshot-123"},
    "spec": {
        "components": [
            {
                "name": "mta-8-3-mta-ops",
                "containerImage": "quay.io/example/mta-ops@sha256:mtaops",
            },
            {
                "name": "mta-8-3-mta-rsync-transfer",
                "containerImage": "quay.io/example/rsync@sha256:rsync",
            },
        ]
    },
}


class RootCozPayloadTests(unittest.TestCase):
    def test_extracts_primary_version_from_mta_ops_binary_output(self):
        output = """crane:
  Version: 8.3.5
  SHA: e73a50eaec68af0b9f082142de7ecc1a9f8e5710
crane-lib:
  Version: v0.0.10
"""

        self.assertEqual(extract_mta_ops_version(output), "8.3.5")
        self.assertEqual(extract_mta_ops_version("Version: v8.3.5\n"), "8.3.5")
        self.assertEqual(extract_mta_ops_version("no version here"), "")

    def test_builds_expected_name_labels_and_tags(self):
        payload = build_payload(
            "<testsuite/>", SNAPSHOT, "mta-ops-konflux-tier0-abc", "8.3.5"
        )

        self.assertEqual(payload["type"], "file")
        self.assertEqual(payload["name"], "mta-ops-cli-tests-kflx-8.3.5-tier0")
        self.assertEqual(payload["raw_xml"], "<testsuite/>")
        self.assertEqual(
            payload["labels"], ["mta-ops", "mta-8.3.5", "mta-ops-konflux-its"]
        )
        self.assertIn("VERSION=8.3.5", payload["tags"])
        self.assertIn("SNAPSHOT=mta-8-3-snapshot-123", payload["tags"])
        self.assertIn("PIPELINE_RUN=mta-ops-konflux-tier0-abc", payload["tags"])
        self.assertIn("MTA_OPS_DIGEST=sha256:mtaops", payload["tags"])
        self.assertIn("RSYNC_DIGEST=sha256:rsync", payload["tags"])
        self.assertFalse(any(tag.startswith("RESULT=") for tag in payload["tags"]))
        self.assertFalse(
            any(tag.startswith("TIER0_STATUS=") for tag in payload["tags"])
        )
        self.assertEqual(
            payload["tests_repo_url"], "https://github.com/migtools/mta-crane"
        )

    def test_missing_component_digest_fails_closed(self):
        snapshot = {
            "metadata": {"name": "mta-8-3-snapshot-123"},
            "spec": {
                "components": [
                    {
                        "name": "mta-8-3-mta-ops",
                        "containerImage": "quay.io/example/mta-ops:8.3.5",
                    }
                ]
            },
        }

        with self.assertRaisesRegex(ValueError, "missing a digest-pinned"):
            build_payload("<testsuite/>", snapshot, "run-123", "8.3.5")

    def test_snapshot_lookup_uses_pipeline_run_snapshot_label(self):
        resource_get = Mock(side_effect=[PIPELINE_RUN, SNAPSHOT])

        result = snapshot_for_pipeline_run(
            "mta-ops-konflux-tier0-abc",
            "art-mta-tenant",
            resource_get=resource_get,
        )

        self.assertEqual(result["metadata"]["name"], "mta-8-3-snapshot-123")
        self.assertEqual(resource_get.call_count, 2)
        self.assertIn(
            "/pipelineruns/mta-ops-konflux-tier0-abc",
            resource_get.call_args_list[0].args[0],
        )
        self.assertIn(
            "/snapshots/mta-8-3-snapshot-123",
            resource_get.call_args_list[1].args[0],
        )

    def test_missing_credentials_or_report_skips_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "junit.xml"
            report.write_text("<testsuite/>", encoding="utf-8")
            opener = Mock()
            resource_get = Mock()

            self.assertFalse(
                upload_report(
                    str(report),
                    {},
                    opener=opener,
                    resource_get=resource_get,
                    output=io.StringIO(),
                )
            )
            self.assertFalse(
                upload_report(
                    str(Path(directory) / "missing.xml"),
                    {
                        "ROOTCOZ_SERVER": "https://rootcoz.example",
                        "ROOTCOZ_API_KEY": "x",
                        "MTA_OPS_VERSION": "8.3.5",
                    },
                    opener=opener,
                    resource_get=resource_get,
                    output=io.StringIO(),
                )
            )
            opener.assert_not_called()
            resource_get.assert_not_called()

    def test_missing_binary_version_skips_upload_without_guessing(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "junit.xml"
            report.write_text("<testsuite/>", encoding="utf-8")
            output = io.StringIO()
            opener = Mock()
            resource_get = Mock()

            uploaded = upload_report(
                str(report),
                {
                    "ROOTCOZ_SERVER": "https://rootcoz.example",
                    "ROOTCOZ_API_KEY": "test-key",
                    "MTA_OPS_VERSION": "unknown",
                    "PIPELINE_RUN_NAME": "mta-ops-konflux-tier0-abc",
                },
                opener=opener,
                resource_get=resource_get,
                output=output,
            )

        self.assertFalse(uploaded)
        self.assertIn(
            "did not report a full major.minor.patch version", output.getvalue()
        )
        opener.assert_not_called()
        resource_get.assert_not_called()

    def test_posts_file_submission_with_mta_bot_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "junit.xml"
            report.write_text("<testsuite/>", encoding="utf-8")
            response = Mock()
            response.status = 202
            response.read.return_value = b'{"job_id":"rootcoz-job-1"}'
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            opener = Mock(return_value=response)
            resource_get = Mock(side_effect=[PIPELINE_RUN, SNAPSHOT])
            output = io.StringIO()

            uploaded = upload_report(
                str(report),
                {
                    "ROOTCOZ_SERVER": "https://rootcoz.example/",
                    "ROOTCOZ_API_KEY": "test-key",
                    "ROOTCOZ_USERNAME": "mta-bot",
                    "MTA_OPS_VERSION": "8.3.5",
                    "POLL_NAMESPACE": "art-mta-tenant",
                    "PIPELINE_RUN_NAME": "mta-ops-konflux-tier0-abc",
                },
                opener=opener,
                resource_get=resource_get,
                output=output,
            )

        self.assertTrue(uploaded)
        request = opener.call_args.args[0]
        self.assertEqual(request.full_url, "https://rootcoz.example/submit")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(request.get_header("Cookie"), "rootcoz_username=mta-bot")
        body = json.loads(request.data)
        self.assertEqual(body["type"], "file")
        self.assertEqual(body["raw_xml"], "<testsuite/>")
        self.assertIn("uploaded", output.getvalue())

    def test_http_failure_is_best_effort(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "junit.xml"
            report.write_text("<testsuite/>", encoding="utf-8")
            error = HTTPError(
                "https://rootcoz.example/submit",
                500,
                "server error",
                {},
                io.BytesIO(b"temporary outage"),
            )
            opener = Mock(side_effect=error)
            resource_get = Mock(side_effect=[PIPELINE_RUN, SNAPSHOT])
            output = io.StringIO()

            uploaded = upload_report(
                str(report),
                {
                    "ROOTCOZ_SERVER": "https://rootcoz.example",
                    "ROOTCOZ_API_KEY": "test-key",
                    "MTA_OPS_VERSION": "8.3.5",
                    "POLL_NAMESPACE": "art-mta-tenant",
                    "PIPELINE_RUN_NAME": "mta-ops-konflux-tier0-abc",
                },
                opener=opener,
                resource_get=resource_get,
                output=output,
            )

        self.assertFalse(uploaded)
        self.assertIn("RootCoz returned HTTP 500", output.getvalue())


if __name__ == "__main__":
    unittest.main()
