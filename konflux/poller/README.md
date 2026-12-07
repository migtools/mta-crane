# MTA-Ops ITS Release Poller Runbook

## What it does

`mta-ops-its-poller` runs every five minutes in `art-mta-tenant`. It uses the
existing `konflux-bot-2` ServiceAccount to:

1. Find the newest successful MTA-Ops and rsync Releases for application
   `mta-8-3` (`Released=True`, `reason=Succeeded`).
2. Match their immutable image digests to application Snapshots.
3. Check all matching Snapshots for an existing run of `mta-ops-test-its`.
4. If no run is recorded, label the newest eligible Snapshot to trigger the ITS.
5. Record a poller-owned annotation with the trigger request and digests.
6. After Tier 0 finishes, upload its JUnit report to RootCoz before cluster cleanup.

Konflux consumes the one-shot `test.appstudio.openshift.io/run` label. The
Snapshot's `test.appstudio.openshift.io/status` annotation retains the scenario
result and PipelineRun name after that label disappears. The poller uses either
that status or its own trigger annotation to prevent duplicates across Snapshots
that reuse the same digest pair.

**Any recorded ITS status counts as already run.** A failed/flaky run is not
automatically retried: each new run provisions two clusters. A new successful
Release digest pair can trigger a new run; an explicit manual retest is still
possible.

The poller does not query ART `/search`.

## RootCoz JUnit upload

The `upload-rootcoz` step runs first in the existing
`delete-fresh-clusters` Pipeline `finally` Task. Tekton runs `finally` Tasks in
parallel and does not support ordering them, so keeping upload and cleanup in
the same Task guarantees the upload attempt finishes before the debug delay and
cluster deletion begin.

The uploader submits the raw
`/workspace/shared-workspace/mta-crane/reports/junitreport.xml` file to
`POST <url>/submit` with `type=file` (no AI analysis). It tags the report with
the full MTA-Ops version, Snapshot name, PipelineRun name, and MTA-Ops/rsync
image digests. The version comes from the first `Version:` line printed by the
extracted `mta-ops version` command. For example, `Version: 8.3.5` yields
`8.3.5`; the later `crane-lib` version line is ignored. If a full
`major.minor.patch` value cannot be parsed, upload is skipped rather than
guessing from `mta-8-3` or another component's version.

`mta-ops-extract-image` writes that version to
`/workspace/shared-workspace/bin/mta-ops-version`; the final cleanup Task reads
the file. Snapshot metadata is used only for the Snapshot name and image digests.

RootCoz naming and metadata:

```text
name:   mta-ops-cli-tests-kflx-8.3.5-tier0
labels: mta-ops, mta-8.3.5, mta-ops-konflux-its
tags:   VERSION=8.3.5, SNAPSHOT, PIPELINE_RUN, MTA_OPS_DIGEST, RSYNC_DIGEST
```

There is deliberately no result/pass/fail tag; the JUnit XML contains the test
outcomes.

`konflux-bot-2` is used by the final cleanup Task to read the PipelineRun's
`appstudio.openshift.io/snapshot` label and fetch that Snapshot's name and image
digests. It is not used to determine the MTA-Ops version.

The Task reads the optional Secret `rootcoz-credentials`:

| Key | Use |
| --- | --- |
| `url` | RootCoz base URL; `/submit` is appended |
| `api_key` | Bearer token for the `mta-bot` identity |

If the Secret or JUnit file is missing, or RootCoz returns an error, the Task
logs a warning and continues to cluster cleanup. Upload status does not change
the Tier 0 result. A PipelineRun created before this change will not upload its
report; the updated Git-resolved Task is used by future PipelineRuns.

To verify an upload, inspect the final cleanup TaskRun:

```bash
PIPELINE_RUN_NAME='mta-ops-konflux-tier0-<suffix>'
TASKRUN=$(oc get taskruns -n art-mta-tenant \
  -l "tekton.dev/pipelineRun=${PIPELINE_RUN_NAME},tekton.dev/pipelineTask=delete-fresh-clusters" \
  -o jsonpath='{.items[0].metadata.name}')
POD=$(oc get taskrun "$TASKRUN" -n art-mta-tenant -o jsonpath='{.status.podName}')
oc logs "pod/$POD" -n art-mta-tenant --all-containers=true
```

## Current configuration

| Setting | Value |
| --- | --- |
| CronJob | `mta-ops-its-poller` |
| Namespace | `art-mta-tenant` |
| Schedule | `*/5 * * * *` |
| ServiceAccount | `konflux-bot-2` |
| Application | `mta-8-3` |
| ITS | `mta-ops-test-its` |
| Live mode | `POLL_DRY_RUN=false` after initial dry-run validation |
| Successful Job history | 3 Jobs |
| Finished Job TTL | 24 hours |

No ConfigMap is required. `render_cronjob.py` embeds the adjacent `poller.py`
source into the CronJob's container command. The ServiceAccount needs permission
to list Releases and Snapshots, patch Snapshots, and get the named PipelineRun.
It does not need ConfigMap permissions.

## Credential expiry and refresh

The downloadable `konflux-bot-2` kubeconfig used for interactive `oc` access
contains a token that expires every 30 days. When local commands start returning
`Unauthorized`, `401`, or an expired-token error, ask the ART team to refresh the
token and provide an updated kubeconfig. Replace the local kubeconfig and verify
access with `oc whoami` and the RBAC checks below. Never commit the kubeconfig or
paste its token into source files or logs.

