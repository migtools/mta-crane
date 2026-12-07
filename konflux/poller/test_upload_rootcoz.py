import io
import json
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import Mock

from upload_rootcoz import build_payload, upload_report


SNAPSHOT = json.dumps(
    {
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
)


class RootCozPayloadTests(unittest.TestCase):
    def test_builds_junit_file_submission_with_snapshot_metadata(self):
        payload = build_payload(
            "<testsuite/>", SNAPSHOT, "mta-ops-konflux-tier0-abc", "Failed"
        )

        self.assertEqual(payload["type"], "file")
        self.assertEqual(payload["name"], "mta-ops-tier0-mta-ops-konflux-tier0-abc")
        self.assertEqual(payload["raw_xml"], "<testsuite/>")
        self.assertIn("SNAPSHOT=mta-8-3-snapshot-123", payload["tags"])
        self.assertIn("TIER0_STATUS=Failed", payload["tags"])
        self.assertIn("RESULT=FAILED", payload["tags"])
        self.assertIn("MTA_OPS_DIGEST=sha256:mtaops", payload["tags"])
        self.assertIn("RSYNC_DIGEST=sha256:rsync", payload["tags"])
        self.assertEqual(payload["labels"], ["mta-ops", "tier0", "mta-8.3"])
        self.assertEqual(
            payload["tests_repo_url"], "https://github.com/migtools/mta-crane"
        )

    def test_missing_credentials_or_report_skips_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "junit.xml"
            report.write_text("<testsuite/>", encoding="utf-8")
            opener = Mock()

            self.assertFalse(
                upload_report(str(report), {}, opener=opener, output=io.StringIO())
            )
            self.assertFalse(
                upload_report(
                    str(Path(directory) / "missing.xml"),
                    {
                        "ROOTCOZ_SERVER": "https://rootcoz.example",
                        "ROOTCOZ_API_KEY": "x",
                    },
                    opener=opener,
                    output=io.StringIO(),
                )
            )
            opener.assert_not_called()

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
            output = io.StringIO()

            uploaded = upload_report(
                str(report),
                {
                    "ROOTCOZ_SERVER": "https://rootcoz.example/",
                    "ROOTCOZ_API_KEY": "test-key",
                    "ROOTCOZ_USERNAME": "mta-bot",
                    "SNAPSHOT_JSON": SNAPSHOT,
                    "PIPELINE_RUN_NAME": "mta-ops-konflux-tier0-abc",
                    "TIER0_TASK_STATUS": "Succeeded",
                },
                opener=opener,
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
            output = io.StringIO()

            uploaded = upload_report(
                str(report),
                {
                    "ROOTCOZ_SERVER": "https://rootcoz.example",
                    "ROOTCOZ_API_KEY": "test-key",
                },
                opener=opener,
                output=output,
            )

        self.assertFalse(uploaded)
        self.assertIn("RootCoz returned HTTP 500", output.getvalue())


if __name__ == "__main__":
    unittest.main()
