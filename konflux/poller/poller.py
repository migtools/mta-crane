#!/usr/bin/env python3
"""Poll Konflux Releases and trigger the MTA-Ops ITS for a matching Snapshot."""

from __future__ import annotations

import base64
import json
import os
import ssl
import sys
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


API_ROOT = os.environ.get("KUBERNETES_API_ROOT", "https://kubernetes.default.svc")
API_GROUP_VERSION = "/apis/appstudio.redhat.com/v1alpha1"
TEKTON_API_VERSION = "/apis/tekton.dev/v1"
TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
CA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
NAMESPACE_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
PAGE_SIZE = 200
REQUEST_TIMEOUT_SECONDS = 20
APPLICATION_LABEL = "appstudio.openshift.io/application"
TRIGGERED_ANNOTATION = "mta-ops.konflux.io/triggered-mta-ops-test-its"
STATUS_ANNOTATION = "test.appstudio.openshift.io/status"


class KubernetesAPIError(RuntimeError):
    """An HTTP or transport error returned by the Kubernetes API."""


def log(message: str) -> None:
    print(f"mta-ops-its-poller: {message}", flush=True)


def load_namespace() -> str:
    namespace = os.environ.get("POLL_NAMESPACE")
    if namespace:
        return namespace
    with open(NAMESPACE_PATH, encoding="utf-8") as namespace_file:
        return namespace_file.read().strip()


def api_request(path: str, method: str = "GET", body: dict | None = None) -> dict:
    token = os.environ.get("KUBERNETES_TOKEN", "")
    if not token:
        with open(TOKEN_PATH, encoding="utf-8") as token_file:
            token = token_file.read().strip()

    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
    }
    if data is not None:
        headers["Content-Type"] = "application/merge-patch+json"

    request = Request(f"{API_ROOT}{path}", data=data, headers=headers, method=method)
    ca_data = os.environ.get("KUBERNETES_CA_DATA", "")
    if ca_data:
        ca_certificate = base64.b64decode(ca_data).decode("utf-8")
        context = ssl.create_default_context(cadata=ca_certificate)
    elif os.path.exists(CA_PATH):
        context = ssl.create_default_context(cafile=CA_PATH)
    else:
        context = ssl.create_default_context()
    try:
        with urlopen(
            request, context=context, timeout=REQUEST_TIMEOUT_SECONDS
        ) as response:
            payload = response.read()
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise KubernetesAPIError(
            f"{method} {path} returned HTTP {error.code}: {detail}"
        ) from error
    except URLError as error:
        raise KubernetesAPIError(f"{method} {path} failed: {error.reason}") from error

    if not payload:
        return {}
    try:
        return json.loads(payload)
    except json.JSONDecodeError as error:
        raise KubernetesAPIError(f"{method} {path} returned invalid JSON") from error


def list_all(resource: str, namespace: str, label_selector: str) -> list[dict]:
    """List a namespaced resource, following Kubernetes continuation tokens."""
    items: list[dict] = []
    continuation = ""
    while True:
        query = {
            "limit": str(PAGE_SIZE),
            "labelSelector": label_selector,
        }
        if continuation:
            query["continue"] = continuation
        path = (
            f"{API_GROUP_VERSION}/namespaces/{namespace}/{resource}?{urlencode(query)}"
        )
        page = api_request(path)
        items.extend(page.get("items", []))
        continuation = page.get("metadata", {}).get("continue", "")
        if not continuation:
            return items


def is_successful_release(release: dict, application: str) -> bool:
    metadata = release.get("metadata", {})
    if metadata.get("labels", {}).get(APPLICATION_LABEL) != application:
        return False
    return any(
        condition.get("type") == "Released"
        and condition.get("status") == "True"
        and condition.get("reason") == "Succeeded"
        for condition in release.get("status", {}).get("conditions", [])
    )


def release_digests(
    releases: list[dict], application: str
) -> dict[str, dict[str, str]]:
    """Return the newest successful digest for each required component."""
    required_suffixes = {
        "mtaOps": "-mta-ops",
        "rsync": "-mta-rsync-transfer",
    }
    selected: dict[str, dict[str, str]] = {}
    successful = [r for r in releases if is_successful_release(r, application)]
    successful.sort(
        key=lambda release: release.get("metadata", {}).get("creationTimestamp", ""),
        reverse=True,
    )

    for release in successful:
        release_name = release.get("metadata", {}).get("name", "unknown")
        for image in release.get("status", {}).get("artifacts", {}).get("images", []):
            image_name = image.get("name", "")
            digest = image.get("shasum", "")
            if not digest.startswith("sha256:"):
                continue
            for component, suffix in required_suffixes.items():
                if component not in selected and image_name.endswith(suffix):
                    selected[component] = {
                        "digest": digest,
                        "release": release_name,
                        "image": image_name,
                    }
    return selected


