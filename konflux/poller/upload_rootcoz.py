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


def slug(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip())
    value = re.sub(r"-+", "-", value).strip("-.")
    return value.lower() or "unknown"


def digest_from_pullspec(pullspec: str) -> str:
    if "@sha256:" not in pullspec:
        return "unknown"
    return pullspec.rsplit("@", 1)[1]


def snapshot_metadata(snapshot_json: str) -> tuple[str, str, str]:
    """Return Snapshot name and MTA-Ops/rsync digests from the Snapshot JSON."""
    snapshot = json.loads(snapshot_json)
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
    return (
        metadata.get("name", "unknown"),
        digests.get("mtaOps", "unknown"),
        digests.get("rsync", "unknown"),
    )


def result_status(task_status: str) -> str:
    return "PASSED" if task_status == "Succeeded" else "FAILED"


def build_payload(
    junit_xml: str,
    snapshot_json: str,
    pipeline_run_name: str,
    tier0_task_status: str,
) -> dict:
    snapshot_name, mta_ops_digest, rsync_digest = snapshot_metadata(snapshot_json)
    run_name = pipeline_run_name or "unknown"
    status = result_status(tier0_task_status)
    tags = [
        f"SNAPSHOT={snapshot_name}",
        f"PIPELINE_RUN={run_name}",
        f"TIER0_STATUS={tier0_task_status or 'unknown'}",
        f"RESULT={status}",
        f"MTA_OPS_DIGEST={mta_ops_digest}",
        f"RSYNC_DIGEST={rsync_digest}",
    ]
    return {
        "type": "file",
        "name": f"mta-ops-tier0-{slug(run_name)}",
        "raw_xml": junit_xml,
        "tags": tags,
        "labels": ["mta-ops", "tier0", "mta-8.3"],
        "tests_repo_url": "https://github.com/migtools/mta-crane",
    }


def upload_report(
    report_path: str,
    environ: Mapping[str, str] | None = None,
    opener: Callable = urlopen,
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
        payload = build_payload(
            junit_xml,
            environ.get("SNAPSHOT_JSON", "{}"),
            environ.get("PIPELINE_RUN_NAME", "unknown"),
            environ.get("TIER0_TASK_STATUS", "unknown"),
        )
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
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