The CronJob does not use that downloadable kubeconfig. It authenticates inside
the cluster with the `konflux-bot-2` ServiceAccount's mounted token. If scheduled
Jobs receive `401` or `403`, inspect their logs and verify the ServiceAccount and
namespace RBAC; ask the ART/cluster administrators for help if the in-cluster
credential or binding needs repair.

## Check whether it is running

Log in with an account that can read these objects, then select the tenant
namespace:

```bash
oc project art-mta-tenant
oc get cronjob mta-ops-its-poller \
  -o jsonpath='schedule={.spec.schedule} suspended={.spec.suspend} lastSchedule={.status.lastScheduleTime} lastSuccess={.status.lastSuccessfulTime} dryRun={.spec.jobTemplate.spec.template.spec.containers[0].env[?(@.name=="POLL_DRY_RUN")].value}{"\n"}'
```

List recent Jobs and inspect the latest one:

```bash
oc get jobs -l app.kubernetes.io/component=its-poller \
  --sort-by=.metadata.creationTimestamp \
  -o custom-columns='NAME:.metadata.name,START:.status.startTime,SUCCEEDED:.status.succeeded,FAILED:.status.failed'

LATEST_JOB=$(oc get jobs -l app.kubernetes.io/component=its-poller \
  --sort-by=.metadata.creationTimestamp -o name | tail -n 1)
oc logs "$LATEST_JOB" --all-containers=true
oc describe "$LATEST_JOB"
```

The CronJob has no explicit `timeZone`, so the schedule follows the cluster's
timezone. `.status.lastScheduleTime` is returned as a timestamp and the console
may display it in local time. Compare timestamps before concluding that a run was
missed.

## Interpret poller logs

- `waiting for successful MTA-Ops and rsync Releases`: one or both Releases are
  not yet successful or do not expose the expected component image.
- `waiting for an application Snapshot containing both successful Release
  digests`: the Releases are ready, but no matching application Snapshot exists
  yet.
- `already processed via Snapshot ... status TestFail/TestPassed/...`: the
  digest pair already has an ITS result; no retry is made.
- `poller trigger marker is present`: a previous trigger was written and the
  poller is waiting for Konflux to publish its status.
- `triggered mta-ops-test-its on Snapshot ...`: the live poller patched the
  Snapshot. Konflux should create the IntegrationTest PipelineRun.
- `DRY RUN: would trigger ...`: the poller matched a candidate but did not patch
  it. This message should only appear while `POLL_DRY_RUN=true`.
- `ERROR: ... HTTP 403`: check the ServiceAccount's namespace RBAC.
- `ERROR: ... connection` or timeout: check API reachability and the Job/Pod
  status with `oc describe job` and `oc describe pod`.

## Find the ITS result

Read the Snapshot status annotation. It records the scenario status and, when
available, the PipelineRun name:

```bash
oc get snapshot <snapshot-name> -o jsonpath='{.metadata.annotations.test\.appstudio\.openshift\.io/status}{"\n"}'
```

The poller only fetches PipelineRun status; it does not fetch task logs. To
inspect the run:

```bash
oc get pipelinerun <pipeline-run-name>
oc get taskruns -l tekton.dev/pipelineRun=<pipeline-run-name>
```

Use the relevant TaskRun name to inspect task logs:

```bash
oc logs <taskrun-pod-name> --all-containers=true
```

The `test.appstudio.openshift.io/run` label is one-shot and may be removed by
Konflux after consumption. Its absence does not mean the ITS never ran; check the
Snapshot status annotation instead.

## Manual retest of the same Snapshot

The poller will not automatically rerun a digest pair that already has a result,
including `TestFail`. If an operator decides a flaky result should be retried,
reapply the one-shot label explicitly:

```bash
oc label --overwrite snapshot <snapshot-name> \
  test.appstudio.openshift.io/run=mta-ops-test-its
```

This explicit action is separate from the poller's automatic path. It may create
two fresh test clusters; inspect the prior result and logs before requesting it.

## Update or recover the CronJob

Render and validate a safe dry-run version:

```bash
python3 konflux/poller/render_cronjob.py | oc apply --dry-run=server -f -
python3 konflux/poller/render_cronjob.py | oc apply -f -
```

After reviewing dry-run logs, render and apply live mode:

```bash
python3 konflux/poller/render_cronjob.py --live | oc apply --dry-run=server -f -
python3 konflux/poller/render_cronjob.py --live | oc apply -f -
```

To pause the poller without deleting it:

```bash
oc patch cronjob mta-ops-its-poller --type=merge -p '{"spec":{"suspend":true}}'
```

To resume it:

```bash
oc patch cronjob mta-ops-its-poller --type=merge -p '{"spec":{"suspend":false}}'
```

If the scheduled Jobs are failing, inspect the CronJob and recent Jobs first.
Do not switch to dry-run or manually retrigger unless the logs indicate a safe
reason to do so.

## RBAC checks

Use the ServiceAccount kubeconfig or an authorized impersonation context to
confirm the runtime permissions:

```bash
oc auth can-i list releases.appstudio.redhat.com -n art-mta-tenant
oc auth can-i list snapshots.appstudio.redhat.com -n art-mta-tenant
oc auth can-i patch snapshots.appstudio.redhat.com -n art-mta-tenant
oc auth can-i get pipelineruns.tekton.dev -n art-mta-tenant
```

The human/deployer identity also needs permission to create or update the
CronJob. Since the poller embeds its script, it does not require a ConfigMap.
