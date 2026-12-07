#!/usr/bin/env python3
"""Best-effort upload of an MTA-Ops Tier 0 JUnit report to RootCoz."""

from __future__ import annotations

import json
import os
import re
import ssl
import sys
from pathlib import Path
from typing import Callable, Mapping, TextIO
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from poller import KubernetesAPIError, api_request, load_namespace

MTA_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
MTA_VERSION_OUTPUT_RE = re.compile(r"(?m)^\s*Version:\s*v?([0-9]+\.[0-9]+\.[0-9]+)\s*$")


def extract_mta_ops_version(version_output: str) -> str:
    """Extract the primary crane Version line, ignoring crane-lib's version."""
    match = MTA_VERSION_OUTPUT_RE.search(version_output)
    return match.group(1) if match else ""


def digest_from_pullspec(pullspec: str) -> str:
    if "@sha256:" not in pullspec:
        return "unknown"
    return pullspec.rsplit("@", 1)[1]


def snapshot_metadata(snapshot: dict) -> tuple[str, str, str]:
    """Return Snapshot name and MTA-Ops/rsync digests."""
    metadata = snapshot.get("metadata", {})
    components = snapshot.get("spec", {}).get("components", [])
    digests: dict[str, str] = {}
    for component in components:
        name = component.get("name", "")
        pullspec = component.get("containerImage", "")
        if name.endswith("-mta-ops"):
            digests["mtaOps"] = digest_from_pullspec(pullspec)
        elif name.endswith("-mta-rsync-transfer"):
            digests["rsync"] = digest_from_pullspec(pullspec)
    if (
        digests.get("mtaOps", "unknown") == "unknown"
        or digests.get("rsync", "unknown") == "unknown"
    ):
        raise ValueError(
            "Snapshot is missing a digest-pinned MTA-Ops or rsync component"
        )
    return (
        metadata.get("name", "unknown"),
        digests.get("mtaOps", "unknown"),
        digests.get("rsync", "unknown"),
    )


def build_payload(
    junit_xml: str,
    snapshot: dict,
    pipeline_run_name: str,
    mta_version: str,
) -> dict:
    if not MTA_VERSION_RE.fullmatch(mta_version):
        raise ValueError(
            f"invalid full MTA version from extracted binary: {mta_version!r}"
        )
    version = mta_version
    snapshot_name, mta_ops_digest, rsync_digest = snapshot_metadata(snapshot)
    run_name = pipeline_run_name or "unknown"
    tags = [
        f"VERSION={version}",
        f"SNAPSHOT={snapshot_name}",
        f"PIPELINE_RUN={run_name}",
        f"MTA_OPS_DIGEST={mta_ops_digest}",
        f"RSYNC_DIGEST={rsync_digest}",
    ]
    return {
        "type": "file",
        "name": f"mta-ops-cli-tests-kflx-{version}-tier0",
        "raw_xml": junit_xml,
        "tags": tags,
        "labels": ["mta-ops", f"mta-{version}", "mta-ops-konflux-its"],
        "tests_repo_url": "https://github.com/migtools/mta-crane",
    }


def snapshot_for_pipeline_run(
    pipeline_run_name: str,
    namespace: str,
    resource_get: Callable = api_request,
) -> dict:
    """Resolve the PipelineRun's associated Snapshot using its Konflux label."""
    pipeline_path = (
        f"/apis/tekton.dev/v1/namespaces/{namespace}/pipelineruns/{pipeline_run_name}"
    )
    pipeline_run = resource_get(pipeline_path)
    snapshot_name = (
        pipeline_run.get("metadata", {})
        .get("labels", {})
        .get("appstudio.openshift.io/snapshot")
    )
    if not snapshot_name:
        raise ValueError(
            f"PipelineRun {pipeline_run_name} has no appstudio.openshift.io/snapshot label"
        )

    snapshot_path = f"/apis/appstudio.redhat.com/v1alpha1/namespaces/{namespace}/snapshots/{snapshot_name}"
    return resource_get(snapshot_path)


def upload_report(
    report_path: str,
    environ: Mapping[str, str] | None = None,
    opener: Callable = urlopen,
    resource_get: Callable = api_request,
    output: TextIO | None = None,
) -> bool:
    """Upload JUnit XML; return success, but never raise on RootCoz failures."""
    environ = os.environ if environ is None else environ
    output = output or sys.stdout

    def log(message: str) -> None:
        print(f"rootcoz-upload: {message}", file=output, flush=True)

    server = environ.get("ROOTCOZ_SERVER", "").strip().rstrip("/")
    api_key = environ.get("ROOTCOZ_API_KEY", "").strip()
    if not server or not api_key:
        log("skipped: rootcoz-credentials Secret is missing url or api_key")
        return False
    mta_version = environ.get("MTA_OPS_VERSION", "").strip()
    if not MTA_VERSION_RE.fullmatch(mta_version):
        log(
            "skipped: extracted mta-ops binary did not report a full major.minor.patch version"
        )
        return False

    report = Path(report_path)
    try:
        if not report.is_file() or report.stat().st_size == 0:
            log(f"skipped: JUnit report not found or empty at {report_path}")
            return False
    except OSError as error:
        log(f"skipped: could not access JUnit report: {error}")
        return False

    try:
        junit_xml = report.read_text(encoding="utf-8")
        pipeline_run_name = environ.get("PIPELINE_RUN_NAME", "").strip()
        if not pipeline_run_name:
            log("skipped: PIPELINE_RUN_NAME is empty")
            return False
        namespace = environ.get("POLL_NAMESPACE") or load_namespace()
        snapshot = snapshot_for_pipeline_run(
            pipeline_run_name, namespace, resource_get=resource_get
        )
        payload = build_payload(
            junit_xml,
            snapshot,
            pipeline_run_name,
            mta_version,
        )
    except (
        OSError,
        UnicodeError,
        KubernetesAPIError,
        ValueError,
        AttributeError,
        TypeError,
    ) as error:
        log(f"skipped: could not prepare JUnit upload: {error}")
        return False

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    username = environ.get("ROOTCOZ_USERNAME", "mta-bot").strip()
    if username:
        headers["Cookie"] = f"rootcoz_username={username}"

    try:
        request = Request(
            f"{server}/submit",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        no_verify = environ.get("ROOTCOZ_NO_VERIFY_SSL", "true").strip().lower()
        context = (
            ssl._create_unverified_context()
            if no_verify in {"1", "true", "yes"}
            else None
        )
        with opener(request, timeout=120, context=context) as response:
            response_body = response.read().decode("utf-8", errors="replace")
            status_code = response.status
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:500]
        log(f"failed: RootCoz returned HTTP {error.code}: {detail}")
        return False
    except (URLError, TimeoutError, OSError) as error:
        log(f"failed: RootCoz request error: {error}")
        return False

    if status_code < 200 or status_code >= 300:
        log(f"failed: RootCoz returned HTTP {status_code}: {response_body[:500]}")
        return False
    try:
        response_data = json.loads(response_body)
    except json.JSONDecodeError:
        log(f"failed: RootCoz returned non-JSON response: {response_body[:500]}")
        return False

    job_id = str(response_data.get("job_id") or "").strip()
    if not job_id:
        log("failed: RootCoz response did not contain job_id")
        return False

    log(f"uploaded {report_path}: {server}/results/{job_id}")
    return True


if __name__ == "__main__":
    report = sys.argv[1] if len(sys.argv) > 1 else ""
    upload_report(report)
