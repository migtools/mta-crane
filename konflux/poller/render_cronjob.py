#!/usr/bin/env python3
"""Render a self-contained CronJob using the adjacent poller.py source."""

import argparse
import json
from pathlib import Path


def build_cronjob(dry_run: bool = True) -> dict:
    poller_source = Path(__file__).with_name("poller.py").read_text(encoding="utf-8")
    return {
        "apiVersion": "batch/v1",
        "kind": "CronJob",
        "metadata": {
            "name": "mta-ops-its-poller",
            "namespace": "art-mta-tenant",
            "labels": {
                "app.kubernetes.io/name": "mta-ops",
                "app.kubernetes.io/component": "its-poller",
            },
        },
        "spec": {
            "schedule": "*/5 * * * *",
            "concurrencyPolicy": "Forbid",
            "startingDeadlineSeconds": 300,
            "successfulJobsHistoryLimit": 3,
            "failedJobsHistoryLimit": 5,
            "jobTemplate": {
                "spec": {
                    "backoffLimit": 0,
                    "activeDeadlineSeconds": 300,
                    "ttlSecondsAfterFinished": 86400,
                    "template": {
                        "metadata": {
                            "labels": {
                                "app.kubernetes.io/name": "mta-ops",
                                "app.kubernetes.io/component": "its-poller",
                            }
                        },
                        "spec": {
                            "serviceAccountName": "konflux-bot-2",
                            "automountServiceAccountToken": True,
                            "restartPolicy": "Never",
                            "securityContext": {
                                "runAsNonRoot": True,
                                "seccompProfile": {"type": "RuntimeDefault"},
                            },
                            "containers": [
                                {
                                    "name": "poller",
                                    "image": "registry.access.redhat.com/ubi9/python-311:latest",
                                    "imagePullPolicy": "IfNotPresent",
                                    "command": ["python3", "-c"],
                                    "args": [poller_source],
                                    "env": [
                                        {
                                            "name": "POLL_NAMESPACE",
                                            "value": "art-mta-tenant",
                                        },
                                        {
                                            "name": "APPLICATION_NAME",
                                            "value": "mta-8-3",
                                        },
                                        {
                                            "name": "ITS_NAME",
                                            "value": "mta-ops-test-its",
                                        },
                                        {
                                            "name": "POLL_DRY_RUN",
                                            "value": str(dry_run).lower(),
                                        },
                                        {
                                            "name": "PYTHONDONTWRITEBYTECODE",
                                            "value": "1",
                                        },
                                        {"name": "PYTHONUNBUFFERED", "value": "1"},
                                    ],
                                    "resources": {
                                        "requests": {"cpu": "25m", "memory": "64Mi"},
                                        "limits": {"cpu": "250m", "memory": "128Mi"},
                                    },
                                    "securityContext": {
                                        "allowPrivilegeEscalation": False,
                                        "capabilities": {"drop": ["ALL"]},
                                        "readOnlyRootFilesystem": True,
                                    },
                                }
                            ],
                        },
                    },
                }
            },
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live",
        action="store_true",
        help="render with live Snapshot patching enabled (default is dry-run)",
    )
    args = parser.parse_args()
    print(json.dumps(build_cronjob(dry_run=not args.live)))