def snapshot_digests(snapshot: dict) -> set[str]:
    digests = set()
    for component in snapshot.get("spec", {}).get("components", []):
        pullspec = component.get("containerImage", "")
        if "@sha256:" in pullspec:
            digests.add(pullspec.rsplit("@", 1)[1])
    return digests


def matching_snapshots(
    snapshots: list[dict], application: str, mta_ops_digest: str, rsync_digest: str
) -> list[dict]:
    required = {mta_ops_digest, rsync_digest}
    matches = []
    for snapshot in snapshots:
        labels = snapshot.get("metadata", {}).get("labels", {})
        if labels.get(APPLICATION_LABEL) != application:
            continue
        if required.issubset(snapshot_digests(snapshot)):
            matches.append(snapshot)
    return sorted(
        matches,
        key=lambda snapshot: snapshot.get("metadata", {}).get("creationTimestamp", ""),
        reverse=True,
    )


def scenario_status(snapshot: dict, scenario: str) -> dict | None:
    raw_status = (
        snapshot.get("metadata", {}).get("annotations", {}).get(STATUS_ANNOTATION, "[]")
    )
    try:
        entries = json.loads(raw_status)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError(f"Snapshot has invalid {STATUS_ANNOTATION} JSON") from error
    if not isinstance(entries, list):
        raise ValueError(f"Snapshot {STATUS_ANNOTATION} annotation is not a JSON array")
    return next(
        (
            entry
            for entry in entries
            if isinstance(entry, dict) and entry.get("scenario") == scenario
        ),
        None,
    )


def skip_reason(snapshot: dict, scenario: str) -> str | None:
    metadata = snapshot.get("metadata", {})
    labels = metadata.get("labels", {})
    annotations = metadata.get("annotations", {})
    trigger_value = labels.get("test.appstudio.openshift.io/run")
    if trigger_value:
        return f"Snapshot already has pending run label {trigger_value}"
    if TRIGGERED_ANNOTATION in annotations:
        return "poller trigger marker already exists"
    try:
        status = scenario_status(snapshot, scenario)
    except ValueError as error:
        return str(error)
    if status is not None:
        run_name = status.get("testPipelineRunName", "not recorded")
        return (
            f"ITS status already records {status.get('status', 'unknown')} "
            f"with PipelineRun {run_name}"
        )
    return None


def scenario_recorded_reason(snapshot: dict, scenario: str) -> str | None:
    """Report whether this Snapshot proves the scenario was already triggered."""
    metadata = snapshot.get("metadata", {})
    labels = metadata.get("labels", {})
    annotations = metadata.get("annotations", {})
    if labels.get("test.appstudio.openshift.io/run") == scenario:
        return "Konflux trigger label is present"

    marker_value = annotations.get(TRIGGERED_ANNOTATION)
    if marker_value:
        try:
            marker = json.loads(marker_value)
        except (TypeError, json.JSONDecodeError):
            return "poller trigger marker is malformed; refusing duplicate trigger"
        if not isinstance(marker, dict) or marker.get("scenario") == scenario:
            return "poller trigger marker is present"

    try:
        status = scenario_status(snapshot, scenario)
    except ValueError as error:
        return str(error)
    if status is not None:
        run_name = status.get("testPipelineRunName", "not recorded")
        return (
            f"Snapshot status records {status.get('status', 'unknown')} "
            f"with PipelineRun {run_name}"
        )
    return None


def choose_unprocessed_snapshot(
    candidates: list[dict], scenario: str
) -> tuple[dict | None, str | None, dict | None]:
    """Trigger once per digest pair, even when newer Snapshots reuse those digests."""
    for snapshot in candidates:
        try:
            status = scenario_status(snapshot, scenario)
        except ValueError as error:
            name = snapshot.get("metadata", {}).get("name", "unknown")
            return None, f"Snapshot {name} has invalid ITS status: {error}", None
        if status is not None:
            name = snapshot.get("metadata", {}).get("name", "unknown")
            run_name = status.get("testPipelineRunName", "not recorded")
            reason = (
                f"already processed via Snapshot {name}: status "
                f"{status.get('status', 'unknown')} with PipelineRun {run_name}"
            )
            return None, reason, status

        reason = scenario_recorded_reason(snapshot, scenario)
        if reason:
            name = snapshot.get("metadata", {}).get("name", "unknown")
            return None, f"already processed via Snapshot {name}: {reason}", None

    for snapshot in candidates:
        trigger_value = (
            snapshot.get("metadata", {})
            .get("labels", {})
            .get("test.appstudio.openshift.io/run")
        )
        if not trigger_value:
            return snapshot, None, None

    return (
        None,
        "all matching Snapshots have a different pending ITS trigger label",
        None,
    )


