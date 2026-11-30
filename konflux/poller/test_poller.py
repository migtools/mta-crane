import json
import unittest
from unittest.mock import patch

from poller import (
    APPLICATION_LABEL,
    STATUS_ANNOTATION,
    TRIGGERED_ANNOTATION,
    choose_unprocessed_snapshot,
    matching_snapshots,
    release_digests,
    scenario_status,
    skip_reason,
    trigger_snapshot,
)


def release(name, created, image_name, digest, released=True):
    return {
        "metadata": {
            "name": name,
            "creationTimestamp": created,
            "labels": {APPLICATION_LABEL: "mta-8-3"},
        },
        "status": {
            "conditions": [
                {
                    "type": "Released",
                    "status": "True" if released else "False",
                    "reason": "Succeeded" if released else "Failed",
                }
            ],
            "artifacts": {"images": [{"name": image_name, "shasum": digest}]},
        },
    }


def snapshot(name, created, images, annotations=None, labels=None):
    return {
        "metadata": {
            "name": name,
            "namespace": "art-mta-tenant",
            "creationTimestamp": created,
            "resourceVersion": "10",
            "labels": {APPLICATION_LABEL: "mta-8-3", **(labels or {})},
            "annotations": annotations or {},
        },
        "spec": {
            "components": [
                {"name": f"component-{index}", "containerImage": image}
                for index, image in enumerate(images)
            ]
        },
    }


class PollerSelectionTests(unittest.TestCase):
    def test_uses_latest_successful_release_per_required_component(self):
        releases = [
            release("old-mta", "2026-11-01T00:00:00Z", "mta-8-3-mta-ops", "sha256:old"),
            release("new-mta", "2026-11-02T00:00:00Z", "mta-8-3-mta-ops", "sha256:new"),
            release(
                "failed-rsync",
                "2026-11-03T00:00:00Z",
                "mta-8-3-mta-rsync-transfer",
                "sha256:bad",
                released=False,
            ),
            release(
                "good-rsync",
                "2026-11-01T00:00:00Z",
                "mta-8-3-mta-rsync-transfer",
                "sha256:rsync",
            ),
        ]

        selected = release_digests(releases, "mta-8-3")

        self.assertEqual(selected["mtaOps"]["digest"], "sha256:new")
        self.assertEqual(selected["mtaOps"]["release"], "new-mta")
        self.assertEqual(selected["rsync"]["digest"], "sha256:rsync")

    def test_requires_both_exact_digests_in_same_snapshot(self):
        snapshots = [
            snapshot(
                "only-mta",
                "2026-11-02T00:00:00Z",
                ["registry/image@sha256:mta"],
            ),
            snapshot(
                "matching-old",
                "2026-11-01T00:00:00Z",
                ["registry/image@sha256:mta", "registry/image@sha256:rsync"],
            ),
            snapshot(
                "matching-new",
                "2026-11-03T00:00:00Z",
                ["registry/image@sha256:mta", "registry/image@sha256:rsync"],
            ),
        ]

        matches = matching_snapshots(snapshots, "mta-8-3", "sha256:mta", "sha256:rsync")

        self.assertEqual(
            [item["metadata"]["name"] for item in matches],
            ["matching-new", "matching-old"],
        )