def observe_pipeline_run(namespace: str, status: dict) -> None:
    run_name = status.get("testPipelineRunName")
    if not run_name:
        log(
            "Snapshot status already records scenario result "
            f"{status.get('status', 'unknown')}; PipelineRun name is not recorded"
        )
        return

    path = f"{TEKTON_API_VERSION}/namespaces/{namespace}/pipelineruns/{run_name}"
    try:
        pipeline_run = api_request(path)
    except KubernetesAPIError as error:
        if "HTTP 404" in str(error):
            log(
                f"Snapshot records {status.get('status', 'unknown')} for PipelineRun "
                f"{run_name}; PipelineRun object is no longer available"
            )
            return
        raise

    condition = next(
        (
            item
            for item in pipeline_run.get("status", {}).get("conditions", [])
            if item.get("type") == "Succeeded"
        ),
        {},
    )
    log(
        f"ITS status={status.get('status', 'unknown')} PipelineRun={run_name} "
        f"condition={condition.get('status', 'unknown')} "
        f"reason={condition.get('reason', 'unknown')}"
    )


def trigger_snapshot(
    snapshot: dict,
    scenario: str,
    digest_info: dict[str, dict[str, str]],
    dry_run: bool,
) -> None:
    metadata = snapshot.get("metadata", {})
    name = metadata["name"]
    reason = skip_reason(snapshot, scenario)
    if reason:
        log(f"skip Snapshot {name}: {reason}")
        return

    marker = {
        "scenario": scenario,
        "triggeredAt": datetime.now(timezone.utc).isoformat(),
        "mtaOpsDigest": digest_info["mtaOps"]["digest"],
        "mtaOpsRelease": digest_info["mtaOps"]["release"],
        "rsyncDigest": digest_info["rsync"]["digest"],
        "rsyncRelease": digest_info["rsync"]["release"],
    }
    patch = {
        "metadata": {
            "resourceVersion": metadata.get("resourceVersion"),
            "labels": {"test.appstudio.openshift.io/run": scenario},
            "annotations": {TRIGGERED_ANNOTATION: json.dumps(marker, sort_keys=True)},
        }
    }
    if dry_run:
        log(f"DRY RUN: would trigger {scenario} on Snapshot {name}")
        return

    namespace = metadata.get("namespace") or load_namespace()
    path = f"{API_GROUP_VERSION}/namespaces/{namespace}/snapshots/{name}"
    api_request(path, method="PATCH", body=patch)
    log(f"triggered {scenario} on Snapshot {name}")


def run() -> None:
    namespace = load_namespace()
    application = os.environ.get("APPLICATION_NAME", "mta-8-3")
    scenario = os.environ.get("ITS_NAME", "mta-ops-test-its")
    dry_run = os.environ.get("POLL_DRY_RUN", "true").lower() in {"1", "true", "yes"}

    log(
        f"polling namespace={namespace} application={application} "
        f"scenario={scenario} dryRun={dry_run}"
    )
    releases = list_all("releases", namespace, f"{APPLICATION_LABEL}={application}")
    digest_info = release_digests(releases, application)
    if "mtaOps" not in digest_info or "rsync" not in digest_info:
        log(
            "waiting for successful MTA-Ops and rsync Releases; "
            f"found components={sorted(digest_info)}"
        )
        return

    log(
        "selected successful releases "
        f"mtaOps={digest_info['mtaOps']['release']} "
        f"rsync={digest_info['rsync']['release']}"
    )
    snapshots = list_all("snapshots", namespace, f"{APPLICATION_LABEL}={application}")
    candidates = matching_snapshots(
        snapshots,
        application,
        digest_info["mtaOps"]["digest"],
        digest_info["rsync"]["digest"],
    )
    if not candidates:
        log(
            "waiting for an application Snapshot containing both successful Release digests"
        )
        return

    candidate, reason, existing_status = choose_unprocessed_snapshot(
        candidates, scenario
    )
    if candidate is None:
        if existing_status is not None:
            if dry_run:
                log(
                    f"Snapshot ITS result={existing_status.get('status', 'unknown')} "
                    "(dry-run; PipelineRun lookup skipped)"
                )
            else:
                observe_pipeline_run(namespace, existing_status)
        log(f"skip digest pair: {reason}")
        return

    snapshot_name = candidate.get("metadata", {}).get("name")
    log(f"matched Snapshot {snapshot_name}")
    try:
        existing_status = scenario_status(candidate, scenario)
    except ValueError as error:
        log(f"skip Snapshot {snapshot_name}: {error}")
        return
    if existing_status is not None:
        observe_pipeline_run(namespace, existing_status)
        return
    trigger_snapshot(candidate, scenario, digest_info, dry_run)


if __name__ == "__main__":
    try:
        run()
    except (KubernetesAPIError, OSError, ValueError, KeyError) as error:
        log(f"ERROR: {error}")
        sys.exit(1)