class PollerIdempotencyTests(unittest.TestCase):
    def test_does_not_retrigger_pair_on_a_newer_snapshot(self):
        newer = snapshot(
            "newer-snapshot",
            "2026-11-03T00:00:00Z",
            ["registry/image@sha256:mta", "registry/image@sha256:rsync"],
        )
        already_tested = snapshot(
            "older-snapshot",
            "2026-11-02T00:00:00Z",
            ["registry/image@sha256:mta", "registry/image@sha256:rsync"],
            annotations={
                STATUS_ANNOTATION: json.dumps(
                    [
                        {
                            "scenario": "mta-ops-test-its",
                            "status": "TestFail",
                            "testPipelineRunName": "mta-ops-konflux-tier0-abcde",
                        }
                    ]
                )
            },
        )

        selected, reason, status = choose_unprocessed_snapshot(
            [newer, already_tested], "mta-ops-test-its"
        )

        self.assertIsNone(selected)
        self.assertEqual(status["status"], "TestFail")
        self.assertIn("already processed via Snapshot older-snapshot", reason)

    def test_other_scenario_result_does_not_block_our_its(self):
        candidate = snapshot(
            "available",
            "2026-11-03T00:00:00Z",
            ["registry/image@sha256:mta", "registry/image@sha256:rsync"],
            annotations={
                STATUS_ANNOTATION: json.dumps(
                    [{"scenario": "different-its", "status": "TestPassed"}]
                )
            },
        )

        selected, reason, status = choose_unprocessed_snapshot(
            [candidate], "mta-ops-test-its"
        )

        self.assertEqual(selected["metadata"]["name"], "available")
        self.assertIsNone(reason)
        self.assertIsNone(status)

    def test_passed_result_also_prevents_automatic_retrigger(self):
        already_passed = snapshot(
            "passed-snapshot",
            "2026-11-02T00:00:00Z",
            ["registry/image@sha256:mta", "registry/image@sha256:rsync"],
            annotations={
                STATUS_ANNOTATION: json.dumps(
                    [
                        {
                            "scenario": "mta-ops-test-its",
                            "status": "TestPassed",
                            "testPipelineRunName": "mta-ops-konflux-tier0-passed",
                        }
                    ]
                )
            },
        )

        selected, reason, status = choose_unprocessed_snapshot(
            [already_passed], "mta-ops-test-its"
        )

        self.assertIsNone(selected)
        self.assertEqual(status["status"], "TestPassed")
        self.assertIn("already processed via Snapshot passed-snapshot", reason)

    def test_reads_konflux_status_annotation_for_scenario(self):
        item = snapshot(
            "already-ran",
            "2026-11-01T00:00:00Z",
            [],
            annotations={
                STATUS_ANNOTATION: json.dumps(
                    [
                        {
                            "scenario": "mta-ops-test-its",
                            "status": "TestFail",
                            "testPipelineRunName": "mta-ops-konflux-tier0-abcde",
                        }
                    ]
                )
            },
        )

        status = scenario_status(item, "mta-ops-test-its")

        self.assertEqual(status["status"], "TestFail")
        self.assertEqual(
            skip_reason(item, "mta-ops-test-its"),
            "ITS status already records TestFail with PipelineRun mta-ops-konflux-tier0-abcde",
        )

    def test_skips_snapshot_while_trigger_label_is_pending(self):
        item = snapshot(
            "pending",
            "2026-11-01T00:00:00Z",
            [],
            labels={"test.appstudio.openshift.io/run": "mta-ops-test-its"},
        )

        self.assertIn("pending run label", skip_reason(item, "mta-ops-test-its"))

    def test_skips_snapshot_after_konflux_consumes_trigger_label(self):
        item = snapshot(
            "triggered",
            "2026-11-01T00:00:00Z",
            [],
            annotations={TRIGGERED_ANNOTATION: '{"scenario":"mta-ops-test-its"}'},
        )

        self.assertEqual(
            skip_reason(item, "mta-ops-test-its"),
            "poller trigger marker already exists",
        )

    def test_dry_run_never_patches_snapshot(self):
        item = snapshot(
            "dry-run",
            "2026-11-01T00:00:00Z",
            ["registry/image@sha256:mta", "registry/image@sha256:rsync"],
        )
        digest_info = {
            "mtaOps": {"digest": "sha256:mta", "release": "release-mta"},
            "rsync": {"digest": "sha256:rsync", "release": "release-rsync"},
        }

        with patch("poller.api_request") as api_request:
            trigger_snapshot(item, "mta-ops-test-its", digest_info, dry_run=True)

        api_request.assert_not_called()

    def test_trigger_patch_sets_label_and_durable_marker_atomically(self):
        item = snapshot(
            "trigger-me",
            "2026-11-01T00:00:00Z",
            ["registry/image@sha256:mta", "registry/image@sha256:rsync"],
        )
        digest_info = {
            "mtaOps": {"digest": "sha256:mta", "release": "release-mta"},
            "rsync": {"digest": "sha256:rsync", "release": "release-rsync"},
        }

        with patch("poller.api_request") as api_request:
            trigger_snapshot(item, "mta-ops-test-its", digest_info, dry_run=False)

        api_request.assert_called_once()
        args, kwargs = api_request.call_args
        self.assertIn("/namespaces/art-mta-tenant/snapshots/trigger-me", args[0])
        self.assertEqual(kwargs["method"], "PATCH")
        metadata = kwargs["body"]["metadata"]
        self.assertEqual(metadata["resourceVersion"], "10")
        self.assertEqual(
            metadata["labels"]["test.appstudio.openshift.io/run"],
            "mta-ops-test-its",
        )
        marker = json.loads(metadata["annotations"][TRIGGERED_ANNOTATION])
        self.assertEqual(marker["mtaOpsDigest"], "sha256:mta")
        self.assertEqual(marker["rsyncDigest"], "sha256:rsync")

    def test_invalid_status_annotation_fails_closed(self):
        item = snapshot(
            "bad-status",
            "2026-11-01T00:00:00Z",
            [],
            annotations={STATUS_ANNOTATION: "not-json"},
        )

        self.assertIn(
            "invalid test.appstudio.openshift.io/status JSON",
            skip_reason(item, "mta-ops-test-its"),
        )


if __name__ == "__main__":
    unittest.main()
